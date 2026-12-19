"""Papier-Boerse fuer den Kontroll-Zwilling (identische Datei in stbot, zerobot, dnabot und ltbbot).

Schalter in settings.json: "echtgeld": {"aktiv": true, "zwilling": true}. Der Bot handelt weiter mit Echtgeld und laesst
dieselben Strategien zusaetzlich auf Papier laufen. Kein Schluessel noetig: Kerzen und Kurse kommen oeffentlich von Bitget.

Konto (artifacts/papier/konto.json) im selben Format wie utils/papier.py der Papier-Bots: das Cockpit liest es
(Kontostand, offene Positionen mit SL/TP, geschlossene Trades). Daneben orders.json: das Orderbuch des Zwillings.

Buchung wie an der Boerse (isolierte Margin, USDT-Perpetuals, Hedge-Modus: je Symbol eine Long- und eine Short-Position):
  Market-Orders zum letzten Kurs +/- Spread 0,05 %, Taker 0,06 %. Limit-Orders fuellen als Maker (0,02 %) zum Limit,
  wenn der Kurs es erreicht; liegt das Limit beim Legen schon im Markt, sofort als Taker (wie Bitget).
  Trigger-Orders (Stopp, Ziel, Trigger-Entry, Trigger-Limit) und Trailing-Stopps loesen am Triggerpreis aus und fuellen
  als Market (Spread + Taker); Trigger-Limit wird nach dem Ausloesen zur Limit-Order.
  Nachkaeufe stocken die Position auf (Durchschnittspreis), reduceOnly-Orders schliessen ganz oder teilweise.
  Liquidation bei Einstieg -/+ (1/Hebel - 0,5 %): die Margin der Position ist weg.
  Funding: echte Bitget-Saetze zu jeder Abrechnungsstunde (wie papier.py).
Abrechnung: bei jedem Zugriff fuer das Symbol mit den abgeschlossenen 1m-Kerzen seit der letzten Pruefung (bei Luecken
ueber 3 Tage 15m). Kursweg je Kerze wie im stbot-Backtester: gruene Kerze Eroeffnung -> Tief -> Hoch -> Schluss, rote
Eroeffnung -> Hoch -> Tief -> Schluss. Neue Orders gelten ab der naechsten vollen Minute. Oeffnet die Kerze schon jenseits
eines Triggers (Luecke), fuellt die Order zur Eroeffnung.
Die Bots starten je Strategie eigene Prozesse: jeder Zugriff laeuft unter einer Dateisperre und liest den Stand neu,
sobald ein anderer Prozess die Dateien geaendert hat (Inode/mtime/Groesse).
"""
import json
import os
import time
import urllib.request
from contextlib import contextmanager

SPREAD = 0.0005
TAKER = 0.0006
MAKER = 0.0002
LIQ_PUFFER = 0.005
MIN_MS = 60_000
STUNDE_MS = 3_600_000
FUNDING_URL = ("https://api.bitget.com/api/v2/mix/market/history-fund-rate"
               "?symbol={sym}&productType=USDT-FUTURES&pageSize=100&pageNo={n}")
EPS = 1e-12
BEHALTEN_MS = 30 * 86_400_000          # erledigte Orders (gefuellt, ausgeloest, SL/TP) 30 Tage behalten
STORNO_BEHALTEN_MS = 2 * 86_400_000    # stornierte, nie ausgeloeste Einstiegs-Orders nur 2 Tage (2026-12-19): ltbbot
                                       # erneuert seine Baender jede Runde -> 54.000 Stornos = 19,5 MB orders.json,
                                       # jede Buchung lud/speicherte das (~1,2 s auf dem MiniPC). Gebraucht werden sie
                                       # nur, um "ausgeloest" von "storniert" zu unterscheiden; fehlt eine ID, gilt
                                       # sie als storniert -- fuer diese Orders ohnehin richtig.


def funding_saetze(symbol, seit_ms=0):
    """Funding-Abrechnungen von Bitget (oeffentlich) bis zurueck zu seit_ms: [(Zeit ms, Satz)], aufsteigend."""
    sym = symbol.split(":")[0].replace("/", "")
    out = {}
    for n in range(1, 11):
        with urllib.request.urlopen(FUNDING_URL.format(sym=sym, n=n), timeout=15) as r:
            d = json.loads(r.read())
        if str(d.get("code")) != "00000":
            raise RuntimeError(f"Bitget Funding {sym}: {d.get('msg')}")
        rows = d.get("data") or []
        out.update((int(x["fundingTime"]), float(x["fundingRate"])) for x in rows)
        if len(rows) < 100 or min(int(x["fundingTime"]) for x in rows) <= seit_ms:
            break
    return sorted(out.items())


def _now_ms():
    return int(time.time() * 1000)


def zwilling_aktiv(settings: dict) -> bool:
    """settings.json "echtgeld": {"aktiv": true, "zwilling": true}. Fehlt der Block: nur Echtgeld, kein Zwilling."""
    eg = settings.get("echtgeld") if isinstance(settings.get("echtgeld"), dict) else {}
    return bool(eg.get("aktiv", True)) and eg.get("zwilling") is True


def startkapital(settings: dict, standard: float = 100.0) -> float:
    eg = settings.get("echtgeld") if isinstance(settings.get("echtgeld"), dict) else {}
    return float(eg.get("papier_startkapital", standard))


def pos_seite(side, reduce):
    """Hedge-Modus: Eroeffnen buy=long/sell=short, Schliessen sell=long/buy=short."""
    if reduce:
        return "long" if side == "sell" else "short"
    return "long" if side == "buy" else "short"


class PapierBoerse:
    def __init__(self, ordner, start, ccxt_ex, now_fn=_now_ms, funding_fn=funding_saetze):
        self.ordner = os.path.abspath(ordner)
        os.makedirs(self.ordner, exist_ok=True)
        self.konto_pfad = os.path.join(self.ordner, "konto.json")
        self.orders_pfad = os.path.join(self.ordner, "orders.json")
        self.sperr_pfad = os.path.join(self.ordner, ".sperre")
        self.ex, self.now, self.funding_fn = ccxt_ex, now_fn, funding_fn
        self._start = float(start)
        self._tiefe = 0
        self.s = self.o = None
        self._stand = None                 # Datei-Stempel nach dem letzten eigenen Laden/Speichern
        with self.tx():
            pass

    # ------------------------------------------------------------------ Sperre + Speicher
    @staticmethod
    def _sperren(fh):
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except ImportError:                       # Windows (nur lokale Tests)
            import msvcrt
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    return
                except OSError:
                    time.sleep(0.05)

    @staticmethod
    def _entsperren(fh):
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except ImportError:
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)

    @contextmanager
    def tx(self):
        """Sperre + aktueller Stand von der Platte (neu geladen, wenn fremd geaendert); am Ende speichern (verschachtelbar)."""
        if self._tiefe:
            self._tiefe += 1
            try:
                yield
            finally:
                self._tiefe -= 1
            return
        fh = open(self.sperr_pfad, "a+")
        self._sperren(fh)
        try:
            # Neu laden nur, wenn ein anderer Prozess die Dateien seit unserem letzten Laden/Speichern geaendert hat
            stempel = self._stempel()
            if self.s is None or stempel is None or stempel != self._stand:
                self._laden()
            self._tiefe = 1
            try:
                yield
                self._speichern()
                self._stand = self._stempel()
            except BaseException:
                self._stand = None             # Speicherstand evtl. halb veraendert -> naechstes Mal frisch laden
                raise
        finally:
            self._tiefe = 0
            self._entsperren(fh)
            fh.close()

    def _stempel(self):
        """(Inode, mtime, Groesse) beider Dateien; os.replace erzeugt bei jedem Speichern eine neue Inode."""
        try:
            a, b = os.stat(self.konto_pfad), os.stat(self.orders_pfad)
        except OSError:
            return None
        return (a.st_ino, a.st_mtime_ns, a.st_size, b.st_ino, b.st_mtime_ns, b.st_size)

    def _laden(self):
        try:
            with open(self.konto_pfad, encoding="utf-8") as f:
                self.s = json.load(f)
        except (OSError, ValueError):
            self.s = {"start": self._start, "cash": self._start, "positions": [], "closed": [],
                      "einzahlungen": [], "erstellt_ms": self.now()}
        try:
            with open(self.orders_pfad, encoding="utf-8") as f:
                self.o = json.load(f)
        except (OSError, ValueError):
            self.o = {}
        self.o.setdefault("orders", [])
        self.o.setdefault("geprueft", {})
        self.o.setdefault("hebel", {})
        self.o.setdefault("n", 0)

    @staticmethod
    def _schreiben(pfad, daten, kompakt=False):
        tmp = pfad + ".tmp"
        # kompakt = schneller C-Encoder (indent erzwingt den reinen Python-Encoder; orders.json ~1 MB wird je
        # Strategie-Lauf ~20x gespeichert, 2026-12-09)
        text = json.dumps(daten, separators=(",", ":")) if kompakt else json.dumps(daten, indent=1)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, pfad)

    def _speichern(self):
        now = self.now()
        self.s["aktualisiert_ms"] = now
        frist, frist_storno = now - BEHALTEN_MS, now - STORNO_BEHALTEN_MS

        def behalten(x):
            if x["status"] == "open":
                return True
            if x["status"] == "canceled" and not x.get("ausgeloest_ms") and not x.get("reduce"):
                return x.get("ende_ms", now) >= frist_storno
            return x.get("ende_ms", now) >= frist
        self.o["orders"] = [x for x in self.o["orders"] if behalten(x)]
        self._schreiben(self.orders_pfad, self.o, kompakt=True)
        self._schreiben(self.konto_pfad, self.s)

    # ------------------------------------------------------------------ Abfragen
    def kurs(self, symbol):
        return float(self.ex.fetch_ticker(symbol)["last"])

    def position(self, symbol, side):
        return next((p for p in self.s["positions"] if p["symbol"] == symbol and p["side"] == side), None)

    def positionen(self, symbol=None):
        with self.tx():
            self.abrechnen(symbol)
            return [dict(p) for p in self.s["positions"] if symbol is None or p["symbol"] == symbol]

    def offene_orders(self, symbol=None):
        with self.tx():
            self.abrechnen(symbol)
            return [dict(x) for x in self.o["orders"]
                    if x["status"] == "open" and (symbol is None or x["symbol"] == symbol)]

    def order(self, oid):
        with self.tx():
            x = next((x for x in self.o["orders"] if x["id"] == str(oid)), None)
            if x is not None:
                self.abrechnen(x["symbol"])
            return dict(x) if x else None

    def frei(self):
        with self.tx():
            self.abrechnen()
            return float(self.s["cash"])

    def realisiert(self):
        """Kasse + gebundene Margin (ohne offene Gewinne/Verluste)."""
        with self.tx():
            self.abrechnen()
            return float(self.s["cash"] + sum(p["margin"] for p in self.s["positions"]))

    def kontowert(self):
        with self.tx():
            self.abrechnen()
            eq = self.s["cash"]
            for p in self.s["positions"]:
                try:
                    k = self.kurs(p["symbol"])
                    eq += p["margin"] + max(-p["margin"], self._pnl(p, k, p["qty"]))
                except Exception:
                    eq += p["margin"]
            return float(eq)

    def setze_hebel(self, symbol, hebel):
        with self.tx():
            self.o["hebel"][symbol] = max(1, int(float(hebel)))

    def hebel(self, symbol):
        return int(self.o["hebel"].get(symbol, 1))

    # ------------------------------------------------------------------ Orders legen
    def _neue_id(self):
        self.o["n"] += 1
        return f"papier-{self.now()}-{self.o['n']}"

    def _ab_ms(self):
        return (self.now() // MIN_MS + 1) * MIN_MS

    def _merke_pruefung(self, symbol):
        """Fuer ein bisher ruhiges Symbol beginnt die Abrechnung ab jetzt (nicht rueckwirkend)."""
        if not self._aktiv(symbol):
            self.o["geprueft"][symbol] = (self.now() // MIN_MS) * MIN_MS

    def _aktiv(self, symbol):
        return any(p["symbol"] == symbol for p in self.s["positions"]) or \
            any(x["symbol"] == symbol and x["status"] == "open" for x in self.o["orders"])

    def market(self, symbol, side, amount, reduce=False, pos_side=None, hebel=None, client_oid=None):
        """Sofort zum letzten Kurs (Spread + Taker). Gibt die erledigte Order zurueck."""
        with self.tx():
            self.abrechnen(symbol)
            amount = float(amount)
            ps = pos_side or pos_seite(side, reduce)
            kurs = self.kurs(symbol)
            px = kurs * (1 + SPREAD) if side == "buy" else kurs * (1 - SPREAD)
            x = {"id": self._neue_id(), "client_oid": client_oid, "symbol": symbol, "side": side, "pos_side": ps,
                 "typ": "market", "amount": amount, "reduce": bool(reduce), "status": "open",
                 "hebel": int(hebel or self.hebel(symbol)), "erstellt_ms": self.now(), "ab_ms": self.now()}
            self._merke_pruefung(symbol)
            if reduce:
                p = self.position(symbol, ps)
                if p is None:
                    raise ValueError(f"Papier: keine {ps}-Position {symbol} zum Schliessen")
                menge = min(amount, p["qty"])
                self._schliessen(p, menge, px, TAKER, "Market", self.now())
                x.update(amount=menge)
            else:
                self._eroeffnen(symbol, ps, amount, px, TAKER, x["hebel"], self.now())
            x.update(status="closed", fill_px=px, filled=x["amount"], ende_ms=self.now())
            self.o["orders"].append(x)
            return dict(x)

    def limit(self, symbol, side, amount, preis, reduce=False, pos_side=None, hebel=None, client_oid=None,
              sl_anhang=None):
        with self.tx():
            self.abrechnen(symbol)
            ps = pos_side or pos_seite(side, reduce)
            x = {"id": self._neue_id(), "client_oid": client_oid, "symbol": symbol, "side": side, "pos_side": ps,
                 "typ": "limit", "amount": float(amount), "preis": float(preis), "reduce": bool(reduce),
                 "status": "open", "hebel": int(hebel or self.hebel(symbol)), "erstellt_ms": self.now(),
                 "ab_ms": self._ab_ms(), "sl_anhang": float(sl_anhang) if sl_anhang else None}
            kurs = self.kurs(symbol)
            self._merke_pruefung(symbol)
            im_markt = kurs <= x["preis"] if side == "buy" else kurs >= x["preis"]
            if im_markt:                                # wie Bitget: sofort als Taker (hoechstens zum Limit)
                self._fuellen(x, self._taker_px(side, kurs, x["preis"]), TAKER, self.now())
            self.o["orders"].append(x)
            return dict(x)

    def trigger(self, symbol, side, amount, trigger, reduce=False, pos_side=None, hebel=None, limit_preis=None,
                plan="normal_plan", client_oid=None, sl_anhang=None):
        """Trigger-Market (limit_preis None) oder Trigger-Limit. Richtung aus dem aktuellen Kurs.
        sl_anhang: an den Einstieg GEHAENGTER Stopp (Bitget stopLossTriggerPrice) -- entsteht erst beim Fill als
        reduceOnly-Trigger plan 'loss_plan' ueber genau die gefuellte Menge."""
        with self.tx():
            self.abrechnen(symbol)
            ps = pos_side or pos_seite(side, reduce)
            kurs = self.kurs(symbol)
            trigger = float(trigger)
            x = {"id": self._neue_id(), "client_oid": client_oid, "symbol": symbol, "side": side, "pos_side": ps,
                 "typ": "trigger_limit" if limit_preis is not None else "trigger", "amount": float(amount),
                 "trigger": trigger, "richtung": "auf" if trigger >= kurs else "ab",
                 "preis": float(limit_preis) if limit_preis is not None else None, "reduce": bool(reduce),
                 "plan": plan, "status": "open", "hebel": int(hebel or self.hebel(symbol)),
                 "erstellt_ms": self.now(), "ab_ms": self._ab_ms(), "sl_anhang": float(sl_anhang) if sl_anhang else None}
            if reduce and self.position(symbol, ps) is None:
                raise ValueError(f"Papier: keine {ps}-Position {symbol} fuer reduceOnly-Trigger")
            self._merke_pruefung(symbol)
            self.o["orders"].append(x)
            self._sync_sl_tp(symbol)
            return dict(x)

    def trailing(self, symbol, side, amount, aktivierung, rueckzug, pos_side=None, client_oid=None):
        """Trailing-Stopp (reduceOnly): aktiv ab aktivierung, schliesst bei rueckzug (Anteil, 0.01 = 1 %) vom Extrem."""
        with self.tx():
            self.abrechnen(symbol)
            ps = pos_side or pos_seite(side, True)
            if self.position(symbol, ps) is None:
                raise ValueError(f"Papier: keine {ps}-Position {symbol} fuer Trailing-Stopp")
            x = {"id": self._neue_id(), "client_oid": client_oid, "symbol": symbol, "side": side, "pos_side": ps,
                 "typ": "trailing", "amount": float(amount), "aktivierung": float(aktivierung),
                 "rueckzug": float(rueckzug), "aktiv": False, "extrem": None, "reduce": True, "plan": "track_plan",
                 "status": "open", "erstellt_ms": self.now(), "ab_ms": self._ab_ms()}
            self.o["orders"].append(x)
            self._sync_sl_tp(symbol)
            return dict(x)

    def stornieren(self, oid):
        with self.tx():
            x = next((x for x in self.o["orders"] if x["id"] == str(oid) and x["status"] == "open"), None)
            if x is None:
                return False
            self.abrechnen(x["symbol"])
            if x["status"] != "open":
                return False
            x.update(status="canceled", ende_ms=self.now())
            self._sync_sl_tp(x["symbol"])
            return True

    def stornieren_alle(self, symbol, nur=None):
        """nur: None = alle, 'normal' = Limit/Market, 'trigger' = Trigger/Trailing."""
        with self.tx():
            self.abrechnen(symbol)
            n = 0
            for x in self.o["orders"]:
                if x["symbol"] != symbol or x["status"] != "open":
                    continue
                ist_trigger = x["typ"] in ("trigger", "trigger_limit", "trailing")
                if nur == "normal" and ist_trigger or nur == "trigger" and not ist_trigger:
                    continue
                x.update(status="canceled", ende_ms=self.now())
                n += 1
            self._sync_sl_tp(symbol)
            return n

    def schliessen(self, symbol, pos_side=None):
        """Position(en) sofort per Market schliessen (wie Flash-Close)."""
        with self.tx():
            self.abrechnen(symbol)
            n = 0
            for p in [p for p in self.s["positions"] if p["symbol"] == symbol
                      and (pos_side is None or p["side"] == pos_side)]:
                self.market(symbol, "sell" if p["side"] == "long" else "buy", p["qty"], reduce=True,
                            pos_side=p["side"])
                n += 1
            return n

    # ------------------------------------------------------------------ Buchungen
    @staticmethod
    def _pnl(p, px, menge):
        return (1 if p["side"] == "long" else -1) * (px - p["entry"]) * menge

    @staticmethod
    def liq_preis(entry, side, lev):
        d = 1 / lev - LIQ_PUFFER
        return entry * (1 - d) if side == "long" else entry * (1 + d)

    def _eroeffnen(self, symbol, side, menge, px, gebuehr, hebel, t_ms):
        if menge <= EPS:
            raise ValueError("Papier: Menge 0")
        hebel = max(1, int(hebel))
        margin, fee = menge * px / hebel, menge * px * gebuehr
        if margin + fee > self.s["cash"] + 1e-9:
            raise ValueError(f"Papier: zu wenig freies Guthaben ({self.s['cash']:.2f} USDT, noetig {margin + fee:.2f})")
        self.s["cash"] -= margin + fee
        p = self.position(symbol, side)
        if p is None:
            p = {"symbol": symbol, "side": side, "qty": 0.0, "entry": px, "lev": hebel, "margin": 0.0, "fee_in": 0.0,
                 "sl": None, "tp": None, "liq": None, "opened_ms": int(t_ms), "funding": 0.0, "funding_bis_ms": int(t_ms)}
            self.s["positions"].append(p)
        neu = p["qty"] + menge
        p["entry"] = (p["qty"] * p["entry"] + menge * px) / neu
        p["qty"] = neu
        p["margin"] += margin
        p["fee_in"] += fee
        p["lev"] = max(1, round(p["qty"] * p["entry"] / p["margin"])) if p["margin"] > 0 else hebel
        p["liq"] = self.liq_preis(p["entry"], side, p["qty"] * p["entry"] / p["margin"])
        self._sync_sl_tp(symbol)
        return p

    def _schliessen(self, p, menge, px, gebuehr, grund, t_ms, liquidiert=False, kerzen=None):
        t_ms = int(t_ms)
        funding_ok = self._funding(p, t_ms, kerzen)
        menge = min(menge, p["qty"])
        f = menge / p["qty"] if p["qty"] > 0 else 1.0
        m_teil, fee_in, fund = p["margin"] * f, p["fee_in"] * f, p.get("funding", 0.0) * f
        if liquidiert:
            px, gross, fee_out = p["liq"], -m_teil, 0.0
        else:
            gross, fee_out = self._pnl(p, px, menge), menge * px * gebuehr
        self.s["cash"] += max(0.0, m_teil + gross - fee_out)
        pnl = max(-m_teil, gross - fee_out) - fee_in + fund
        c = {"symbol": p["symbol"], "side": p["side"], "qty": menge, "entry": p["entry"], "exit": px, "lev": p["lev"],
             "margin": m_teil, "pnl": pnl, "fee": fee_in + fee_out, "funding": fund, "opened_ms": p["opened_ms"],
             "closed_ms": t_ms, "grund": grund}
        if not funding_ok:
            c["funding_unvollstaendig"] = True
        self.s["closed"].append(c)
        p["qty"] -= menge
        p["margin"] -= m_teil
        p["fee_in"] -= fee_in
        p["funding"] = p.get("funding", 0.0) - fund
        if p["qty"] <= EPS * max(1.0, menge) or p["margin"] <= 1e-9:
            self.s["positions"].remove(p)
            for x in self.o["orders"]:              # Positions-Orders (reduceOnly) erloeschen mit der Position
                if x["status"] == "open" and x["reduce"] and x["symbol"] == p["symbol"] and x["pos_side"] == p["side"]:
                    x.update(status="canceled", ende_ms=t_ms, grund="Position geschlossen")
        self._sync_sl_tp(p["symbol"])
        return pnl

    def _fuellen(self, x, px, gebuehr, t_ms, kerzen=None):
        """Order x zum Preis px ausfuehren. False, wenn sie nicht ausgefuehrt werden konnte (dann storniert)."""
        try:
            if x["reduce"]:
                p = self.position(x["symbol"], x["pos_side"])
                if p is None:
                    raise ValueError("keine Position")
                menge = min(x["amount"], p["qty"])
                grund = {"trailing": "Trailing"}.get(x["typ"]) or x.get("grund_name") or \
                    ("SL" if self._ist_stopp(x, p) else "TP" if x["typ"].startswith("trigger") else "Limit")
                self._schliessen(p, menge, px, gebuehr, grund, t_ms, kerzen=kerzen)
            else:
                menge = x["amount"]
                self._eroeffnen(x["symbol"], x["pos_side"], menge, px, gebuehr, x["hebel"], t_ms)
            x.update(status="closed", fill_px=px, filled=menge, ende_ms=int(t_ms))
            if not x["reduce"] and x.get("sl_anhang"):
                self._haenge_sl_an(x, menge, t_ms)
            return True
        except ValueError as e:
            x.update(status="canceled", ende_ms=int(t_ms), grund=str(e))
            return False

    def _haenge_sl_an(self, x, menge, t_ms):
        """Angehaengter Stopp eines gefuellten Einstiegs (wie Bitget 'loss_plan', gilt ab dem Fill)."""
        lng = x["pos_side"] == "long"
        self.o["orders"].append({
            "id": self._neue_id(), "client_oid": None, "symbol": x["symbol"], "side": "sell" if lng else "buy",
            "pos_side": x["pos_side"], "typ": "trigger", "amount": float(menge), "trigger": float(x["sl_anhang"]),
            "richtung": "ab" if lng else "auf", "preis": None, "reduce": True, "plan": "loss_plan",
            "status": "open", "hebel": x["hebel"], "erstellt_ms": int(t_ms), "ab_ms": int(t_ms),
            "anhang_von": x["id"]})
        self._sync_sl_tp(x["symbol"])

    @staticmethod
    def _ist_stopp(x, p):
        """reduceOnly-Trigger auf der Verlustseite des Einstiegs = Stopp, sonst Ziel."""
        t = x.get("trigger") or x.get("preis") or 0
        return t < p["entry"] if p["side"] == "long" else t > p["entry"]

    def _sync_sl_tp(self, symbol):
        """sl/tp/trail der Positionen aus den offenen reduceOnly-Orders (fuer Cockpit und Bot-Abfragen)."""
        for p in self.s["positions"]:
            if p["symbol"] != symbol:
                continue
            sl = tp = trail = None
            for x in self.o["orders"]:
                if x["status"] != "open" or not x["reduce"] or x["symbol"] != symbol or x["pos_side"] != p["side"]:
                    continue
                if x["typ"] == "trailing":
                    trail = x
                    continue
                t = x.get("trigger") if x["typ"] != "limit" else x.get("preis")
                if t is None:
                    continue
                if self._ist_stopp(x, p):
                    sl = t if sl is None else (max(sl, t) if p["side"] == "long" else min(sl, t))
                else:
                    tp = t if tp is None else (min(tp, t) if p["side"] == "long" else max(tp, t))
            p["sl"], p["tp"] = sl, tp
            p["trail"] = None if trail is None else {"aktivierung": trail["aktivierung"], "rueckzug": trail["rueckzug"],
                                                     "aktiv": trail["aktiv"], "extrem": trail["extrem"]}

    # ------------------------------------------------------------------ Funding
    def _funding(self, p, bis_ms, kerzen=None):
        seit = p.setdefault("funding_bis_ms", p["opened_ms"])
        p.setdefault("funding", 0.0)
        if bis_ms // STUNDE_MS <= seit // STUNDE_MS:
            return True
        try:
            saetze = self.funding_fn(p["symbol"], seit)
        except Exception:
            return False
        kurs_bei = {int(k[0]): float(k[1]) for k in (kerzen or [])}
        for t, satz in saetze:
            if seit < t <= bis_ms:
                betrag = (-1 if p["side"] == "long" else 1) * satz * p["qty"] * kurs_bei.get(t, p["entry"])
                self.s["cash"] += betrag
                p["funding"] += betrag
        p["funding_bis_ms"] = int(bis_ms)
        return True

    # ------------------------------------------------------------------ Abrechnung
    def _kerzen(self, symbol, seit_ms, bis_ms):
        tf, step = ("1m", MIN_MS) if bis_ms - seit_ms <= 3 * 86_400_000 else ("15m", 15 * MIN_MS)
        seit_ms = (seit_ms // step) * step
        out, since = [], seit_ms
        for _ in range(400):
            batch = self.ex.fetch_ohlcv(symbol, tf, since, 200)
            batch = [c for c in batch if c[0] >= since and c[0] + step <= bis_ms]
            if not batch:
                break
            out += batch
            since = batch[-1][0] + step
            if since + step > bis_ms:
                break
        return out, step

    def abrechnen(self, symbol=None):
        """Offene Orders und Positionen (eines Symbols oder aller) mit den Kerzen seit der letzten Pruefung abrechnen."""
        with self.tx():
            syms = [symbol] if symbol else sorted({p["symbol"] for p in self.s["positions"]} |
                                                  {x["symbol"] for x in self.o["orders"] if x["status"] == "open"})
            for sym in syms:
                if sym and self._aktiv(sym):
                    self._abrechnen_symbol(sym)

    def _abrechnen_symbol(self, sym):
        now = self.now()
        seit = int(self.o["geprueft"].get(sym) or (now // MIN_MS) * MIN_MS)
        if seit + MIN_MS > now:
            return
        try:
            kerzen, step = self._kerzen(sym, seit, now)
        except Exception:
            return                                     # Netz-Hickser: naechster Zugriff prueft dieselben Kerzen
        for k in kerzen:
            t, o, h, l, c = k[0], float(k[1]), float(k[2]), float(k[3]), float(k[4])
            weg = [o, l, h, c] if c >= o else [o, h, l, c]
            for i, px in enumerate(weg):
                self._punkt(sym, px, i == 0, t, t + step, kerzen)
            for p in self.s["positions"]:
                if p["symbol"] == sym:
                    self._funding(p, t + step, kerzen)
            self.o["geprueft"][sym] = t + step
            if not self._aktiv(sym):
                break
        if kerzen:
            self.o["geprueft"][sym] = max(self.o["geprueft"].get(sym, 0), kerzen[-1][0] + step)

    def _punkt(self, sym, px, eroeffnung, t, t_ende, kerzen):
        """Ein Punkt des Kurswegs: Liquidation, dann Positions-Orders (reduceOnly), dann Einstiegs-Orders."""
        for p in [p for p in self.s["positions"] if p["symbol"] == sym and p["opened_ms"] <= t]:
            if (px <= p["liq"]) if p["side"] == "long" else (px >= p["liq"]):
                self._schliessen(p, p["qty"], p["liq"], 0.0, "Liquidation", t_ende, liquidiert=True, kerzen=kerzen)
        offen = [x for x in self.o["orders"] if x["symbol"] == sym and x["status"] == "open" and x["ab_ms"] <= t]
        offen.sort(key=lambda x: (not x["reduce"], x["erstellt_ms"]))
        for x in offen:
            if x["status"] != "open":
                continue
            if x["typ"] == "trailing":
                self._trailing_punkt(x, px, eroeffnung, t_ende, kerzen)
            elif x["typ"] in ("trigger", "trigger_limit"):
                hit = px >= x["trigger"] if x["richtung"] == "auf" else px <= x["trigger"]
                if not hit:
                    continue
                fill = px if eroeffnung else x["trigger"]
                if x["typ"] == "trigger":
                    pf = fill * (1 + SPREAD) if x["side"] == "buy" else fill * (1 - SPREAD)
                    self._fuellen(x, pf, TAKER, t_ende, kerzen)
                else:                                     # Trigger-Limit -> Limit-Order
                    x["typ"], x["ausgeloest_ms"] = "limit", int(t)
                    if x["side"] == "buy" and fill <= x["preis"] or x["side"] == "sell" and fill >= x["preis"]:
                        self._fuellen(x, self._taker_px(x["side"], fill, x["preis"]), TAKER, t_ende, kerzen)
            elif x["typ"] == "limit":
                self._limit_punkt(x, px, eroeffnung, t_ende, kerzen)

    @staticmethod
    def _taker_px(side, kurs, limit):
        """Sofort ausfuehrbare Limit-Order: Kurs +/- Spread, aber nie schlechter als das Limit."""
        return min(kurs * (1 + SPREAD), limit) if side == "buy" else max(kurs * (1 - SPREAD), limit)

    def _limit_punkt(self, x, px, eroeffnung, t_ende, kerzen):
        hit = px <= x["preis"] if x["side"] == "buy" else px >= x["preis"]
        if hit:
            fill = (min(px, x["preis"]) if x["side"] == "buy" else max(px, x["preis"])) if eroeffnung else x["preis"]
            self._fuellen(x, fill, MAKER, t_ende, kerzen)

    def _trailing_punkt(self, x, px, eroeffnung, t_ende, kerzen):
        lng = x["pos_side"] == "long"
        if not x["aktiv"]:
            if (px >= x["aktivierung"]) if lng else (px <= x["aktivierung"]):
                x["aktiv"], x["extrem"] = True, px
            else:
                return
        x["extrem"] = max(x["extrem"], px) if lng else min(x["extrem"], px)
        stopp = x["extrem"] * (1 - x["rueckzug"]) if lng else x["extrem"] * (1 + x["rueckzug"])
        if (px <= stopp) if lng else (px >= stopp):
            fill = px if eroeffnung else stopp
            pf = fill * (1 - SPREAD) if x["side"] == "sell" else fill * (1 + SPREAD)
            self._fuellen(x, pf, TAKER, t_ende, kerzen)
        else:
            self._sync_sl_tp(x["symbol"])

    # ------------------------------------------------------------------ ccxt-aehnliche Ausgaben
    @staticmethod
    def ccxt_order(x):
        status = {"open": "open", "closed": "closed", "canceled": "canceled"}[x["status"]]
        trig = x.get("trigger") if x["typ"] in ("trigger", "trigger_limit") else \
            x.get("aktivierung") if x["typ"] == "trailing" else None
        typ = "limit" if x["typ"] in ("limit", "trigger_limit") else "market"
        plan = x.get("plan") or ("track_plan" if x["typ"] == "trailing" else None)
        return {"id": x["id"], "clientOrderId": x.get("client_oid"), "symbol": x["symbol"], "side": x["side"],
                "type": typ, "amount": x["amount"], "price": x.get("preis"), "triggerPrice": trig, "stopPrice": trig,
                "reduceOnly": x["reduce"], "status": status, "filled": x.get("filled", 0.0),
                "remaining": 0.0 if status == "closed" else x["amount"], "average": x.get("fill_px"),
                "timestamp": x["erstellt_ms"], "lastTradeTimestamp": x.get("ende_ms"),
                "info": {"orderId": x["id"], "posSide": x["pos_side"], "planType": plan, "papier": x["typ"],
                         "triggerPrice": trig, "tradeSide": "close" if x["reduce"] else "open",
                         "callbackRatio": x.get("rueckzug"), "planStatus": {"open": "live", "closed": "executed",
                                                                            "canceled": "cancelled"}[x["status"]]}}

    def ccxt_position(self, p, kurs=None):
        info = {"posSide": p["side"], "cTime": str(p["opened_ms"]), "holdSide": p["side"]}
        if kurs:
            info["markPrice"] = kurs
        upnl = self._pnl(p, kurs, p["qty"]) if kurs else 0.0
        return {"symbol": p["symbol"], "side": p["side"], "contracts": p["qty"], "contractSize": 1.0,
                "entryPrice": p["entry"], "markPrice": kurs, "unrealizedPnl": upnl, "initialMargin": p["margin"],
                "collateral": p["margin"], "leverage": p["lev"], "liquidationPrice": p["liq"],
                "stopLossPrice": p.get("sl"), "takeProfitPrice": p.get("tp"), "marginMode": "isolated",
                "notional": p["qty"] * (kurs or p["entry"]), "timestamp": p["opened_ms"], "info": info}
