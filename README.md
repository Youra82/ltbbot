# 📊 LTBBot – Envelope-Trading-Bot (RobotTraders-Modus, Long + Short)

<div align="center">

![LTBBot](https://img.shields.io/badge/LTBBot-RT--Modus-blue?style=for-the-badge)
[![Python](https://img.shields.io/badge/Python-3.8+-green?style=for-the-badge&logo=python)](https://www.python.org/)
[![CCXT](https://img.shields.io/badge/CCXT-4.3.5-red?style=for-the-badge)](https://github.com/ccxt/ccxt)
[![Bitget](https://img.shields.io/badge/Börse-Bitget%20USDT--M-00c4b4?style=for-the-badge)](https://www.bitget.com/)

**Mean-Reversion an Moving-Average-Envelopes auf Bitget-Perpetuals – Long im BTC-Aufwärtstrend, Short im BTC-Abwärtstrend,
wöchentlich neu gewähltes Team (aktuell 54 Strategien) auf 6h / 4h / 2h / 1h, höchstens 10 gleichzeitig offen,
Einsatz je Tag über das Phasen-Tor.**

[Strategie](#-die-strategie) • [Ergebnisse](#-ergebnisse) • [Phasen-Tor](#-phasen-tor-einsatz-je-tag-seit-2026-11-01) • [Pipeline](#-pipeline-und-zeitfenster) • [Installation](#-installation) • [Live-Trading](#-live-trading) • [Werkzeuge](#-werkzeuge) • [Wartung](#-wartung)

</div>

---

## 📌 Stand (2026-11-01)

| Baustein | Einstellung |
|---|---|
| Modus | `strategy_mode: "rt"` – RobotTraders-Original-Envelope, ehrlich nachgetestet |
| Seiten | **Long** wenn BTC-Tages-Close > SMA200, **Short** wenn BTC < SMA200 **und** < SMA50 |
| Portfolio | **wöchentlich neu** aus 137 bestätigten Configs, Quote 10–15 je Timeframe, jedes Symbol einmal – aktuell **54 Strategien** |
| Phasen-Tor | Einsatz je Tag **×0 bis ×2** nach der Vortags-Trefferquote aller Configs, nur soweit bewiesen (sonst ×1) – live und in allen Backtests |
| Gleichzeitig offen | **max. 10 Strategien** mit Position (Live und Backtest identisch) |
| Größe | Long **60 %**, Short **30 %** des Kontos je Position, **Hebel 2**, min. 5 USDT je Band |
| Prüfzeitraum | **OOS = fest die letzten 26 Wochen**; trainiert und ausgewählt wird nur davor |
| Wochen-Replay 25.05.–31.10.2026 | 23 Wochenteams wie live nachgestellt: **mit Tor +745 %, MaxDD 12,6 %** · ohne Tor +718 %, MaxDD 19,0 % · 478 Trades, Trefferquote 78 % |

> ⚠️ Im Training (10/2024–04/2026, inkl. Crash vom 10.10.2025) hatte dasselbe Portfolio einen **MaxDD von 55.9 %**.
> Die gute OOS-Phase ist kein Versprechen – siehe [Risiken](#️-risiken).

---

## 🤖 Die Strategie

![ltbbot RT-Modus: Long- und Short-Bänder an einer aktiven Config und die acht Bausteine](docs/rt_strategy_overview.png)

Der Bot legt um eine gleitende **Mitte** drei Bänder darunter (Long) und drei darüber (Short). Fällt der Kurs ins
untere Band, wird gekauft; der Gewinn wird an der **Mitte** mitgenommen. Short funktioniert spiegelbildlich, aber mit
eigenen, festen Parametern (die gespiegelten Long-Werte verloren im Test).

| Baustein | Long | Short | Config-Schalter |
|---|---|---|---|
| Mitte | vom Optimizer gesucht (SMA / EMA / Donchian …) | **EMA 20** | `average_type`, `average_period`, `strategy.short.*` |
| Bänder | 3 Bänder, vom Optimizer gesucht (RT-Standard −7 / −11 / −15 %) | **+10 / +14 / +18 %** | `envelopes`, `strategy.short.envelopes` |
| Einstieg | Trigger-Order **direkt am Band** (Docht genügt, kein Close nötig) | gleich | `strategy.entry_mode: "touch"` |
| Not-SL | je Band, vom Optimizer gesucht, nativ an der Entry-Order | **30 %** | `risk.stop_loss_pct`, `risk.short_stop_loss_pct` |
| Take-Profit | wandernde Mitte, jeden 15-Min-Zyklus neu gelegt | Short-Mitte | – |
| BTC-Filter | BTC-Tages-Close > SMA200 | BTC < SMA200 **und** < SMA50 | `strategy.btc_trend_filter`, `strategy.short.btc_filter: "sma200_sma50"` |
| Regime-Ausstieg | – | offene Shorts zu, sobald BTC wieder > SMA200 | `strategy.short.regime_exit: true` |
| Nach SL | Seite gesperrt, bis eine Kerze wieder **über** der Mitte schließt | spiegelbildlich | `strategy.reentry_after_sl: "cross_average"` |
| Größe | 60 % des Kontos, auf die Bänder verteilt | 30 % | `risk.position_size_pct`, `risk.short_position_size_pct` |
| Hebel | 2 | 2 | `risk.leverage` |
| Mindestorder | unter 5 USDT Notional wird auf die Bitget-Mindestorder angehoben und auf die Kontraktgröße aufgerundet | gleich | `risk.min_notional_bump`, `market.amount_step` |
| Positions-Grenze | höchstens 10 Strategien gleichzeitig mit Position, sonst keine neuen Einstiege | gleich | `live_trading_settings.max_concurrent_positions` |
| ADX / Trend-Sperren | keine | keine | `strategy.regime_filter: false` |

Live, Backtest und Portfolio-Simulator nutzen **dieselben Funktionen** aus
[`envelope_logic.py`](src/ltbbot/strategy/envelope_logic.py) (BTC-Filter, Sperre nach SL, Größe, Positions-Grenze,
Regime-Ausstieg). Tests: [`tests/test_rt_mode.py`](tests/test_rt_mode.py).

### 🧭 Welche Seite darf handeln?

![BTC-Tageschart mit SMA200 und SMA50: grün Long erlaubt, rot Short erlaubt, sonst Pause](docs/rt_btc_regime.png)

Grün = nur Long, rot = nur Short, dunkel = Pause (BTC unter SMA200, aber über SMA50 – typische Erholungsrallye, in der
Shorts früher verloren). Gemessen wird an der **letzten abgeschlossenen** BTC-Tageskerze, live wie im Backtest.

### 🧩 So entsteht ein Trade

![Entstehung eines Trades: Bänder, Kauf-Trigger, Fill im Docht, wandernder TP, Ausstieg an der Mitte](docs/rt_trade_lifecycle.png)

*Echter Backtest-Trade im OOS mit der ausgelieferten Config:*

1. **Kerze schließt** → Mitte und Bänder werden aus den *abgeschlossenen* Kerzen neu berechnet – kein Blick in die laufende Kerze.
2. **Filter prüfen**: BTC-Regime erlaubt die Seite, weniger als 10 Strategien haben eine Position, keine Sperre nach SL.
   Dann liegen Trigger-Orders an allen drei Bändern; jede trägt ihren eigenen Not-SL (Bitget legt ihn beim Fill an).
3. **Docht taucht ins Band** → Band 1, 2, 3 werden nacheinander gefüllt (tiefer = günstiger).
4. **TP wandert**: jeden 15-Min-Zyklus wird ein gebündelter TP an die aktuelle Mitte gelegt.
5. **Ausstieg an der Mitte** → alle Bänder schließen gemeinsam. Die Prozentzahlen im Bild sind Kursbewegung; aufs
   eingesetzte Kapital wirkt Hebel 2.

Geht der Kurs stattdessen bis zum Not-SL, sperrt der Bot diese Seite auf dem Coin, bis eine Kerze wieder über (Long)
bzw. unter (Short) der Mitte schließt (RobotTraders-`ReentryGuard`).

---

## 📈 Ergebnisse

### Wochen-Replay 25.05.2026 – 31.10.2026: wöchentliches Team, mit und ohne Phasen-Tor

So ehrlich wie möglich nachgestellt: An jedem Montag wählt der Portfolio-Optimierer das Team **nur mit Daten bis zu
diesem Montag** (26 Wochen Rückblick, Quote 10–15 je Timeframe). Mit diesem Team wird bis zum nächsten Montag gehandelt.
Fällt eine Strategie aus dem Team, macht sie keine neuen Einstiege mehr; offene Positionen laufen bis TP/SL aus, wie live.

![Wochen-Replay: Konto, Drawdown und Tagesfaktor des Phasen-Tors, mit und ohne Tor](docs/rt_weekly_replay_phase_gate.png)

| 1.000 USDT Start | Ohne Tor (bisher) | Mit Phasen-Tor |
|---|---|---|
| Endkapital | 8.185 USDT (+718 %) | **8.451 USDT (+745 %)** |
| Max. Drawdown | 19,0 % | **12,6 %** |
| Trades / Trefferquote | 478 / 77,8 % | 478 / 77,8 % |

- 23 Wochenteams mit 52–55 Strategien, zusammen 112 verschiedene Strategien und 263 Wechsel.
- Das Tor ändert nur die Größe, nicht die Trades. Den Unterschied machen vor allem die Tage nach schlechten Tagen
  (September/Oktober): Dort setzt das Tor weniger ein, der tiefste Rückgang wird um ein Drittel kleiner.
- **Vorsicht:** Ohne Feindaten gerechnet, und alle Strategien laufen mit ihren heutigen Parametern. Die absoluten
  Zahlen sind deshalb zu optimistisch; aussagekräftig ist der Vergleich (gleiche Teams, gleiche Daten).
- Der Optimierer auf dem VPS meldet für sein aktuelles Team noch viel höhere Werte (z. B. +2.131 %). Das ist ein
  Rückblick: Das Team wird auf genau dem Zeitraum ausgesucht, auf dem es gemessen wird – keine Prognose.

### Backtest 01.05.2026 – 07.10.2026 (Team vom 07.10., 20 USDT Gesamtkapital)

![Equity, Drawdown und gleichzeitig offene Strategien des Live-Portfolios seit 01.05.2026](docs/rt_backtest_equity.png)

| Kennzahl | Wert |
|---|---|
| Start → Ende | 20.00 → **85.63 USDT (+328.2 %)** |
| Max. Drawdown | **19.1 %** |
| Trades | 222 (Long 170, Short 52) |
| Trefferquote | 79 % |
| Ø je Trade | **+3.13 %** |
| Stop-Loss-Ausstiege | 7 |
| Gleichzeitig offen | max. 10 (Grenze wird erreicht, siehe unteres Feld) |

Das Portfolio wurde **nur mit Daten bis 07.04.2026** ausgewählt; alles ab 08.04.2026 ist echtes Out-of-Sample.
Bis Ende Mai gab es keinen Trade (BTC in der Pause-Zone), danach zuerst Shorts, ab August fast nur Longs.

### Die 35 Strategien im Live-Portfolio (Stand 07.10.2026)

![OOS-PnL jeder einzelnen Strategie des Live-Portfolios, gefärbt nach Timeframe](docs/rt_portfolio_strategies.png)

Jede Strategie hat das OOS-Gate einzeln bestanden oder läuft mit den RT-Standard-Parametern (gelb umrandet: Training
positiv, OOS nicht negativ). ETH, KNC und TRX (1h) hatten im OOS-Fenster kein einziges Signal und wurden allein wegen
ihres Trainings-Beitrags gewählt.

### Entscheidungen auf dem Weg hierher

| Datum | Änderung | Grund |
|---|---|---|
| 2026-10-04 | Rückkehr zum Envelope-Stand `9a404ef` | Breakout-Variante verworfen |
| 2026-10-05 | RT-Modus (Orders am Band, Not-SL, BTC-Filter, Sperre nach SL) | 846 Binance-Perps inkl. delisteter: nur Long + BTC-Filter **+0.86 %/Trade, t = 6.5** im OOS |
| 2026-10-05 | Short-Seite mit Schutzhebeln A (Regime-Ausstieg), B (SMA200 + SMA50), C (kleinere Shorts) | ohne BTC-Filter ruinierte Long + Short das Konto (−80 %) |
| 2026-10-06 | 60 % / Hebel 2 | größte Einstellung, bei der ein voller SL über 3 Bänder ~30 % des Kontos kostet |
| 2026-10-06 | OOS fest 26 Wochen, Training davor je Timeframe | nur die aktuelle Marktphase soll entscheiden |
| 2026-10-06 | 4 Timeframes mit Quote 10–15, max. 10 Positionen | mehr Signale, begrenzte Gleichzeitigkeit |
| 2026-10-07 | Telegram „Kapital voll im Einsatz“ nur noch bei Zustandswechsel | vorher eine Meldung je Strategie und Zyklus |
| 2026-11-01 | Phasen-Tor: Einsatz je Tag nach Vortags-Trefferquote, live + alle Backtests + Wochen-Optimierer | ltbbot-Configs gewinnen/verlieren gebündelt und die Phase hält an; Wochen-Replay MaxDD 19,0 → 12,6 % |

---

## 🧭 Marktphasen: wann der Bot verdient

Backtest des aktuellen Teams aus `settings.json` (35 Strategien, gemeinsames Kapital wie live), 2507 Trades vom 03.01.2024 bis 26.10.2026. Jeder Tag ist der BTC-Marktphase am Vortag zugeordnet,
gemessen an der BTC-Bewegung der letzten 30 Tage.

![BTC-Tageskerzen mit Marktphasen und Bot-Ergebnis](docs/img/marktphasen_btc.png)

**So liest man das Bild:**

- **Kerzen:** BTC-Tageskerzen, ein Jahr pro Zeile. Blau = Tag im Plus, rot = Tag im Minus. Gestrichelt: SMA200.
- **Hintergrund:** BTC-Marktphase, eingefärbt nach dem Ergebnis dieses Bots.
  - **Hellblau = günstig:** BTC in 30 Tagen −10 bis −3 % oder über +10 %. Im Schnitt **+38,4 % pro 30 Tage**.
  - **Beige = ungünstig:** alle übrigen Phasen. Im Schnitt **−1,2 % pro 30 Tage**.
- **Farbstreifen unter jedem Jahr:** Rendite des Bots über die letzten 30 Tage (mit Zinseszins). Kräftiges Blau = gut verdient, Rot = Verlust.

**Ergebnis nach BTC-Bewegung der letzten 30 Tage:**

| BTC in 30 Tagen | Rendite pro 30 Tage | Trades | Ø Trade (vom Konto) | Trefferquote |
|---|---|---|---|---|
| unter −10 % (Crash oder starke Korrektur) | −4,7 % | 154 | +0,38 % | 81 % |
| −10 bis −3 % | +15,7 % | 413 | +0,14 % | 68 % |
| ±3 % (seitwärts) | +6,5 % | 410 | +0,05 % | 69 % |
| +3 bis +10 % | −7,1 % | 514 | +0,04 % | 72 % |
| über +10 % (Rally) | +56,2 % | 1016 | +0,31 % | 76 % |

**Was man sieht:**

- Der Bot verdient vor allem in **starken Rallys** (über +10 % in 30 Tagen): etwa +56 % pro 30 Tage. Auch bei leicht fallendem BTC ist er gut (+16 %).
- Schwach ist er in Crashs (−5 %) und bei moderatem Anstieg (−7 %).
- Die Trefferquote ist in allen Phasen hoch (68–81 %). Die Verluste kommen aus wenigen großen Stop-Loss-Treffern.
- Die besten Zeiträume: März 2024 (+169 % in 30 Tagen), November–Dezember 2024 (+124 %) sowie September–Oktober 2026.
- Der schwächste Zeitraum: Oktober–November 2025 (−41 %), als BTC vom Hoch bei 113k auf 102k fiel.
- Aktuell (26.10.2026) liegt BTC in der Phase **−10 bis −3 %**. Für diesen Bot ist das eine günstige Phase. Im Backtest lagen die letzten 30 Tage bei +15,7 %.

**Einschränkung:** Das ist ein Backtest. Die Configs wurden auf Teilen dieses Zeitraums optimiert, deshalb sind die
absoluten Zahlen zu optimistisch. Aussagekräftig ist vor allem der Vergleich der Phasen untereinander. Die Phasen
wurden im Nachhinein bestimmt. Ein Filter „nur in günstigen Phasen handeln“ müsste erst vorab festgelegt auf
ungesehenen Daten bestehen, bevor er eingebaut wird.

---

## 🚦 Phasen-Tor: Einsatz je Tag (seit 2026-11-01)

Gewinnen oder verlieren viele Configs am selben Tag, hält diese Phase oft noch einen Tag an. Das Phasen-Tor nutzt das
für die **Einsatzgröße**. Welche Trades der Bot macht, bleibt gleich.

![Phasen-Tor: Tages-Trefferquote, Beweis-Anteil und Einsatz-Faktor seit 10/2024](docs/rt_phase_gate_mechanism.png)

Oben die Tages-Trefferquote aller bestätigten Configs. In der Mitte, wie weit das Tor seine Regel schon bewiesen hat:
anfangs 0 (Einsatz immer ×1), ab Frühjahr 2025 fast 1. Unten der Faktor, mit dem der Bot an jedem Tag seine Größe
multipliziert. Lücken = Tage mit weniger als 3 geschlossenen Trades (z. B. BTC-Pause-Zone).

- **Signal:** Trefferquote der gestern geschlossenen Trades aller bestätigten Configs, verglichen mit dem Durchschnitt.
- **Beweis statt Annahme:** Das Tor wirkt nur so stark, wie es seinen Nutzen bisher bewiesen hat. Dafür zählt ein
  Beweis-Konto einmal pro Tag (nicht pro Trade). Ohne Beweis bleibt der Einsatz ×1.
- **Einsatz:** ×0 bis ×2 (meist nahe 1). Fehlt der Vortag oder ist es aus, gilt ×1.
- **Wo es wirkt:** Live-Bot (`trade_manager`), Einzel-Backtest, Portfolio-Simulator, wöchentliche Portfolio-Optimierung,
  `show_results` und der tägliche Live-vs-Backtest-Bericht. Überall läuft dieselbe Funktion
  (`src/ltbbot/strategy/phase_gate.py`).
- **Tagesreihe:** `phase_gate_update.py` (startet täglich mit dem `master_runner`) schreibt
  `artifacts/phase_gate_state.json`. Der Erststand liegt in `deploy/phase_gate_seed.json`.
- **Ein/aus:** `settings.json` → `live_trading_settings.phase_gate_since` (Datum oder `null`).

Ergebnis im Wochen-Replay: siehe [Ergebnisse](#-ergebnisse) (MaxDD 19,0 → 12,6 %, gleiche 478 Trades).
Herkunft und Tests: `gewinn-forschung` (Labor 16, Übertragung, Wochen-Replay); Tests in `tests/test_phase_gate.py`.

---

## 🔁 Pipeline und Zeitfenster

![Pipeline: Kandidaten, Optuna-Suche nur im Training, OOS-Gate, Rückfall auf RT-Standard, Portfolio-Optimizer mit Quote, Live](docs/rt_pipeline.png)

![Zeitfenster: Training je Timeframe unterschiedlich lang, OOS fest die letzten 26 Wochen](docs/rt_oos_window.png)

| Schritt | Was passiert | Einstellung |
|---|---|---|
| Kandidaten | 102 liquideste Bitget-Coins × 6h / 4h / 2h / 1h | `optimization_settings.candidate_strategies` |
| Zeitfenster | OOS = letzte 26 Wochen bis gestern; Training davor: 6h/4h 1095, 2h 730, 1h 548 Tage | `oos_weeks`, `train_days_by_timeframe` ([`oos_window.py`](src/ltbbot/utils/oos_window.py)) |
| Optuna-Suche | Mitte, Bänder und Long-SL **nur auf dem Training**, K-Fold-Minimum gegen Zufallstreffer | `run_pipeline.sh` → `optimizer.py` |
| OOS-Gate | ≥ 5 OOS-Trades, Profit-Faktor ≥ 1.3, PnL > 0, DD ≤ 30 % → eigene Parameter | `min_oos_trades`, `min_oos_profit_factor` |
| Rückfall | sonst RT-Standard-Parameter, wenn Training > 0 und OOS ≥ 0 | – |
| Portfolio-Optimizer | wählt wöchentlich das beste Team auf den **letzten 26 Wochen bis heute** (wie stbot), Quote 10–15 je Timeframe, jedes Symbol einmal, schreibt es in `settings.json` | `backtest_lookback_weeks`, `portfolio_quota`, `auto_optimizer_scheduler.py` |
| Live | `master_runner.py` alle 15 Min, je Strategie ein Prozess | `live_trading_settings` |

Junge Coins ohne Historie bis zum Trainingsbeginn (z. B. auf 4h/6h vor 2023) werden übersprungen.

---

## 👯 Papier-Zwilling (Kontrolle)

ltbbot handelt mit Echtgeld. Auf Wunsch laufen dieselben Strategien zusätzlich als **Papier-Zwilling**. So lässt
sich jederzeit vergleichen, was die Strategie ohne die Eigenheiten des echten Kontos gemacht hätte.

```json
"echtgeld": {"aktiv": true, "zwilling": true, "papier_startkapital": 95}
```

- Der Zwilling läuft **nicht** im Echtgeld-Lauf, sondern versetzt mit eigenem Cron-Eintrag:
  `master_runner.py --zwilling` (setzt `LTBBOT_ZWILLING=1`). Die Strategien laufen nacheinander, immer nur ein
  Prozess, damit der MiniPC zur Viertelstunden-Spitze der Echtgeld-Läufe nicht voll läuft. Auf dem
  MiniPC ruft ein gemeinsamer Eintrag um :07/:22/:37/:52 alle Zwillinge nacheinander auf, unter der Sperre
  `~/zwillinge.lock`.
- Diese Runde bucht im Papierkonto `artifacts/papier/` (`konto.json` + `orders.json`, Kern `utils/papier_boerse.py`):
  - Trigger-Limit-Einstiege je Band mit angehängtem Stop-Loss (entsteht wie bei Bitget erst beim Fill als `loss_plan` über die gefüllte Menge), gebündelter TP und Market-Ausstiege
  - Spread 0,05 %, Taker 0,06 %, Maker 0,02 %, echte Funding-Sätze, Liquidation
  - Abrechnung über 1m-Kerzen; Orders gelten ab der nächsten vollen Minute
  - Dateisperre, weil die Strategie-Prozesse parallel laufen
- Der Zwilling hat einen eigenen Tracker `artifacts/tracker_zwilling/` und eigene Logs `logs/ltbbot_*_zwilling.log`.
- Auch die Stellen, an denen ltbbot das ccxt-Objekt direkt fragt (`fetch_positions`, `fetchClosedOrders`), liefern im Zwilling Papierdaten.
- Verwaiste Positionen und alte Kauf-Orders räumt der Zwilling im **Papierkonto** auf, nie im echten Konto. Der Health-Check schreibt im Zwilling nie in `settings.json`.
- Er schickt **keine Telegram-Nachrichten** und **keine Orders**. Er braucht keinen Schlüssel, weil Kurse und
  Märkte öffentlich von Bitget kommen.
- Fehlt `zwilling` oder steht es auf `false`, läuft ltbbot wie bisher nur mit Echtgeld.
- Das Cockpit erkennt den Zwilling über `cockpit.json` und zeigt ihn als **ltbbot-zwilling**.

---

## 💻 Installation

```bash
git clone https://github.com/Youra82/ltbbot.git
cd ltbbot
chmod +x install.sh && ./install.sh      # legt .venv an und installiert requirements.txt
```

Windows (nur Entwicklung/Backtests):

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### API-Zugang (`secret.json` im Hauptordner)

```json
{
  "ltbbot": [
    {
      "name": "DeinAccountName",
      "apiKey": "DEIN_API_KEY",
      "secret": "DEIN_SECRET",
      "password": "DEINE_API_PASSPHRASE"
    }
  ],
  "telegram": {
    "bot_token": "DEIN_BOT_TOKEN",
    "chat_id": "DEINE_CHAT_ID"
  }
}
```

⚠️ `secret.json` nie committen oder teilen. API-Key nur mit Trading-Rechten (keine Auszahlungen), IP-Whitelist aktivieren.

---

## 🔴 Live-Trading

### Cronjob (VPS)

```bash
crontab -e
```

```
*/15 * * * * /usr/bin/flock -n /home/ubuntu/ltbbot/ltbbot.lock /bin/sh -c "cd /home/ubuntu/ltbbot && .venv/bin/python3 master_runner.py >> /home/ubuntu/ltbbot/logs/cron.log 2>&1"
```

```bash
mkdir -p /home/ubuntu/ltbbot/logs
```

Manuell einen Zyklus auslösen:

```bash
cd /home/ubuntu/ltbbot && .venv/bin/python3 master_runner.py
```

Der Master Runner liest `settings.json::live_trading_settings.active_strategies`, startet je Strategie einen Prozess
und stößt zusätzlich die Scheduler an (täglicher Live-vs-Backtest-Check, tägliche Parameter-Suche für ein Paar,
wöchentliche Portfolio-Wahl).

### Telegram-Meldungen

- Neue Position mit Chart, TP/SL-Ausstiege, Regime-Ausstieg von Shorts
- **💤 Kapital voll im Einsatz** – einmal fürs ganze Konto, wenn das freie Guthaben ≤ 1 USDT fällt
  (das Kapital steckt dann als Margin in offenen Positionen, neue Einstiege pausieren automatisch)
- **✅ Wieder freies Kapital** – einmal, sobald wieder > 3 USDT frei sind
- Ergebnisse von Portfolio-Optimizer und Analysen

---

## 🧰 Werkzeuge

| Script | Zweck |
|---|---|
| `./run_pipeline.sh` | Optuna-Suche für Symbol(e)/Timeframe(s), leer = alle Kandidaten; speichert `config_*_envelope.json` |
| `./show_results.sh` | 1 Einzel-Backtests · 2 manuelle Portfolio-Simulation · 3 automatische Portfolio-Optimierung · 4 interaktive Charts |
| `python run_portfolio_optimizer.py --capital 20 --auto-write` | Portfolio wählen (Quote, MaxDD) und in `settings.json` schreiben; Equity-Chart + Excel bis heute |
| `./run_analysis.sh` | 10 Analysen (Walk-Forward, Slippage/Gebühren, Monte Carlo, Kelly, Korrelation, Tageszeit, Drawdown-Dauer …), Ergebnis per Telegram |
| `./show_status.sh` | Konfiguration, offene Positionen, Kontostand, letzte Logs |
| `python screen_volatility.py` | schneller Vorfilter neuer Coins (Kerzen-Kennzahlen, Historien-Check) |
| `python screen_candidates.py` | reduzierter Optuna-Screen, isoliert von der Produktion |
| `./push_configs.sh` | Configs + `settings.json` committen und pushen |

### Analysen (`run_analysis.sh`)

| # | Analyse | Frage |
|---|---|---|
| 1 | Walk-Forward Lookback | Wie viele Wochen Rückblick sind am robustesten? |
| 2 | Parameter Walk-Forward | Ist der SL-Wert optimal (×0.5 … ×2.0)? |
| 3 | Slippage & Gebühren | Bleibt der Bot nach realen Kosten profitabel? Break-Even-Gebühr |
| 4 | Monte Carlo | Drawdown- und Ruin-Verteilung über 10 000 Trade-Reihenfolgen |
| 5 | Anti-Korrelation | Welche Paare verlieren selten gleichzeitig? |
| 6 | Kelly | mathematisch optimale Größe je Paar |
| 7 | Regime | in welchen Marktphasen verdient die Strategie? |
| 8 | Tageszeit | bessere Einstiegs-Stunden/Sessions? |
| 9 | Drawdown-Dauer | wie lange dauern Verlustphasen? |
| 10 | Snapshot-Glättung | wird die wöchentliche Auswahl mit mehreren Stichtagen stabiler? |

```bash
.venv/bin/python3 src/ltbbot/analysis/analysis_runner.py --mode 4 --capital 20 --lookback 365 --simulations 10000
```

---

## 🛠️ Wartung

### Bot aktualisieren (VPS)

```bash
cd ~/ltbbot && ./update.sh
```

`update.sh` sichert `secret.json`, die VPS-eigenen Configs und `settings.json`-Werte, holt den neuesten Stand und
stellt die Sicherung wieder her. **Ausnahme:** enthält `deploy/release.json` eine neue `release_id`, werden Configs,
aktives Portfolio und Einstellungen **einmalig aus dem Repo übernommen** (vermerkt in `.applied_release`). So landen
neue Portfolios zuverlässig auf dem VPS, ohne dass spätere Updates die wöchentliche VPS-Auswahl überschreiben.

### Auto-Optimizer

```bash
# Portfolio-Wahl sofort erzwingen
cd ~/ltbbot && .venv/bin/python3 auto_optimizer_scheduler.py --force

# Logs
tail -f ~/ltbbot/logs/auto_optimizer_trigger.log
tail -f ~/ltbbot/logs/auto_parameter_optimizer_trigger.log

# alle Optimizer stoppen und Marker aufräumen
pkill -f "auto_optimizer_scheduler" ; pkill -f "run_pipeline_automated" ; pkill -f "optimizer.py"
rm -f ~/ltbbot/data/cache/.optimization_in_progress
```

Zeitplan: `optimization_settings.schedule` (Standard Samstag 15:00, alle 7 Tage).

### Logs

```bash
tail -f logs/cron.log
tail -n 100 logs/ltbbot_ETHUSDTUSDT_1h.log
grep -i "ERROR" logs/cron.log
```

### Tests

```bash
# sicher (ohne Live-Orders)
python -m pytest tests/ --ignore=tests/test_workflow.py -q
```

⚠️ `tests/test_workflow.py` bzw. `./run_tests.sh` platziert **echte Orders** auf Bitget – nur bewusst ausführen.

---

## 📂 Projekt-Struktur

```
ltbbot/
├── src/ltbbot/
│   ├── strategy/
│   │   ├── run.py                    # ein Zyklus für eine Strategie
│   │   ├── envelope_logic.py         # geteilte Logik Live + Backtest (Bänder, Filter, Größe, Grenzen)
│   │   ├── phase_gate.py             # Phasen-Tor: Einsatz-Faktor je Tag (Live + alle Backtests)
│   │   └── configs/                  # config_<COIN>USDTUSDT_<TF>_envelope.json
│   ├── analysis/
│   │   ├── optimizer.py              # Optuna-Suche + OOS-Gate
│   │   ├── backtester.py             # Einzel-Backtest
│   │   ├── portfolio_simulator.py    # Multi-Strategie-Simulation (gemeinsames Kapital)
│   │   ├── portfolio_optimizer.py    # Auswahl mit Quote und DD-Grenze
│   │   ├── analysis_runner.py        # run_analysis.sh
│   │   └── show_results.py           # show_results.sh
│   └── utils/
│       ├── trade_manager.py          # Live: Orders, SL/TP, Sperren, Telegram
│       ├── exchange.py               # Bitget via CCXT
│       ├── oos_window.py             # Training-/OOS-Fenster je Timeframe
│       └── telegram.py
├── docs/                             # README-Grafiken
├── deploy/release.json               # Release-Kennung für update.sh
├── deploy/phase_gate_seed.json       # Phasen-Tor: Erststand der Tagesreihe
├── tests/
├── master_runner.py                  # Einstieg für Cron
├── run_pipeline.sh / run_portfolio_optimizer.py / show_results.sh / run_analysis.sh
├── auto_optimizer_scheduler.py       # wöchentliche Portfolio-Wahl
├── auto_parameter_optimizer_scheduler.py  # tägliche Parameter-Suche (1 Paar)
├── daily_live_vs_backtest_check.py   # täglicher Abgleich Live vs. Backtest
├── phase_gate_update.py              # Phasen-Tor: tägliche Tagesreihe → artifacts/phase_gate_state.json
├── settings.json
└── secret.json                       # nicht committen!
```

---

## ⚠️ Risiken

- **Hohe Drawdowns möglich.** Im Training lag der MaxDD des aktuellen Portfolios bei 55.9 % (Crash 10.10.2025).
  An marktweiten Crash-Tagen fallen viele Coins gleichzeitig in ihre Bänder – die Positions-Grenze von 10 begrenzt das,
  verhindert es aber nicht.
- **Kleines Konto:** Bei ~20 USDT hebt die Bitget-Mindestorder (5 USDT Notional) einzelne Bänder über die geplante Größe.
- **Lange Pausen:** Liegt BTC zwischen SMA50 und SMA200, handelt der Bot gar nicht.
- **Hebel 2:** Ein voller Stop über drei Bänder kostet bis zu ~30 % des Kontos.
- **OOS ist kurz:** 26 Wochen sind eine einzige Marktphase. Vergangene Ergebnisse garantieren nichts.
- **Phasen-Tor:** Nach guten Tagen setzt der Bot bis zu ×1,5–2 ein. Kippt die Phase über Nacht, ist der Verlust an
  diesem Tag größer als ohne Tor. Ausschalten: `phase_gate_since: null`.

Nur Kapital einsetzen, dessen Verlust verkraftbar ist.

---

## 🙏 Credits

Strategie-Grundlage: [RobotTraders](https://github.com/RobotTraders) Envelope · gebaut mit
[CCXT](https://github.com/ccxt/ccxt), [Optuna](https://optuna.org/), [Pandas](https://pandas.pydata.org/), [Matplotlib](https://matplotlib.org/).

<div align="center">

[🔝 Nach oben](#-ltbbot--envelope-trading-bot-robottraders-modus-long--short)

</div>
