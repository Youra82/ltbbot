# src/ltbbot/analysis/backtester.py
import os
import pandas as pd
import numpy as np
from datetime import timedelta
import json
import sys
import logging
import ta as _ta

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
sys.path.append(os.path.join(PROJECT_ROOT, 'src'))

from ltbbot.utils.exchange import Exchange, nur_futures_maerkte # Für load_data
from ltbbot.strategy.phase_gate import day_index, resolve as _resolve_size_multiplier
from ltbbot.strategy.envelope_logic import (side_leverage, calculate_indicators_and_signals, calculate_position_margin, margin_fits,
                                            classify_regime, compute_band_sl_price, simulate_entry_fill,
                                            stop_fill_price, is_touch_mode, btc_filter_enabled, btc_trend_series,
                                            btc_trend_up_at, btc_side_allowed, reentry_blocks_until_cross,
                                            reentry_block_cleared, fraction_band_amount, uses_fraction_sizing,
                                            average_col, btc_below50_at, short_regime_exit)

secrets_cache = None
# EINE gemeinsame Exchange-Instanz fuer alle LazyFineData (je Instanz ~57 MB durch load_markets):
# vorher eigene je Strategie -> Auto-Portfolio-Optimizer mit 276 Configs auf dem VPS per OOM
# beendet (2 GB RSS, 2026-10-10).
_fine_exchange = None

# --- KONSTANTEN FÜR REALISTISCHERE SIMULATION ---
SLIPPAGE_PCT_EXIT  = 0.0005  # 0.05% Slippage auf Exit (Market Order TP/SL)
SLIPPAGE_PCT_ENTRY = 0.0012  # 0.12% Slippage auf Entry (Trigger-Limit, beobachtet live: +0.10–0.20%)
# --- ENDE KONSTANTEN ---

# Feinere Timeframe je Strategie-Timeframe fuer die SL/TP-Intrabar-Reihenfolgen-
# Aufloesung (oraclebot-Muster).
FINE_TF_MAP = {
    '5m': '1m', '15m': '1m', '30m': '1m',
    '1h': '5m', '2h': '5m',
    '4h': '15m', '6h': '15m',
    '1d': '1h',
}


def _resolve_ambiguous_exit(fine_slice, sl_price, tp_price, side):
    """
    Wenn eine Coarse-Kerze SOWOHL SL als auch den (fuer diese Kerze aktuellen)
    TP-MA-Wert beruehrt haette, per feineren Kerzen die tatsaechliche
    Reihenfolge aufloesen, statt SL blind zu bevorzugen (bisherige Konvention).
    """
    if fine_slice is None or fine_slice.empty:
        return None
    for _, bar in fine_slice.iterrows():
        if side == 'long':
            if bar['low'] <= sl_price:
                return sl_price
            if bar['high'] >= tp_price:
                return tp_price
        else:
            if bar['high'] >= sl_price:
                return sl_price
            if bar['low'] <= tp_price:
                return tp_price
    return None


def _shared_exchange():
    """EINE gemeinsame Exchange-Instanz fuer load_data() und LazyFineData (je Instanz ~57 MB und mehrere
    Requests durch load_markets). Vorher je Download bzw. je Strategie eine eigene: Portfolio-Optimizer
    per OOM beendet (2026-10-10), Tagesbericht mit 54 Strategien hing minutenlang (2026-10-26)."""
    global secrets_cache, _fine_exchange
    if _fine_exchange is not None:
        return _fine_exchange
    try:
        if secrets_cache is None:
            with open(os.path.join(PROJECT_ROOT, 'secret.json'), "r") as f:
                secrets_cache = json.load(f)
        api_setup = None
        if 'ltbbot' in secrets_cache and isinstance(secrets_cache['ltbbot'], list) and secrets_cache['ltbbot']:
            api_setup = secrets_cache['ltbbot'][0]
        if api_setup:
            _fine_exchange = Exchange(api_setup)
            if not _fine_exchange.markets:
                _fine_exchange = None  # beim naechsten Aufruf erneut versuchen
    except Exception:
        _fine_exchange = None
    return _fine_exchange


class LazyFineData:
    def __init__(self, symbol, fine_tf):
        self.symbol = symbol
        self.fine_tf = fine_tf
        self._days = {}

    def _get_exchange(self):
        return _shared_exchange()

    def _ensure_day(self, day):
        if day in self._days:
            return
        exchange = self._get_exchange()
        if exchange is None or not exchange.markets:
            self._days[day] = None
            return
        try:
            day_str = day.strftime('%Y-%m-%d')
            next_day_str = (day + pd.Timedelta(days=1)).strftime('%Y-%m-%d')
            df = exchange.fetch_historical_ohlcv(self.symbol, self.fine_tf, day_str, next_day_str)
            self._days[day] = df if df is not None and not df.empty else None
        except Exception:
            self._days[day] = None

    def get_slice(self, start_ts, end_ts):
        if self.fine_tf is None:
            return None
        start_ts = pd.Timestamp(start_ts)
        end_ts = pd.Timestamp(end_ts)
        first_day = start_ts.floor('D')
        last_day = (end_ts - pd.Timedelta(microseconds=1)).floor('D')
        parts = []
        day = first_day
        while day <= last_day:
            self._ensure_day(day)
            if self._days[day] is not None:
                parts.append(self._days[day])
            day += pd.Timedelta(days=1)
        if not parts:
            return None
        combined = pd.concat(parts).sort_index()
        combined = combined[~combined.index.duplicated(keep='first')]
        return combined.loc[(combined.index >= start_ts) & (combined.index < end_ts)]


def _get_fine_slice(fine_data, start_ts, end_ts):
    if fine_data is None:
        return None
    if hasattr(fine_data, 'get_slice'):
        return fine_data.get_slice(start_ts, end_ts)
    # binaere Suche statt Maske ueber den ganzen Fein-DataFrame (wird jetzt auch
    # waehrend der Optuna-Suche fuer jede Entry-Kerze aufgerufen)
    if fine_data.index.is_monotonic_increasing:
        lo = fine_data.index.searchsorted(start_ts, side='left')
        hi = fine_data.index.searchsorted(end_ts, side='left')
        return fine_data.iloc[lo:hi]
    return fine_data.loc[(fine_data.index >= start_ts) & (fine_data.index < end_ts)]


def _read_cache_meta(cache_file):
    try:
        with open(cache_file + '.meta') as f:
            return pd.to_datetime(f.read().strip(), utc=True)
    except Exception:
        return None


def _write_cache_meta(cache_file, start_date_str):
    """Merkt den fruehesten je angefragten Start (fuer junge Coins, s. load_data)."""
    try:
        old = _read_cache_meta(cache_file)
        new = pd.to_datetime(start_date_str, utc=True)
        if old is None or new < old:
            with open(cache_file + '.meta', 'w') as f:
                f.write(new.strftime('%Y-%m-%d'))
    except Exception:
        pass


def load_data(symbol, timeframe, start_date_str, end_date_str):
    """Lädt historische OHLCV-Daten, entweder aus dem Cache oder von der Börse."""
    cache_dir = os.path.join(PROJECT_ROOT, 'data', 'cache')
    os.makedirs(cache_dir, exist_ok=True)
    symbol_filename = symbol.replace('/', '-').replace(':', '-')
    cache_file = os.path.join(cache_dir, f"{symbol_filename}_{timeframe}.csv")

    data = pd.DataFrame() # Initialisiere leeres DataFrame

    # --- Versuch 1: Aus Cache laden ---
    if os.path.exists(cache_file):
        try:
            data = pd.read_csv(cache_file, index_col='timestamp', parse_dates=True)
            if data.index.tz is None:
                data.index = data.index.tz_localize('UTC')
            else:
                data.index = data.index.tz_convert('UTC')

            cache_start = data.index.min()
            cache_end = data.index.max()
            req_start = pd.to_datetime(start_date_str, utc=True)
            req_end = pd.to_datetime(end_date_str + 'T23:59:59Z', utc=True)

            # Junge Coins: liegt das Listing nach req_start, beginnt der Cache zwangslaeufig
            # spaeter. Ein frueherer Download, der schon ab <= req_start angefragt hatte,
            # deckt den Zeitraum trotzdem vollstaendig ab (Meta-Datei, 2026-10-04).
            _meta_start = _read_cache_meta(cache_file)
            _start_ok = cache_start <= req_start or (_meta_start is not None and _meta_start <= req_start)
            # Letzte Kerze eines Tages beginnt vor 23:59:59 -- Kerzenlaenge als Toleranz,
            # sonst galt der Cache bei Tages-Enddaten NIE als vollstaendig (jeder Aufruf lud neu).
            _tf_len = pd.Timedelta(timeframe.replace('m', 'min')) if timeframe[-1] in 'mhd' else pd.Timedelta(0)
            if _start_ok and cache_end + _tf_len > req_end:
                return data.loc[req_start:req_end].copy()
            else:
                logger.info(f"Cache für {symbol} ({timeframe}) deckt Zeitraum NICHT ab. Download notwendig.")
                _cached_old = data
                data = pd.DataFrame()
        except Exception as e:
            logger.error(f"Fehler beim Lesen oder Verarbeiten der Cache-Datei {cache_file}: {e}")
            data = pd.DataFrame()

    # --- Versuch 2: Von Börse herunterladen ---
    if data.empty:
        logger.info(f"Starte Download für {symbol} ({timeframe}) von der Börse [{start_date_str} bis {end_date_str}]...")
        try:
            exchange = _shared_exchange()
            if exchange is None:
                raise ValueError("Keine Boersenverbindung (secret.json 'ltbbot' oder load_markets fehlgeschlagen).")

            full_data = exchange.fetch_historical_ohlcv(symbol, timeframe, start_date_str, end_date_str)

            if full_data is not None and not full_data.empty:
                logger.info(f"Download erfolgreich. Speichere {len(full_data)} Kerzen im Cache: {cache_file}")
                if full_data.index.tz is None:
                    full_data.index = full_data.index.tz_localize('UTC')
                else:
                    full_data.index = full_data.index.tz_convert('UTC')
                # Mit vorhandenem Cache zusammenfuehren statt ihn zu ueberschreiben (2026-10-04:
                # ein kuerzerer Abruf hatte die BTC-1d-Historie auf 192 Tage gekuerzt).
                _old = locals().get('_cached_old')
                if _old is not None and not _old.empty:
                    full_data = pd.concat([_old, full_data])
                    full_data = full_data[~full_data.index.duplicated(keep='last')].sort_index()
                full_data.to_csv(cache_file)
                _write_cache_meta(cache_file, start_date_str)
                req_start = pd.to_datetime(start_date_str, utc=True)
                req_end = pd.to_datetime(end_date_str + 'T23:59:59Z', utc=True)
                # Sicherstellen, dass nur der angeforderte Bereich zurückgegeben wird
                return full_data.loc[req_start:req_end].copy()
            else:
                logger.error(f"Download für {symbol} ({timeframe}) fehlgeschlagen oder keine Daten erhalten.")
                return pd.DataFrame()
        except FileNotFoundError:
            logger.error(f"secret.json nicht gefunden unter {secret_path}. Download nicht möglich.")
            return pd.DataFrame()
        except (IndexError, KeyError, ValueError) as e: # Fängt Fehler bei ungültigem secret.json Format ab
            logger.error(f"Fehlerhafter oder fehlender Account-Eintrag ('ltbbot') in secret.json: {e}")
            return pd.DataFrame()
        except Exception as e:
            logger.error(f"Fehler beim Daten-Download für {symbol} ({timeframe}): {e}", exc_info=True)
            return pd.DataFrame()

    logger.error(f"Konnte Daten für {symbol} ({timeframe}) weder aus Cache laden noch herunterladen.")
    return pd.DataFrame()

_BTC_TREND_CACHE = {}


def load_btc_trend(start_ts, end_ts):
    """BTC-Tagestrend (Close > SMA200) fuer den BTC-Filter (RobotTraders-Modus), gecacht.
    Laedt 260 Tage Vorlauf fuer die SMA200."""
    # fester frueher Start: ein Download je Prozess und End-Datum statt einer je Teilfenster
    start = min(pd.Timestamp(start_ts).tz_localize(None) if pd.Timestamp(start_ts).tzinfo else pd.Timestamp(start_ts),
                pd.Timestamp('2022-06-01')) - pd.Timedelta(days=260)
    start = start.strftime('%Y-%m-%d')
    end = pd.Timestamp(end_ts).strftime('%Y-%m-%d')
    key = (start, end)
    if key not in _BTC_TREND_CACHE:
        try:
            d = load_data('BTC/USDT:USDT', '1d', start, end)
        except Exception as e:
            logger.warning(f"BTC-Tageskerzen fuer den Trendfilter nicht ladbar: {e}")
            d = pd.DataFrame()
        _BTC_TREND_CACHE[key] = btc_trend_series(d, with_sma50=True)
    return _BTC_TREND_CACHE[key]


# --- NEUER BACKTESTER FÜR ENVELOPE (MIT KORREKTUREN) ---
def run_envelope_backtest(data, params, start_capital=1000, show_progress=True, sim_start_date=None, fine_data=None, multi_band_entries=True,
                          mark_data=None, mark_fine_data=None, btc_trend=None, size_multiplier='auto'):
    """
    Führt einen Backtest für die Envelope-Strategie durch.
    KORRIGIERT: Verwendet Startkapital für Positionsgrößen, simuliert Slippage und Max Position Size.

    multi_band_entries (Default True seit 2026-08-27):
    Der Live-Bot (trade_manager.py) platziert pro Kerze IMMER Orders fuer ALLE
    konfigurierten Envelope-Baender gleichzeitig (z.B. 3 offene Limit-Orders pro
    Seite). War urspruenglich (2026-08-26) als Opt-in mit Default False eingefuehrt
    worden, um bestehende Aufrufer nicht zu veraendern -- das fuehrte aber
    wiederholt dazu, dass neue/uebersehene Aufrufstellen (u.a. show_results.py
    Einzel-Analyse-Modus, erst am 2026-08-27 durch einen Live-Test auf dem VPS
    aufgefallen) weiterhin die alte, NICHT live-konsistente Logik nutzten, ohne
    dass es auffiel. Mit multi_band_entries=False (jetzt explizit anzufordern)
    oeffnet der Backtester pro Kerze/Seite weiterhin hoechstens EINE Position --
    das flachste passende Band gewinnt, tiefere Baender werden nie geprueft
    (empirisch verifiziert 2026-08-26: 0 von 1363 Trades ueber 4 Configs nutzten
    Band 2/3) -- nur noch fuer explizite historische Vergleiche mit dem
    urspruenglichen (Band-1-only) 12-Konfigurationen-Sweep gedacht.
    """
    if data.empty:
        logger.warning("Leeres DataFrame an Backtester übergeben.")
        # Rückgabeformat beibehalten
        return {"total_pnl_pct": -100, "trades_count": 0, "win_rate": 0, "max_drawdown_pct": 100, "end_capital": 0, "start_capital": start_capital}

    # --- Parameter extrahieren ---
    # Fange potenzielle KeyError ab, falls Config unvollständig ist
    try:
        strategy_params = params['strategy']
        risk_params = params['risk']
        behavior_params = params['behavior']

        leverage = risk_params['leverage']
        risk_per_entry_pct = risk_params.get('risk_per_entry_pct', 0.5) # Risiko pro Layer
        num_envelopes = len(strategy_params['envelopes'])
        use_longs = behavior_params.get('use_longs', True)
        use_shorts = behavior_params.get('use_shorts', True)
        trigger_delta_pct = strategy_params.get('trigger_price_delta_pct', 0.05) / 100.0
        # SL-Modus (Priorität: sl_ratio → ATR-mult → fixer %)
        if 'sl_to_env1_ratio' in risk_params:
            _sl_mode = 'ratio'
            _sl_ratio = risk_params['sl_to_env1_ratio']
            _envelopes = strategy_params['envelopes']
            stop_loss_pct_param = None; _atr_sl_mult = None; _atr_sl_period = 14; _min_sl_pct = 0.0
        elif 'stop_loss_atr_multiplier' in risk_params:
            _sl_mode = 'atr'
            _atr_sl_mult   = risk_params['stop_loss_atr_multiplier']
            _atr_sl_period = risk_params.get('stop_loss_atr_period', 14)
            _min_sl_pct    = risk_params.get('min_stop_loss_pct', 0.5) / 100.0
            stop_loss_pct_param = None; _sl_ratio = None; _envelopes = []
        else:
            _sl_mode = 'fixed'
            stop_loss_pct_param = risk_params['stop_loss_pct'] / 100.0
            _sl_ratio = None; _envelopes = []; _atr_sl_mult = None; _atr_sl_period = 14; _min_sl_pct = 0.0
        use_atr_sl = (_sl_mode == 'atr')
    except KeyError as e:
         logger.error(f"Fehlender Schlüssel in Parameter-Dict: {e}. Backtest abgebrochen.")
         return {"total_pnl_pct": -1000, "trades_count": 0, "win_rate": 0, "max_drawdown_pct": 100, "end_capital": 0, "start_capital": start_capital}


    fee_pct = 0.0006 # Beispiel: 0.06% Maker/Taker Fee

    # --- Indikatoren berechnen ---
    try:
        df, band_prices = calculate_indicators_and_signals(data.copy(), params)
        if df.empty:
            raise ValueError("Indikatorberechnung ergab leeres DataFrame.")
        
        # Extrahiere Regime-Informationen für spätere Verwendung
        # Die calculate_indicators_and_signals Funktion gibt band_prices mit regime/trend_direction zurück
        # Aber da wir Kerze für Kerze durchgehen, müssen wir das Regime für jede Kerze neu bestimmen
        # Das Regime ist bereits im df als Spalten vorhanden (falls detect_market_regime es setzt)
        # Alternativ: Wir berechnen es pro Kerze neu im Loop
        
    except Exception as e:
        logger.warning(f"Fehler bei Indikatorberechnung im Backtest: {e}")
        # Rückgabeformat beibehalten
        return {"total_pnl_pct": -1000, "trades_count": 0, "win_rate": 0, "max_drawdown_pct": 100, "end_capital": 0, "start_capital": start_capital}

    # --- Initialisierung für den Backtest-Loop ---
    capital = start_capital # Aktuelles REALISIERTES Kapital
    # peak_capital = start_capital # Höchststand inkl. unreal. PnL (wird jetzt aus equity_curve berechnet)
    # max_drawdown_pct = 0.0 # (wird jetzt aus equity_curve berechnet)

    positions = [] # [{entry_price, amount_coins, side, sl_price, tp_price, leverage, margin}, ...]
    closed_trades = [] # [{pnl, side}, ...]
    equity_curve_data = [] # Für Drawdown-Berechnung am Ende

    # Margin ist eine gemeinsame, endliche Ressource (wie beim echten Exchange-Konto):
    # jede offene Position bindet capital/leverage USDT Margin. used_margin trackt die
    # Summe ueber alle aktuell offenen Positionen; vor jeder neuen Order wird geprueft,
    # ob genug FREIE Margin (capital - used_margin) uebrig ist -- sonst wuerde die
    # Order live mit InsufficientFunds abgelehnt (User-Vorgabe 2026-09-02: ein Trade,
    # der schon (fast) das ganze Kapital bindet, darf einen zweiten NICHT zulassen).
    used_margin = 0.0
    
    # Starte Equity Curve mit Start Capital
    if not df.empty:
        first_timestamp = df.index[0]
        equity_curve_data.append({'timestamp': first_timestamp, 'equity': start_capital})
    
    # ATR-Serie für SL-Berechnung (nur wenn ATR-SL aktiv)
    _atr_sl_pre = _ta.volatility.average_true_range(df['high'], df['low'], df['close'], window=_atr_sl_period) if use_atr_sl else None
    # Typische Kerzenbewegung (ATR14/Close) fuer die Stop-Slippage (stop_fill_price)
    _atr_pct_pre = _ta.volatility.average_true_range(df['high'], df['low'], df['close'], window=14) / df['close']

    # Regime-Indikatoren einmalig vorab berechnen (O(n) statt O(n²))
    _adx_pre   = _ta.trend.adx(df['high'], df['low'], df['close'], window=14)
    _sma20_pre = _ta.trend.sma_indicator(df['close'], window=20)
    _sma50_pre = _ta.trend.sma_indicator(df['close'], window=50)

    # sim_start_date: Warmup-Kerzen werden für Indikatoren genutzt, Trades erst ab hier
    sim_start_ts = pd.to_datetime(sim_start_date, utc=True) if sim_start_date else None
    # Phasen-Tor (strategy/phase_gate.py): 'auto' = wie im Portfolio-Simulator, None = ohne Tor
    size_multiplier = _resolve_size_multiplier(size_multiplier)

    # Progress Bar Setup
    total_candles = len(df)
    if show_progress:
        logger.info(f"Starte Backtest mit {total_candles} Kerzen...")
    progress_interval = max(1, total_candles // 20)  # 20 Updates (5% Schritte)
    coarse_duration = df.index[1] - df.index[0] if len(df.index) >= 2 else None

    # Mark-Preis (2026-10-04): live loesen Entry-Trigger, Band-SL und TP auf den MARK-Preis aus
    # (ccxt/Bitget-Standard triggerType mark_price). Baender/Indikatoren kommen weiter aus den
    # Last-Preis-Kerzen (wie live fetch_ohlcv). Mit mark_data/mark_fine_data werden alle
    # Order-Entscheidungen der Kerze (Open/High/Low/Close + Fein-Aufloesung) auf Mark-Kerzen
    # geprueft -- ohne sie wie bisher auf Last-Preis-Kerzen.
    _mk = None
    if mark_data is not None and not mark_data.empty:
        _mk = mark_data.reindex(df.index)[['open', 'high', 'low', 'close']]
    order_fine = mark_fine_data if mark_fine_data is not None else fine_data

    # RobotTraders-Modus (Schalter in params, siehe envelope_logic): Orders direkt am Band,
    # BTC-Trendfilter, Sperre nach SL bis Close jenseits der Mitte, Kapitalanteil-Groesse.
    touch_mode = is_touch_mode(params)
    fraction_sizing = uses_fraction_sizing(params)
    block_until_cross = reentry_blocks_until_cross(params)
    if btc_filter_enabled(params) and btc_trend is None:
        btc_trend = load_btc_trend(df.index[0], df.index[-1])
    sl_block = {'long': None, 'short': None}  # Kerzen-Index des SL, solange gesperrt

    def _close_position(pos, exit_price, exit_reason, exit_ts, atr_pct=None):
        """Realisiert eine Position (Gebuehren + Slippage) und gibt den PnL zurueck."""
        pos_entry = pos['entry_price']; pos_amount = pos['amount_coins']
        if exit_reason == 'SL':
            exit_price = stop_fill_price(pos['side'], exit_price, atr_pct)
        if pos['side'] == 'long':
            pnl = (exit_price - pos_entry) * pos_amount
        else:
            pnl = (pos_entry - exit_price) * pos_amount
        # Gebühren abziehen (Notional ohne Leverage-Faktor)
        entry_notional_value = pos_entry * pos_amount
        exit_notional_value = exit_price * pos_amount
        pnl -= (entry_notional_value * fee_pct) + (exit_notional_value * fee_pct)
        # Slippage auf Entry (Trigger-Limit) UND Exit (Market Order)
        pnl -= abs(entry_notional_value * SLIPPAGE_PCT_ENTRY) + abs(exit_notional_value * SLIPPAGE_PCT_EXIT)
        closed_trades.append({
            'pnl': pnl, 'side': pos['side'], 'band': pos.get('band'),
            'entry_time': pos.get('entry_time'), 'exit_time': exit_ts,
            'entry_price': pos_entry, 'exit_price': exit_price,
            'exit_reason': exit_reason,
        })
        return pnl

    # KEIN LOOKAHEAD (2026-09-27): Waehrend Kerze i gelten -- wie live
    # (drop_incomplete_last_candle) -- Baender, TP-MA, Regime und ATR der letzten
    # ABGESCHLOSSENEN Kerze i-1. Vorher kamen sie aus Kerze i selbst (inkl. deren
    # Close); der Optimizer hat das systematisch ausgenutzt (alle Configs am
    # Suchraum-Rand, Backtest-WR 31.8% vs. ehrlich 19.4%, siehe
    # bugfix_ltbbot_backtester_band_lookahead). Kerze i liefert nur noch den
    # Preisverlauf (open/high/low), gegen den Orders ausgefuehrt werden.
    for i in range(1, len(df)):
        # Progress Bar Update
        if show_progress and (i % progress_interval == 0 or i == total_candles - 1):
            progress_pct = (i + 1) / total_candles * 100
            bar_length = 30
            filled = int(bar_length * (i + 1) / total_candles)
            bar = '█' * filled + '░' * (bar_length - filled)
            print(f"\r  Progress: [{bar}] {progress_pct:.1f}% ({i+1}/{total_candles})", end='', flush=True)

        current_candle = df.iloc[i]
        signal_candle = df.iloc[i - 1]  # letzte abgeschlossene Kerze
        timestamp = current_candle.name # Zeitstempel der Kerze
        candle_open = current_candle['open']
        candle_high = current_candle['high']
        candle_low = current_candle['low']
        candle_close = current_candle['close']
        if _mk is not None:
            _m = _mk.iloc[i]
            if not _m.isna().any():
                candle_open, candle_high, candle_low, candle_close = _m['open'], _m['high'], _m['low'], _m['close']

        # Warmup-Kerzen: Indikatoren berechnen, aber keine Trades
        if sim_start_ts and timestamp < sim_start_ts:
            continue


        # --- Ausstiege prüfen (TP und SL) ---
        remaining_positions = []
        exit_pnl_current_candle = 0.0
        # Same-Candle-Sperre wie live (arm_same_candle_reentry_guard): ein in dieser
        # Kerze geschlossenes Band wird erst in der naechsten Kerze neu eroeffnet
        closed_bands_this_candle = set()
        # TP = MA der letzten abgeschlossenen Kerze (live von manage_existing_position()
        # jeden Zyklus neu gesetzt)
        for pos in positions:
            pos_side = pos['side']
            pos_sl = pos['sl_price']
            # TP = Mitte der jeweiligen Seite (eigene Short-Mitte, falls konfiguriert)
            tp_price_current = signal_candle[average_col(pos_side)]
            tp_valid = pd.notna(tp_price_current) and tp_price_current > 0
            exit_price = None
            exit_reason = None

            if pos_side == 'long':
                sl_hit = candle_low <= pos_sl
                tp_hit = tp_valid and candle_high >= tp_price_current
                sl_gap = candle_open <= pos_sl
                tp_gap = tp_valid and candle_open >= tp_price_current
            else:
                sl_hit = candle_high >= pos_sl
                tp_hit = tp_valid and candle_low <= tp_price_current
                sl_gap = candle_open >= pos_sl
                tp_gap = tp_valid and candle_open <= tp_price_current

            if pos_side == 'short' and short_regime_exit(params) and btc_trend_up_at(btc_trend, timestamp):
                # Regime-Ausstieg: BTC wieder ueber SMA200 -> offene Shorts zum Kerzen-Open schliessen
                exit_price, exit_reason = candle_open, 'REGIME'
            elif sl_gap:
                # Preis oeffnet schon jenseits des SL -> Stop-Market fuellt zum Open
                exit_price, exit_reason = candle_open, 'SL'
            elif tp_gap:
                exit_price, exit_reason = candle_open, 'TP'
            elif sl_hit and tp_hit:
                # Beide Level in derselben Kerze moeglich -- Reihenfolge unklar
                # ohne feinere Daten. Per fine_data (falls vorhanden) real
                # aufloesen statt SL blind zu bevorzugen (oraclebot-Muster).
                resolved = None
                if order_fine is not None and coarse_duration is not None:
                    fine_slice = _get_fine_slice(order_fine, timestamp, timestamp + coarse_duration)
                    resolved = _resolve_ambiguous_exit(fine_slice, pos_sl, tp_price_current, pos_side)
                if resolved is None or resolved == pos_sl:
                    exit_price, exit_reason = pos_sl, 'SL'  # Fallback: SL-first-Konvention
                else:
                    exit_price, exit_reason = tp_price_current, 'TP'
            elif sl_hit:
                exit_price, exit_reason = pos_sl, 'SL'
            elif tp_hit:
                exit_price, exit_reason = tp_price_current, 'TP'

            if exit_price is not None and exit_price > 0:
                exit_pnl_current_candle += _close_position(pos, exit_price, exit_reason, timestamp,
                                                           _atr_pct_pre.iloc[i - 1])
                used_margin -= pos.get('margin', 0.0) # Margin wieder freigeben
                closed_bands_this_candle.add((pos_side, pos.get('band')))
                if exit_reason == 'SL' and block_until_cross:
                    sl_block[pos_side] = i
            else:
                remaining_positions.append(pos) # Position bleibt offen

        positions = remaining_positions
        used_margin = max(0.0, used_margin) # Rundungsdrift abfangen
        capital += exit_pnl_current_candle # Realisiertes Kapital nach Ausstiegen aktualisieren

        # --- Einstiege prüfen ---
        # Wie Live Bot: bei offener Position nur weitere, noch nicht offene Baender
        # auf DERSELBEN Seite (Bitget One-Way-Modus, restrict_side in place_entry_orders)
        open_side = positions[0]['side'] if positions else None
        open_bands = {(p['side'], p.get('band')) for p in positions}
        if capital > 0:

            # Marktregime der letzten abgeschlossenen Kerze (geteilte Funktion mit Live)
            if i - 1 >= 49:
                regime, trade_allowed, trend_direction = classify_regime(
                    _adx_pre.iloc[i - 1], signal_candle['close'], signal_candle['average'],
                    _sma20_pre.iloc[i - 1], _sma50_pre.iloc[i - 1], strategy_params)
            else:
                regime, trade_allowed, trend_direction = "UNCERTAIN", True, "NEUTRAL"

            # STRONG_TREND: Kein Einstieg (wie Live Bot)
            if trade_allowed:
                # Trend-Bias: Im Uptrend nur Longs, im Downtrend nur Shorts (wie Live Bot)
                current_use_longs = use_longs and trend_direction != "DOWNTREND"
                current_use_shorts = use_shorts and trend_direction != "UPTREND"
                # BTC-Trendfilter + Sperre nach SL (RobotTraders-Modus, geteilte Funktionen mit Live)
                _btc_up = btc_trend_up_at(btc_trend, timestamp) if btc_filter_enabled(params) else None
                _btc_b50 = btc_below50_at(btc_trend, timestamp) if btc_filter_enabled(params) else None
                current_use_longs = current_use_longs and btc_side_allowed(params, 'long', _btc_up, _btc_b50)
                current_use_shorts = current_use_shorts and btc_side_allowed(params, 'short', _btc_up, _btc_b50)
                for _s in ('long', 'short'):
                    if sl_block[_s] is not None and i - 1 >= sl_block[_s] and reentry_block_cleared(
                            _s, signal_candle['close'], signal_candle[average_col(_s)]):
                        sl_block[_s] = None
                if sl_block['long'] is not None:
                    current_use_longs = False
                if sl_block['short'] is not None:
                    current_use_shorts = False

                # Risiko basiert auf dem AKTUELLEN realisierten Kapital (Compounding,
                # konsistent mit Live Bot -- User-Entscheidung 2026-08-26: "keine
                # kuenstliche Bremse", Positionsgroesse soll mit dem Gesamtkapital
                # mitwachsen/-schrumpfen statt an einem fixen Startwert zu kleben).
                # Risikobasis = freies Kapital (live: fetch_balance_usdt() = Bitgets 'free')
                risk_amount_usd = max(0.0, capital - used_margin) * (risk_per_entry_pct / 100.0)
                _size_mult = size_multiplier.get(day_index(timestamp), (1.0,))[0] if size_multiplier else 1.0
                atr_value = _atr_sl_pre.iloc[i - 1] if use_atr_sl else None

                # Wie Live Bot: Long- UND Short-Trigger unabhängig prüfen.
                # Wenn beide in derselben Kerze getroffen werden, gewinnt der dessen
                # Trigger-Preis näher am Kerzeneröffnungspreis liegt (= zuerst ausgelöst).
                MIN_NOTIONAL_USDT = 5.0
                candidates = {'long': [], 'short': []}
                _fine_memo = {}

                def _entry_fine_bars():
                    # Fein-Kerzen dieser Entry-Kerze, nur bei Bedarf geladen (einmal je Kerze)
                    if 'v' not in _fine_memo:
                        _fine_memo['v'] = (_get_fine_slice(order_fine, timestamp, timestamp + coarse_duration)
                                           if order_fine is not None and coarse_duration is not None else None)
                    return _fine_memo['v']
                for side, allowed in (('long', current_use_longs), ('short', current_use_shorts)):
                    if not allowed or risk_amount_usd <= 0:
                        continue
                    if open_side is not None and side != open_side:
                        continue
                    for k in range(1, num_envelopes + 1):
                        if (side, k) in open_bands or (side, k) in closed_bands_this_candle:
                            continue
                        band_col = f'band_low_{k}' if side == 'long' else f'band_high_{k}'
                        if band_col not in signal_candle.index:
                            continue
                        band_price = signal_candle.get(band_col, float('nan'))
                        if pd.isna(band_price) or band_price <= 0 or pd.isna(signal_candle['close']):
                            continue
                        # Close-Confirmation: letzte abgeschlossene Kerze muss jenseits des Bands geschlossen haben
                        # (nicht im RobotTraders-Modus: dort liegt die Order direkt am Band)
                        if not touch_mode and side == 'long' and signal_candle['close'] > band_price:
                            continue
                        if not touch_mode and side == 'short' and signal_candle['close'] < band_price:
                            continue
                        sl_price = compute_band_sl_price(side, band_price, k - 1, params, regime, atr_value)
                        if sl_price is None:
                            continue
                        sl_dist = abs(band_price - sl_price)
                        if sl_dist <= 0:
                            continue
                        trigger_price = band_price * (1 - trigger_delta_pct) if side == 'long' else band_price * (1 + trigger_delta_pct)
                        fill_price, stopped = simulate_entry_fill(side, candle_open, candle_high, candle_low,
                                                                  candle_close, trigger_price, sl_price,
                                                                  fine_bars=_entry_fine_bars)
                        if fill_price is None:
                            continue
                        # Groesse wie live: aus Band-Preis und SL-Abstand (bzw. Kapitalanteil)
                        if fraction_sizing:
                            amount_coins = fraction_band_amount(max(0.0, capital - used_margin), params,
                                                                band_price, num_envelopes, side=side,
                                                                size_mult=_size_mult)
                            if amount_coins is None:
                                continue
                        else:
                            amount_coins = risk_amount_usd / sl_dist * _size_mult
                        if amount_coins * band_price < MIN_NOTIONAL_USDT:
                            continue
                        candidates[side].append((fill_price, sl_price, amount_coins,
                                                 abs(candle_open - trigger_price), k, stopped))
                        if not multi_band_entries:
                            break

                # Wenn beide Seiten gleichzeitig getriggert: naeherer Trigger zum Open gewinnt
                if candidates['long'] and candidates['short']:
                    nearest_long = min(c[3] for c in candidates['long'])
                    nearest_short = min(c[3] for c in candidates['short'])
                    if nearest_long <= nearest_short:
                        candidates['short'] = []
                    else:
                        candidates['long'] = []

                # Reihenfolge Band 1->3 = engste (naeheste) Baender zuerst, wie sie live
                # auch zuerst ausloesen wuerden. Jede Order muss sich gegen die noch FREIE
                # Margin behaupten -- reicht sie nicht mehr, wird die Order uebersprungen
                # (= live InsufficientFunds), NICHT auf Kredit geoeffnet.
                entry_pnl_current_candle = 0.0
                stopped_margin = 0.0
                for side in ('long', 'short'):
                    for entry_price, sl_price, amount_coins, _, band_k, stopped in candidates[side]:
                        margin_required = calculate_position_margin(amount_coins, entry_price, side_leverage(params, side))
                        if not margin_fits(used_margin, margin_required, capital):
                            continue
                        pos = {
                            'entry_price': entry_price, 'amount_coins': amount_coins,
                            'side': side, 'sl_price': sl_price, 'leverage': leverage,
                            'band': band_k, 'entry_time': timestamp, 'margin': margin_required
                        }
                        if stopped:
                            # Marge eines in DIESER Kerze gefuellten UND gestoppten Bands bleibt bis Kerzenende belegt
                        # (2026-10-05): die Fills kommen auf dem Weg nach unten VOR den Stops -- live lehnt
                        # Bitget weitere Trigger mangels Marge ab. Vorher gab der Stop die Marge sofort frei,
                        # im Crash 10.10.2025 oeffnete die Simulation so 30 USDT Notional bei 18 USDT Konto.
                            used_margin += margin_required
                            stopped_margin += margin_required
                            # SL noch in der Entry-Kerze erreicht (konservativ, siehe simulate_entry_fill)
                            entry_pnl_current_candle += _close_position(pos, sl_price, 'SL', timestamp,
                                                                        _atr_pct_pre.iloc[i - 1])
                            if block_until_cross:
                                sl_block[side] = i
                            continue
                        used_margin += margin_required
                        positions.append(pos)
                used_margin = max(0.0, used_margin - stopped_margin)
                capital += entry_pnl_current_candle
                exit_pnl_current_candle += entry_pnl_current_candle

        # --- Equity Curve aktualisieren (nur bei Trade-Exit) ---
        if exit_pnl_current_candle != 0.0:
            equity_curve_data.append({'timestamp': timestamp, 'equity': capital})

        # --- Abbruch bei Totalverlust (basierend auf Equity Curve Start) ---
    
    # Progress Bar abschließen
    if show_progress:
        print()  # Newline nach Progress Bar
        logger.info("Backtest abgeschlossen. Berechne Metriken...")
    
    # --- Endauswertung ---
    final_equity = capital # KORREKTUR: Verwende die Variable 'capital'
    final_unrealized_pnl = 0.0
    if not df.empty and positions: # Nur wenn Positionen am Ende noch offen sind
        last_close_price = df['close'].iloc[-1]
        # Sicherstellen, dass der letzte Preis gültig ist
        if pd.isna(last_close_price) or last_close_price <= 0:
             logger.warning("Letzter Schlusspreis ungültig. Unrealisierter PnL am Ende könnte 0 sein.")
             # Fallback: Versuche letzten gültigen Close zu finden
             valid_closes = df['close'].dropna()
             last_close_price = valid_closes.iloc[-1] if not valid_closes.empty else 0

        if last_close_price > 0:
            for pos in positions:
                pos_amount_final = pos['amount_coins']
                pos_entry_final = pos['entry_price']
                if pos['side'] == 'long':
                    final_unrealized_pnl += (last_close_price - pos_entry_final) * pos_amount_final
                else: # short
                    final_unrealized_pnl += (pos_entry_final - last_close_price) * pos_amount_final

    final_total_equity = max(0, final_equity + final_unrealized_pnl) # Endgültiges Gesamtkapital

    # Füge den letzten Equity-Punkt hinzu (basierend auf Schlusskurs), falls Daten vorhanden
    if not df.empty:
         last_timestamp = df.index[-1]
         # Nur hinzufügen, wenn der Zeitstempel noch nicht existiert (verhindert Duplikate bei Abbruch)
         if not equity_curve_data or equity_curve_data[-1]['timestamp'] != last_timestamp:
              equity_curve_data.append({'timestamp': last_timestamp, 'equity': final_total_equity})

    total_pnl = final_total_equity - start_capital
    total_pnl_pct = (total_pnl / start_capital) * 100 if start_capital != 0 else 0
    trades_count = len(closed_trades)
    wins_count = sum(1 for trade in closed_trades if trade['pnl'] > 0)
    win_rate = (wins_count / trades_count) * 100 if trades_count > 0 else 0

    # Drawdown aus Equity Curve berechnen
    equity_df = pd.DataFrame(equity_curve_data)
    calculated_max_dd_pct = 0.0
    if not equity_df.empty:
        # Nur wenn Timestamp nicht bereits Index ist und Spalte existiert
        if 'timestamp' in equity_df.columns:
            # Duplikate im Timestamp entfernen, bevor Index gesetzt wird
            equity_df = equity_df.drop_duplicates(subset=['timestamp'], keep='last')
            equity_df.set_index('timestamp', inplace=True)
        # Überprüfe, ob 'equity' Spalte existiert
        if 'equity' in equity_df.columns:
            # Stelle sicher, dass Equity numerisch ist und fülle NaNs evtl. mit ffill
            equity_df['equity'] = pd.to_numeric(equity_df['equity'], errors='coerce')
            equity_df['equity'] = equity_df['equity'].ffill().fillna(start_capital) # Vorwärts füllen, dann mit Startkapital

            equity_df['peak'] = equity_df['equity'].cummax()
            # Vermeide Division durch Null oder NaNs im Peak
            peak_for_calc = equity_df['peak'].replace(0, np.nan)
            equity_df['drawdown_pct'] = ((peak_for_calc - equity_df['equity']) / peak_for_calc).fillna(0) * 100
            # Stelle sicher, dass DD nicht negativ wird (kann durch ffill passieren)
            equity_df['drawdown_pct'] = equity_df['drawdown_pct'].clip(lower=0)

            calculated_max_dd_pct = equity_df['drawdown_pct'].max() if not equity_df['drawdown_pct'].empty else 0.0
        else:
             logger.warning("Spalte 'equity' nicht im Equity DataFrame gefunden für Drawdown-Berechnung.")
    else:
        logger.warning("Equity Curve DataFrame ist leer. Drawdown kann nicht berechnet werden.")


    results = {
        "total_pnl_pct": round(total_pnl_pct, 2),
        "trades_count": trades_count,
        "win_rate": round(win_rate, 2),
        "max_drawdown_pct": round(calculated_max_dd_pct, 2), # Verwende berechneten DD
        "end_capital": round(final_total_equity, 2), # Verwende finales Gesamtkapital
        "start_capital": start_capital,
        "equity_curve": equity_curve_data,  # Füge Equity Curve hinzu für Chart-Darstellung
        "trades": closed_trades  # Vollstaendige Trade-Liste (Band/Zeiten/Preise) fuer Introspektion
    }
    return results


MARK_1M_KEEP_DAYS = 200   # 26 Wochen Rueckblick + Puffer; aelter wird beim Speichern abgeschnitten


def _mark_cache_file(symbol, timeframe):
    """1m-Mark-Kerzen komprimiert (.csv.gz, ~1/4 der Groesse), andere Timeframes wie bisher."""
    ext = 'csv.gz' if timeframe == '1m' else 'csv'
    return os.path.join(PROJECT_ROOT, 'data', 'cache',
                        f"{symbol.replace('/', '-').replace(':', '-')}_{timeframe}_mark.{ext}")


def _trim_1m(df, keep_from=None):
    """Nur die letzten MARK_1M_KEEP_DAYS Tage behalten (kein alter Ballast im Cache). Wird NUR von
    prune_mark_cache (Ende des woechentlichen Optimizer-Laufs) benutzt -- beim Speichern gekuerzt, schnitt ein
    Lauf ueber ein spaeteres Fenster einem frueheren die Daten weg (2026-11-07: April-Daten je Coin neu geladen)."""
    cut = pd.Timestamp.now(tz='UTC') - pd.Timedelta(days=MARK_1M_KEEP_DAYS)
    if keep_from is not None:
        cut = min(cut, pd.Timestamp(keep_from))
    return df[df.index >= cut]


def _t_now():
    import time as _time
    return _time.time()


def prune_mark_cache(keep_symbols, log=None):
    """Mark-Cache aufraeumen: 1m-Dateien von Coins ausserhalb keep_symbols loeschen, behaltene auf
    MARK_1M_KEEP_DAYS kuerzen, alte unkomprimierte 1m-Dateien (*_1m_mark.csv) und Temp-Reste loeschen."""
    import glob as _glob
    keep = {_mark_cache_file(s, '1m') for s in keep_symbols}
    removed = trimmed = 0
    cache_dir = os.path.join(PROJECT_ROOT, 'data', 'cache')
    for path in _glob.glob(os.path.join(cache_dir, '*_1m_mark.csv*')):
        if path.endswith('.tmp'):   # Temp-Rest eines abgebrochenen Laufs (laufende Schreiber: < 1 h alt)
            if _t_now() - os.path.getmtime(path) > 3600:
                try:
                    os.remove(path); removed += 1
                except OSError:
                    pass
            continue
        if path.endswith('_1m_mark.csv') or path not in keep:
            try:
                os.remove(path); removed += 1
            except OSError:
                pass
            continue
        try:
            d = _read_mark_csv(path)
            d.index = d.index.tz_localize('UTC') if d.index.tz is None else d.index.tz_convert('UTC')
            t = _trim_1m(d)
            if len(t) < len(d):
                _atomic_csv(t, path); trimmed += 1
        except Exception:
            pass
    if log:
        log(f"Mark-Cache: {removed} Dateien geloescht, {trimmed} gekuerzt, {len(keep)} Coins behalten")
    return removed, trimmed


def prefetch_mark_1m(symbols, start_date_str, end_date_str, threads=3, log=None):
    """1m-Mark-Kerzen mehrerer Coins PARALLEL in den Cache von load_mark_data (2026-11-07).
    Sequentiell dauert ein Coin ueber 26 Wochen ~7 Min (1300 Abrufe a 200 Kerzen). Laedt je Coin nur
    die fehlenden Enden (Anfang/Ende), oeffentliche Endpunkte ohne Schluessel. Bitget drosselt bei
    zu vielen gleichzeitigen Abrufen (429) -> 3 Threads, Pause und Wiederholung."""
    import time as _t
    from concurrent.futures import ThreadPoolExecutor
    import ccxt as _ccxt
    os.makedirs(os.path.join(PROJECT_ROOT, 'data', 'cache'), exist_ok=True)
    req_start = pd.to_datetime(start_date_str, utc=True)
    req_end = min(pd.to_datetime(end_date_str + 'T23:59:59Z', utc=True), pd.Timestamp.now(tz='UTC') - pd.Timedelta(minutes=1))

    def fetch(ex, sym, a, b):
        rows, since, err = [], int(a.timestamp() * 1000), 0
        end_ms = int(b.timestamp() * 1000)
        while since < end_ms:
            try:
                page = ex.fetch_mark_ohlcv(sym, '1m', since, 200)
            except Exception as e:
                err += 1
                if err > 300:
                    raise
                _t.sleep(10 if '429' in str(e) else 3)
                continue
            if not page:
                since += 200 * 60000
                continue
            rows += page
            nxt = page[-1][0] + 60000
            if nxt <= since:
                break
            since = nxt
        d = pd.DataFrame(rows, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        d['timestamp'] = pd.to_datetime(d['timestamp'], unit='ms', utc=True)
        return d.set_index('timestamp')

    from ltbbot.utils import schonung

    def one(sym):
        schonung.warten()
        path = _mark_cache_file(sym, '1m')
        cached = None
        if os.path.exists(path):
            try:
                cached = _read_mark_csv(path)
                cached.index = cached.index.tz_localize('UTC') if cached.index.tz is None else cached.index.tz_convert('UTC')
            except Exception:
                cached = None
        parts = []
        if cached is None or cached.empty:
            gaps = [(req_start, req_end)]
        else:
            gaps = []
            if cached.index.min() > req_start + pd.Timedelta(minutes=1):
                gaps.append((req_start, cached.index.min()))
            if cached.index.max() < req_end - pd.Timedelta(minutes=1):
                gaps.append((cached.index.max(), req_end))
        if not gaps:
            return sym, 'vorhanden'
        ex = nur_futures_maerkte(_ccxt.bitget({'enableRateLimit': True, 'options': {'defaultType': 'swap'}}))
        for a, b in gaps:
            parts.append(fetch(ex, sym, a, b))
        d = pd.concat(([cached] if cached is not None else []) + parts)
        d = d[~d.index.duplicated(keep='last')].sort_index()   # gekuerzt wird nur in prune_mark_cache
        _atomic_csv(d, path)
        return sym, f'{len(d)} Kerzen'

    out = {}
    with ThreadPoolExecutor(max(1, int(threads))) as pool:
        for sym, res in pool.map(lambda s: _safe(one, s), sorted(set(symbols))):
            out[sym] = res
            if log:
                log(f"Mark 1m {sym}: {res}")
    return out


def _read_mark_csv(path):
    """Mark-Cache lesen, Zeitstempel als ISO8601 (schnell; ohne Formatangabe parst pandas jede Zeile einzeln)."""
    d = pd.read_csv(path)
    d['timestamp'] = pd.to_datetime(d['timestamp'], utc=True, format='ISO8601')
    return d.set_index('timestamp')


def _atomic_csv(df, path):
    """Erst Temp-Datei, dann umbenennen: ein paralleler Leser (Tagesbericht / Optimierer) sieht nie eine halbe Datei."""
    tmp = f"{path}.{os.getpid()}.tmp"
    df.to_csv(tmp, compression='gzip' if path.endswith('.gz') else None)
    os.replace(tmp, path)


def _safe(fn, arg):
    try:
        return fn(arg)
    except Exception as e:
        return arg, f'FEHLER {e}'


def load_mark_data(symbol, timeframe, start_date_str, end_date_str):
    """Mark-Preis-Kerzen (Bitget), gecacht unter data/cache/<symbol>_<tf>_mark.csv.
    Live loesen Entry-Trigger, Band-SL und TP auf den Mark-Preis aus (2026-10-04)."""
    cache_dir = os.path.join(PROJECT_ROOT, 'data', 'cache')
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = _mark_cache_file(symbol, timeframe)
    req_start = pd.to_datetime(start_date_str, utc=True)
    req_end = pd.to_datetime(end_date_str + 'T23:59:59Z', utc=True)
    tf_len = pd.Timedelta(timeframe.replace('m', 'min')) if timeframe.endswith('m') else pd.Timedelta(timeframe)
    # Bis heute angefragt: nur bis zur letzten abgeschlossenen Kerze moeglich (vorher lud jeder Aufruf
    # mit Ende = heute alles neu, weil der Cache nie bis Mitternacht reichen kann)
    avail_end = min(req_end, pd.Timestamp.now(tz='UTC') - tf_len)
    cached = None
    if os.path.exists(cache_file):
        try:
            c = _read_mark_csv(cache_file)
            c.index = c.index.tz_localize('UTC') if c.index.tz is None else c.index.tz_convert('UTC')
            if c.index.min() <= req_start + tf_len:
                if c.index.max() + tf_len > avail_end:
                    return c.loc[req_start:req_end].copy()
                cached = c   # Anfang passt -> nur das fehlende Ende nachladen
        except Exception:
            pass
    try:
        shared = _shared_exchange()   # eine Verbindung statt load_markets je Coin (~5 s pro Aufruf)
        if shared is None:
            raise ValueError("Keine Boersenverbindung (secret.json 'ltbbot' oder load_markets fehlgeschlagen).")
        ex = shared.exchange
        first = req_start if cached is None else cached.index.max()
        since, end_ms, rows = int(first.timestamp() * 1000), int(req_end.timestamp() * 1000), []
        while since < end_ms:
            try:
                page = ex.fetch_mark_ohlcv(symbol, timeframe, since, 200)
            except Exception as e:
                logger.warning(f"Mark-Kerzen {symbol} {timeframe}: {e}")
                import time as _t; _t.sleep(3); continue
            if not page:
                since += int(tf_len.total_seconds() * 1000) * 200
                continue
            rows += page
            nxt = page[-1][0] + 1
            if nxt <= since:
                break
            since = nxt
        if not rows:
            return pd.DataFrame() if cached is None else cached.loc[req_start:req_end].copy()
        d = pd.DataFrame(rows, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        d['timestamp'] = pd.to_datetime(d['timestamp'], unit='ms', utc=True)
        d = d.set_index('timestamp')
        if cached is not None:
            d = pd.concat([cached, d])
        d = d[~d.index.duplicated(keep='last')].sort_index()
        _atomic_csv(d, cache_file)
        return d.loc[req_start:req_end].copy()
    except Exception as e:
        logger.error(f"Mark-Kerzen fuer {symbol} ({timeframe}) nicht ladbar: {e}")
        return pd.DataFrame()
