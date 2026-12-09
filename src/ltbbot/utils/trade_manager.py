# src/ltbbot/utils/trade_manager.py
import logging
import time
import ccxt
import os
import json
from datetime import datetime
import sys
import pandas as pd # Hinzugefügt für pd.isna Check
import ta  # Für ATR-Berechnung

# Pfade für die Tracker-Datei definieren
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
# Papier-Zwilling (LTBBOT_ZWILLING=1, gestartet vom master_runner): eigener Tracker, nie der Live-Stand
ZWILLING = os.environ.get('LTBBOT_ZWILLING') == '1'
TRACKER_DIR = os.path.join(PROJECT_ROOT, 'artifacts', 'tracker_zwilling' if ZWILLING else 'tracker')

# Sicherstellen, dass das src-Verzeichnis im PYTHONPATH ist (kann in manchen Setups helfen)
sys.path.append(os.path.join(PROJECT_ROOT, 'src'))

from ltbbot.utils.telegram import send_message, send_photo
from ltbbot.strategy import phase_gate
from ltbbot.strategy.envelope_logic import (calculate_indicators_and_signals, calculate_position_margin, margin_fits,
                                            compute_band_sl_price, entry_blocked_by_sl, is_touch_mode,
                                            btc_filter_enabled, btc_trend_series, btc_trend_up_at, btc_side_allowed,
                                            reentry_blocks_until_cross, reentry_block_cleared,
                                            fraction_band_amount, uses_fraction_sizing, average_col,
                                            btc_below50_at, short_regime_exit,
                                            max_concurrent_positions, concurrency_allows_new,
                                            tp_already_reached, side_leverage)
from ltbbot.utils.exchange import Exchange, drop_incomplete_last_candle # Import hinzugefügt, falls Type Hinting verwendet wird (optional)


# --- Chart-Generierung ---

def _generate_ltbbot_chart_png(df: pd.DataFrame, band_prices: dict, signal_side: str,
                                entry_price: float, sl_price: float, tp_price: float,
                                symbol: str, timeframe: str, n_candles: int = 60, running_candle=None) -> str:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import uuid

    df_plot = df.tail(n_candles).reset_index(drop=True)
    n = len(df_plot)

    fig, ax = plt.subplots(figsize=(14, 7))
    fig.patch.set_facecolor('#0d1117')
    ax.set_facecolor('#0d1117')

    # Candlesticks
    for i in range(n):
        row = df_plot.iloc[i]
        o, h, l, c = float(row['open']), float(row['high']), float(row['low']), float(row['close'])
        bull = c >= o
        body_color = '#26a69a' if bull else '#ef5350'
        wick_color = '#4cceac' if bull else '#ff6b6b'
        ax.plot([i, i], [l, h], color=wick_color, linewidth=0.8)
        ax.add_patch(plt.Rectangle((i - 0.35, min(o, c)), 0.7, abs(c - o),
                                    color=body_color, zorder=2))

    # Laufende Kerze nur zur Anzeige (halbtransparent) -- Baender/MA/Signal basieren
    # bewusst nur auf abgeschlossenen Kerzen (kein Lookahead, identisch zum Backtest)
    if running_candle is not None:
        try:
            o, h, l, c = (float(running_candle['open']), float(running_candle['high']),
                          float(running_candle['low']), float(running_candle['close']))
            col = '#26a69a' if c >= o else '#ef5350'
            ax.plot([n, n], [l, h], color=col, linewidth=0.8, alpha=0.45)
            ax.add_patch(plt.Rectangle((n - 0.35, min(o, c)), 0.7, max(abs(c - o), 1e-12),
                                       facecolor=col, edgecolor=col, alpha=0.45, linestyle='--', zorder=2))
            ax.text(n, h, 'läuft', color='#aaaaaa', fontsize=7, ha='center', va='bottom')
        except Exception:
            pass

    # Moving Average (envelope center = TP target)
    if 'average' in df_plot.columns:
        avg_vals = pd.to_numeric(df_plot['average'], errors='coerce')
        ax.plot(range(n), avg_vals, color='#00bcd4', linewidth=1.3, label='MA', zorder=3)

    # Envelope bands as dashed lines
    band_colors = ['#7b68ee', '#ba55d3', '#c71585', '#ff69b4']
    band_idx = 0
    while True:
        b = band_idx + 1
        lo_col = f'band_low_{b}'
        hi_col = f'band_high_{b}'
        if lo_col not in df_plot.columns:
            break
        color = band_colors[band_idx % len(band_colors)]
        lo_vals = pd.to_numeric(df_plot[lo_col], errors='coerce')
        hi_vals = pd.to_numeric(df_plot[hi_col], errors='coerce')
        ax.plot(range(n), lo_vals, color=color, linewidth=0.8, linestyle='--', alpha=0.65)
        ax.plot(range(n), hi_vals, color=color, linewidth=0.8, linestyle='--', alpha=0.65)
        band_idx += 1

    # Entry / SL / TP horizontal lines
    ax.axhline(entry_price, color='#ffd700', linewidth=1.0, linestyle='--', zorder=4)
    ax.axhline(sl_price,    color='#ef5350', linewidth=1.2, linestyle='-',  zorder=4)
    ax.axhline(tp_price,    color='#26a69a', linewidth=1.2, linestyle='-',  zorder=4)

    # Price tags (right side)
    x_tag = n + 0.3
    fmt = '{:.6g}'
    for price, label, color in [
        (tp_price,    f'TP {fmt.format(tp_price)}',    '#26a69a'),
        (entry_price, f'Entry {fmt.format(entry_price)}', '#ffd700'),
        (sl_price,    f'SL {fmt.format(sl_price)}',    '#ef5350'),
    ]:
        ax.text(x_tag, price, label,
                color=color, fontsize=7.5, va='center', ha='left',
                bbox=dict(facecolor='#0d1117', edgecolor=color, boxstyle='round,pad=0.2', alpha=0.85),
                zorder=6)

    # Infobox
    regime = band_prices.get('regime', '')
    trend  = band_prices.get('trend_direction', '')
    adx    = band_prices.get('adx')
    sl_pct = abs(entry_price - sl_price) / entry_price * 100 if entry_price > 0 else 0
    tp_pct = abs(tp_price - entry_price) / entry_price * 100 if entry_price > 0 else 0
    rr     = tp_pct / sl_pct if sl_pct > 0 else 0.0
    adx_str = f'  ADX: {adx:.1f}' if adx is not None else ''
    side_label = 'LONG' if signal_side == 'buy' else 'SHORT'
    side_color = '#26a69a' if signal_side == 'buy' else '#ef5350'

    info_text = '\n'.join([
        f'{side_label}   R:R 1:{rr:.1f}',
        f'Regime: {regime} | Trend: {trend}{adx_str}',
        f'Signal: Envelope Mean-Reversion',
        f'SL: {sl_pct:.2f}%  TP: {tp_pct:.2f}% (MA)',
    ])
    ax.text(0.01, 0.98, info_text, transform=ax.transAxes,
            fontsize=7.5, verticalalignment='top', color='white',
            bbox=dict(facecolor='#1e2530', edgecolor=side_color, boxstyle='round,pad=0.5', alpha=0.9),
            zorder=7)

    sym_clean = symbol.split('/')[0] if '/' in symbol else symbol
    ax.set_title(f'{sym_clean} / {timeframe} — {side_label} Setup (Envelope)',
                 color='white', fontsize=11, pad=8)
    ax.tick_params(colors='#aaaaaa')
    ax.set_xlim(-1, n + 10)
    for spine in ax.spines.values():
        spine.set_edgecolor('#333333')
    ax.grid(axis='y', color='#2a2a2a', linewidth=0.5)
    ax.set_xticks([])
    plt.tight_layout()

    tmp_dir = os.path.join(PROJECT_ROOT, 'artifacts', 'tmp')
    os.makedirs(tmp_dir, exist_ok=True)
    path = os.path.join(tmp_dir, f'ltbbot_chart_{uuid.uuid4().hex[:8]}.png')
    plt.savefig(path, dpi=130, bbox_inches='tight', facecolor=fig.get_facecolor())
    plt.close(fig)
    return path


def _send_ltbbot_chart(df: pd.DataFrame, band_prices: dict, signal_side: str,
                        entry_price: float, sl_price: float, tp_price: float,
                        symbol: str, timeframe: str, telegram_config: dict,
                        logger: logging.Logger, running_candle=None):
    try:
        path = _generate_ltbbot_chart_png(df, band_prices, signal_side, entry_price,
                                           sl_price, tp_price, symbol, timeframe,
                                           running_candle=running_candle)
        if not path or not os.path.exists(path):
            return
        sl_pct = abs(entry_price - sl_price) / entry_price * 100 if entry_price > 0 else 0
        tp_pct = abs(tp_price - entry_price) / entry_price * 100 if entry_price > 0 else 0
        rr = tp_pct / sl_pct if sl_pct > 0 else 0.0
        side_label = 'LONG' if signal_side == 'buy' else 'SHORT'
        caption = (
            f"LTBBOT | {symbol} ({timeframe})\n"
            f"{side_label} @ {entry_price:.6g}  |  SL: {sl_price:.6g}  |  TP: {tp_price:.6g}\n"
            f"R:R 1:{rr:.1f}  |  Envelope Mean-Reversion"
        )
        send_photo(telegram_config.get('bot_token'), telegram_config.get('chat_id'), path, caption)
        os.remove(path)
    except Exception as e:
        logger.warning(f"Fehler beim Senden des Envelope-Charts: {e}")


# --- Performance Tracking ---

def update_performance_stats(tracker_file_path, trade_result, logger):
    """
    Aktualisiert Performance-Statistiken nach jedem Trade.
    
    Args:
        tracker_file_path: Pfad zur Tracker-Datei
        trade_result: 'win' oder 'loss'
        logger: Logger-Instanz
    """
    tracker_info = read_tracker_file(tracker_file_path)
    
    # Initialisiere Performance-Stats falls nicht vorhanden
    if 'performance' not in tracker_info:
        tracker_info['performance'] = {
            'total_trades': 0,
            'winning_trades': 0,
            'losing_trades': 0,
            'consecutive_losses': 0,
            'consecutive_wins': 0,
            'max_consecutive_losses': 0
        }
    
    perf = tracker_info['performance']
    perf['total_trades'] += 1
    
    if trade_result == 'win':
        perf['winning_trades'] += 1
        perf['consecutive_wins'] += 1
        perf['consecutive_losses'] = 0
    else:
        perf['losing_trades'] += 1
        perf['consecutive_losses'] += 1
        perf['consecutive_wins'] = 0
        perf['max_consecutive_losses'] = max(perf['max_consecutive_losses'], perf['consecutive_losses'])
    
    # Berechne Win-Rate
    if perf['total_trades'] > 0:
        win_rate = (perf['winning_trades'] / perf['total_trades']) * 100
        perf['win_rate'] = win_rate
        
        # Warnung bei schlechter Performance
        if perf['total_trades'] >= 30 and win_rate < 30:
            logger.warning(f"⚠️ SCHLECHTE PERFORMANCE: Win-Rate {win_rate:.1f}% nach {perf['total_trades']} Trades")
    
    update_tracker_file(tracker_file_path, tracker_info)

def should_reduce_risk(tracker_file_path):
    """
    Prüft ob Risiko reduziert werden sollte basierend auf Performance.
    
    Returns:
        tuple: (reduce_risk: bool, reason: str)
    """
    tracker_info = read_tracker_file(tracker_file_path)
    
    if 'performance' not in tracker_info:
        return False, "Keine Performance-Daten"
    
    perf = tracker_info['performance']
    
    # Risiko-Reduktion bei:
    # 1. 5+ aufeinanderfolgende Verluste
    if perf.get('consecutive_losses', 0) >= 5:
        return True, f"5+ aufeinanderfolgende Verluste ({perf['consecutive_losses']})"
    
    # 2. Win-Rate < 25% nach mindestens 30 Trades
    if perf.get('total_trades', 0) >= 30:
        win_rate = perf.get('win_rate', 50)
        if win_rate < 25:
            return True, f"Win-Rate zu niedrig: {win_rate:.1f}%"
    
    return False, "Performance OK"

# --- ATR-basierte Stop-Loss Anpassung ---

def calculate_atr_adjusted_stop_loss(exchange: Exchange, symbol: str, base_sl_pct: float, logger: logging.Logger):
    """
    Berechnet einen ATR-basierten Stop-Loss, der sich an die aktuelle Marktvolatilität anpasst.
    
    Args:
        exchange: Exchange-Instanz
        symbol: Trading-Symbol (z.B. 'BTC/USDT:USDT')
        base_sl_pct: Basis Stop-Loss in Prozent (aus Config)
        logger: Logger-Instanz
    
    Returns:
        float: Angepasster Stop-Loss in Prozent (z.B. 0.015 für 1.5%)
    """
    try:
        # Timeframe dynamisch aus Symbol ableiten (z.B. "SOL/USDT:USDT (30m)" → "30m")
        # Annahme: Symbol ist im Format "COIN/USDT:USDT" und Timeframe wird separat übergeben
        # Hole Timeframe aus Symbol falls vorhanden, sonst Default "30m"
        timeframe = "30m"
        if ":" in symbol and "_" in symbol:
            # z.B. "SOLUSDTUSDT_30m" → "30m"
            parts = symbol.split("_")
            if len(parts) > 1:
                timeframe = parts[-1]
        
        # Hole aktuelle Kerzen für ATR-Berechnung (14 Perioden + etwas Buffer)
        ohlcv_df = exchange.fetch_recent_ohlcv(symbol, timeframe, limit=50)
        ohlcv_df = drop_incomplete_last_candle(ohlcv_df)
        if ohlcv_df is None or len(ohlcv_df) < 14:
            logger.warning(f"Nicht genug Daten für ATR-Berechnung. Verwende Basis-SL: {base_sl_pct*100:.2f}%")
            return base_sl_pct
        
        # Berechne ATR (14 Perioden Standard)
        atr_value = ta.volatility.average_true_range(
            high=ohlcv_df['high'],
            low=ohlcv_df['low'],
            close=ohlcv_df['close'],
            window=14
        ).iloc[-1]
        current_price = ohlcv_df['close'].iloc[-1]
        atr_pct = (atr_value / current_price)
        atr_multiplier = 2.0  # Kann in Config konfigurierbar gemacht werden
        atr_based_sl = atr_pct * atr_multiplier
        min_sl = base_sl_pct * 0.8  # Mindestens 80% des Basis-SL
        max_sl = base_sl_pct * 3.0  # Maximal 3x Basis-SL
        adjusted_sl = max(min_sl, min(atr_based_sl, max_sl))
        logger.info(f"📊 ATR Stop-Loss Anpassung:")
        logger.info(f"   ATR: {atr_value:.4f} ({atr_pct*100:.2f}% vom Preis)")
        logger.info(f"   Basis-SL: {base_sl_pct*100:.2f}% → ATR-basiert: {atr_based_sl*100:.2f}%")
        logger.info(f"   Finaler SL: {adjusted_sl*100:.2f}% (Min: {min_sl*100:.2f}%, Max: {max_sl*100:.2f}%)")
        return adjusted_sl
    except Exception as e:
        logger.error(f"Fehler bei ATR-Berechnung: {e}. Verwende Basis-SL.")
        return base_sl_pct

# --- Kontoweiter Hinweis "freies Guthaben aufgebraucht" ---

LOW_BALANCE_MARKER = os.path.join(TRACKER_DIR, '_low_balance.flag')


def low_balance_transition(balance, threshold=1.0, recover_above=3.0, marker_path=None):
    """Kontoweiter Zustandswechsel fuer niedriges freies Guthaben (statt Telegram je Symbol und Zyklus).
    'entered' genau einmal beim Eintritt (Marker atomar per O_EXCL angelegt -> parallele
    Strategie-Prozesse senden nicht doppelt), 'recovered' genau einmal, sobald wieder > recover_above
    (Hysterese gegen Hin-und-her-Meldungen um die Schwelle), sonst None."""
    marker_path = marker_path or LOW_BALANCE_MARKER
    if balance <= threshold:
        try:
            os.makedirs(os.path.dirname(marker_path), exist_ok=True)
            fd = os.open(marker_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return None
        except OSError:
            return None
        with os.fdopen(fd, 'w') as f:
            f.write(datetime.now().isoformat())
        return 'entered'
    if balance <= recover_above:
        return None
    try:
        os.remove(marker_path)
        return 'recovered'
    except FileNotFoundError:
        return None
    except OSError:
        return None


# --- Tracker File Handling ---

def get_tracker_file_path(symbol, timeframe):
    """Generiert den Pfad zur Tracker-Datei für eine Strategie."""
    os.makedirs(TRACKER_DIR, exist_ok=True) # Stelle sicher, dass das Verzeichnis existiert
    safe_filename = f"{symbol.replace('/', '-').replace(':', '-')}_{timeframe}.json"
    return os.path.join(TRACKER_DIR, safe_filename)

def read_tracker_file(file_path):
    """Liest den Status aus der Tracker-Datei."""
    default_data = {"status": "ok_to_trade", "last_side": None, "stop_loss_ids": []}
    if not os.path.exists(file_path):
        try: # Versuch, Standard zu schreiben
            with open(file_path, 'w') as f:
                json.dump(default_data, f, indent=4)
            logging.info(f"Initiale Tracker-Datei erstellt: {file_path}")
        except Exception as write_err:
            logging.error(f"Konnte initiale Tracker-Datei nicht schreiben {file_path}: {write_err}")
        return default_data
    try:
        with open(file_path, 'r') as f:
            # Füge zusätzliche Prüfung hinzu, ob die Datei leer ist
            content = f.read()
            if not content:
                logging.warning(f"Tracker-Datei {file_path} ist leer. Setze auf Standard zurück.")
                # Versuche, die leere Datei mit Standardwerten zu überschreiben
                try:
                    with open(file_path, 'w') as fw:
                        json.dump(default_data, fw, indent=4)
                except Exception as write_err:
                     logging.error(f"Konnte leere Tracker-Datei nicht überschreiben {file_path}: {write_err}")
                return default_data
            return json.loads(content)
    except (json.JSONDecodeError, FileNotFoundError):
        logging.error(f"Fehler beim Lesen oder Parsen der Tracker-Datei {file_path}. Setze auf Standard zurück.")
        try: # Versuch, korrupte Datei zu überschreiben
            with open(file_path, 'w') as f:
                json.dump(default_data, f, indent=4)
        except Exception as write_err:
            logging.error(f"Konnte korrupte Tracker-Datei nicht überschreiben {file_path}: {write_err}")
        return default_data
    except Exception as e:
         logging.error(f"Unerwarteter Fehler beim Lesen von {file_path}: {e}")
         return default_data


def update_tracker_file(file_path, data):
    """Schreibt den Status in die Tracker-Datei."""
    try:
        # Stelle sicher, dass das Verzeichnis existiert
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, 'w') as f:
            json.dump(data, f, indent=4)
        logging.debug(f"Tracker-Datei aktualisiert: {file_path} mit Daten: {data}")
    except Exception as e:
        logging.error(f"Fehler beim Schreiben der Tracker-Datei {file_path}: {e}")

# --- Order Management ---

def check_and_notify_new_position(exchange: Exchange, position: dict, params: dict, tracker_file_path: str, telegram_config: dict, logger: logging.Logger):
    """
    Prüft, ob eine Position NEU eröffnet wurde und sendet eine detaillierte Telegram-Benachrichtigung.
    Diese Funktion wird jedes Mal aufgerufen, wenn eine offene Position gefunden wird.
    Sie prüft den Tracker-Status, um festzustellen, ob es sich um eine NEUE Position handelt.
    
    Args:
        exchange: Exchange-Instanz
        position: Die aktuelle offene Position (dict)
        params: Trading-Parameter
        tracker_file_path: Pfad zur Tracker-Datei
        telegram_config: Telegram-Konfiguration
        logger: Logger-Instanz
    """
    try:
        tracker_info = read_tracker_file(tracker_file_path)
        symbol = params['market']['symbol']
        timeframe = params['market']['timeframe']
        account_name = exchange.account.get('name', 'Standard-Account')
        
        # Prüfe ob diese Position bereits gemeldet wurde
        # Verwende Entry-Preis und Seite als Identifikator
        current_entry_price = float(position.get('entryPrice', 0))
        current_side = position.get('side', '')
        current_contracts = float(position.get('contracts', 0))
        
        # Hole die zuletzt gemeldete Position aus dem Tracker
        last_notified_entry = tracker_info.get('last_notified_entry_price')
        last_notified_side = tracker_info.get('last_notified_side')
        
        # Wenn die Position neu ist (anderer Entry-Preis oder andere Seite)
        is_new_position = (
            last_notified_entry is None or 
            last_notified_side is None or
            abs(current_entry_price - last_notified_entry) > (current_entry_price * 0.001) or  # 0.1% Toleranz
            current_side != last_notified_side
        )
        
        if is_new_position:
            # Hole zusätzliche Position-Informationen
            unrealized_pnl = position.get('unrealizedPnl', 0)
            liquidation_price = position.get('liquidationPrice', 0)
            leverage = position.get('leverage', params['risk'].get('leverage', 1))
            margin_used = position.get('initialMargin', 0)
            
            # Hole TP und SL Preise aus offenen Orders
            tp_price = None
            sl_price = None
            try:
                open_triggers = exchange.fetch_open_trigger_orders(symbol)
                for order in open_triggers:
                    if order.get('reduceOnly'):
                        trigger_price = order.get('triggerPrice') or order.get('stopPrice')
                        order_side = order.get('side', '')
                        # Für Long-Position: TP=sell (über Entry), SL=sell (unter Entry)
                        # Für Short-Position: TP=buy (unter Entry), SL=buy (über Entry)
                        if trigger_price:
                            trigger_price = float(trigger_price)
                            if current_side == 'long' and order_side == 'sell':
                                if trigger_price > current_entry_price:
                                    tp_price = trigger_price
                                elif trigger_price < current_entry_price:
                                    sl_price = trigger_price
                            elif current_side == 'short' and order_side == 'buy':
                                if trigger_price < current_entry_price:
                                    tp_price = trigger_price
                                elif trigger_price > current_entry_price:
                                    sl_price = trigger_price
            except Exception as e:
                logger.warning(f"Konnte TP/SL-Preise nicht abrufen: {e}")
            
            # Erstelle detaillierte Nachricht
            side_emoji = "🟢" if current_side == 'long' else "🔴"
            message = f"{side_emoji} *NEUE POSITION ERÖFFNET*\n\n"
            message += f"💼 Account: {account_name}\n"
            message += f"📊 Symbol: {symbol}\n"
            message += f"⏱ Timeframe: {timeframe}\n"
            message += f"📈 Richtung: {current_side.upper()}\n"
            message += f"📦 Menge: {current_contracts:.4f} Kontrakte\n"
            message += f"💵 Entry-Preis: {current_entry_price:.6f} USDT\n"
            message += f"⚡️ Hebel: {leverage}x\n"
            message += f"💰 Margin verwendet: {margin_used:.2f} USDT\n"
            
            if tp_price:
                tp_distance_pct = abs((tp_price - current_entry_price) / current_entry_price * 100)
                message += f"🎯 Take-Profit: {tp_price:.6f} USDT (+{tp_distance_pct:.2f}%)\n"
            else:
                message += f"🎯 Take-Profit: Nicht gefunden\n"
            
            if sl_price:
                sl_distance_pct = abs((sl_price - current_entry_price) / current_entry_price * 100)
                message += f"🛑 Stop-Loss: {sl_price:.6f} USDT (-{sl_distance_pct:.2f}%)\n"
            else:
                message += f"🛑 Stop-Loss: Nicht gefunden\n"
            
            if tp_price and sl_price:
                risk_reward = abs(tp_price - current_entry_price) / abs(current_entry_price - sl_price)
                message += f"⚖️ Risk/Reward: 1:{risk_reward:.2f}\n"
            
            message += f"\n📉 Unreal. P&L: {unrealized_pnl:.2f} USDT\n"
            
            if liquidation_price and liquidation_price > 0:
                message += f"⚠️ Liquidation: {liquidation_price:.6f} USDT\n"
            
            message += f"\n🕐 Zeit: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            
            # Sende Telegram-Nachricht
            send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), message)
            logger.info(f"✅ Telegram-Benachrichtigung für NEUE Position gesendet: {current_side} {current_contracts:.4f} @ {current_entry_price:.6f}")
            
            # Aktualisiere Tracker mit der gemeldeten Position
            tracker_info['last_notified_entry_price'] = current_entry_price
            tracker_info['last_notified_side'] = current_side
            tracker_info['last_notified_timestamp'] = datetime.now().isoformat()
            update_tracker_file(tracker_file_path, tracker_info)
        else:
            logger.debug(f"Position bereits gemeldet. Keine neue Benachrichtigung erforderlich.")
            
    except Exception as e:
        logger.error(f"Fehler beim Prüfen/Benachrichtigen neuer Position: {e}", exc_info=True)


def cancel_strategy_orders(exchange: Exchange, symbol: str, logger: logging.Logger, tracker_file_path: str = None):
    """Storniert alle offenen Limit- und Trigger-Orders für die Strategie.

    Optional: wenn `tracker_file_path` übergeben wird und Orders storniert wurden,
    werden die im Tracker gespeicherten SL-/TP-IDs gelöscht, um Inkonsistenzen zu vermeiden.

    protected_order_ids (aus dem Tracker, falls tracker_file_path uebergeben):
    IDs der eigenen, per-Band FIXEN SL-Orders (band_sl_orders) UND des aktuellen
    TP (take_profit_ids) -- diese werden NIEMALS storniert, unabhaengig vom
    reduceOnly-Flag der Boerse. Live beobachtet 2026-09-03: Bitgets Trigger-
    Order-Liste (fetch_open_trigger_orders -> ccxt 'normal_plan'-Orders) meldet
    reduceOnly beim Zurueck-Lesen NICHT zuverlaessig (obwohl beim Platzieren
    korrekt gesetzt), wodurch die eigene per-Band SL trotz der reduceOnly-Pruefung
    weiter unten JEDEN Zyklus storniert und NIE wieder neu gesetzt wurde, sobald
    das Band einmal committed war (place_entry_orders() platziert dann nichts
    mehr fuer dieses Band). Der eigene Tracker ist die zuverlaessige Quelle,
    NICHT die Boerse.
    """
    cancelled_count = 0
    protected_order_ids = set()
    if tracker_file_path:
        try:
            _tracker = read_tracker_file(tracker_file_path)
            _band_sl = _tracker.get("band_sl_orders") or {}
            _committed = _tracker.get("committed_bands") or {"long": [], "short": []}
            # Position je Seite: SLs nie gefuellter (nur pending) Baender werden mit ihrer
            # Entry-Order storniert (2026-10-02, FIL 4h: Signal endete mit neuer Kerze,
            # Entry wurde storniert, der SL blieb als verwaiste "Long schliessen"-Order
            # stehen und haette spaeter eine NEUE Position zu einem alten Kurs teilweise
            # schliessen koennen). Geschuetzt bleiben SLs gefuellter (committed) Baender --
            # und, falls auf der Seite eine Position existiert, sicherheitshalber ALLE
            # (ein Entry koennte gerade erst zwischen sync_band_fills() und hier gefuellt
            # worden sein; dann darf sein SL keinesfalls weg).
            try:
                _pos_sides = {p.get('side') for p in exchange.fetch_open_positions(symbol)
                              if float(p.get('contracts') or 0) > 0}
            except Exception:
                _pos_sides = {"long", "short"}  # unklar -> nichts unprotecten
            for _side_key, _side_ids in _band_sl.items():
                for _band_str, _sl_id in (_side_ids or {}).items():
                    if _side_key in _pos_sides or int(_band_str) in _committed.get(_side_key, []):
                        protected_order_ids.add(str(_sl_id))
            protected_order_ids.update(str(v) for v in (_tracker.get("take_profit_ids") or []))
        except Exception as e:
            logger.debug(f"Konnte Tracker fuer geschuetzte Order-IDs nicht lesen: {e}")
    try:
        # Normale Limit-Orders (könnten Reste sein)
        # Wichtig: Nur Orders für DIESES Symbol stornieren!
        orders = exchange.fetch_open_orders(symbol)
        logger.debug(f"Gefundene offene Limit Orders für {symbol}: {len(orders)}")
        for order in orders:
            try:
                exchange.cancel_order(order['id'], symbol)
                cancelled_count += 1
                logger.info(f"Normale Order {order['id']} ({order['side']} {order['amount']} @ {order.get('price', 'N/A')}) storniert.")
                time.sleep(0.1) # Kleine Pause
            except ccxt.OrderNotFound:
                logger.debug(f"Normale Order {order['id']} war bereits geschlossen/storniert.")
            except Exception as e:
                logger.warning(f"Konnte normale Order {order['id']} nicht stornieren: {e}")

        # Trigger Orders (Entry, TP, SL)
        trigger_orders = exchange.fetch_open_trigger_orders(symbol)
        logger.debug(f"Gefundene offene Trigger Orders für {symbol}: {len(trigger_orders)}")
        for order in trigger_orders:
            # WICHTIG: eigene, getrackte SL-/TP-Orders NIEMALS stornieren -- das
            # reduceOnly-Flag der Boerse ist beim Zurueck-Lesen NICHT
            # zuverlaessig (siehe Docstring), daher zaehlt NUR der eigene
            # Tracker als Schutz, nicht order.get('reduceOnly').
            if str(order['id']) in protected_order_ids:
                logger.debug(f"Überspringe getrackte SL/TP Trigger Order {order['id']} ({order.get('side')} {order.get('amount')} @ Trigger {order.get('stopPrice', 'N/A')}).")
                continue
            try:
                exchange.cancel_trigger_order(order['id'], symbol)
                cancelled_count += 1
                logger.info(f"Trigger Order {order['id']} ({order['side']} {order['amount']} @ Trigger {order.get('stopPrice', 'N/A')}) storniert.")
                time.sleep(0.1) # Kleine Pause
            except ccxt.OrderNotFound:
                logger.debug(f"Trigger Order {order['id']} war bereits geschlossen/storniert.")
            except Exception as e:
                logger.warning(f"Konnte Trigger Order {order['id']} nicht stornieren: {e}")

        if cancelled_count > 0:
            logger.info(f"{cancelled_count} offene Order(s) für {symbol} erfolgreich storniert.")
            # HINWEIS: Frueher wurde hier bei JEDER Stornierung pauschal
            # tracker_info["take_profit_ids"]/["stop_loss_ids"] geleert -- auch
            # wenn die TP/SL selbst gar nicht betroffen war (z.B. weil nur eine
            # veraltete Entry-Order storniert wurde). Das liess manage_existing_
            # position() beim naechsten Aufruf "vergessen", welche TP sie
            # eigentlich stornieren sollte -> Waisen-TP blieb liegen, neue kam
            # dazu (live beobachtet 2026-09-04: staendig 2 fast identische TP-
            # Orders fuer XRP). protected_order_ids oben sorgt bereits dafuer,
            # dass eine getrackte SL/TP hier NIE storniert wird -- der Tracker
            # darf also gar nicht mehr beruehrt werden, das macht ausschliesslich
            # manage_existing_position()/check_stop_loss_trigger() selbst.
        else:
            logger.debug(f"Keine offenen Orders für {symbol} zum Stornieren gefunden.")
        return cancelled_count
    except Exception as e:
        logger.error(f"Fehler beim Stornieren der Orders für {symbol}: {e}", exc_info=True)
        return cancelled_count # Gib bisherige Anzahl zurück

# --- Stop Loss Trigger Check ---

def check_stop_loss_trigger(exchange: Exchange, symbol: str, tracker_file_path: str, logger: logging.Logger,
                            current_candle_ts=None):
    """Prüft PRO BAND, ob dessen eigene, feste SL ausgelöst wurde (Multi-Band,
    2026-09-01: jedes Band hat seine eigene SL-Order, siehe place_entry_orders()
    -- nicht mehr EIN SL fuer die gesamte genettete Position). Ein ausgeloestes
    Band-SL schliesst NUR dieses Band; die anderen (falls noch offen) bleiben
    unberuehrt. Erst wenn KEIN Band mehr committed ist, gilt die Position als
    komplett geschlossen (Tracker-Vollreset inkl. last_notified_*).

    current_candle_ts: Zeitstempel der aktuell letzten ABGESCHLOSSENEN Kerze
        (aus data_with_indicators.index[-1]). Wird pro Band gespeichert, wenn
        dessen SL feuert -- verhindert in place_entry_orders() einen sofortigen
        Re-Entry INNERHALB derselben Kerze (der Live-Cronjob laeuft alle 15 Min,
        die Close-Confirmation aendert sich aber erst mit der naechsten Kerze;
        ohne diese Bremse wuerde ein Band bei sehr engem SL innerhalb einer
        einzigen Kerze wiederholt eroeffnet und sofort wieder gestoppt --
        beobachtet 2026-09-03 bei ADA/6h, SL-Abstand nur 0.246%)."""
    tracker_info = read_tracker_file(tracker_file_path)
    band_sl_orders = tracker_info.get("band_sl_orders") or {"long": {}, "short": {}}
    all_sl_ids = list(band_sl_orders.get("long", {}).values()) + list(band_sl_orders.get("short", {}).values())
    if not all_sl_ids:
        logger.debug("Keine aktiven per-Band SL-Order-IDs im Tracker gefunden.")
        return False

    logger.debug(f"Prüfe {len(all_sl_ids)} per-Band SL-Order-IDs im Tracker: {all_sl_ids}")

    try:
        open_triggers = exchange.fetch_open_trigger_orders(symbol)
        open_ids = {str(o['id']) for o in open_triggers}
        # An Entries gehaengte Band-SLs (seit 2026-10-03) liegen in der Position-TP/SL-Kategorie
        open_ids |= {str(o['id']) for o in exchange.fetch_position_tpsl_orders(symbol)}
        tpsl_status = {}
        if any(str(i) not in open_ids for i in all_sl_ids):
            # ccxt-closed-Liste ist unter ccxt 4.3.5 immer leer -> rohe Plan-Historie
            # beider Kategorien (separate Alt-SLs: normal_plan, angehaengte: profit_loss)
            tpsl_status = {**exchange.fetch_plan_history_status(symbol, 'normal_plan'),
                           **exchange.fetch_position_tpsl_history(symbol)}

        closed_triggers = []
        params = {'stop': True} if 'bitget' in exchange.exchange.id else {}
        # limit=100 (Bitget-Maximum) statt vormals 15: cancel_strategy_orders()
        # erzeugt jeden ~15-Min-Zyklus 2-3 neue "canceled"-Plan-Order-Eintraege
        # (storniert nicht getroffene Band-Orders) -- bei limit=15 scrollte eine
        # tatsaechlich gefeuerte SL innerhalb von ca. 1-2h aus dem Fenster, BEVOR
        # sie als status='closed' erkannt wurde. Live beobachtet 2026-09-22
        # (ARB/6h): Band 1 wurde dadurch 7x innerhalb EINER Kerze neu eroeffnet
        # und sofort wieder gestoppt, weil sl_fired_candle_ts (siehe
        # place_entry_orders()) nie gesetzt wurde -- die Same-Candle-Re-Entry-
        # Bremse von 2026-09-03 (Commit d1c8e92) war dadurch seit ihrer
        # Einfuehrung faktisch wirkungslos.
        if exchange.exchange.has['fetchClosedOrders']:
            closed_triggers = exchange.exchange.fetchClosedOrders(symbol, limit=100, params=params)
            closed_triggers = [o for o in closed_triggers if o.get('stopPrice') is not None]
        elif exchange.exchange.has['fetchOrders']:
            all_orders = exchange.exchange.fetchOrders(symbol, limit=100, params=params)
            closed_triggers = [o for o in all_orders if o.get('stopPrice') is not None and o['status'] in ['closed', 'canceled']]
        else:
            logger.warning("Weder fetchClosedOrders noch fetchOrders wird unterstützt, um SL-Trigger zu prüfen.")
            return False
        closed_by_id = {str(o.get('id')): o for o in closed_triggers}

        band_sl_prices = tracker_info.get("band_sl_prices") or {"long": {}, "short": {}}
        any_triggered = False
        for side_key in ("long", "short"):
            still_open = {}
            for band_str, sl_id in list(band_sl_orders.get(side_key, {}).items()):
                if str(sl_id) in open_ids:
                    still_open[band_str] = sl_id
                    continue
                closed_order = closed_by_id.get(str(sl_id))
                status = closed_order.get('status') if closed_order else None
                if status is None and tpsl_status.get(str(sl_id)) == 'executed':
                    status = 'closed'  # SL hat laut Bitget-Plan-Historie ausgeloest
                if status == 'closed':
                    logger.warning(f"🚨 STOP LOSS für Band {band_str} ({side_key}) von {symbol} ausgelöst! Order ID: {sl_id}")
                    any_triggered = True
                    committed = tracker_info.get("committed_bands") or {"long": [], "short": []}
                    if int(band_str) in committed.get(side_key, []):
                        committed[side_key].remove(int(band_str))
                    tracker_info["committed_bands"] = committed
                    band_sl_prices.get(side_key, {}).pop(band_str, None)
                    if current_candle_ts is not None:
                        sl_fired_candle_ts = tracker_info.get("sl_fired_candle_ts") or {"long": {}, "short": {}}
                        sl_fired_candle_ts.setdefault(side_key, {})[band_str] = str(current_candle_ts)
                        tracker_info["sl_fired_candle_ts"] = sl_fired_candle_ts
                else:
                    # Nicht mehr offen, aber auch nicht 'closed' -- z.B. bereits
                    # anderweitig entfernt. Sicherheitshalber einfach fallen lassen.
                    logger.debug(f"Band-SL {sl_id} ({side_key} Band {band_str}) nicht mehr offen (Status={status}).")
                    band_sl_prices.get(side_key, {}).pop(band_str, None)
            band_sl_orders[side_key] = still_open

        tracker_info["band_sl_orders"] = band_sl_orders
        tracker_info["band_sl_prices"] = band_sl_prices

        committed = tracker_info.get("committed_bands") or {"long": [], "short": []}
        fully_flat = not committed.get("long") and not committed.get("short")
        if fully_flat and (any_triggered or not (band_sl_orders.get("long") or band_sl_orders.get("short"))):
            # Keine Baender mehr offen -- Position ist komplett zu, wie ein
            # klassisches "ein SL hat alles geschlossen" (kann durch ein
            # einzelnes Band, das zufaellig das letzte war, oder durch
            # mehrere gleichzeitig ausgeloeste Band-SLs passieren).
            tracker_info["status"] = "stop_loss_triggered" if any_triggered else tracker_info.get("status", "ok_to_trade")
            tracker_info["pending_band_orders"] = {"long": {}, "short": {}}
            tracker_info["band_sl_prices"] = {"long": {}, "short": {}}
            if 'last_notified_entry_price' in tracker_info:
                del tracker_info['last_notified_entry_price']
            if 'last_notified_side' in tracker_info:
                del tracker_info['last_notified_side']

        update_tracker_file(tracker_file_path, tracker_info)
        return any_triggered

    except Exception as e:
        logger.error(f"Fehler beim Prüfen geschlossener SL-Orders für {symbol}: {e}", exc_info=True)
        return False


def check_take_profit_trigger(exchange: Exchange, symbol: str, tracker_file_path: str, logger: logging.Logger):
    """Prüft, ob ein von dieser Strategie gesetzter TP ausgelöst wurde."""
    tracker_info = read_tracker_file(tracker_file_path)
    current_tp_ids = tracker_info.get("take_profit_ids", [])
    if not current_tp_ids:
        logger.debug("Keine aktiven TP-Order-IDs im Tracker gefunden.")
        return False

    logger.debug(f"Prüfe {len(current_tp_ids)} TP-Order-IDs im Tracker: {current_tp_ids}")

    try:
        closed_triggers = []
        # limit=100 statt vormals 10 -- selbes Rauschen-Problem wie in
        # check_stop_loss_trigger() (siehe dortiger Kommentar): routinemaessige
        # Order-Stornierungen fluten das kleine Fenster, bevor die tatsaechlich
        # gefeuerte TP-Order als status='closed' erkannt wird.
        if exchange.exchange.has['fetchClosedOrders']:
            params = {'stop': True} if 'bitget' in exchange.exchange.id else {}
            closed_triggers = exchange.exchange.fetchClosedOrders(symbol, limit=100, params=params)
            closed_triggers = [o for o in closed_triggers if o.get('stopPrice') is not None]
        elif exchange.exchange.has['fetchOrders']:
            params = {'stop': True} if 'bitget' in exchange.exchange.id else {}
            all_orders = exchange.exchange.fetchOrders(symbol, limit=100, params=params)
            closed_triggers = [o for o in all_orders if o.get('stopPrice') is not None and o['status'] in ['closed', 'canceled']]
        else:
            logger.warning("Weder fetchClosedOrders noch fetchOrders wird unterstützt, um TP-Trigger zu prüfen.")
            return False

        # ccxt 4.3.5 liefert oben fuer Bitget immer [] -> ausgeloeste TPs ueber die rohe
        # Plan-Historie ergaenzen (planStatus 'executed' == ausgeloest)
        plan_status = exchange.fetch_plan_history_status(symbol, 'normal_plan')
        known = {str(o.get('id')) for o in closed_triggers}
        for tp_id in current_tp_ids:
            if str(tp_id) not in known and plan_status.get(str(tp_id)) == 'executed':
                closed_triggers.append({'id': tp_id, 'status': 'closed'})

        if not closed_triggers:
            logger.debug(f"Keine kürzlich geschlossenen Trigger-Orders für {symbol} gefunden (TP-Prüfung).")
            open_triggers = exchange.fetch_open_trigger_orders(symbol)
            open_trigger_ids = {o['id'] for o in open_triggers}
            still_open_tp_ids = [tp_id for tp_id in current_tp_ids if tp_id in open_trigger_ids]
            if set(still_open_tp_ids) != set(current_tp_ids):
                logger.info("Einige TP-IDs aus dem Tracker sind nicht mehr offen. Aktualisiere Tracker.")
                tracker_info["take_profit_ids"] = still_open_tp_ids
                update_tracker_file(tracker_file_path, tracker_info)
            return False

        triggered_tp_found = False
        for closed_order in closed_triggers:
            closed_id = closed_order['id']
            if closed_id in current_tp_ids:
                if closed_order.get('status') == 'closed':
                    logger.warning(f"✅ TAKE PROFIT wurde für {symbol} ausgelöst! Order ID: {closed_id}")
                    triggered_tp_found = True
                    break

        if triggered_tp_found:
            # Bevor IRGENDEINE Band-SL storniert wird: an der Boerse pruefen, ob die
            # Position wirklich zu ist (2026-10-02, FIL 4h live: Bitget meldete einen
            # TP als 'closed', die Position war aber noch offen -> alle SLs wurden
            # storniert, danach setzte manage_existing_position() nur einen neuen TP
            # -> offene Position OHNE Stop). Bitgets Plan-Order-Status ist bekannt
            # unzuverlaessig (siehe sync_band_fills()/cancel_strategy_orders()) --
            # die reale Position ist das robuste Signal.
            try:
                still_open_positions = [p for p in exchange.fetch_open_positions(symbol)
                                        if float(p.get('contracts') or 0) > 0]
            except Exception as _pe:
                logger.warning(f"TP als ausgeloest gemeldet, Position aber nicht pruefbar ({_pe}) -- "
                               f"Band-SLs bleiben sicherheitshalber stehen.")
                return False
            if still_open_positions:
                logger.warning(f"⚠️ TP {closed_id} von Bitget als 'closed' gemeldet, Position für {symbol} ist aber "
                               f"noch OFFEN -- Fehlmeldung, Band-SLs bleiben bestehen.")
                tracker_info["take_profit_ids"] = [t for t in current_tp_ids if t != closed_id]
                update_tracker_file(tracker_file_path, tracker_info)
                return False

            # TP schließt IMMER die komplette genettete Position (sized auf die
            # aktuelle Gesamtgröße, siehe manage_existing_position()) -- alle
            # Bänder sind wieder frei. Etwaige noch offene per-Band SL-Orders
            # sind jetzt verwaist (keine Position mehr zum Reduzieren) und
            # werden explizit storniert statt sie stehen zu lassen.
            band_sl_orders = tracker_info.get("band_sl_orders") or {"long": {}, "short": {}}
            # Angehaengte SLs (profit_loss) entfernt Bitget beim Schliessen selbst --
            # nur noch offene, separate Alt-SLs (normal_plan) stornieren
            try:
                _open_normal = {str(o['id']) for o in exchange.fetch_open_trigger_orders(symbol)}
            except Exception:
                _open_normal = None
            for side_key in ("long", "short"):
                for band_str, sl_id in band_sl_orders.get(side_key, {}).items():
                    if _open_normal is not None and str(sl_id) not in _open_normal:
                        continue
                    try:
                        exchange.cancel_trigger_order(sl_id, symbol)
                        logger.debug(f"Verwaiste Band-SL {sl_id} ({side_key} Band {band_str}) nach TP storniert.")
                    except Exception as _ce:
                        logger.debug(f"Verwaiste Band-SL {sl_id} bereits entfernt oder Fehler: {_ce}")
            tracker_info.update({
                "status": "take_profit_triggered",
                "take_profit_ids": [],
                "committed_bands": {"long": [], "short": []},
                "pending_band_orders": {"long": {}, "short": {}},
                "band_sl_orders": {"long": {}, "short": {}},
                "band_sl_prices": {"long": {}, "short": {}},
            })
            # Position wurde geschlossen, lösche gemeldete Position aus Tracker
            if 'last_notified_entry_price' in tracker_info:
                del tracker_info['last_notified_entry_price']
            if 'last_notified_side' in tracker_info:
                del tracker_info['last_notified_side']
            update_tracker_file(tracker_file_path, tracker_info)
            return True
        else:
            open_triggers = exchange.fetch_open_trigger_orders(symbol)
            open_trigger_ids = {o['id'] for o in open_triggers}
            still_open_tp_ids = [tp_id for tp_id in current_tp_ids if tp_id in open_trigger_ids]
            if set(still_open_tp_ids) != set(current_tp_ids):
                logger.info("Einige TP-IDs aus dem Tracker sind nicht mehr offen (erneute Prüfung). Aktualisiere Tracker.")
                tracker_info["take_profit_ids"] = still_open_tp_ids
                update_tracker_file(tracker_file_path, tracker_info)
            else:
                logger.debug("Keine ausgelösten TPs gefunden. Alle bekannten TPs sind entweder noch offen oder wurden nicht als 'closed' gemeldet.")
            return False

    except Exception as e:
        logger.error(f"Fehler beim Prüfen geschlossener TP-Orders für {symbol}: {e}", exc_info=True)
        return False


def check_catastrophic_band_breach(exchange: Exchange, symbol: str, params: dict, tracker_file_path: str,
                                    telegram_config: dict, logger: logging.Logger) -> bool:
    """
    Notfall-Failsafe (User-Vorgabe 2026-09-01): Fuer Band 1/2 ist ein verpasster
    oder verzoegerter SL tolerierbar (kleinere, engere Positionen). Fuer das
    AEUSSERSTE (breiteste) Band gilt das NICHT -- durchbricht der Live-Preis
    dessen SL-Niveau, obwohl die native Bitget-SL-Order das eigentlich haette
    verhindern muessen (z.B. bei Unklarheiten in der Trigger-Richtung des
    generischen Plan-Order-Endpoints, siehe Recherche 2026-09-01), wird die
    GESAMTE Position sofort per Market-Order zwangsgeschlossen, ALLE Orders
    fuer das Symbol storniert und eine dringende Telegram-Meldung verschickt.

    Muss VOR sync_band_fills()/cancel_strategy_orders() im Zyklus laufen, damit
    band_sl_prices/committed_bands noch den vollen, unveraenderten Stand haben.
    """
    try:
        tracker_info = read_tracker_file(tracker_file_path)
        band_sl_prices = tracker_info.get("band_sl_prices") or {"long": {}, "short": {}}
        committed = tracker_info.get("committed_bands") or {"long": [], "short": []}
        num_envelopes = len(params.get('strategy', {}).get('envelopes', []))
        if num_envelopes == 0:
            return False
        last_band = str(num_envelopes)

        checks = (('long', lambda live, sl: live < sl), ('short', lambda live, sl: live > sl))
        for side_key, is_breached in checks:
            if int(last_band) not in committed.get(side_key, []):
                continue
            sl_price = band_sl_prices.get(side_key, {}).get(last_band)
            if sl_price is None:
                continue
            try:
                ticker = exchange.fetch_ticker(symbol)
                live_price = float(ticker['last']) if ticker and ticker.get('last') else None
            except Exception as e:
                logger.warning(f"Notfall-Check: Konnte Live-Preis für {symbol} nicht abrufen: {e}")
                continue
            if live_price is None or not is_breached(live_price, float(sl_price)):
                continue

            logger.critical(
                f"🚨🚨 NOTFALL für {symbol}: Live-Preis {live_price:.6g} hat die SL des äußersten "
                f"Bands {last_band} ({side_key}, SL={float(sl_price):.6g}) durchbrochen, ohne dass "
                f"die native SL-Order gefeuert hat! Löse Zwangsschließung aus."
            )
            _emergency_force_close(exchange, symbol, side_key, tracker_file_path, telegram_config,
                                    logger, live_price, float(sl_price), last_band)
            return True
        return False
    except Exception as e:
        logger.error(f"Fehler im Notfall-Breach-Check für {symbol}: {e}", exc_info=True)
        return False


def _emergency_force_close(exchange: Exchange, symbol: str, pos_side: str, tracker_file_path: str,
                            telegram_config: dict, logger: logging.Logger,
                            live_price: float, sl_price: float, band_num: str):
    """Storniert ALLE Orders (inkl. reduceOnly) und schliesst die Position per
    Market-Order zwangsweise -- Notfallpfad, siehe check_catastrophic_band_breach()."""
    try:
        exchange.cancel_all_orders_for_symbol(symbol)
    except Exception as e:
        logger.error(f"Fehler beim Stornieren aller Orders während Notfall-Schließung ({symbol}): {e}")

    try:
        positions = exchange.fetch_open_positions(symbol)
        if positions:
            amount = float(positions[0].get('contracts', 0))
            if amount > 0:
                close_side = 'sell' if pos_side == 'long' else 'buy'
                exchange.place_market_order(symbol, close_side, amount, reduce=True)
                logger.critical(f"Position {symbol} zwangsgeschlossen (Market {close_side}, Menge {amount}).")
        else:
            logger.info(f"Notfall-Schließung {symbol}: Keine offene Position mehr vorhanden (evtl. bereits geschlossen).")
    except Exception as e:
        logger.error(f"FEHLER beim Zwangsschließen der Position {symbol}: {e}", exc_info=True)

    tracker_info = read_tracker_file(tracker_file_path)
    tracker_info.update({
        "status": "emergency_closed",
        "committed_bands": {"long": [], "short": []},
        "pending_band_orders": {"long": {}, "short": {}},
        "band_sl_orders": {"long": {}, "short": {}},
        "band_sl_prices": {"long": {}, "short": {}},
        "take_profit_ids": [],
    })
    if 'last_notified_entry_price' in tracker_info:
        del tracker_info['last_notified_entry_price']
    if 'last_notified_side' in tracker_info:
        del tracker_info['last_notified_side']
    update_tracker_file(tracker_file_path, tracker_info)

    msg = (
        f"🚨🚨🚨 NOTFALL-SCHLIESSUNG {symbol}\n\n"
        f"Live-Preis ({live_price:.6g}) hat die SL des äußersten Bands {band_num} "
        f"({sl_price:.6g}) durchbrochen, OHNE dass die native SL-Order gefeuert hat.\n"
        f"Alle Orders storniert, Position per Market-Order zwangsgeschlossen.\n"
        f"BITTE MANUELL AUF BITGET PRÜFEN!"
    )
    send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), msg)


def check_naked_position(exchange: Exchange, symbol: str, tracker_file_path: str,
                          telegram_config: dict, logger: logging.Logger) -> bool:
    """
    Zweiter, vom Tracker UNABHAENGIGER Notfall-Check (User-Vorgabe 2026-09-06,
    nach dem DOGE/4h-Vorfall): sync_band_fills() hatte einen tatsaechlich
    gefuellten Entry nicht als committed erkannt, wodurch die reale Position
    ueber Stunden immer weniger Deckung hatte (jede neue "Band 1"-SL ueberschrieb
    die vorherige im Tracker, die dann von cancel_strategy_orders() als
    "nicht mehr getrackt" storniert wurde) -- am Ende war nur noch ein Bruchteil
    der Position abgesichert, ohne dass der Bot das je gemerkt haette.

    Prueft DIREKT an der Boerse (nicht ueber committed_bands/band_sl_orders,
    die ja gerade Ursache des Problems waren): wie viele Contracts der
    aktuellen Position sind durch eine echte SL-RICHTUNGS-Order gedeckt
    (Trigger auf der Verlustseite vom Entry -- TP-Orders zaehlen nicht, die
    schuetzen nicht vor Verlust)? Prueft dabei BEIDE Bitget-Order-Kategorien:
    normale Trigger (fetch_open_trigger_orders, planType=normal_plan) UND die
    separate "Position TP/SL"-Kategorie (fetch_position_tpsl_orders,
    planType=profit_loss) -- letztere war live beobachtet fuer den Bot
    komplett unsichtbar, obwohl der User dort manuell eine SL gesetzt hatte.

    Deckung < 90% der Position -> sofortige Zwangsschliessung + Telegram,
    exakt wie beim bestehenden check_catastrophic_band_breach()-Failsafe.
    """
    try:
        positions = exchange.fetch_open_positions(symbol)
        if not positions:
            return False
        position = positions[0]
        pos_side = position.get('side')
        contracts = float(position.get('contracts') or 0)
        entry_price = float(position.get('entryPrice') or 0)
        if contracts <= 0 or entry_price <= 0:
            return False

        try:
            protective_orders = exchange.fetch_open_trigger_orders(symbol) + exchange.fetch_position_tpsl_orders(symbol)
        except Exception as e:
            logger.warning(f"Naked-Position-Check: Konnte Schutz-Orders für {symbol} nicht abrufen: {e}")
            return False

        sl_covered = 0.0
        for o in protective_orders:
            info = o.get('info', {}) or {}
            if info.get('tradeSide') != 'close':
                continue  # keine reduzierende (schliessende) Order -- ignorieren
            trigger_price = o.get('stopPrice')
            if trigger_price is None:
                trigger_price = info.get('triggerPrice')
            amount = o.get('amount')
            if amount is None:
                amount = info.get('size')
            try:
                trigger_price = float(trigger_price)
                amount = float(amount)
            except (TypeError, ValueError):
                continue
            if amount <= 0:
                continue
            # SL-Richtung: fuer Short ueber dem Entry (Preis steigt = Verlust),
            # fuer Long unter dem Entry (Preis faellt = Verlust). TP-Richtung
            # (die andere Seite) zaehlt hier bewusst NICHT als Schutz.
            is_sl_direction = (trigger_price > entry_price) if pos_side == 'short' else (trigger_price < entry_price)
            if is_sl_direction:
                sl_covered += amount

        coverage = sl_covered / contracts
        if coverage >= 0.9:
            return False

        logger.critical(
            f"🚨🚨 NOTFALL für {symbol}: Offene {pos_side}-Position ({contracts:.4f} Contracts) hat nur "
            f"{coverage*100:.1f}% SL-Deckung ({sl_covered:.4f} Contracts)! Löse Zwangsschließung aus."
        )
        _emergency_close_naked_position(exchange, symbol, pos_side, tracker_file_path, telegram_config,
                                         logger, contracts, coverage)
        return True
    except Exception as e:
        logger.error(f"Fehler im Naked-Position-Check für {symbol}: {e}", exc_info=True)
        return False


def _emergency_close_naked_position(exchange: Exchange, symbol: str, pos_side: str, tracker_file_path: str,
                                     telegram_config: dict, logger: logging.Logger,
                                     contracts: float, coverage: float):
    """Storniert ALLE Orders (inkl. reduceOnly) und schliesst die Position per
    Market-Order zwangsweise -- Notfallpfad, siehe check_naked_position()."""
    try:
        exchange.cancel_all_orders_for_symbol(symbol)
    except Exception as e:
        logger.error(f"Fehler beim Stornieren aller Orders während Notfall-Schließung ({symbol}): {e}")

    try:
        positions = exchange.fetch_open_positions(symbol)
        if positions:
            amount = float(positions[0].get('contracts', 0))
            if amount > 0:
                close_side = 'sell' if pos_side == 'long' else 'buy'
                exchange.place_market_order(symbol, close_side, amount, reduce=True)
                logger.critical(f"Position {symbol} zwangsgeschlossen (Market {close_side}, Menge {amount}).")
        else:
            logger.info(f"Notfall-Schließung {symbol}: Keine offene Position mehr vorhanden (evtl. bereits geschlossen).")
    except Exception as e:
        logger.error(f"FEHLER beim Zwangsschließen der Position {symbol}: {e}", exc_info=True)

    tracker_info = read_tracker_file(tracker_file_path)
    tracker_info.update({
        "status": "emergency_closed_naked_position",
        "committed_bands": {"long": [], "short": []},
        "pending_band_orders": {"long": {}, "short": {}},
        "band_sl_orders": {"long": {}, "short": {}},
        "band_sl_prices": {"long": {}, "short": {}},
        "take_profit_ids": [],
    })
    if 'last_notified_entry_price' in tracker_info:
        del tracker_info['last_notified_entry_price']
    if 'last_notified_side' in tracker_info:
        del tracker_info['last_notified_side']
    update_tracker_file(tracker_file_path, tracker_info)

    msg = (
        f"🚨🚨🚨 NOTFALL-SCHLIESSUNG {symbol}\n\n"
        f"Offene {pos_side}-Position ({contracts:.4f} Contracts) hatte nur {coverage*100:.1f}% SL-Deckung "
        f"(unabhaengig vom internen Tracker direkt an der Börse geprüft).\n"
        f"Alle Orders storniert, Position per Market-Order zwangsgeschlossen.\n"
        f"BITTE MANUELL AUF BITGET PRÜFEN!"
    )
    send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), msg)


def sync_band_fills(exchange: Exchange, symbol: str, tracker_file_path: str, logger: logging.Logger,
                    current_candle_ts=None):
    """
    Multi-Band: gleicht die im Tracker gemerkten "pending" Band-Entry-Order-IDs
    mit der Boerse ab, BEVOR cancel_strategy_orders() sie storniert (das wuerde
    sonst die Unterscheidung "gefuellt vs. nie getriggert" zerstoeren).

    Live beobachtet 2026-09-06 (DOGE/4h): der `status`-Wert aus fetchClosedOrders()
    erkannte einen tatsaechlich GEFUELLTEN Entry (Order verschwand korrekt aus den
    offenen Triggern, die Position wuchs auf der Boerse nachweislich) NICHT
    zuverlaessig als 'closed' -- dieselbe Art Bitget/ccxt-Status-Unschaerfe bei
    Hedge-Mode-Plan-Orders wie schon bei reduceOnly (siehe cancel_strategy_orders()).
    Band 1 wurde dadurch NIE als committed markiert und JEDEN Zyklus erneut
    "eroeffnet" -- jede neue SL-ID ueberschrieb die vorherige im Tracker, die
    dadurch verwaist und beim naechsten Zyklus von cancel_strategy_orders()
    (zu Recht) storniert wurde. Endresultat: die real wachsende Position verlor
    schleichend JEDE Absicherung, bis nur noch die zuletzt getrackte (kleinste)
    Teilmenge eine SL hatte.

    Fix: die tatsaechliche POSITION auf der Boerse ist das robuste Signal, nicht
    der fragile Status-String. Existiert nach Verschwinden der Pending-Order
    eine reale Position auf dieser Seite, wird das Band als committed markiert
    -- im schlimmsten Fall (Order war doch nur storniert) bedeutet das nur ein
    uebersprungenes Signal fuer eine Kerze, NIEMALS eine unentdeckt wachsende,
    ungeschuetzte Position wie zuvor.
    """
    tracker_info = read_tracker_file(tracker_file_path)
    pending = tracker_info.get("pending_band_orders") or {"long": {}, "short": {}}
    if not pending.get("long") and not pending.get("short"):
        return

    try:
        open_triggers = exchange.fetch_open_trigger_orders(symbol)
        open_ids = {str(o['id']) for o in open_triggers}
    except Exception as e:
        logger.warning(f"Konnte offene Trigger-Orders für Band-Fill-Abgleich nicht laden: {e}")
        return

    has_position = {"long": False, "short": False}
    try:
        for p in exchange.fetch_open_positions(symbol):
            side = p.get('side')
            if side in has_position and float(p.get('contracts') or 0) > 0:
                has_position[side] = True
    except Exception as e:
        logger.warning(f"Konnte Position für Band-Fill-Abgleich nicht laden: {e}")
        # Ohne Positionsdaten NICHT raten -- lieber pending stehen lassen als
        # faelschlich als "storniert" freigeben (siehe Docstring: Sicherheit
        # geht vor verpasstem Signal).
        return

    committed = tracker_info.get("committed_bands") or {"long": [], "short": []}
    new_pending = {"long": {}, "short": {}}
    changed = False
    sl_fired_candle_ts = tracker_info.get("sl_fired_candle_ts") or {"long": {}, "short": {}}
    plan_status = None

    for side_key in ("long", "short"):
        for band_str, order_id in pending.get(side_key, {}).items():
            if str(order_id) in open_ids:
                new_pending[side_key][band_str] = order_id
                continue
            changed = True
            band_num = int(band_str)
            if has_position[side_key]:
                if band_num not in committed.get(side_key, []):
                    committed.setdefault(side_key, []).append(band_num)
                logger.info(f"✅ Band {band_num} ({side_key}) für {symbol} wurde GEFÜLLT (Order {order_id}, "
                            f"reale Position vorhanden) -- als committed markiert.")
            else:
                # Fill UND Schliessen (SL/TP) zwischen zwei Zyklen: Entry weg, keine Position.
                # Laut Plan-Historie ausgeloest -> Band bis Kerzenende sperren wie im Backtest
                # (2026-10-03, LDO 4h: Fill 18:04, SL 18:07, Re-Entry 18:47 in derselben Kerze).
                if plan_status is None:
                    plan_status = exchange.fetch_plan_history_status(symbol, 'normal_plan')
                if current_candle_ts is not None and plan_status.get(str(order_id)) == 'executed':
                    sl_fired_candle_ts.setdefault(side_key, {})[band_str] = str(current_candle_ts)
                    logger.info(f"🔒 Band {band_num} ({side_key}) für {symbol} wurde zwischen zwei Zyklen gefüllt "
                                f"und wieder geschlossen -- kein Re-Entry bis zur naechsten Kerze.")
                else:
                    logger.debug(f"Band {band_num} ({side_key}) Entry-Order {order_id} nicht mehr offen, "
                                 f"KEINE Position auf {side_key} vorhanden -- vermutlich storniert, Band wird wieder frei.")

    if changed:
        tracker_info["pending_band_orders"] = new_pending
        tracker_info["committed_bands"] = committed
        tracker_info["sl_fired_candle_ts"] = sl_fired_candle_ts
        update_tracker_file(tracker_file_path, tracker_info)


def release_bands_without_position(exchange: Exchange, symbol: str, tracker_file_path: str, logger: logging.Logger):
    """Sicherheitsnetz (2026-10-03): committed Baender einer Seite, auf der an der Boerse
    KEINE Position mehr existiert, werden freigegeben -- egal ob TP, SL oder manuell
    geschlossen. Vorher hing die Freigabe allein an der Erkennung des TP/SL-Order-Status;
    unter ccxt 4.3.5 lieferte die dafuer genutzte closed-Liste immer [] -> Baender blieben
    nach dem Schliessen dauerhaft 'committed' und wurden nie wieder eroeffnet.
    Positionsabfrage bewusst STRIKT (Exception -> nichts tun), da fetch_open_positions()
    Fehler als [] schluckt. Der Same-Candle-Re-Entry-Schutz greift danach ueber
    arm_same_candle_reentry_guard() (Vorher/Nachher-Diff)."""
    tracker_info = read_tracker_file(tracker_file_path)
    committed = tracker_info.get("committed_bands") or {"long": [], "short": []}
    if not committed.get("long") and not committed.get("short"):
        return
    try:
        raw = exchange.exchange.fetch_positions([symbol], params={'productType': 'USDT-FUTURES', 'marginCoin': 'USDT'})
        open_sides = {p.get('side') for p in raw if abs(float(p.get('contracts') or 0)) > 1e-9}
    except Exception as e:
        logger.warning(f"Positionsabfrage für Band-Freigabe fehlgeschlagen ({e}) -- nichts geändert.")
        return
    changed = False
    for side_key in ("long", "short"):
        if committed.get(side_key) and side_key not in open_sides:
            logger.info(f"🔓 Keine {side_key}-Position mehr für {symbol} -- gebe Bänder {committed[side_key]} frei.")
            committed[side_key] = []
            for key in ("band_sl_orders", "band_sl_prices"):
                d = tracker_info.get(key) or {"long": {}, "short": {}}
                d[side_key] = {}
                tracker_info[key] = d
            changed = True
    if changed:
        tracker_info["committed_bands"] = committed
        if not committed.get("long") and not committed.get("short"):
            tracker_info["take_profit_ids"] = []
            tracker_info.pop('last_notified_entry_price', None)
            tracker_info.pop('last_notified_side', None)
        update_tracker_file(tracker_file_path, tracker_info)


def link_attached_band_sls(exchange: Exchange, symbol: str, tracker_file_path: str, logger: logging.Logger):
    """Band-SLs haengen seit 2026-10-03 an der Entry-Order (siehe place_entry_orders())
    und entstehen bei Bitget erst beim Fill als 'loss_plan' (Kategorie profit_loss).
    Fuer jedes committed Band ohne SL-ID wird die passende Order ueber Seite und
    Trigger-Preis (= gemerkter band_sl_prices-Wert) gesucht und im Tracker hinterlegt,
    damit check_stop_loss_trigger() ihr Ausloesen erkennt."""
    tracker_info = read_tracker_file(tracker_file_path)
    committed = tracker_info.get("committed_bands") or {"long": [], "short": []}
    band_sl_orders = tracker_info.get("band_sl_orders") or {"long": {}, "short": {}}
    band_sl_prices = tracker_info.get("band_sl_prices") or {"long": {}, "short": {}}
    missing = [(s, str(b)) for s in ("long", "short") for b in committed.get(s, [])
               if str(b) not in (band_sl_orders.get(s) or {}) and band_sl_prices.get(s, {}).get(str(b)) is not None]
    if not missing:
        return
    try:
        tpsl_orders = exchange.fetch_position_tpsl_orders(symbol)
    except Exception as e:
        logger.warning(f"Konnte Position-TP/SL-Orders für SL-Zuordnung nicht laden: {e}")
        return
    used = {str(v) for s in ("long", "short") for v in (band_sl_orders.get(s) or {}).values()}
    changed = False
    for side_key, band_str in missing:
        sl_price = float(band_sl_prices[side_key][band_str])
        best = None
        for o in tpsl_orders:
            info = o.get('info', {}) or {}
            oid = str(o.get('id'))
            if oid in used or info.get('planType') != 'loss_plan' or info.get('posSide') != side_key:
                continue
            trig = o.get('stopPrice') if o.get('stopPrice') is not None else info.get('triggerPrice')
            try:
                dev = abs(float(trig) - sl_price) / sl_price
            except (TypeError, ValueError, ZeroDivisionError):
                continue
            if dev <= 0.002 and (best is None or dev < best[0]):
                best = (dev, oid)
        if best:
            band_sl_orders.setdefault(side_key, {})[band_str] = best[1]
            used.add(best[1])
            changed = True
            logger.info(f"🔗 Angehängter SL {best[1]} Band {band_str} ({side_key}) für {symbol} zugeordnet (SL {sl_price:.6g}).")
        else:
            logger.warning(f"Kein angehängter SL für committed Band {band_str} ({side_key}, SL {sl_price:.6g}) "
                           f"bei {symbol} gefunden -- Deckung prüft check_naked_position().")
    if changed:
        tracker_info["band_sl_orders"] = band_sl_orders
        update_tracker_file(tracker_file_path, tracker_info)


def arm_same_candle_reentry_guard(tracker_file_path: str, committed_bands_before: dict,
                                   current_candle_ts, logger: logging.Logger, symbol: str) -> dict:
    """Setzt sl_fired_candle_ts fuer jedes Band, das seit `committed_bands_before`
    (Snapshot VOR check_take_profit_trigger()/check_stop_loss_trigger()/
    sync_band_fills() in full_trade_cycle()) nicht mehr committed ist -- diese
    Baender haben irgendwie geschlossen (SL, TP oder ein Notfall-Failsafe) und
    duerfen laut place_entry_orders() erst wieder ab der naechsten Kerze neu
    eroeffnet werden.

    Ersetzt die urspruengliche Same-Candle-Re-Entry-Bremse (Commit d1c8e92,
    2026-09-03), die sl_fired_candle_ts NUR aus check_stop_loss_trigger()s
    Interpretation von Bitgets Order-Status setzte (fetchClosedOrders sucht
    einen bestimmten sl_id in einer begrenzten, moeglicherweise falsch
    kategorisierten Liste -- siehe check_naked_position()s Docstring zur
    zweiten, separaten "profit_loss"-Plan-Kategorie). Live beobachtet
    2026-09-15/16 (ARB/6h): Band 1 wurde trotz aktiver Bremse 7x innerhalb
    EINER Kerze neu eroeffnet und sofort wieder gestoppt.

    committed_bands ist dagegen bereits die robuste Quelle: sync_band_fills()
    markiert ein Band NUR als committed, wenn eine ECHTE Position an der Boerse
    existiert (Fix 2026-09-06, siehe dortiger Docstring). Ein einfacher
    Vorher/Nachher-Diff darauf braucht keine Interpretation von Bitgets
    Order-Status-Strings mehr und ist dadurch unabhaengig von limit-Fenstern
    oder Plan-Order-Kategorien korrekt.

    Gibt das (ggf. aktualisierte) sl_fired_candle_ts-Dict zurueck, zu
    Testzwecken -- der Live-Aufrufer braucht den Rueckgabewert nicht."""
    current_candle_ts_str = str(current_candle_ts)
    tracker_info = read_tracker_file(tracker_file_path)
    committed_bands_after = tracker_info.get("committed_bands") or {"long": [], "short": []}
    newly_closed = {
        side_key: sorted(set(committed_bands_before.get(side_key, [])) - set(committed_bands_after.get(side_key, [])))
        for side_key in ("long", "short")
    }
    sl_fired_candle_ts = tracker_info.get("sl_fired_candle_ts") or {"long": {}, "short": {}}
    if not newly_closed["long"] and not newly_closed["short"]:
        return sl_fired_candle_ts

    for side_key, bands in newly_closed.items():
        for band_num in bands:
            sl_fired_candle_ts.setdefault(side_key, {})[str(band_num)] = current_candle_ts_str
            logger.info(f"🔒 Band {band_num} ({side_key}) für {symbol} wurde diese Kerze geschlossen -- "
                        f"kein Re-Entry bis zur naechsten Kerze.")
    tracker_info["sl_fired_candle_ts"] = sl_fired_candle_ts
    update_tracker_file(tracker_file_path, tracker_info)
    return sl_fired_candle_ts


# --- RobotTraders-Modus: BTC-Trend + Sperre nach SL ---

def fetch_btc_trend_up(exchange: Exchange, logger: logging.Logger):
    """BTC-Tagestrend wie im Backtest (envelope_logic.btc_trend_series/btc_trend_up_at):
    letzte ABGESCHLOSSENE BTC-Tageskerze. Returns (Close > SMA200, Close < SMA50) -- (None, None)
    bei Fehler (-> BTC-Filter sperrt beide Seiten)."""
    try:
        raw = exchange.fetch_recent_ohlcv('BTC/USDT:USDT', '1d', limit=260)
        daily = drop_incomplete_last_candle(raw)
        trend = btc_trend_series(daily, with_sma50=True)
        now = pd.Timestamp.now(tz='UTC')
        return btc_trend_up_at(trend, now), btc_below50_at(trend, now)
    except Exception as e:
        logger.warning(f"BTC-Trend nicht abrufbar ({e}) -- BTC-Filter sperrt vorsichtshalber.")
        return None, None


def is_adopted_position(committed_bands, side) -> bool:
    """Offene Position, fuer die DIESE Strategie kein Band als gefuellt gefuehrt hat -> uebernommen
    (anderer Timeframe/alte Strategie desselben Coins). Dann keine eigenen Nachkaeufe."""
    return not ((committed_bands or {}).get(side) or [])


def _close_position_market(exchange: Exchange, symbol: str, tracker_file_path: str, telegram_config: dict,
                           logger: logging.Logger, reason: str, message: str) -> bool:
    """Regulaerer Ausstieg per Market: alle Orders stornieren, Position reduceOnly schliessen,
    Tracker zuruecksetzen (gleicher Ablauf wie _emergency_force_close). True = geschlossen."""
    try:
        exchange.cancel_all_orders_for_symbol(symbol)
    except Exception as e:
        logger.error(f"{reason} {symbol}: Stornieren fehlgeschlagen: {e}")
    try:
        pl = exchange.fetch_open_positions(symbol)
        if pl and float(pl[0].get('contracts', 0)) > 0:
            close_side = 'sell' if pl[0].get('side') == 'long' else 'buy'
            exchange.place_market_order(symbol, close_side, float(pl[0]['contracts']), reduce=True)
    except Exception as e:
        logger.error(f"{reason} {symbol}: Schliessen fehlgeschlagen: {e}", exc_info=True)
        return False
    tracker_info = read_tracker_file(tracker_file_path)
    tracker_info.update({"committed_bands": {"long": [], "short": []},
                         "pending_band_orders": {"long": {}, "short": {}},
                         "band_sl_orders": {"long": {}, "short": {}},
                         "band_sl_prices": {"long": {}, "short": {}}, "take_profit_ids": []})
    tracker_info.pop('last_notified_entry_price', None)
    tracker_info.pop('last_notified_side', None)
    update_tracker_file(tracker_file_path, tracker_info)
    send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), message)
    return True


def _close_short_on_regime(exchange: Exchange, symbol: str, tracker_file_path: str,
                           telegram_config: dict, logger: logging.Logger):
    """Regime-Ausstieg: offenen Short per Market schliessen (BTC wieder ueber SMA200)."""
    return _close_position_market(exchange, symbol, tracker_file_path, telegram_config, logger, 'Regime-Ausstieg',
                                  f"🔄 REGIME-AUSSTIEG {symbol}\nBTC schliesst wieder ueber SMA200 -- Short-Position geschlossen.")


def update_sl_reentry_block(tracker_file_path: str, committed_before: dict, sl_prices_before: dict,
                            last_closed_ts, current_price, logger: logging.Logger, symbol: str):
    """Sperre nach SL (reentry_after_sl='cross_average', wie backtester.py sl_block):
    ein seit dem Snapshot geschlossenes Band gilt als SL-Ausstieg, wenn der aktuelle Kurs
    noch nahe/jenseits seines SL liegt (TP liegt an der Mitte, weit entfernt) -- bewusst
    ueber den Kurs statt ueber Bitgets Order-Status (unter ccxt 4.3.5 unzuverlaessig).
    Gespeichert wird der Zeitstempel der letzten abgeschlossenen Kerze bei Erkennung."""
    tracker_info = read_tracker_file(tracker_file_path)
    after = tracker_info.get("committed_bands") or {"long": [], "short": []}
    block = tracker_info.get("sl_reentry_block") or {}
    changed = False
    for side_key in ("long", "short"):
        closed = set(committed_before.get(side_key, [])) - set(after.get(side_key, []))
        for band in closed:
            sl = (sl_prices_before.get(side_key) or {}).get(str(band))
            if sl is None or current_price is None:
                continue
            sl = float(sl)
            hit = current_price <= sl * 1.05 if side_key == 'long' else current_price >= sl * 0.95
            if hit and block.get(side_key) is None:
                block[side_key] = str(last_closed_ts)
                changed = True
                logger.warning(f"🔒 {symbol}: SL-Ausstieg {side_key} (Band {band}) -- neue {side_key}-Einstiege gesperrt, "
                               f"bis eine Kerze wieder jenseits der Mitte schliesst.")
    if changed:
        tracker_info["sl_reentry_block"] = block
        update_tracker_file(tracker_file_path, tracker_info)


def blocked_sides_after_sl(tracker_file_path: str, df: pd.DataFrame, logger: logging.Logger, symbol: str) -> set:
    """Hebt die Sperre auf, sobald eine NACH der SL-Erkennung abgeschlossene Kerze jenseits
    der Mitte schliesst (geteilte Regel reentry_block_cleared). Gibt die gesperrten Seiten zurueck."""
    tracker_info = read_tracker_file(tracker_file_path)
    block = tracker_info.get("sl_reentry_block") or {}
    if not block or df is None or df.empty:
        return {k for k, v in block.items() if v is not None}
    last = df.iloc[-1]
    last_ts = df.index[-1]
    changed = False
    for side_key, ts_str in list(block.items()):
        if ts_str is None:
            continue
        if last_ts > pd.Timestamp(ts_str) and reentry_block_cleared(
                side_key, last['close'], last.get(average_col(side_key), last.get('average'))):
            block[side_key] = None
            changed = True
            logger.info(f"🔓 {symbol}: Close {last['close']:.6g} wieder jenseits der Mitte -- {side_key}-Sperre aufgehoben.")
    if changed:
        tracker_info["sl_reentry_block"] = block
        update_tracker_file(tracker_file_path, tracker_info)
    return {k for k, v in block.items() if v is not None}


# --- Positions-Management ---

def manage_existing_position(exchange: Exchange, position: dict, band_prices: dict, params: dict, tracker_file_path: str, logger: logging.Logger):
    """Verwaltet eine bestehende Position: aktualisiert NUR den gebündelten TP
    (aktuelle MA, jeden Zyklus neu, sized auf die aktuelle genettete Positionsgröße).

    SL wird hier NICHT mehr gesetzt/angefasst -- jedes Band hat seine eigene,
    feste SL-Order (siehe place_entry_orders()), die unveraendert bestehen
    bleibt bis sie feuert (sync_band_sl_fills()) oder der gebündelte TP die
    komplette Position schließt (check_take_profit_trigger()). Das matcht
    backtester.py, wo jede Band-Position ihre eigene feste SL hat und nur
    der TP fuer alle gemeinsam dynamisch ist (2026-09-01, "das muss sauber
    sein" -- vorher wurde hier faelschlich EINE SL fuer die gesamte genettete
    Position neu berechnet, was Band-1-SL-Level ignorierte sobald Band 2/3
    zu einem guenstigeren Average-Entry dazukamen).
    """
    symbol = params['market']['symbol']
    pos_side = position['side']
    logger.info(f"Verwalte bestehende {pos_side}-Position für {symbol} (Größe: {position.get('contracts', 'N/A')}) -- aktualisiere gebündelten TP.")

    amount_contracts = position['contracts']
    try:
        amount_contracts_float = float(amount_contracts)
        if amount_contracts_float == 0:
             logger.warning("Positionsgröße ist 0, kann TP nicht setzen.")
             return
    except (ValueError, TypeError) as e:
        logger.error(f"Konnte Positionsgröße ('{amount_contracts}') nicht in Float umwandeln: {e}")
        return

    # NUR die zuvor getrackten TP-Order(s) stornieren -- die per-Band SL-Orders
    # (ebenfalls reduceOnly) bleiben unangetastet.
    tracker_info = read_tracker_file(tracker_file_path)
    old_tp_ids = tracker_info.get("take_profit_ids", [])
    if old_tp_ids:
        for _tp_id in old_tp_ids:
            try:
                exchange.cancel_trigger_order(_tp_id, symbol)
                logger.debug(f"Alter TP storniert: {_tp_id}")
            except Exception as _ce:
                logger.debug(f"TP {_tp_id} bereits entfernt oder Fehler: {_ce}")

    new_tp_ids = []
    try:
        # TP = Mitte der Positionsseite (eigene Short-Mitte, falls konfiguriert -- wie backtester.py)
        tp_price = band_prices.get(average_col(pos_side), band_prices.get('average'))
        if tp_price is None or pd.isna(tp_price) or tp_price <= 0:
            logger.error("Ungültiger Average-Preis für TP. Überspringe TP-Platzierung.")
        else:
            tp_side = 'sell' if pos_side == 'long' else 'buy'

            use_native_tp = params.get('risk', {}).get('use_native_trailing_tp', False)
            tp_callback_rate = params.get('risk', {}).get('tp_trailing_callback_rate_pct', 0.5) / 100.0
            tp_activation_delta = params.get('strategy', {}).get('tp_activation_delta_pct', 0.5) / 100.0
            avg_entry_price_str = position.get('entryPrice', position.get('info', {}).get('avgOpenPrice'))
            if avg_entry_price_str is None:
                avg_entry_price_str = position.get('info', {}).get('openPriceAvg')
            try:
                avg_entry_price = float(avg_entry_price_str) if avg_entry_price_str is not None else tp_price
            except (ValueError, TypeError):
                avg_entry_price = tp_price

            if use_native_tp:
                if pos_side == 'long':
                    activation_price = max(tp_price, avg_entry_price * (1 + tp_activation_delta))
                else:
                    activation_price = min(tp_price, avg_entry_price * (1 - tp_activation_delta))
                try:
                    resp = exchange.place_trailing_stop_order(
                        symbol=symbol, side=tp_side, amount=amount_contracts_float,
                        activation_price=activation_price, callback_rate_decimal=tp_callback_rate,
                        params={'reduceOnly': True}
                    )
                    tp_id = None
                    if isinstance(resp, dict):
                        if 'data' in resp and isinstance(resp['data'], dict):
                            for key in ('orderId', 'planId', 'id'):
                                if key in resp['data']:
                                    tp_id = resp['data'][key]
                                    break
                        for key in ('orderId', 'planId', 'id'):
                            if not tp_id and key in resp:
                                tp_id = resp[key]
                    if tp_id:
                        new_tp_ids.append(tp_id)
                    logger.info(f"Neuen native Trailing-TP für {pos_side} gesetzt (activation={activation_price:.4f}, callback={tp_callback_rate*100:.2f}%). RespID={tp_id}")
                except Exception as e:
                    logger.warning(f"Native Trailing-TP nicht möglich, fallback auf Trigger-TP: {e}")
                    tp_order = exchange.place_trigger_market_order(symbol, tp_side, amount_contracts_float, tp_price, reduce=True)
                    if tp_order and 'id' in tp_order:
                        new_tp_ids.append(tp_order['id'])
                    logger.info(f"Neuen TP für {pos_side} @ {tp_price:.4f} gesetzt (Größe: {amount_contracts_float:.4f}).")
            else:
                tp_order = exchange.place_trigger_market_order(symbol, tp_side, amount_contracts_float, tp_price, reduce=True)
                if tp_order and 'id' in tp_order:
                    new_tp_ids.append(tp_order['id'])
                logger.info(f"Neuen TP für {pos_side} @ {tp_price:.4f} gesetzt (Größe: {amount_contracts_float:.4f}).")
            time.sleep(0.1)

    except ccxt.InsufficientFunds as e:
         logger.error(f"Nicht genügend Guthaben zum Setzen von TP (sollte bei reduceOnly nicht passieren): {e}")
    except ccxt.ExchangeError as e:
         logger.warning(f"Börsenfehler beim Setzen von TP für {symbol}: {e}")
    except Exception as e:
        logger.error(f"Fehler beim Setzen von neuem TP für {symbol}: {e}", exc_info=True)

    tracker_info = read_tracker_file(tracker_file_path)
    tracker_info["take_profit_ids"] = new_tp_ids
    update_tracker_file(tracker_file_path, tracker_info)


# --- Entry Order Platzierung ---

def place_entry_orders(exchange: Exchange, band_prices: dict, params: dict, balance: float, tracker_file_path: str, telegram_config: dict, logger: logging.Logger, df: pd.DataFrame = None,
                       restrict_side: str = None, committed_bands: dict = None, sl_fired_candle_ts: dict = None,
                       running_candle=None, blocked_sides: set = None):
    """Platziert die gestaffelten Entry- und (pro Band eigene, feste) SL-Orders
    basierend auf Risiko. Der TP wird NICHT hier gesetzt -- er ist fuer alle
    Baender identisch (aktuelle MA) und wird deshalb gebuendelt, sized auf die
    jeweils aktuelle genettete Positionsgroesse, von manage_existing_position()
    verwaltet, sobald eine Position existiert.

    Multi-Band: pro Zyklus werden ALLE Baender geprueft (kein break mehr nach dem
    ersten Treffer) -- matcht backtester.py, das ebenfalls jede Kerze alle
    qualifizierenden Baender oeffnet.

    restrict_side: 'long'/'short' beschraenkt auf eine Seite (wird gesetzt, wenn
        bereits eine Position offen ist -- verhindert, dass zusaetzlich die
        Gegenseite eroeffnet wird, was in Bitgets One-Way-Modus die bestehende
        Position teilweise gegenrechnen wuerde).
    committed_bands: {'long': [1,2,...], 'short': [...]} -- Baender, die laut
        Tracker bereits GEFUELLT sind (nicht mehr nur pending) und daher nicht
        erneut eroeffnet werden duerfen.
    sl_fired_candle_ts: {'long': {'1': ts, ...}, 'short': {...}} -- pro Band der
        Zeitstempel der Kerze, in der dessen SL zuletzt ausgeloest wurde (siehe
        check_stop_loss_trigger()). Ist die aktuelle letzte Kerze (df.index[-1])
        dieselbe, wird dieses Band NICHT erneut eroeffnet -- verhindert, dass
        ein Band mit engem SL innerhalb derselben Kerze wiederholt (alle 15 Min
        Cronjob) neu getriggert und sofort wieder gestoppt wird, was der
        Backtester (nur 1 Ergebnis pro Kerze) so nie sehen wuerde.
    """
    if committed_bands is None:
        committed_bands = {'long': [], 'short': []}
    if sl_fired_candle_ts is None:
        sl_fired_candle_ts = {'long': {}, 'short': {}}
    current_candle_ts = str(df.index[-1]) if df is not None and not df.empty else None
    symbol = params['market']['symbol']
    timeframe = params['market']['timeframe']
    risk_params = params['risk']
    strategy_params = params['strategy']
    behavior_params = params['behavior'].copy()  # Copy um zu modifizieren
    account_name = exchange.account.get('name', 'Standard-Account')
    touch_mode = is_touch_mode(params)
    fraction_sizing = uses_fraction_sizing(params)
    # Mengen-Schrittweite des Kontrakts (aufrunden statt abrunden, siehe fraction_band_amount)
    try:
        _amount_step = float(exchange.markets[symbol]['precision']['amount'])
    except Exception:
        _amount_step = params.get('market', {}).get('amount_step')
    # RobotTraders-Modus: gesperrte Seiten (BTC-Trend / Sperre nach SL), vom Aufrufer bestimmt
    for _side in (blocked_sides or set()):
        behavior_params['use_longs' if _side == 'long' else 'use_shorts'] = False
        logger.info(f"{_side}-Einstiege fuer {symbol} gesperrt (BTC-Trend oder Sperre nach SL).")

    logger.info(f"Platziere neue Entry-Orders für {symbol} "
                f"({'Kapitalanteil' if uses_fraction_sizing(params) else 'Risikobasierte Größe'}). Aktueller Saldo: {balance:.2f} USDT")
    
    # Marktregime prüfen
    regime = band_prices.get('regime', 'UNCERTAIN')
    trend_direction = band_prices.get('trend_direction', 'NEUTRAL')
    supertrend_direction = band_prices.get('supertrend_direction', 'NEUTRAL')
    adx = band_prices.get('adx')
    price_distance_pct = band_prices.get('price_distance_pct')
    logger.info(f"📊 Marktregime: {regime} | Trend: {trend_direction} | Supertrend: {supertrend_direction} | ADX: {adx} | price_distance_pct: {price_distance_pct}")

    # NEU: Bei STRONG_TREND sofort abbrechen, keine Trigger platzieren
    if regime == "STRONG_TREND":
        logger.warning(f"⚠️ STRONG_TREND erkannt - KEINE neuen Trigger/Entries werden platziert! (ADX={adx})")
        return

    # Trend-Bias anwenden (asymmetrisches Trading - MIT dem Trend handeln)
    # Im Uptrend bei Pullbacks kaufen, im Downtrend bei Rallies shorten
    if trend_direction == "UPTREND":
        # Im Uptrend: Nur Longs erlaubt (Shorts deaktiviert)
        behavior_params['use_shorts'] = False
        logger.warning(f"⬆️ UPTREND erkannt - Short-Entries DEAKTIVIERT (Trading MIT dem Trend)")
    elif trend_direction == "DOWNTREND":
        # Im Downtrend: Nur Shorts erlaubt (Longs deaktiviert)
        behavior_params['use_longs'] = False
        logger.warning(f"⬇️ DOWNTREND erkannt - Long-Entries DEAKTIVIERT (Trading MIT dem Trend)")

    # Parameter holen
    leverage = risk_params['leverage']
    risk_per_entry_pct = risk_params.get('risk_per_entry_pct', 0.5) # Risiko pro Layer aus Config

    # SL-Modus (Priorität: sl_ratio → ATR-mult → fixer %)
    _envelopes_cfg = strategy_params.get('envelopes', [0.03, 0.05, 0.08])
    if 'sl_to_env1_ratio' in risk_params:
        _sl_mode    = 'ratio'
        _sl_ratio   = risk_params['sl_to_env1_ratio']
        stop_loss_pct_param = None; _current_atr = 0.0; _atr_sl_mult = 0.0; _min_sl_pct = 0.0
    elif 'stop_loss_atr_multiplier' in risk_params:
        _sl_mode       = 'atr'
        _atr_sl_mult   = risk_params['stop_loss_atr_multiplier']
        _atr_sl_period = risk_params.get('stop_loss_atr_period', 14)
        _min_sl_pct    = risk_params.get('min_stop_loss_pct', 0.5) / 100.0
        if df is not None and len(df) >= _atr_sl_period:
            _atr_series  = ta.volatility.average_true_range(df['high'], df['low'], df['close'], window=_atr_sl_period)
            _current_atr = float(_atr_series.iloc[-1]) if pd.notna(_atr_series.iloc[-1]) else 0.0
        else:
            _current_atr = 0.0
        stop_loss_pct_param = None; _sl_ratio = None
    else:
        _sl_mode = 'fixed'
        stop_loss_pct_param = risk_params['stop_loss_pct'] / 100.0
        _current_atr = 0.0; _atr_sl_mult = 0.0; _min_sl_pct = 0.0; _sl_ratio = None
        if regime == "TREND" or regime == "STRONG_TREND":
            stop_loss_pct_param *= 1.5
            logger.info(f"📈 Trend-Markt: Stop-Loss erweitert auf {stop_loss_pct_param*100:.2f}%")
    num_envelopes = len(strategy_params['envelopes'])
    min_amount_tradable = exchange.fetch_min_amount_tradable(symbol)
    trigger_delta_pct_cfg = strategy_params.get('trigger_price_delta_pct', 0.05) / 100.0

    # Aktueller LIVE-Preis fuer SL-Sofort-Pruefung (vermeidet sofortigen SL-Trigger).
    # Vorher wurde hier df['close'].iloc[-1] verwendet -- der Schlusskurs der letzten
    # ABGESCHLOSSENEN Kerze, bis zu einem ganzen Timeframe (z.B. 30 Min) alt. Beobachtet
    # 2026-09-01: Preis fiel zwischen Kerzen-Close und Zyklus-Auswertung so weit, dass er
    # den SL-Level bereits unterschritten hatte, WAEHREND der stale Kerzen-Close-Check noch
    # "ueber SL" zeigte -- die Entry-Order (samt SL) wurde trotzdem platziert. Fix: echten
    # Live-Preis per Ticker abfragen statt der potenziell veralteten Kerze.
    current_close = None
    try:
        _ticker = exchange.fetch_ticker(symbol)
        if _ticker and _ticker.get('last'):
            current_close = float(_ticker['last'])
    except Exception as e:
        logger.warning(f"Konnte Live-Ticker für Sofort-SL-Pruefung nicht abrufen ({e}), nutze Kerzen-Close als Fallback.")
    if current_close is None and df is not None and not df.empty:
        current_close = float(df['close'].iloc[-1])
    # Kurs bei Beginn der laufenden Kerze (= Close der letzten abgeschlossenen)
    candle_open_proxy = float(df['close'].iloc[-1]) if df is not None and not df.empty else None

    # *** RISIKOBASIS: echter, aktueller Kontostand (Compounding, konsistent mit Backtester) ***
    # User-Entscheidung 2026-08-26: Positionsgroesse soll vom TATSAECHLICHEN
    # Gesamtkapital abhaengen, kein statischer Referenzwert als kuenstliche
    # Bremse mehr. `balance` ist der echte, gerade erst via fetch_balance_usdt()
    # abgerufene Kontostand (siehe Aufrufer). Fallback-Reihenfolge:
    # 1) initial_capital_live in Config (expliziter Override, falls gesetzt),
    # 2) aktueller Kontostand, 3) nur falls beides fehlt/ungueltig: statischer
    # Wert aus settings.json als letzte Notbremse (z.B. API-Fehler lieferte 0).
    risk_base_capital = params.get('initial_capital_live') or balance
    if not risk_base_capital:
        try:
            settings_path = os.path.join(PROJECT_ROOT, 'settings.json')
            with open(settings_path, 'r') as _f:
                _settings = json.load(_f)
            risk_base_capital = _settings.get('optimization_settings', {}).get('start_capital', 10)
        except Exception:
            risk_base_capital = 10
    logger.info(f"Risikoberechnung basiert auf: {risk_base_capital:.2f} USDT")

    new_sl_ids = {'long': {}, 'short': {}}
    new_sl_prices = {'long': {}, 'short': {}}
    new_pending_entries = {'long': {}, 'short': {}}

    # Margin ist eine gemeinsame, endliche Ressource -- dasselbe Problem wie im
    # Backtester (siehe backtester.py/portfolio_simulator.py, 2026-09-02): ein
    # einzelnes Band, dessen Margin-Bedarf (risk_pct / sl_pct / leverage) nahe
    # oder ueber 100% des Kontos liegt (typischerweise bei niedrigem Hebel +
    # engem SL), wuerde sonst blind praktisch das GESAMTE Guthaben binden und
    # jedem weiteren Band -- dieser ODER jeder anderen, parallel als eigener
    # Prozess laufenden Strategie -- keinen Spielraum mehr lassen. `balance` ist
    # der echte, gerade erst abgerufene freie Kontostand (spiegelt bereits alle
    # AKTUELL offenen Positionen anderer Symbole wider, da ein Bitget-Konto die
    # Margin teilt) -- used_margin_this_cycle verhindert zusaetzlich, dass
    # mehrere Baender INNERHALB dieses einen Aufrufs sich gegenseitig ueberbieten.
    # Der bestehende ccxt.InsufficientFunds-Handler bleibt als letzte Absicherung
    # gegen den verbleibenden Race zwischen parallel laufenden Symbol-Prozessen.
    used_margin_this_cycle = 0.0

    # Phasen-Tor (strategy/phase_gate.py, gleiche Funktion wie Portfolio-Simulator): Einsatz-Multiplikator
    # des heutigen UTC-Tags; 1.0 wenn aus, ohne Beweis oder ohne Daten.
    try:
        size_mult, pg_info = phase_gate.current_multiplier()
    except Exception as e:
        size_mult, pg_info = 1.0, f'Fehler: {e}'
    logger.info(f"Phasen-Tor: Einsatz x{size_mult:.2f} ({pg_info})")

    # --- Long Orders ---
    if behavior_params.get('use_longs', True) and restrict_side in (None, 'long'):
        side = 'buy'
        logger.info(f"Prüfe Long Entry Bands: {band_prices.get('long', [])}")
        for i, entry_limit_price in enumerate(band_prices.get('long', [])):
            if (i + 1) in committed_bands.get('long', []):
                logger.debug(f"Long Band {i+1} bereits gefuellt (Tracker). Ueberspringe.")
                continue
            if current_candle_ts is not None and sl_fired_candle_ts.get('long', {}).get(str(i + 1)) == current_candle_ts:
                logger.info(f"Long Band {i+1}: SL bereits INNERHALB dieser Kerze ausgeloest -- kein Re-Entry bis zur naechsten Kerze.")
                continue
            if entry_limit_price is None or pd.isna(entry_limit_price) or entry_limit_price <= 0:
                logger.warning(f"Ungültiger Long-Entry-Preis ({entry_limit_price}) für Band {i+1}. Überspringe.")
                continue

            try:
                # Close-Confirmation: letzte abgeschlossene Kerze muss unterhalb des Bands geschlossen haben
                # (nicht im RobotTraders-Modus 'touch': dort liegt die Order direkt am Band)
                if not touch_mode and df is not None and not df.empty:
                    last_close = float(df['close'].iloc[-1])
                    low_band_col = f'band_low_{i+1}'
                    last_band_low = float(df[low_band_col].iloc[-1]) if low_band_col in df.columns else entry_limit_price
                    if last_close > last_band_low:
                        logger.info(f"Long Layer {i+1}: Kein Close-Confirmation (Close {last_close:.6g} > Band {last_band_low:.6g}). Überspringe.")
                        continue

                # 1. Risiko in USD berechnen (basierend auf gewählter Basis)
                risk_amount_usd = risk_base_capital * (risk_per_entry_pct / 100.0)
                if risk_amount_usd <= 0:
                    logger.warning(f"Risk amount <= 0 ({risk_amount_usd:.2f}) für Layer {i+1}. Skipping.")
                    continue

                # 2. SL-Preis und Distanz berechnen (geteilte Funktion mit Backtest/Portfolio-Sim)
                entry_price_for_calc = entry_limit_price
                sl_price = compute_band_sl_price('long', entry_price_for_calc, i, params, regime, _current_atr)
                if sl_price is None:
                    logger.warning(f"Kein gueltiger SL-Preis fuer Long Layer {i+1} (Entry {entry_price_for_calc:.4f}). Überspringe.")
                    continue
                # Preis bereits jenseits SL → Entry würde sofort gestoppt (immediate SL-Trigger)
                if entry_blocked_by_sl('long', current_close, sl_price):
                    logger.warning(f"⚠️ Aktueller Preis {current_close:.4f} < SL {sl_price:.4f} für Long Layer {i+1} → überspringe (sofortiger SL vermieden).")
                    continue
                # Wie im Backtest (simulate_entry_fill): lag der Kurs schon bei Beginn der
                # laufenden Kerze (= Close der letzten abgeschlossenen) jenseits des SL, bleibt
                # das Band fuer die GANZE Kerze gesperrt. Vorher wurde es spaeter in derselben
                # Kerze doch platziert, sobald der Kurs zurueckkam -- "Nur-live-Trades" nach
                # einem Spike, die der Backtest nie geprueft hat (US 4h, 2026-10-01).
                if candle_open_proxy is not None and entry_blocked_by_sl('long', candle_open_proxy, sl_price):
                    logger.info(f"Long Layer {i+1}: Kerze begann schon jenseits SL ({candle_open_proxy:.6g} vs SL {sl_price:.6g}) → Band bis Kerzenschluss gesperrt (wie Backtest).")
                    continue
                sl_distance_price = abs(entry_price_for_calc - sl_price)
                if sl_distance_price <= 0:
                    logger.warning(f"SL distance <= 0 für entry {entry_price_for_calc:.4f}. Skipping Layer {i+1}.")
                    continue

                # 3. Positionsgröße (amount_coins) berechnen (geteilte Funktion mit Backtest im Kapitalanteil-Modus)
                if fraction_sizing:
                    amount_coins = fraction_band_amount(balance, params, entry_price_for_calc, num_envelopes,
                                                        amount_step=_amount_step, side='long', size_mult=size_mult)
                    if amount_coins is None:
                        continue
                else:
                    amount_coins = risk_amount_usd / sl_distance_price * size_mult

                # 4. Mindestmenge prüfen
                if amount_coins < min_amount_tradable:
                    logger.warning(f"Berechnete Long-Menge {amount_coins:.8f} für Layer {i+1} liegt unter Minimum {min_amount_tradable:.8f}. Überspringe.")
                    continue

                # 4b. Mindest-Notional-Wert prüfen (Bitget: min. 5 USDT)
                MIN_NOTIONAL_USDT = 5.0
                notional_value = amount_coins * entry_price_for_calc
                if notional_value < MIN_NOTIONAL_USDT:
                    logger.warning(f"Notional-Wert {notional_value:.2f} USDT für Long Layer {i+1} unter Bitget-Minimum {MIN_NOTIONAL_USDT} USDT (Kapital zu klein für diesen SL-Abstand). Überspringe.")
                    continue

                # 5. Benötigte Margin berechnen und gegen das TATSAECHLICH freie
                # Guthaben pruefen -- reicht es nicht, wird dieses Band uebersprungen
                # (= wie eine Ablehnung durch die Boerse), statt blind zu oeffnen.
                # Geteilte Funktion mit backtester.py/portfolio_simulator.py (siehe
                # envelope_logic.py) -- Live und Backtest muessen identisch rechnen.
                margin_required = calculate_position_margin(amount_coins, entry_price_for_calc, side_leverage(params, 'long'))
                if not margin_fits(used_margin_this_cycle, margin_required, balance):
                    logger.warning(
                        f"⚠️ Long Layer {i+1}: Margin {margin_required:.2f} USDT wuerde freies "
                        f"Guthaben ({balance - used_margin_this_cycle:.2f} USDT) uebersteigen. Überspringe."
                    )
                    continue
                used_margin_this_cycle += margin_required
                logger.debug(f"Long Layer {i+1}: Risk={risk_amount_usd:.2f}$, Size={amount_coins:.8f}, MarginReq={margin_required:.2f}$ (Verfügbar ca.: {balance:.2f})")

                # KORRIGIERT: Trigger UNTER dem Limit-Preis für Long
                # (Entry erst wenn Preis tief genug gefallen ist)
                entry_trigger_price = entry_limit_price * (1 - trigger_delta_pct_cfg)


                # Eigene, FESTE SL fuer GENAU dieses Band -- direkt an die Entry-Order
                # GEHAENGT (stopLossTriggerPrice): Bitget legt sie erst beim Fill ueber
                # genau die gefuellte Menge an. Vorher wurde sie als separate reduceOnly-
                # Trigger-Order VOR dem Fill gesetzt; fiel der Kurs danach unter den SL,
                # zuendete sie ohne Position ins Leere ('fail_execute') und war weg,
                # waehrend die Entry-Order aktiv blieb -> drohender Fill OHNE Stop
                # (MOVR 2h, 2026-10-02/03, 3x). Die SL-ID wird nach dem Fill per
                # link_attached_band_sls() im Tracker hinterlegt. Matcht den Backtester
                # (backtester.py: pos['sl_price'] ab Fill).
                entry_order = exchange.place_trigger_limit_order(
                    symbol=symbol, side=side, amount=amount_coins,
                    trigger_price=entry_trigger_price, price=entry_limit_price,
                    stop_loss_price=sl_price
                )
                if entry_order and 'id' in entry_order:
                    new_pending_entries['long'][i + 1] = entry_order['id']
                    new_sl_prices['long'][i + 1] = sl_price
                logger.info(f"✅ Long Entry {i+1}/{num_envelopes} platziert: Amount={amount_coins:.4f}, Trigger@{entry_trigger_price:.4f}, Limit@{entry_limit_price:.4f}")
                time.sleep(0.1)

                # Telegram (kein TP-Preis mehr hier -- der gebuendelte TP wird
                # von manage_existing_position() gesetzt, sobald die Position
                # existiert, und deckt dann alle offenen Baender gemeinsam ab)
                if sl_price and sl_price > 0 and not touch_mode:
                    sl_pct_msg = abs(entry_limit_price - sl_price) / entry_limit_price * 100 if entry_limit_price > 0 else 0
                    regime_msg = band_prices.get('regime', '')
                    trend_msg  = band_prices.get('trend_direction', '')
                    msg = (
                        f"LONG ENTRY-ORDER PLATZIERT\n\n"
                        f"Symbol: {symbol} ({timeframe})\n"
                        f"Entry: {entry_limit_price:.6g} USDT (Band {i+1})\n"
                        f"SL: {sl_price:.6g} USDT (-{sl_pct_msg:.2f}%, fest für dieses Band)\n"
                        f"TP: folgt gebündelt via MA sobald gefüllt\n"
                        f"Hebel: {leverage}x\n"
                        f"Regime: {regime_msg} | Trend: {trend_msg}"
                    )
                    send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), msg)
                    if df is not None:
                        _send_ltbbot_chart(df, band_prices, 'buy', entry_limit_price,
                                           sl_price, band_prices.get('average'), symbol, timeframe,
                                           telegram_config, logger, running_candle=running_candle)
                # Kein break mehr: alle qualifizierenden Baender pruefen (Multi-Band,
                # 2026-09-01) -- Bitget nettet ohnehin zu einer Position pro Symbol.

            except ccxt.InsufficientFunds as e:
                logger.error(f"Nicht genügend Guthaben für Long-Order-Gruppe {i+1}: {e}. Stoppe weitere Orders für DIESE SEITE.")
                break
            except ccxt.ExchangeError as e:
                 logger.error(f"Börsenfehler beim Platzieren der Long-Order-Gruppe {i+1}: {e}")
                 # Hier könnte man spezifische Fehler behandeln, z.B. Preis zu weit weg etc.
            except Exception as e:
                logger.error(f"Allg. Fehler beim Platzieren der Long-Order-Gruppe {i+1}: {e}", exc_info=True)
                # Nicht abbrechen, versuche nächsten Layer

    # --- Short Orders ---
    if behavior_params.get('use_shorts', True) and restrict_side in (None, 'short'):
        side = 'sell'
        logger.info(f"Prüfe Short Entry Bands: {band_prices.get('short', [])}")
        for i, entry_limit_price in enumerate(band_prices.get('short', [])):
            if (i + 1) in committed_bands.get('short', []):
                logger.debug(f"Short Band {i+1} bereits gefuellt (Tracker). Ueberspringe.")
                continue
            if current_candle_ts is not None and sl_fired_candle_ts.get('short', {}).get(str(i + 1)) == current_candle_ts:
                logger.info(f"Short Band {i+1}: SL bereits INNERHALB dieser Kerze ausgeloest -- kein Re-Entry bis zur naechsten Kerze.")
                continue
            if entry_limit_price is None or pd.isna(entry_limit_price) or entry_limit_price <= 0:
                logger.warning(f"Ungültiger Short-Entry-Preis ({entry_limit_price}) für Band {i+1}. Überspringe.")
                continue

            try:
                # Close-Confirmation: letzte abgeschlossene Kerze muss oberhalb des Bands geschlossen haben
                # (nicht im RobotTraders-Modus 'touch': dort liegt die Order direkt am Band)
                if not touch_mode and df is not None and not df.empty:
                    last_close = float(df['close'].iloc[-1])
                    high_band_col = f'band_high_{i+1}'
                    last_band_high = float(df[high_band_col].iloc[-1]) if high_band_col in df.columns else entry_limit_price
                    if last_close < last_band_high:
                        logger.info(f"Short Layer {i+1}: Kein Close-Confirmation (Close {last_close:.6g} < Band {last_band_high:.6g}). Überspringe.")
                        continue

                # 1. Risiko in USD berechnen (basierend auf gewählter Basis)
                risk_amount_usd = risk_base_capital * (risk_per_entry_pct / 100.0)
                if risk_amount_usd <= 0: continue

                # 2. SL-Preis und Distanz berechnen (geteilte Funktion mit Backtest/Portfolio-Sim)
                entry_price_for_calc = entry_limit_price
                sl_price = compute_band_sl_price('short', entry_price_for_calc, i, params, regime, _current_atr)
                if sl_price is None:
                    logger.warning(f"Kein gueltiger SL-Preis fuer Short Layer {i+1} (Entry {entry_price_for_calc:.4f}). Überspringe.")
                    continue
                # Preis bereits jenseits SL → Entry würde sofort gestoppt (immediate SL-Trigger)
                if entry_blocked_by_sl('short', current_close, sl_price):
                    logger.warning(f"⚠️ Aktueller Preis {current_close:.4f} > SL {sl_price:.4f} für Short Layer {i+1} → überspringe (sofortiger SL vermieden).")
                    continue
                # Wie im Backtest (simulate_entry_fill): lag der Kurs schon bei Beginn der
                # laufenden Kerze (= Close der letzten abgeschlossenen) jenseits des SL, bleibt
                # das Band fuer die GANZE Kerze gesperrt. Vorher wurde es spaeter in derselben
                # Kerze doch platziert, sobald der Kurs zurueckkam -- "Nur-live-Trades" nach
                # einem Spike, die der Backtest nie geprueft hat (US 4h, 2026-10-01).
                if candle_open_proxy is not None and entry_blocked_by_sl('short', candle_open_proxy, sl_price):
                    logger.info(f"Short Layer {i+1}: Kerze begann schon jenseits SL ({candle_open_proxy:.6g} vs SL {sl_price:.6g}) → Band bis Kerzenschluss gesperrt (wie Backtest).")
                    continue
                sl_distance_price = abs(entry_price_for_calc - sl_price)
                if sl_distance_price <= 0: continue

                # 3. Positionsgröße (amount_coins) berechnen (geteilte Funktion mit Backtest im Kapitalanteil-Modus)
                if fraction_sizing:
                    amount_coins = fraction_band_amount(balance, params, entry_price_for_calc, num_envelopes,
                                                        amount_step=_amount_step, side='short', size_mult=size_mult)
                    if amount_coins is None:
                        continue
                else:
                    amount_coins = risk_amount_usd / sl_distance_price * size_mult

                # 4. Mindestmenge prüfen
                if amount_coins < min_amount_tradable:
                    logger.warning(f"Berechnete Short-Menge {amount_coins:.8f} für Layer {i+1} liegt unter Minimum {min_amount_tradable:.8f}. Überspringe.")
                    continue

                # 4b. Mindest-Notional-Wert prüfen (Bitget: min. 5 USDT)
                MIN_NOTIONAL_USDT = 5.0
                notional_value = amount_coins * entry_price_for_calc
                if notional_value < MIN_NOTIONAL_USDT:
                    logger.warning(f"Notional-Wert {notional_value:.2f} USDT für Short Layer {i+1} unter Bitget-Minimum {MIN_NOTIONAL_USDT} USDT (Kapital zu klein für diesen SL-Abstand). Überspringe.")
                    continue

                # 5. Benötigte Margin berechnen und gegen das TATSAECHLICH freie
                # Guthaben pruefen (siehe Long-Block-Kommentar weiter oben).
                margin_required = calculate_position_margin(amount_coins, entry_price_for_calc, side_leverage(params, 'short'))
                if not margin_fits(used_margin_this_cycle, margin_required, balance):
                    logger.warning(
                        f"⚠️ Short Layer {i+1}: Margin {margin_required:.2f} USDT wuerde freies "
                        f"Guthaben ({balance - used_margin_this_cycle:.2f} USDT) uebersteigen. Überspringe."
                    )
                    continue
                used_margin_this_cycle += margin_required
                logger.debug(f"Short Layer {i+1}: Risk={risk_amount_usd:.2f}$, Size={amount_coins:.8f}, MarginReq={margin_required:.2f}$ (Verfügbar ca.: {balance:.2f})")

                # KORRIGIERT: Trigger ÜBER dem Limit-Preis für Short
                # (Entry erst wenn Preis hoch genug gestiegen ist)
                entry_trigger_price = entry_limit_price * (1 + trigger_delta_pct_cfg)


                # Eigene, FESTE SL fuer GENAU dieses Band, an die Entry gehaengt
                # (siehe Long-Block-Kommentar weiter oben).
                entry_order = exchange.place_trigger_limit_order(
                    symbol=symbol, side=side, amount=amount_coins,
                    trigger_price=entry_trigger_price, price=entry_limit_price,
                    stop_loss_price=sl_price
                )
                if entry_order and 'id' in entry_order:
                    new_pending_entries['short'][i + 1] = entry_order['id']
                    new_sl_prices['short'][i + 1] = sl_price
                logger.info(f"✅ Short Entry {i+1}/{num_envelopes} platziert: Amount={amount_coins:.4f}, Trigger@{entry_trigger_price:.4f}, Limit@{entry_limit_price:.4f}")
                time.sleep(0.1)

                # Telegram (kein TP-Preis mehr hier -- siehe Long-Block-Kommentar)
                if sl_price and sl_price > 0 and not touch_mode:
                    sl_pct_msg = abs(sl_price - entry_limit_price) / entry_limit_price * 100 if entry_limit_price > 0 else 0
                    regime_msg = band_prices.get('regime', '')
                    trend_msg  = band_prices.get('trend_direction', '')
                    msg = (
                        f"SHORT ENTRY-ORDER PLATZIERT\n\n"
                        f"Symbol: {symbol} ({timeframe})\n"
                        f"Entry: {entry_limit_price:.6g} USDT (Band {i+1})\n"
                        f"SL: {sl_price:.6g} USDT (+{sl_pct_msg:.2f}%, fest für dieses Band)\n"
                        f"TP: folgt gebündelt via MA sobald gefüllt\n"
                        f"Hebel: {side_leverage(params, 'short')}x\n"
                        f"Regime: {regime_msg} | Trend: {trend_msg}"
                    )
                    send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), msg)
                    if df is not None:
                        _send_ltbbot_chart(df, band_prices, 'sell', entry_limit_price,
                                           sl_price, band_prices.get('average'), symbol, timeframe,
                                           telegram_config, logger, running_candle=running_candle)
                # Kein break mehr: alle qualifizierenden Baender pruefen (Multi-Band,
                # 2026-09-01) -- Bitget nettet ohnehin zu einer Position pro Symbol.

            except ccxt.InsufficientFunds as e:
                logger.error(f"Nicht genügend Guthaben für Short-Order-Gruppe {i+1}: {e}. Stoppe weitere Orders für DIESE SEITE.")
                break
            except ccxt.ExchangeError as e:
                 logger.error(f"Börsenfehler beim Platzieren der Short-Order-Gruppe {i+1}: {e}")
            except Exception as e:
                logger.error(f"Allg. Fehler beim Platzieren der Short-Order-Gruppe {i+1}: {e}", exc_info=True)


    # Tracker aktualisieren: neue per-Band SL-IDs + neue pending Band-Entry-IDs
    # (beide zusammenfuehren, nicht ueberschreiben -- andere Baender/Seiten
    # koennen bereits eigene Eintraege haben, die noch nicht durch
    # sync_band_fills()/check_stop_loss_trigger() aufgeloest wurden).
    any_new_sl = bool(new_sl_ids['long']) or bool(new_sl_ids['short'])
    any_new_pending = bool(new_pending_entries['long']) or bool(new_pending_entries['short'])
    if any_new_sl or any_new_pending:
        tracker_info = read_tracker_file(tracker_file_path)
        band_sl_orders = tracker_info.get("band_sl_orders") or {"long": {}, "short": {}}
        band_sl_prices = tracker_info.get("band_sl_prices") or {"long": {}, "short": {}}
        pending = tracker_info.get("pending_band_orders") or {"long": {}, "short": {}}
        for side_key in ("long", "short"):
            band_sl_orders.setdefault(side_key, {})
            band_sl_prices.setdefault(side_key, {})
            pending.setdefault(side_key, {})
            for band_num, order_id in new_sl_ids[side_key].items():
                band_sl_orders[side_key][str(band_num)] = order_id
            for band_num, price_val in new_sl_prices[side_key].items():
                band_sl_prices[side_key][str(band_num)] = price_val
            for band_num, order_id in new_pending_entries[side_key].items():
                pending[side_key][str(band_num)] = order_id
        tracker_info["band_sl_orders"] = band_sl_orders
        # band_sl_prices: die tatsaechlichen SL-PREISE (nicht nur Order-IDs) pro
        # Band, persistiert fuer check_catastrophic_band_breach() -- der Notfall-
        # Failsafe braucht den Preis auch dann noch, wenn die native SL-Order aus
        # irgendeinem Grund nicht wie erwartet feuert (User-Vorgabe 2026-09-01:
        # "wenn Trade bei Band 3 unter SL, dann alles automatisch schliessen").
        tracker_info["band_sl_prices"] = band_sl_prices
        tracker_info["pending_band_orders"] = pending
        # WICHTIG: Wenn neue Entries platziert werden, ist der Cooldown definitiv vorbei
        tracker_info["status"] = "ok_to_trade"
        tracker_info["last_side"] = None
        update_tracker_file(tracker_file_path, tracker_info)
        if any_new_sl:
            logger.info(f"Tracker mit neuen per-Band SL-IDs aktualisiert: {new_sl_ids}")
        if any_new_pending:
            logger.info(f"Tracker mit pending Band-Entries aktualisiert: {new_pending_entries}")
    elif not any(p is not None and not pd.isna(p) for p in band_prices.get('long', [])) and \
         not any(p is not None and not pd.isna(p) for p in band_prices.get('short', [])): # Keine gültigen Preise gefunden
           logger.info("Keine gültigen Entry-Preise gefunden, keine Orders platziert.")
    else:
           logger.info("Keine Entry-Orders platziert (ggf. Menge zu klein, Margin, Max Pos Size oder Fehler).")

# --- Haupt-Zyklus ---

def cycle_leverage(params: dict, blocked_sides: set, logger: logging.Logger = None, symbol: str = '') -> int:
    """Hebel, der in diesem Zyklus fuer das Symbol gesetzt wird (2026-11-07). Bitget kennt nur EINEN Hebel je Symbol
    (set-leverage setzt Long und Short gemeinsam). Mit BTC-Filter sind die Seiten exklusiv (Long nur BTC > SMA200,
    Short nur darunter) -> Hebel der erlaubten Seite, passend zu side_leverage() in Margin-Pruefung und Simulator.
    Duerfen beide Seiten (ohne BTC-Filter) und die Hebel unterscheiden sich: der kleinere (Liquidation hinter beiden SL)."""
    long_lev, short_lev = side_leverage(params, 'long'), side_leverage(params, 'short')
    blocked = blocked_sides or set()
    if 'long' in blocked and 'short' not in blocked:
        return int(short_lev)
    if 'short' in blocked and 'long' not in blocked:
        return int(long_lev)
    if long_lev != short_lev and logger:
        logger.warning(f"{symbol}: Long- und Short-Einstiege moeglich, Hebel {long_lev}/{short_lev} -> beide {min(long_lev, short_lev)}")
    return int(min(long_lev, short_lev))


def full_trade_cycle(exchange: Exchange, params: dict, telegram_config: dict, logger: logging.Logger):
    """Der Haupt-Handelszyklus für eine einzelne Envelope-Strategie."""
    symbol = params['market']['symbol']
    timeframe = params['market']['timeframe']
    tracker_file_path = get_tracker_file_path(symbol, timeframe)
    account_name = exchange.account.get('name', 'Standard-Account')
    logger.info(f"===== Starte Handelszyklus für {symbol} ({timeframe}) auf '{account_name}' =====")

    try:
        # --- 1. Daten holen und Indikatoren berechnen ---
        # Brauchen genug Daten für den längsten Indikator (average_period) + etwas Puffer
        required_candles = params['strategy'].get('average_period', 20) + 50 # Puffer erhöht
        raw_data = exchange.fetch_recent_ohlcv(symbol, timeframe, limit=required_candles)
        data = drop_incomplete_last_candle(raw_data)
        # Laufende Kerze NUR fuer die Chart-Anzeige (nicht fuer Berechnungen)
        running_candle = raw_data.iloc[-1] if raw_data is not None and len(raw_data) > len(data) else None
        if data.empty or len(data) < params['strategy'].get('average_period', 1):
            logger.warning(f"Nicht genügend Daten für {symbol} ({timeframe}) erhalten ({len(data)} Kerzen). Überspringe Zyklus.")
            return

        data_with_indicators, band_prices = calculate_indicators_and_signals(data, params)

        # Prüfen ob band_prices und der average gültig sind
        current_average = band_prices.get('average')
        if current_average is None or pd.isna(current_average):
            logger.warning(f"Konnte Indikatoren (Average) nicht berechnen für {symbol}. Überspringe.")
            return

        last_price = data['close'].iloc[-1]
        logger.info(f"Aktueller Status: Preis={last_price:.4f}, Average={current_average:.4f}")
        # Debug Log für Bandpreise
        logger.debug(f"Berechnete Bandpreise: Long={band_prices.get('long')}, Short={band_prices.get('short')}")
        
        # Marktregime-Check
        regime = band_prices.get('regime', 'UNCERTAIN')
        trade_allowed = band_prices.get('trade_allowed', True)
        trend_direction = band_prices.get('trend_direction', 'NEUTRAL')
        supertrend_direction = band_prices.get('supertrend_direction', 'NEUTRAL')
        adx = band_prices.get('adx')
        price_distance_pct = band_prices.get('price_distance_pct')

        logger.info(f"📊 Marktregime: {regime} | Trend: {trend_direction} | Supertrend: {supertrend_direction} | Trading: {'✅' if trade_allowed else '❌'} | ADX: {adx:.2f} | Abstand: {price_distance_pct:.2f}%")

        # Bei starkem Trend: Nur bestehende Positionen verwalten
        if regime == "STRONG_TREND" and not trade_allowed:
            logger.warning(f"⚠️ STARKER TREND erkannt - Keine neuen Entries erlaubt! (ADX={adx})")
            cancel_strategy_orders(exchange, symbol, logger, tracker_file_path=tracker_file_path)
            # Prüfe ob Position existiert
            position_list = exchange.fetch_open_positions(symbol)
            if position_list:
                logger.info("Position vorhanden - verwalte TP/SL")
                manage_existing_position(exchange, position_list[0], band_prices, params, tracker_file_path, logger)
            return  # Beende Zyklus früh


        # --- 1b. Notfall-Failsafe: aeusserstes Band durchbrochen trotz aktiver SL? ---
        # Muss VOR allem anderen laufen, das committed_bands/band_sl_prices veraendert.
        if check_catastrophic_band_breach(exchange, symbol, params, tracker_file_path, telegram_config, logger):
            logger.critical(f"Notfall-Zwangsschließung für {symbol} ausgelöst -- Zyklus wird beendet.")
            return

        # --- 1c. Notfall-Failsafe #2: reale Position ohne ausreichende SL-Deckung?
        # Bewusst UNABHAENGIG vom Tracker (committed_bands/band_sl_orders) --
        # genau deren Fehlannahme war Ursache des DOGE/4h-Vorfalls 2026-09-06
        # (sync_band_fills() erkannte einen Fill nicht, Position wuchs stundenlang
        # ohne dass der Bot es merkte). Prueft direkt an der Boerse.
        if check_naked_position(exchange, symbol, tracker_file_path, telegram_config, logger):
            logger.critical(f"Notfall-Zwangsschließung (fehlende SL-Deckung) für {symbol} ausgelöst -- Zyklus wird beendet.")
            return

        # --- 2. Prüfen, ob TP/SL ausgelöst wurden SEIT dem letzten Lauf ---
        # committed_bands VOR den Checks merken (Snapshot) -- Grundlage fuer den
        # robusten Re-Entry-Schutz direkt im Anschluss (siehe Kommentar dort).
        _tracker_before = read_tracker_file(tracker_file_path)
        committed_bands_before = _tracker_before.get("committed_bands") or {"long": [], "short": []}
        sl_prices_before = json.loads(json.dumps(_tracker_before.get("band_sl_prices") or {"long": {}, "short": {}}))

        check_take_profit_trigger(exchange, symbol, tracker_file_path, logger)
        check_stop_loss_trigger(exchange, symbol, tracker_file_path, logger,
                                current_candle_ts=data_with_indicators.index[-1])

        # --- 2b. Multi-Band: pending Entry-Orders mit der Börse abgleichen (gefüllt
        # vs. storniert), BEVOR cancel_strategy_orders() sie gleich wegwirft ---
        sync_band_fills(exchange, symbol, tracker_file_path, logger,
                        current_candle_ts=data_with_indicators.index[-1])
        release_bands_without_position(exchange, symbol, tracker_file_path, logger)
        link_attached_band_sls(exchange, symbol, tracker_file_path, logger)

        # --- 2c. Robuster Re-Entry-Schutz (siehe arm_same_candle_reentry_guard()
        # fuer die vollstaendige Begruendung): JEDES Band, das VOR diesem Zyklus
        # noch committed war und es jetzt nicht mehr ist, hat diese Kerze
        # geschlossen -- unabhaengig davon, ob check_stop_loss_trigger() das per
        # Bitget-Order-Status zuverlaessig erkennen konnte.
        arm_same_candle_reentry_guard(tracker_file_path, committed_bands_before,
                                       data_with_indicators.index[-1], logger, symbol)

        # --- 2d. RobotTraders-Modus: Sperre nach SL + BTC-Trendfilter (wie backtester.py) ---
        blocked_sides = set()
        if reentry_blocks_until_cross(params):
            try:
                _px = float(exchange.fetch_ticker(symbol).get('last'))
            except Exception:
                _px = float(raw_data['close'].iloc[-1])
            update_sl_reentry_block(tracker_file_path, committed_bands_before, sl_prices_before,
                                    data_with_indicators.index[-1], _px, logger, symbol)
            blocked_sides |= blocked_sides_after_sl(tracker_file_path, data_with_indicators, logger, symbol)
        if btc_filter_enabled(params):
            _btc_up, _btc_b50 = fetch_btc_trend_up(exchange, logger)
            for _side in ('long', 'short'):
                if not btc_side_allowed(params, _side, _btc_up, _btc_b50):
                    blocked_sides.add(_side)
            logger.info(f"BTC-Trend (Tages-Close > SMA200): {_btc_up}, < SMA50: {_btc_b50} -> gesperrt: {sorted(blocked_sides) or '-'}")
            # Regime-Ausstieg (wie backtester.py): offene Shorts schliessen, sobald BTC ueber SMA200
            if short_regime_exit(params) and _btc_up:
                _pl = exchange.fetch_open_positions(symbol)
                if _pl and _pl[0].get('side') == 'short':
                    logger.warning(f"🔄 Regime-Ausstieg {symbol}: BTC wieder ueber SMA200 -- Short wird geschlossen.")
                    _close_short_on_regime(exchange, symbol, tracker_file_path, telegram_config, logger)
                    return

        # --- 3. Alle alten Orders der Strategie stornieren (wichtig!) ---
        cancel_strategy_orders(exchange, symbol, logger, tracker_file_path=tracker_file_path)

        # --- 4. Offene Position prüfen und verwalten ---
        position_list = exchange.fetch_open_positions(symbol)
        position = position_list[0] if position_list else None

        tracker_info = read_tracker_file(tracker_file_path)
        committed_bands = tracker_info.get("committed_bands") or {"long": [], "short": []}
        sl_fired_candle_ts = tracker_info.get("sl_fired_candle_ts") or {"long": {}, "short": {}}

        if position:
            # TP schon erreicht (Mitte liegt auf/hinter dem Kurs)? -> sofort schliessen wie backtester.py
            # (tp_gap: Ausstieg zum Open). Ein Trigger-TP dort waere fuer Bitget ein Stop.
            _tp = band_prices.get(average_col(position['side']), band_prices.get('average'))
            try:
                _px = float(exchange.fetch_ticker(symbol).get('last'))
            except Exception:
                _px = None
            if tp_already_reached(position['side'], _px, _tp):
                logger.info(f"TP erreicht {symbol}: Kurs {_px} jenseits der Mitte {_tp:.6g} -- schliesse per Market.")
                _close_position_market(exchange, symbol, tracker_file_path, telegram_config, logger, 'TP-Ausstieg',
                                       f"✅ TP erreicht {symbol} ({position['side']})\nKurs {_px} steht jenseits der Mitte "
                                       f"{_tp:.6g} -- Position per Market geschlossen (Entry {position.get('entryPrice')}).")
                return
            manage_existing_position(exchange, position, band_prices, params, tracker_file_path, logger)
            logger.info(f"Position für {symbol} ist offen ({position['side']} {position['contracts']}). TP aktualisiert.")
            check_and_notify_new_position(exchange, position, params, tracker_file_path, telegram_config, logger)

            # Multi-Band: auf derselben Seite koennen weitere, noch nicht committete
            # Baender dazukommen (Bitget nettet zu EINER Position; jedes neue Band
            # bekommt seine eigene feste SL, der gebuendelte TP wird im naechsten
            # Zyklus von manage_existing_position() automatisch auf die dann
            # groessere Positionsgroesse angepasst).
            if params.get('_manage_only'):
                logger.info(f"{symbol}: verwaiste Position (nicht mehr in active_strategies) -- nur TP/SL, keine weiteren Baender.")
                return
            if is_adopted_position(committed_bands, position['side']):
                # Position stammt nicht von dieser Strategie (kein eigenes Band gefuellt), z.B. nach
                # Portfolio-Wechsel auf einen anderen Timeframe desselben Coins (SAND 6h -> 4h, HBAR 4h -> 6h,
                # 2026-10-11). Nur TP/SL verwalten, keine eigenen Baender obendrauf -- im Backtest startet
                # die neue Strategie flach. Pending-Eintraege leeren: die gerade stornierten Kauf-Orders
                # wuerde sync_band_fills() sonst im naechsten Zyklus als "gefuellt" werten.
                _ti = read_tracker_file(tracker_file_path)
                _pend = _ti.get("pending_band_orders") or {"long": {}, "short": {}}
                _pend[position['side']] = {}
                _ti["pending_band_orders"] = _pend
                update_tracker_file(tracker_file_path, _ti)
                logger.info(f"{symbol}: uebernommene Position ohne eigene Baender -- nur TP/SL bis zum Ausstieg, keine Nachkaeufe.")
                return
            current_balance = exchange.fetch_balance_usdt()
            place_entry_orders(exchange, band_prices, params, current_balance, tracker_file_path, telegram_config, logger,
                               df=data_with_indicators, restrict_side=position['side'],
                               committed_bands=committed_bands, sl_fired_candle_ts=sl_fired_candle_ts,
                               running_candle=running_candle, blocked_sides=blocked_sides)

        else:
              logger.info(f"Keine offene Position für {symbol}.")
              if params.get('_manage_only'):
                  logger.info(f"{symbol}: nicht mehr in active_strategies und keine Position -- keine neuen Einstiege.")
                  return
              # Hoechstzahl gleichzeitig offener Positionen (wie portfolio_simulator): bei erreichter Grenze
              # keine neuen Einstiege. Abfrage STRIKT -- Fehler = keine Einstiege (fail-closed).
              _limit = max_concurrent_positions()
              if _limit:
                  try:
                      _raw = exchange.exchange.fetch_positions(params={'productType': 'USDT-FUTURES', 'marginCoin': 'USDT'})
                      _n_open = len({p.get('symbol') for p in _raw if abs(float(p.get('contracts') or 0)) > 1e-9})
                  except Exception as _e:
                      logger.warning(f"Positionsabfrage fuer Positions-Grenze fehlgeschlagen ({_e}) -- keine neuen Einstiege.")
                      return
                  if not concurrency_allows_new(_n_open, _limit):
                      logger.info(f"{_n_open} Positionen offen (Grenze {_limit}) -- keine neuen Einstiege fuer {symbol}.")
                      return
              current_balance = exchange.fetch_balance_usdt()
              _state = low_balance_transition(current_balance)
              if _state == 'entered':
                  send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'),
                               f"💤 *Kapital voll im Einsatz* ({account_name}): freies Guthaben "
                               f"{current_balance:.2f} USDT. Neue Einstiege pausieren, bis Positionen schliessen.")
              elif _state == 'recovered':
                  send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'),
                               f"✅ *Wieder freies Kapital* ({account_name}): {current_balance:.2f} USDT -- "
                               f"neue Einstiege laufen wieder.")
              if current_balance <= 1:
                  logger.info(f"Freies Guthaben {current_balance:.2f} USDT -- keine neuen Entry-Orders fuer {symbol}.")
                  return

              try:
                  risk_params = params['risk']
                  exchange.set_margin_mode(symbol, margin_mode=risk_params['margin_mode'])
                  time.sleep(0.5)
                  exchange.set_leverage(symbol, margin_mode=risk_params['margin_mode'],
                                        leverage=cycle_leverage(params, blocked_sides, logger, symbol))
                  time.sleep(0.5)
              except Exception as e:
                  logger.warning(f"Konnte Margin Mode/Leverage nicht setzen (evtl. schon korrekt?): {e}")

              place_entry_orders(exchange, band_prices, params, current_balance, tracker_file_path, telegram_config, logger,
                                 df=data_with_indicators, committed_bands=committed_bands, sl_fired_candle_ts=sl_fired_candle_ts,
                                 running_candle=running_candle, blocked_sides=blocked_sides)


    except ccxt.AuthenticationError as e:
        logger.critical(f"Authentifizierungsfehler für {symbol}: {e}. API-Keys prüfen!")
        # Guardian sollte dies fangen, aber zusätzliche Logs schaden nicht
        raise # Fehler weitergeben, damit Guardian ihn sieht

    except ccxt.InsufficientFunds as e:
        logger.error(f"Fehler: Nicht genügend Guthaben für {symbol}. {e}")
        message = f"🚨 *Guthabenfehler* bei {account_name} ({symbol}):\nNicht genügend Guthaben für die Aktion."
        send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), message)
        # Nicht weiter werfen, damit der Prozess nicht ständig neu startet? ODER doch? -> Doch, Guardian soll es mitbekommen.
        raise e

    except ccxt.NetworkError as e:
        logger.error(f"Netzwerkfehler bei der Kommunikation mit der Börse für {symbol}: {e}")
        # Nicht weiter werfen, erneuter Versuch im nächsten Zyklus wahrscheinlich erfolgreich

    except ccxt.ExchangeError as e:
        logger.error(f"Börsenfehler für {symbol}: {e}", exc_info=False)
        # Potenziell kritisch, aber Prozess nicht unbedingt beenden? Hängt vom Fehler ab.
        # Wenn es z.B. "Order not found" ist, ist es nicht kritisch.
        # Sende Nachricht, aber lasse den Prozess weiterlaufen.
        message = f"⚠️ *Börsenfehler* bei {account_name} ({symbol}):\n`{type(e).__name__}: {e}`"
        send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), message)
        # raise e # Optional: Werfen, wenn der Prozess gestoppt werden soll

    except Exception as e:
        logger.critical(f"Unerwarteter kritischer Fehler im Handelszyklus für {symbol}: {e}", exc_info=True)
        message = f"💥 *Kritischer Fehler* im Trade Cycle für {account_name} ({symbol}):\n`{type(e).__name__}: {e}`"
        send_message(telegram_config.get('bot_token'), telegram_config.get('chat_id'), message)
        raise e # Fehler weiter werfen für Guardian

    finally:
        logger.info(f"===== Handelszyklus für {symbol} ({timeframe}) abgeschlossen =====")
