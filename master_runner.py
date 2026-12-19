# master_runner.py
import json
import subprocess
import sys
import os
import time
import logging

# Pfad anpassen, damit die utils importiert werden können
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = SCRIPT_DIR
sys.path.append(os.path.join(PROJECT_ROOT, 'src'))
from ltbbot.utils.team_history import record_team, strategy_key
from ltbbot.utils.papier_boerse import zwilling_aktiv, startkapital

# Importiere Exchange nur noch, wenn Balance Check wieder rein soll
# from ltbbot.utils.exchange import Exchange

# Logging Setup (einfach)
log_dir = os.path.join(PROJECT_ROOT, 'logs')
os.makedirs(log_dir, exist_ok=True)
log_file = os.path.join(log_dir, 'master_runner.log')
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(levelname)s - %(message)s',
                    handlers=[logging.FileHandler(log_file), logging.StreamHandler()])

def _speicher_frei_mb():
    """MemAvailable in MB (Linux); None, wenn unbekannt (dann keine Bremse)."""
    try:
        with open('/proc/meminfo') as f:
            for z in f:
                if z.startswith('MemAvailable:'):
                    return int(z.split()[1]) // 1024
    except Exception:
        return None
    return None


def _speicher_abwarten(log=print, mindest_mb=1000, max_warten_s=600):
    """Zwilling: nur starten, wenn genug Speicher frei ist (die Echtgeld-Spitze hat Vorrang). Wartet hoechstens
    max_warten_s; False = weiter knapp -> diese Strategie in diesem Lauf auslassen."""
    t0 = time.time()
    while True:
        frei = _speicher_frei_mb()
        if frei is None or frei >= mindest_mb:
            return True
        if time.time() - t0 >= max_warten_s:
            log(f"[ZWILLING] nur {frei} MB frei -- Strategie in diesem Lauf ausgelassen")
            return False
        time.sleep(10)


def _optimierung_laeuft(max_alter_h=12):
    """Name des Bots, dessen Optimierung gerade laeuft, sonst None. Sucht in allen Bot-Ordnern neben diesem (bis 3
    Ebenen tief, ohne versteckte Ordner wie .venv) nach frischen Marken ".*_in_progress" -- erkennt so auch neu
    hinzugekommene Bots. Aelter als 12 h = Rest eines abgebrochenen Laufs (z. B. OOM), zaehlt nicht. Laeuft eine
    Optimierung, setzt die Zwillingsrunde aus: Optimierer und Zwillinge sollen den MiniPC nie gleichzeitig belasten."""
    import glob
    import time as _t
    basis = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for muster in ('*', '*/*', '*/*/*'):
        for p in glob.glob(os.path.join(basis, muster, '.*_in_progress')):
            try:
                if _t.time() - os.path.getmtime(p) < max_alter_h * 3600:
                    return os.path.relpath(p, basis).split(os.sep)[0]
            except OSError:
                pass
    return None


def _zwilling_runde(settings, team_list, python_executable, bot_runner_script):
    """Papier-Zwilling (settings.json \"echtgeld\": {\"aktiv\": true, \"zwilling\": true}): dieselben Strategien
    noch einmal mit LTBBOT_ZWILLING=1 -- Papierkonto artifacts/papier, Tracker artifacts/tracker_zwilling, keine
    Orders an Bitget, kein Telegram. Waisen und liegengebliebene Kauf-Orders aus dem PAPIERkonto, nicht dem echten."""
    from ltbbot.utils.exchange import PapierExchange
    zw_list = [s for s in team_list if isinstance(s, dict) and s.get('active') and s.get('symbol') and s.get('timeframe')]
    active_symbols = {s['symbol'] for s in zw_list}
    try:
        pex = PapierExchange(os.path.join(SCRIPT_DIR, 'artifacts', 'papier'), startkapital(settings))
        for _sym, _oid in pex.cancel_stale_entry_orders(active_symbols):
            logging.info(f"[ZWILLING] alte Kauf-Order {_oid} auf {_sym} (nicht in active_strategies) storniert.")
        tracker_dir = os.path.join(SCRIPT_DIR, 'artifacts', 'tracker_zwilling')
        for orph in sorted({p['symbol'] for p in pex.fetch_all_open_positions()} - active_symbols):
            prefix = orph.replace('/', '-').replace(':', '-') + '_'
            cands = sorted(((os.path.getmtime(os.path.join(tracker_dir, fn)), fn) for fn in os.listdir(tracker_dir)
                            if fn.startswith(prefix) and fn.endswith('.json')), reverse=True) if os.path.isdir(tracker_dir) else []
            if not cands:
                logging.warning(f"[ZWILLING] verwaiste Papierposition {orph} ohne Tracker -- uebersprungen.")
                continue
            zw_list.append({'symbol': orph, 'timeframe': cands[0][1][len(prefix):-len('.json')], 'active': True,
                            'manage_only': True})
    except Exception as e:
        logging.error(f"[ZWILLING] Housekeeper fehlgeschlagen: {e}")
    # NACHEINANDER (immer nur ein Prozess) -- versetzter eigener Cron, nicht zur Echtgeld-Spitze (OOM 09.12.2026)
    for s in zw_list:
        command = [python_executable, bot_runner_script, '--symbol', s['symbol'], '--timeframe', s['timeframe']]
        if s.get('manage_only'):
            command.append('--manage-only')
        logging.info(f"[ZWILLING] {s['symbol']} ({s['timeframe']})")
        if not _speicher_abwarten(logging.info):
            continue
        try:
            subprocess.run(command, env={**os.environ, 'LTBBOT_ZWILLING': '1'}, timeout=300)
        except subprocess.TimeoutExpired:
            logging.error(f"[ZWILLING] {s['symbol']}_{s['timeframe']} nach 300s abgebrochen")
        except Exception as e:
            logging.error(f"[ZWILLING] {s['symbol']}_{s['timeframe']} fehlgeschlagen: {e}")


def zwilling_main():
    """Nur der Papier-Zwilling ("echtgeld": {"aktiv": true, "zwilling": true}) -- eigener, versetzter Cron
    (master_runner.py --zwilling). Dieselbe Strategieauswahl wie die Echtgeld-Runde (eine Strategie je Symbol),
    keine Optimizer, kein Tagesabgleich, kein Schluessel."""
    with open(os.path.join(SCRIPT_DIR, 'settings.json'), 'r') as f:
        settings = json.load(f)
    if not zwilling_aktiv(settings):
        return
    live_settings = settings.get('live_trading_settings', {})
    strategy_list = [s for s in live_settings.get('active_strategies', []) if isinstance(s, dict) and s.get('active')]
    if live_settings.get('use_auto_optimizer_results', False) and not strategy_list:
        f = os.path.join(SCRIPT_DIR, 'artifacts', 'results', 'last_optimizer_run.json')
        if os.path.exists(f):
            strategy_list = [{'symbol': e['symbol'], 'timeframe': e['timeframe'], 'active': True}
                             for e in json.load(open(f)).get('saved', [])]
    team, gesehen = [], set()
    for s in strategy_list:
        if s.get('symbol') in gesehen:
            continue
        gesehen.add(s.get('symbol'))
        team.append(s)
    opt = _optimierung_laeuft()
    if opt:
        # Waehrend einer Optimierung nur Strategien mit frischem Kerzenschluss (30 min): sonst bleiben die Band-Orders
        # des Zwillings auf dem alten Durchschnitt liegen, waehrend Echtgeld sie nach dem Kerzenschluss erneuert.
        from zwilling_takt import frischer_kerzenschluss
        team = [s for s in team if frischer_kerzenschluss(s.get('timeframe'), 30)]
        if not team:
            print(f"[ZWILLING] Optimierung von {opt} laeuft -- Zwillingsrunde ausgesetzt", flush=True)
            return
        print(f"[ZWILLING] Optimierung von {opt} laeuft -- nur {len(team)} Strategie(n) mit frischem "
              f"Kerzenschluss", flush=True)
    _zwilling_runde(settings, team, os.path.join(SCRIPT_DIR, '.venv', 'bin', 'python3'),
                    os.path.join(SCRIPT_DIR, 'src', 'ltbbot', 'strategy', 'run.py'))


def main():
    """
    Der Master Runner für den ltbbot (Envelope Strategie).
    - Liest die settings.json.
    - Startet für jede als "active" markierte Strategie einen separaten run.py Prozess.
    - Dieser Runner läuft EINMAL durch und wird durch den Cronjob regelmäßig neu aufgerufen.
    """
    settings_file           = os.path.join(SCRIPT_DIR, 'settings.json')
    last_optimizer_run_file = os.path.join(SCRIPT_DIR, 'artifacts', 'results', 'last_optimizer_run.json')
    bot_runner_script       = os.path.join(SCRIPT_DIR, 'src', 'ltbbot', 'strategy', 'run.py')
    secret_file             = os.path.join(SCRIPT_DIR, 'secret.json')

    # Finde den Python-Interpreter in der venv
    python_executable = os.path.join(SCRIPT_DIR, '.venv', 'bin', 'python3')
    if not os.path.exists(python_executable):
        logging.critical(f"Fehler: Python-Interpreter in der venv nicht gefunden unter {python_executable}")
        return

    logging.info("=======================================================")
    logging.info("ltbbot Master Runner v1.1 (Cronjob-basiert)")
    logging.info("=======================================================")

    try:
        with open(settings_file, 'r') as f:
            settings = json.load(f)

        with open(secret_file, 'r') as f:
            secrets = json.load(f)

        if not secrets.get('ltbbot'): # Prüfe auf den richtigen Key
            logging.critical("Fehler: Kein 'ltbbot'-Account in secret.json gefunden.")
            return

        live_settings = settings.get('live_trading_settings', {})
        use_autopilot = live_settings.get('use_auto_optimizer_results', False)

        strategy_list = []
        if use_autopilot:
            # Portfolio-Optimizer schreibt direkt in active_strategies — das ist die
            # autoritative Quelle. last_optimizer_run.json dient nur als Legacy-Fallback.
            logging.info("Modus: Autopilot. Lese Strategien aus active_strategies (Portfolio-Optimizer)...")
            strategy_list = [
                s for s in live_settings.get('active_strategies', [])
                if s.get('active')
            ]
            if not strategy_list:
                logging.warning("  → Keine aktiven Strategien in settings.json. Pruefe last_optimizer_run.json...")
                if os.path.exists(last_optimizer_run_file):
                    with open(last_optimizer_run_file, 'r') as f:
                        run_data = json.load(f)
                    saved = run_data.get('saved', [])
                    strategy_list = [
                        {'symbol': e['symbol'], 'timeframe': e['timeframe'], 'active': True}
                        for e in saved
                    ]
                if not strategy_list:
                    logging.warning("  → Kein Fallback gefunden. Ueberspringe.")
        else:
            logging.info("Modus: Manuell. Lese Strategien aus den manuellen Einstellungen...")
            strategy_list = live_settings.get('active_strategies', [])

        # ==========================================================
        # Hoechstens EINE Strategie pro Symbol (2026-10-02)
        # ==========================================================
        # Bitget fuehrt pro Symbol und Richtung nur EINE Position, und jede Strategie
        # storniert in cancel_strategy_orders() alle Orders des Symbols, die nicht in
        # IHREM Tracker stehen. Zwei aktive Strategien auf demselben Symbol (z.B.
        # FIL 4h + FIL 6h) stornierten sich so gegenseitig die Stop-Loss-Orders --
        # live 2026-10-02: offene Positionen ohne Stop, 6 Notfall-Zwangsschliessungen.
        # Der Portfolio-Optimizer waehlt bereits nur ein Timeframe pro Symbol; diese
        # Sperre faengt jede andere Quelle ab (manuelle Liste, Release, Fallback).
        _seen_symbols = set()
        _deduped = []
        for _s in strategy_list:
            if not isinstance(_s, dict) or not _s.get('active', False):
                _deduped.append(_s)
                continue
            if _s.get('symbol') in _seen_symbols:
                logging.warning(f"⚠️ {_s.get('symbol')} ({_s.get('timeframe')}) übersprungen: für dieses Symbol läuft "
                                f"bereits eine andere Strategie (nur eine pro Symbol erlaubt, sonst stornieren "
                                f"sich die Strategien gegenseitig die Stop-Loss-Orders).")
                continue
            _seen_symbols.add(_s.get('symbol'))
            _deduped.append(_s)
        strategy_list = _deduped
        team_list = list(strategy_list)   # fuer den Papier-Zwilling (eigene Waisen aus dem Papierkonto)

        # ==========================================================
        # Housekeeper: verwaiste Positionen aufspueren und mitlaufen lassen
        # ==========================================================
        # Wird ein Symbol aus active_strategies entfernt (manuell oder durch den
        # woechentlichen Auto-Optimizer, der hier gerade aktiv ist -- siehe
        # use_auto_optimizer_results oben), aber es liegt noch eine offene
        # Position vor, wuerde master_runner sie nie wieder anfassen: kein
        # SL/TP-Management, kein Trailing mehr, obwohl der zugehoerige
        # SL/TP-Trigger auf Bitget weiterlaeuft -- Ghost-Trigger-Risiko, exakt
        # das Muster das bei mbot gefunden und dort per active_positions.json +
        # kontoweitem Position-Check gefixt wurde (siehe master_runner.py dort).
        # ltbbot hat keine zentrale active_positions.json, aber pro Symbol/TF
        # eine Tracker-Datei in artifacts/tracker/ -- daraus laesst sich die
        # wahrscheinliche (Symbol, Timeframe)-Kombination einer verwaisten
        # Position ableiten (juengste Tracker-Datei fuer das Symbol, da Bitget
        # Positionen nicht nach Strategie/Timeframe taggt).
        try:
            from ltbbot.utils.exchange import Exchange
            active_symbols = {s.get('symbol') for s in strategy_list if isinstance(s, dict)}
            position_symbols = set()
            for account in secrets.get('ltbbot', []):
                exch = Exchange(account)
                if not exch.markets:
                    continue
                for p in exch.fetch_all_open_positions():
                    if p.get('symbol'):
                        position_symbols.add(p['symbol'])
                # Kauf-Orders von Symbolen ausserhalb active_strategies (z.B. nach Release-/Portfolio-
                # Wechsel liegengeblieben) stornieren -- sonst werden sie spaeter ungesteuert gefuellt.
                try:
                    for _sym, _oid in exch.cancel_stale_entry_orders(active_symbols):
                        logging.warning(f"Housekeeper: liegengebliebene Kauf-Order {_oid} auf {_sym} "
                                        f"(nicht in active_strategies) storniert.")
                except Exception as _ce:
                    logging.error(f"Housekeeper: Stornieren alter Kauf-Orders fehlgeschlagen: {_ce}")
            orphaned_symbols = position_symbols - active_symbols

            if orphaned_symbols:
                tracker_dir = os.path.join(SCRIPT_DIR, 'artifacts', 'tracker')
                for orph_symbol in orphaned_symbols:
                    safe_prefix = orph_symbol.replace('/', '-').replace(':', '-') + '_'
                    candidates = []
                    if os.path.isdir(tracker_dir):
                        for fn in os.listdir(tracker_dir):
                            if fn.startswith(safe_prefix) and fn.endswith('.json'):
                                candidates.append((os.path.getmtime(os.path.join(tracker_dir, fn)), fn))
                    if not candidates:
                        logging.warning(
                            f"Verwaiste Position auf {orph_symbol}, aber keine Tracker-Datei in "
                            f"artifacts/tracker/ gefunden -- kann Timeframe nicht bestimmen, überspringe."
                        )
                        continue
                    candidates.sort(reverse=True)
                    orph_timeframe = candidates[0][1][len(safe_prefix):-len('.json')]
                    logging.warning(
                        f"Verwaiste Position gefunden: {orph_symbol} ({orph_timeframe}) — "
                        f"nicht mehr in active_strategies, wird trotzdem weiter verwaltet."
                    )
                    strategy_list.append({'symbol': orph_symbol, 'timeframe': orph_timeframe, 'active': True,
                                          'manage_only': True})
        except Exception as _e:
            logging.error(f"Housekeeper-Check für verwaiste Positionen fehlgeschlagen: {_e}", exc_info=True)

        if not strategy_list:
            logging.warning("Keine aktiven Strategien zum Ausführen gefunden.")
            return

        logging.info("=======================================================")

        # Überprüfe, welche Prozesse bereits laufen
        # (Einfache Prüfung; für robustere Implementierung wäre PID-Management nötig)
        # Für diese Architektur gehen wir davon aus, dass der Cron-Interval (z.B. 15min)
        # länger ist als die Ausführungszeit von run.py.
        # Wir starten einfach alle als aktiv markierten Prozesse.
        # Der Guardian im run.py verhindert den Start, falls etwas schiefgeht.

        started_keys = []
        for i, strategy_info in enumerate(strategy_list):
            if not isinstance(strategy_info, dict):
                logging.warning(f"Ungültiger Eintrag in active_strategies (kein Dictionary): {strategy_info}")
                continue

            if not strategy_info.get("active", False): # Prüfe, ob aktiv
                continue # Überspringe inaktive

            symbol = strategy_info.get('symbol')
            timeframe = strategy_info.get('timeframe')

            if not symbol or not timeframe:
                logging.warning(f"Unvollständige Strategie-Info: {strategy_info}. Überspringe.")
                continue

            # (HINWEIS: Um zu verhindern, dass ein Prozess gestartet wird,
            # der vom letzten Cronjob noch läuft, könnte man hier eine PID-Prüfung
            # oder eine Lock-Datei pro Strategie einbauen.
            # Für den Moment verlassen wir uns auf den Guardian im run.py)

            logging.info(f"\n--- Starte Bot für: {symbol} ({timeframe}) ---")

            command = [
                python_executable,
                bot_runner_script,
                "--symbol", symbol,
                "--timeframe", timeframe,
            ]
            if strategy_info.get('manage_only'):
                command.append("--manage-only")
            else:
                started_keys.append(strategy_key(symbol, timeframe))

            try:
                # Starte den Prozess und lass ihn im Hintergrund laufen
                # Popen startet den Prozess und geht sofort weiter
                process = subprocess.Popen(command, env={**os.environ, 'LTBBOT_ZWILLING': '0'})
                logging.info(f"Prozess für {symbol}_{timeframe} gestartet (PID: {process.pid}).")
                time.sleep(2) # Kurze Pause zwischen Starts
            except Exception as e:
                logging.error(f"Fehler beim Starten des Prozesses für {symbol}_{timeframe}: {e}")

        # Teamhistorie: welches Portfolio ab wann live lief (fuer Live-vs-Backtest-Abgleich);
        # manage_only-Positionen (nicht mehr im Team) zaehlen nicht dazu
        # Papier-Zwilling: NICHT hier, sondern versetzt per eigenem Cron (master_runner.py --zwilling)

        try:
            if record_team(started_keys, source='master_runner'):
                logging.info(f"Teamhistorie: neues Team aufgezeichnet ({len(started_keys)} Strategien).")
        except Exception as e:
            logging.warning(f"Teamhistorie nicht geschrieben: {e}")

        # === SCHLEIFE ENTFERNT ===
        # Das Skript beendet sich hier, der Cronjob startet es neu.

        # --- Auto-Portfolio-Optimizer im Hintergrund starten ---
        auto_opt_script = os.path.join(SCRIPT_DIR, 'auto_optimizer_scheduler.py')
        if os.path.exists(auto_opt_script):
            logging.info("[Portfolio-Optimizer] Prüfe ob Portfolio-Optimierung fällig...")
            logs_dir = os.path.join(SCRIPT_DIR, 'logs')
            os.makedirs(logs_dir, exist_ok=True)
            subprocess.Popen(
                [python_executable, auto_opt_script],
                stdout=open(os.path.join(logs_dir, 'auto_optimizer_trigger.log'), 'a'),
                stderr=subprocess.STDOUT,
            )

        # --- Taeglicher Live-vs-Backtest-Vergleich im Hintergrund starten ---
        # Prueft selbst (wie auto_optimizer_scheduler.py oben), ob ein Lauf
        # faellig ist -- siehe [[research_ltbbot_live_vs_backtest_2026_09]].
        daily_check_script = os.path.join(SCRIPT_DIR, 'daily_live_vs_backtest_check.py')
        if os.path.exists(daily_check_script):
            logs_dir = os.path.join(SCRIPT_DIR, 'logs')
            os.makedirs(logs_dir, exist_ok=True)
            subprocess.Popen(
                [python_executable, daily_check_script],
                stdout=open(os.path.join(logs_dir, 'daily_live_vs_backtest_check.log'), 'a'),
                stderr=subprocess.STDOUT,
            )

        # --- Phasen-Tor: Tagesreihe des Signal-Pools fortschreiben (strategy/phase_gate.py) ---
        # Prueft selbst, ob eingeschaltet (phase_gate_since) und ob ein Tag fehlt; Sperre gegen Doppelstart.
        phase_gate_script = os.path.join(SCRIPT_DIR, 'phase_gate_update.py')
        if os.path.exists(phase_gate_script):
            logs_dir = os.path.join(SCRIPT_DIR, 'logs')
            os.makedirs(logs_dir, exist_ok=True)
            subprocess.Popen(
                [python_executable, phase_gate_script],
                stdout=open(os.path.join(logs_dir, 'phase_gate_trigger.log'), 'a'),
                stderr=subprocess.STDOUT,
            )

        # --- Parameter-Suche (Schritt 1, optimizer.py) im Hintergrund starten ---
        # Getrennt von auto_optimizer_scheduler.py oben (das ist nur Schritt 2,
        # die woechentliche Portfolio-AUSWAHL aus bestehenden Configs). Ohne
        # dieses Skript wuerden die Envelope-Parameter selbst nie automatisch
        # aktualisiert -- siehe [[research_ltbbot_live_vs_backtest_2026_09]],
        # 2026-09-25: Median OOS/IS-PnL-Verhaeltnis lag bei 0.10, obwohl Schritt
        # 2 laengst woechentlich lief. Prueft selbst taeglich, ob ein Paar
        # faellig ist, optimiert dann hoechstens EINES (verteilt die Last).
        param_search_script = os.path.join(SCRIPT_DIR, 'auto_parameter_optimizer_scheduler.py')
        if os.path.exists(param_search_script):
            logs_dir = os.path.join(SCRIPT_DIR, 'logs')
            os.makedirs(logs_dir, exist_ok=True)
            subprocess.Popen(
                [python_executable, param_search_script],
                stdout=open(os.path.join(logs_dir, 'auto_parameter_optimizer_trigger.log'), 'a'),
                stderr=subprocess.STDOUT,
            )

    except FileNotFoundError as e:
        logging.critical(f"Fehler: Eine wichtige Datei wurde nicht gefunden: {e}")
    except json.JSONDecodeError as e:
        logging.critical(f"Fehler beim Lesen einer JSON-Datei (settings.json oder secret.json): {e}")
    except Exception as e:
        logging.critical(f"Ein unerwarteter Fehler im Master Runner ist aufgetreten: {e}", exc_info=True)

if __name__ == "__main__":
    if '--zwilling' in sys.argv:
        zwilling_main()
    else:
        main()
