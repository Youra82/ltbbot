# src/ltbbot/analysis/portfolio_optimizer.py
import pandas as pd
import numpy as np
import itertools
from tqdm import tqdm
import logging
import os
import sys
import json # Added for saving results

# Verwende den Logger, der in show_results.py konfiguriert wird
logger = logging.getLogger("show_results") # Verwende denselben Logger-Namen

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
sys.path.append(os.path.join(PROJECT_ROOT, 'src'))

from ltbbot.analysis.portfolio_simulator import run_portfolio_simulation
from ltbbot.analysis.backtester import run_envelope_backtest
from ltbbot.utils import schonung


def _smoothed_score(strategy_id, strat_data, start_capital, start_date, end_date,
                    step_days, num_samples):
    """
    Mittelt den Calmar-Score ueber mehrere, um step_days versetzte Snapshot-
    Fenster gleicher Laenge (statt nur den aktuellen Stichtag zu messen) —
    validiert in zerobot (2 Tage x 7 Snapshots: Calmar 20.7 vs. 14.1 Baseline,
    OOS-Test). Reduziert die Anfaelligkeit der woechentlichen "Star-Spieler"-
    Auswahl fuer einen Ausreisser-Trade kurz vor dem exakten Stichtag.
    Aendert NICHTS an der tatsaechlich simulierten Team-Performance (die bleibt
    auf dem realen, aktuellen Fenster) — nur an der Rangfolge der Kandidaten.

    Laedt pro Snapshot frisch per load_data() (Cache-Hit im Normalfall), statt
    das bereits geladene strat_data['data'] zu wiederverwenden — das Fenster ist
    bei kurzen backtest_lookback_weeks (z.B. 1 Woche bei ltbbot) oft zu knapp
    zugeschnitten, um zusaetzlich 12 Tage weiter zurueckzureichen.
    """
    from ltbbot.analysis.backtester import load_data
    symbol, timeframe = strat_data['symbol'], strat_data['timeframe']
    start_dt = pd.to_datetime(start_date, utc=True)
    end_dt   = pd.to_datetime(end_date, utc=True)
    window   = end_dt - start_dt
    scores   = []
    for k in range(num_samples):
        shift        = pd.Timedelta(days=k * step_days)
        anchor_end    = end_dt - shift
        anchor_start  = anchor_end - window
        anchor_end_str, anchor_start_str = anchor_end.strftime('%Y-%m-%d'), anchor_start.strftime('%Y-%m-%d')
        try:
            snap_data = load_data(symbol, timeframe, anchor_start_str, anchor_end_str)
            if snap_data is None or snap_data.empty or len(snap_data) < 50:
                continue
            snap_strat = {**strat_data, 'data': snap_data}
            res = run_portfolio_simulation(
                start_capital, {strategy_id: snap_strat}, anchor_start_str, anchor_end_str,
                multi_band_entries=True)
        except Exception:
            continue
        if not res or res.get('end_capital', 0) <= 0 or res.get('liquidation_date'):
            continue
        pnl_pct    = res.get('total_pnl_pct', -100.0)
        max_dd_pct = max(res.get('max_drawdown_pct', 100.0), 0.1)
        scores.append(pnl_pct / max_dd_pct if max_dd_pct > 0 else (pnl_pct if pnl_pct > 0 else -1000))
    return float(np.mean(scores)) if scores else None


def team_simulator_mode(settings=None):
    """settings.json::optimization_settings.team_simulator: 'live' = Team-Schritte (DD-Grenze, Vergleich mit dem
    aktuellen Team) mit dem Live-Takt-Simulator (2026-11-07). Die Einzel-Rangfolge bleibt beim Kerzen-Simulator --
    einzeln liegen beide nah beieinander (137 Configs 08.10.-07.11.: +78.9 vs +71.6 USDT), im Team unterschaetzte der
    Kerzen-Simulator den DD mit F2-Groesse um die Haelfte (13.0 vs 26.5 %)."""
    if settings is None:
        try:
            with open(os.path.join(PROJECT_ROOT, 'settings.json'), encoding='utf-8') as f:
                settings = json.load(f)
        except Exception:
            return 'candle'
    return (settings.get('optimization_settings') or {}).get('team_simulator', 'candle')


def team_simulation(start_capital, team_data, start_date, end_date):
    """Team-Simulation mit dem eingestellten Simulator (gleiches Ergebnis-Format)."""
    if team_simulator_mode() == 'live':
        from ltbbot.analysis.portfolio_live_sim import simulate_team
        return simulate_team(start_capital, team_data, start_date, end_date, log=logger.info)
    return run_portfolio_simulation(start_capital, team_data, start_date, end_date, multi_band_entries=True)


# --- Portfolio Optimizer Logic (Greedy Approach) ---
def _quota_select(ranked, strategies_data, start_capital, start_date, end_date, max_dd, quota):
    """Team mit Quote je Timeframe (User-Vorgabe 2026-10-06: je 10-15 Strategien auf 6h/4h/2h/1h).

    1. Rangfolge der Einzelstrategien (sort_score, bereits nach Einzel-DD <= Limit gefiltert).
    2. Absteigend auffuellen: je Timeframe bis quota['max'], jedes Symbol nur EINMAL (es landet
       beim Timeframe, auf dem es am besten rangiert).
    3. Team gemeinsam simulieren; solange MaxDD > Limit: schwaechstes Mitglied entfernen, dessen
       Timeframe danach noch >= quota['min'] hat. Schneller als der volle Greedy (der bei ~200
       Kandidaten jede Runde alle durchsimuliert).
    """
    tfs = quota.get('timeframes') or sorted({strategies_data[r['strategy_id']]['timeframe'] for r in ranked})
    q_min, q_max = int(quota.get('min', 10)), int(quota.get('max', 15))
    chosen, used_symbols, count = [], set(), {tf: 0 for tf in tfs}
    for r in ranked:
        tf = strategies_data[r['strategy_id']]['timeframe']
        if tf not in count or count[tf] >= q_max or r['symbol'] in used_symbols:
            continue
        chosen.append(r)
        used_symbols.add(r['symbol'])
        count[tf] += 1
    logger.info(f"Quote je Timeframe: {count} (Ziel {q_min}-{q_max})")

    def _sim(members):
        return team_simulation(start_capital, {m['strategy_id']: strategies_data[m['strategy_id']] for m in members},
                               start_date, end_date)

    result = _sim(chosen) if chosen else None
    while result and result.get('max_drawdown_pct', 100.0) > max_dd * 100:
        removable = [m for m in chosen if count[strategies_data[m['strategy_id']]['timeframe']] > q_min]
        if not removable:
            logger.warning(f"Quote-Minimum erreicht, MaxDD {result.get('max_drawdown_pct', 0):.1f}% bleibt ueber dem Limit.")
            break
        weakest = min(removable, key=lambda m: m['sort_score'])
        chosen.remove(weakest)
        count[strategies_data[weakest['strategy_id']]['timeframe']] -= 1
        logger.info(f"-> Entferne {weakest['strategy_id']} (DD {result.get('max_drawdown_pct', 0):.1f}% > Limit)")
        result = _sim(chosen)
    for tf in tfs:
        if count[tf] < q_min:
            logger.warning(f"Timeframe {tf}: nur {count[tf]} geeignete Strategien (Ziel mind. {q_min}).")
    ids = [m['strategy_id'] for m in chosen]
    logger.info(f"Quote-Auswahl: {len(ids)} Strategien {count} | PnL {result.get('total_pnl_pct', 0):.1f}% "
                f"| MaxDD {result.get('max_drawdown_pct', 0):.1f}%" if result else "Quote-Auswahl leer")
    _save_results(ids, result or {})
    return {"optimal_portfolio": ids, "final_result": result or {}, "quota_counts": count}


def _save_results(best_portfolio_ids, best_portfolio_result):
    """Ergebnis nach artifacts/results/portfolio_optimization_results.json schreiben -- liest u.a. die
    Telegram-Abschlussmeldung von auto_optimizer_scheduler.py. Muss fuer JEDEN Auswahlweg laufen
    (Quote und Greedy), sonst zeigt die Meldung eine veraltete Datei (2026-10-11: altes Portfolio
    AAVE 2h/SOL 30m/DOGE 30m/BTC 1d, +32488 %, obwohl die Quote-Auswahl ein anderes Team schrieb)."""
    if not best_portfolio_result:
        best_portfolio_result = {}
    results_dir = os.path.join(PROJECT_ROOT, 'artifacts', 'results')
    os.makedirs(results_dir, exist_ok=True)
    results_file_path = os.path.join(results_dir, 'portfolio_optimization_results.json')
    try:
        # Erstelle eine serialisierbare Kopie des Ergebnisses
        final_result_serializable = best_portfolio_result.copy()

        # Serialisiere DataFrames und Timestamps
        if 'equity_curve' in final_result_serializable and isinstance(final_result_serializable['equity_curve'], pd.DataFrame):
             # Wandle Index (Timestamp) in eine Spalte um, bevor es in Dict umgewandelt wird
             ec_df = final_result_serializable['equity_curve'].reset_index()
             ec_df['timestamp'] = ec_df['timestamp'].dt.strftime('%Y-%m-%d %H:%M:%S%z') # ISO Format mit TZ
             final_result_serializable['equity_curve_list'] = ec_df.to_dict('records')
             del final_result_serializable['equity_curve']

        # Serialisiere pnl_per_strategy, trades_per_strategy und trades_df DataFrames
        for key in ['pnl_per_strategy', 'trades_per_strategy', 'trades_df']:
            if key in final_result_serializable and isinstance(final_result_serializable[key], pd.DataFrame):
                final_result_serializable[key] = final_result_serializable[key].to_dict('records')

        # Serialisiere einzelne Timestamps
        for key in ['max_drawdown_date', 'liquidation_date']:
            if final_result_serializable.get(key) and isinstance(final_result_serializable[key], pd.Timestamp):
                 final_result_serializable[key] = final_result_serializable[key].strftime('%Y-%m-%d %H:%M:%S%z')


        save_data = {
            "optimal_portfolio": best_portfolio_ids,
            "final_summary": final_result_serializable # Verwende die serialisierte Version
        }
        with open(results_file_path, 'w') as f:
            json.dump(save_data, f, indent=4, default=str) # default=str als Fallback
        logger.info(f"Optimierungsergebnisse gespeichert in: {results_file_path}")

    except Exception as e:
        logger.error(f"Fehler beim Speichern der Optimierungsergebnisse als JSON: {e}", exc_info=True)


def run_portfolio_optimizer(start_capital, strategies_data, start_date, end_date,
                            max_portfolio_dd_constraint=0.3,
                            smoothing_step_days=2, smoothing_samples=7, quota=None): # NEU: max_portfolio_dd_constraint hinzugefügt
    """
    Findet eine gute Kombination von Envelope-Strategien mithilfe eines Greedy-Algorithmus.
    Optimierungsziel: Maximierung einer risikoadjustierten Metrik (vereinfachte Calmar Ratio).
    Stellt sicher, dass jedes Symbol nur einmal im Portfolio vorkommt und der Portfolio-Drawdown eingehalten wird.

    smoothing_step_days/smoothing_samples: die Wahl des "Star-Spielers" (Startpunkt
        des Greedy-Aufbaus) basiert auf dem Mittel mehrerer versetzter Trailing-
        Snapshots statt nur dem aktuellen Stichtag. smoothing_samples<=1 schaltet
        die Glaettung aus (altes Verhalten).
    """
    logger.info("\n--- Starte automatische Portfolio-Optimierung (Envelope, Symbol-Exklusiv, Portfolio DD Constraint)... ---")

    if not strategies_data:
        logger.error("Keine Strategien zum Optimieren übergeben.")
        return None

    # --- 1. Einzel-Performance analysieren (nur profitable, nicht liquidierte Strategien betrachten) ---
    logger.info("1/3: Analysiere Einzel-Performance jeder Strategie...")
    use_smoothing = smoothing_samples and smoothing_samples > 1
    if use_smoothing:
        logger.info(f"    (Rangfolge geglaettet: {smoothing_samples} Snapshots alle {smoothing_step_days} Tage)")
    single_strategy_results = []
    # Quote + Live-Takt-Simulator: Feinkerzen und Einzelergebnisse werden nach der Bewertung nicht mehr gebraucht
    # -> freigeben (276 Configs hielten sie bis zur Team-Simulation, OOM auf dem Mini-PC 12/2026).
    speicher_sparen = bool(quota) and team_simulator_mode() == 'live'

    for strategy_id, strat_data in tqdm(strategies_data.items(), desc="Bewerte Einzelstrategien"):
        sim_data_single = {strategy_id: strat_data}
        schonung.warten()
        try:
            result = run_portfolio_simulation(start_capital, sim_data_single, start_date, end_date,
                                               multi_band_entries=True)

            if result and result.get("end_capital", 0) > 0 and not result.get("liquidation_date"):
                pnl_pct = result.get('total_pnl_pct', -100.0)
                max_dd_pct = result.get('max_drawdown_pct', 100.0)
                if max_dd_pct < 0.1: max_dd_pct = 0.1 # Minimalwert für Score

                # Score = Vereinfachte Calmar Ratio (PnL / Max Drawdown)
                score = pnl_pct / max_dd_pct if max_dd_pct > 0 else pnl_pct if pnl_pct > 0 else -1000

                sort_score = score
                if use_smoothing:
                    smoothed = _smoothed_score(strategy_id, strat_data, start_capital,
                                               start_date, end_date,
                                               smoothing_step_days, smoothing_samples)
                    if smoothed is not None:
                        sort_score = smoothed

                # Nur Strategien berücksichtigen, deren EIGENER Drawdown unter dem Portfolio-Limit liegt
                # (Optional, aber sinnvoll, um extrem riskante Einzelstrategien auszuschließen)
                if max_dd_pct <= max_portfolio_dd_constraint * 100:
                    single_strategy_results.append({
                        'strategy_id': strategy_id,
                        'symbol': strat_data['symbol'], # Symbol für spätere Prüfung
                        'score': score,
                        'sort_score': sort_score,
                        'pnl_pct': pnl_pct,
                        'max_dd_pct': max_dd_pct,
                        'result': None if quota else result # Vollständiges Ergebnis (nur der Greedy-Weg nutzt es)
                    })
                else:
                     logger.debug(f"Strategie {strategy_id} ausgeschlossen: Einzel-DD ({max_dd_pct:.1f}%) > Portfolio-Limit ({max_portfolio_dd_constraint*100:.1f}%).")

            else:
                reason = "Liquidiert" if result and result.get("liquidation_date") else "Nicht profitabel/Fehler"
                logger.debug(f"Strategie {strategy_id} ausgeschlossen: {reason}")

        except Exception as e:
            logger.error(f"Fehler bei Einzel-Simulation von {strategy_id}: {e}", exc_info=False)
            continue
        finally:
            tage = getattr(strat_data.get('fine_data'), '_days', None)
            if speicher_sparen and tage:
                tage.clear()   # wird bei Bedarf neu geladen (LazyFineData)

    if not single_strategy_results:
        logger.error(f"Keine einzige Strategie war profitabel, überlebensfähig und unter dem Portfolio DD Limit ({max_portfolio_dd_constraint*100:.1f}%). Portfolio-Optimierung nicht möglich.")
        return None

    single_strategy_results.sort(key=lambda x: x['sort_score'], reverse=True)

    # --- 2a. Quote je Timeframe (settings optimization_settings.portfolio_quota, 2026-10-06) ---
    if quota:
        return _quota_select(single_strategy_results, strategies_data, start_capital, start_date, end_date,
                             max_portfolio_dd_constraint, quota)

    # --- 2. Greedy-Algorithmus: Bestes Team aufbauen ---

    best_portfolio_ids = [single_strategy_results[0]['strategy_id']]
    best_portfolio_symbols = {single_strategy_results[0]['symbol']} # Set mit Symbolen
    best_portfolio_score = single_strategy_results[0]['score']
    best_portfolio_result = single_strategy_results[0]['result']

    logger.info(f"2/3: Star-Spieler gefunden: {best_portfolio_ids[0]} (Symbol: {single_strategy_results[0]['symbol']}, Score: {best_portfolio_score:.2f})")
    logger.info("3/3: Suche die besten Team-Kollegen...")

    candidate_pool = single_strategy_results[1:] # Pool der verbleibenden Kandidaten (als Dictionaries)

    while True:
        best_next_addition_candidate = None
        # Akzeptanzkriterium: absolute PnL muss steigen (DD-Constraint ist bereits
        # ein harter Filter weiter unten) -- NICHT mehr "Calmar-Ratio muss steigen".
        # Die Ratio-Regel liess den Greedy-Aufbau nach dem ersten Kandidaten mit
        # aussergewoehnlich hoher Solo-Ratio abbrechen, da jede weitere (fuer sich
        # genommen gute) Ergaenzung die BLENDED Ratio zunaechst verwaesserte --
        # obwohl das DD-Budget noch laengst nicht ausgeschoepft war. Gefunden beim
        # manuellen Test eines 11-Paar-Portfolios (743.5% PnL/24.1% DD, weit unter
        # dem 30%-Limit) gegen die vom alten Kriterium gewaehlte Einzelstrategie
        # (159.8%/10.18% DD) -- 2026-08-31.
        best_pnl_with_addition = best_portfolio_result.get('total_pnl_pct', -100.0)
        current_best_result_with_addition = best_portfolio_result

        candidates_to_evaluate = list(candidate_pool)
        progress_bar = tqdm(candidates_to_evaluate, desc=f"Teste Team mit {len(best_portfolio_ids)+1} Mitgliedern", leave=False)

        for candidate in progress_bar:
            candidate_id = candidate['strategy_id']
            candidate_symbol = candidate['symbol']

            # --- Symbol-Exklusivitäts-Check ---
            if candidate_symbol in best_portfolio_symbols:
                continue # Nächsten Kandidaten prüfen

            # Potenzielle neue Team-Zusammensetzung
            current_potential_team_ids = best_portfolio_ids + [candidate_id]
            current_team_data = {
                team_member_id: strategies_data[team_member_id]
                for team_member_id in current_potential_team_ids
            }

            # --- Simulation für das potenzielle Team ---
            try:
                result = run_portfolio_simulation(start_capital, current_team_data, start_date, end_date,
                                                   multi_band_entries=True)

                # Bewerte das Ergebnis
                if result and result.get("end_capital", 0) > 0 and not result.get("liquidation_date"):
                    pnl_pct = result.get('total_pnl_pct', -100.0)
                    max_dd_pct = result.get('max_drawdown_pct', 100.0)
                    if max_dd_pct < 0.1: max_dd_pct = 0.1

                    # *** Portfolio DD Constraint Check (harte Grenze) ***
                    if max_dd_pct > max_portfolio_dd_constraint * 100:
                         # logger.debug(f"Potenzielles Team mit {candidate_id} überschreitet Portfolio DD Limit ({max_dd_pct:.1f}% > {max_portfolio_dd_constraint*100:.1f}%).")
                         continue # Dieses Team ist ungültig

                    # Wenn dieser Kandidat das Team verbessert (mehr PnL, DD im Budget), merke ihn dir
                    if pnl_pct > best_pnl_with_addition:
                        best_pnl_with_addition = pnl_pct
                        best_next_addition_candidate = candidate
                        current_best_result_with_addition = result

            except Exception as e:
                logger.error(f"Fehler bei Simulation von Team mit {candidate_id}: {e}", exc_info=False)
                continue

        # --- Entscheide, ob das Team erweitert wird ---
        if best_next_addition_candidate:
            best_next_id = best_next_addition_candidate['strategy_id']
            best_next_symbol = best_next_addition_candidate['symbol']
            new_dd = max(current_best_result_with_addition.get('max_drawdown_pct', 100.0), 0.1)
            best_portfolio_score = best_pnl_with_addition / new_dd

            logger.info(f"-> Füge hinzu: {best_next_id} (Symbol: {best_next_symbol}, "
                        f"Neues PnL: {best_pnl_with_addition:.2f}%, DD: {new_dd:.2f}%)")
            best_portfolio_ids.append(best_next_id)
            best_portfolio_symbols.add(best_next_symbol) # Symbol zum Set hinzufügen
            best_portfolio_result = current_best_result_with_addition

            # Entferne hinzugefügten Kandidaten aus Pool
            candidate_pool = [c for c in candidate_pool if c['strategy_id'] != best_next_id]

            if not candidate_pool:
                logger.info("Alle Kandidaten getestet.")
                break
        else:
            logger.info("Keine weitere Verbesserung durch Hinzufügen von Strategien gefunden (unter Berücksichtigung der Symbol-Exklusivität und DD-Constraint). Optimierung beendet.")
            break

    # --- Vergleich: Ist eine Einzelstrategie besser als das Portfolio? ---
    # Wichtig: portfolio_simulator erfasst unrealisierten PnL bei jeder Kerze → DD höher als im
    # Backtester (der nur bei Trade-Exits aufzeichnet). Deshalb nutzen wir run_envelope_backtest()
    # für die akkurate DD-Prüfung – konsistent mit den Ergebnissen aus Option 1 (Einzel-Analyse).
    # Dieser Check läuft immer (auch bei 1 Strategie), da der portfolio_simulator die Strategien
    # anders bewertet als der Backtester → ETH könnte vom Backtester besser bewertet werden.
    if len(best_portfolio_ids) >= 1:
        portfolio_pnl = best_portfolio_result.get('total_pnl_pct', -9999)
        logger.info("Prüfe ob eine Einzelstrategie das Portfolio übertrifft (Backtester-Verifikation)...")

        best_bt_pnl = portfolio_pnl  # Muss diesen Wert übertreffen
        best_bt_dd = 100.0
        best_bt_candidate_id = None

        for strategy_id, strat_data in tqdm(strategies_data.items(), desc="Verifiziere Einzelstrategien"):
            try:
                bt_result = run_envelope_backtest(
                    strat_data['data'].copy(), strat_data['params'], start_capital,
                    show_progress=False, sim_start_date=start_date, fine_data=strat_data.get('fine_data'),
                    multi_band_entries=True
                )
                if not bt_result:
                    continue
                bt_pnl = bt_result.get('total_pnl_pct', -100.0)
                bt_dd  = bt_result.get('max_drawdown_pct', 100.0)
                bt_end = bt_result.get('end_capital', 0)

                if (bt_end > 0
                        and bt_pnl > best_bt_pnl
                        and bt_dd <= max_portfolio_dd_constraint * 100):
                    best_bt_pnl = bt_pnl
                    best_bt_dd  = bt_dd
                    best_bt_candidate_id = strategy_id
            except Exception as e:
                logger.debug(f"Backtester-Fehler für {strategy_id}: {e}")
                continue

        if best_bt_candidate_id:
            logger.info(
                f"⚡ Einzelstrategie '{best_bt_candidate_id}' übertrifft Portfolio: "
                f"{best_bt_pnl:.2f}% > {portfolio_pnl:.2f}% PnL (DD: {best_bt_dd:.2f}%) → Wähle Einzelstrategie."
            )
            sim_data_winner = {best_bt_candidate_id: strategies_data[best_bt_candidate_id]}
            winner_result = run_portfolio_simulation(start_capital, sim_data_winner, start_date, end_date,
                                                      multi_band_entries=True)
            if winner_result:
                best_portfolio_ids   = [best_bt_candidate_id]
                best_portfolio_result = winner_result
                best_portfolio_score  = best_bt_pnl / max(0.1, best_bt_dd)
        else:
            logger.info("Keine Einzelstrategie übertrifft das Portfolio nach Backtester-Verifikation.")

    # --- Endergebnis zurückgeben ---
    logger.info(f"Optimierung abgeschlossen. Bestes Portfolio hat {len(best_portfolio_ids)} Strategien mit Score {best_portfolio_score:.2f}.")

    _save_results(best_portfolio_ids, best_portfolio_result)

    # Gib das Original-Ergebnis mit DataFrame zurück für show_results.py
    return {"optimal_portfolio": best_portfolio_ids, "final_result": best_portfolio_result}
