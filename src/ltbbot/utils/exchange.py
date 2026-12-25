# src/ltbbot/utils/exchange.py
# KORRIGIERTE VERSION (BASIEREND AUF JAEGERBOT/TITANBOT-LOGIK)
import ccxt
import pandas as pd
from datetime import datetime, timezone
import logging
import time # Hinzugefügt für fetch_recent_ohlcv
from typing import Optional, Dict, List, Any 
import os 
import sys 

# Pfad Setup für utils Import (ggf. anpassen)
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
sys.path.append(os.path.join(PROJECT_ROOT, 'src'))

logger = logging.getLogger(__name__)


def nur_futures_maerkte(ex):
    """ccxt-Objekt so einstellen, dass load_markets() nur die Futures (Swap) laedt, nicht Spot und Waehrungsliste.
    Die Bots handeln ausschliesslich Perpetuals, die volle Liste (4600 statt 980 Maerkte) kostet aber ~55 MB und
    ~2 s in JEDEM Strategie-Prozess -- zum 15-Min-Takt laufen ~37 davon gleichzeitig (Mini-PC am Speicherlimit,
    25.12.2026). Aufruf vor dem ersten load_markets(). ccxt 4.3 erwartet eine Liste, 4.5 ein Dict mit 'types'."""
    alt = ex.options.get('fetchMarkets')
    ex.options['fetchMarkets'] = {**alt, 'types': ['swap']} if isinstance(alt, dict) else ['swap']
    ex.has['fetchCurrencies'] = False
    return ex


class Exchange:
    def __init__(self, account_config):
        self.account = account_config
        self.exchange = getattr(ccxt, 'bitget')({
            'apiKey': self.account.get('apiKey'),
            'secret': self.account.get('secret'),
            'password': self.account.get('password'),
            'options': {
                'defaultType': 'swap',
                'adjustForTimeDifference': True,
            },
            'enableRateLimit': True,
        })
        nur_futures_maerkte(self.exchange)

        # Ab welchem Alter fetch_ohlcv vom "recent"- auf den "history-candles"-
        # Endpoint wechselt (2026-09-30). Die in requirements.txt gepinnte ccxt 4.3.5
        # nimmt hier 1h=83 / 30m=52 / 15m=52 Tage an, Bitgets recent-Endpoint liefert
        # fuer so alte Zeitraeume aber inzwischen LEERE Antworten -> 26-Wochen-1h-
        # Downloads brachen still am 14.07. ab (2588 statt 4392 Kerzen), 30m/15m
        # ebenso. Werte aus ccxt 4.5.35 (dort korrekt). Beide Schluesselnamen, weil
        # ccxt sie zwischen den Versionen umbenannt hat.
        _recent_days = {'1m': 30, '3m': 30, '5m': 30, '15m': 30, '30m': 30, '1h': 60,
                        '2h': 120, '4h': 240, '6h': 360, '12h': 720, '1d': 1440}
        _ohlcv_opts = self.exchange.options.setdefault('fetchOHLCV', {})
        _ohlcv_opts['maxDaysPerTimeframe'] = dict(_ohlcv_opts.get('maxDaysPerTimeframe', {}), **_recent_days)
        _ohlcv_opts['maxRecentDaysPerTimeframe'] = dict(_ohlcv_opts.get('maxRecentDaysPerTimeframe', {}), **_recent_days)

        try:
            self.markets = self._maerkte_laden()
            # Kalibriert den lokalen Uhr-Offset gegen Bitgets Serverzeit einmalig
            # beim Start -- ohne das (bzw. ohne adjustForTimeDifference oben)
            # schlagen signierte Requests bei ausreichend Zeit-Drift sporadisch mit
            # ccxt.InvalidNonce ("Request timestamp expired") fehl. Live beobachtet
            # 2026-09-22 in tests/test_workflow.py (mehrere Order-Platzierungen
            # scheiterten deshalb), reines Read-Only-Skript-Testing zeigte ~30s
            # Drift auf diesem Rechner.
            if self._signiert:
                self.exchange.load_time_difference()
            logger.info("Märkte erfolgreich geladen.")
        except Exception as e:
            logger.critical(f"Konnte Märkte nicht laden! API-Keys oder Verbindung prüfen. Fehler: {e}")
            self.markets = {}

    _signiert = True        # echte Konten signieren Anfragen -> Uhr-Offset noetig

    def _maerkte_laden(self):
        return self.exchange.load_markets()

    # --- OHLCV Methoden ---
    def fetch_recent_ohlcv(self, symbol, timeframe, limit=1000):
        if not self.markets: return pd.DataFrame() 
        if not self.exchange.has['fetchOHLCV']:
            raise ccxt.NotSupported("fetchOHLCV not supported by the exchange.")

        timeframe_duration_in_ms = self.exchange.parse_timeframe(timeframe) * 1000
        since = self.exchange.milliseconds() - timeframe_duration_in_ms * limit
        all_ohlcv = []
        fetch_limit = 200 

        while since < self.exchange.milliseconds():
            try:
                ohlcv = self.exchange.fetch_ohlcv(symbol, timeframe, since, fetch_limit)
                if not ohlcv: break
                all_ohlcv.extend(ohlcv)
                # Bitgets since-Parameter ist EXKLUSIV (liefert nur timestamp > since).
                # +timeframe_duration_in_ms trifft exakt den Timestamp der naechsten
                # Kerze und ueberspringt sie dadurch -- gleicher Bug wie in
                # dbot/dnabot/knnbot/oraclebot (siehe bugfix_exchange_pagination),
                # hier gefixt auf +1ms.
                since = ohlcv[-1][0] + 1
                time.sleep(self.exchange.rateLimit / 1000)
            except ccxt.RateLimitExceeded as e:
                logger.warning(f"Rate limit exceeded: {e}. Waiting...")
                time.sleep(5)
            except Exception as e:
                logger.error(f"Error fetching OHLCV chunk for {symbol}: {e}")
                time.sleep(1)
                break

        if not all_ohlcv:
            logger.warning(f"No OHLCV data fetched for {symbol} ({timeframe}).")
            return pd.DataFrame()

        df = pd.DataFrame(all_ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        df['timestamp'] = pd.to_datetime(df['timestamp'], unit='ms', utc=True)
        df.set_index('timestamp', inplace=True)
        df.sort_index(inplace=True)
        df = df[~df.index.duplicated(keep='last')]

        if len(df) > limit:
            df = df.iloc[-limit:]

        return df


    def fetch_historical_ohlcv(self, symbol, timeframe, start_date_str, end_date_str):
        if not self.markets: return pd.DataFrame() 
        if not self.exchange.has['fetchOHLCV']:
            raise ccxt.NotSupported("fetchOHLCV not supported by the exchange.")

        start_ts = int(self.exchange.parse8601(start_date_str + 'T00:00:00Z'))
        end_ts = int(self.exchange.parse8601(end_date_str + 'T23:59:59Z'))
        timeframe_duration_in_ms = self.exchange.parse_timeframe(timeframe) * 1000
        all_ohlcv = []
        fetch_limit = 200
        current_ts = start_ts
        logger.info(f"Starte historischen Download für {symbol} ({timeframe}) von {start_date_str} bis {end_date_str}")

        # Schutz gegen Endlosschleife (uebernommen von titanbot/exchange.py):
        # bei dauerhaftem Fehler auf demselben current_ts (z.B. Exchange lehnt
        # den Chunk wiederholt ab) nach max_retries abbrechen statt ewig zu
        # retrien. Zaehler wird bei jedem erfolgreichen Chunk zurueckgesetzt.
        max_retries = 5
        retries = 0

        while current_ts < end_ts and retries < max_retries:
            try:
                ohlcv = self.exchange.fetch_ohlcv(symbol, timeframe, current_ts, fetch_limit)
                if not ohlcv: break
                ohlcv = [candle for candle in ohlcv if candle[0] <= end_ts]
                if not ohlcv: break
                all_ohlcv.extend(ohlcv)
                last_ts = ohlcv[-1][0]
                if last_ts >= current_ts:
                    # Gleicher Off-by-one wie oben in fetch_recent_ohlcv (siehe
                    # bugfix_exchange_pagination/bugfix_periodic_91day_gap_historical_ohlcv):
                    # +timeframe_duration_in_ms ueberspringt die naechste Kerze, weil
                    # Bitgets since exklusiv ist. Fix: +1ms.
                    current_ts = last_ts + 1
                else:
                    logger.warning("WARNUNG: Kein Zeitfortschritt beim Datenabruf, breche ab.")
                    break
                retries = 0
                last_date = pd.to_datetime(ohlcv[-1][0], unit='ms', utc=True).strftime('%Y-%m-%d')
                logger.debug(f"Daten bis {last_date} heruntergeladen...")
                time.sleep(self.exchange.rateLimit / 1000)
            except ccxt.RateLimitExceeded as e:
                retries += 1
                logger.warning(f"Rate limit exceeded during historical fetch: {e}. Versuch {retries}/{max_retries}. Waiting...")
                time.sleep(10)
            except Exception as e:
                retries += 1
                logger.error(f"Error fetching historical OHLCV chunk ({retries}/{max_retries}): {e}")
                time.sleep(5)

        if retries >= max_retries:
            logger.error(
                f"Abbruch: {max_retries}x hintereinander fehlgeschlagen bei current_ts={current_ts} "
                f"({pd.to_datetime(current_ts, unit='ms', utc=True)}). Gebe bisher geladene Daten zurück (falls vorhanden)."
            )

        if not all_ohlcv:
            logger.warning(f"Keine historischen OHLCV-Daten für {symbol} im Zeitraum gefunden.")
            return pd.DataFrame()

        # Laut statt still: endet der Download deutlich vor dem angefragten Ende,
        # ist die Historie unvollstaendig (2026-09-30: ccxt-4.3.5-Endpoint-Bug lieferte
        # still nur 59% der 1h-Kerzen, alle 1h-Optimierungen liefen auf Teildaten).
        _last_ts = all_ohlcv[-1][0]
        _now_ms = self.exchange.milliseconds()
        if _last_ts < min(end_ts, _now_ms) - 3 * timeframe_duration_in_ms:
            logger.error(
                f"UNVOLLSTAENDIGE HISTORIE {symbol} ({timeframe}): Daten enden "
                f"{pd.to_datetime(_last_ts, unit='ms', utc=True)}, angefragt bis {end_date_str}. "
                f"Ergebnisse auf diesen Daten sind nicht aussagekraeftig.")

        df = pd.DataFrame(all_ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        df['timestamp'] = pd.to_datetime(df['timestamp'], unit='ms', utc=True)
        df.set_index('timestamp', inplace=True)
        df.sort_index(inplace=True)
        df = df[~df.index.duplicated(keep='last')]
        df = df[(df.index >= pd.to_datetime(start_date_str, utc=True)) & (df.index <= pd.to_datetime(end_date_str + 'T23:59:59Z', utc=True))]

        logger.info(f"Daten geladen: {symbol} ({timeframe}) | {start_date_str} → {end_date_str} | {len(df)} Kerzen")
        return df

    # --- Getter Methoden ---
    def fetch_ticker(self, symbol):
        if not self.markets: return None 
        try:
            return self.exchange.fetch_ticker(symbol)
        except Exception as e:
            logger.error(f"Fehler beim Abrufen des Tickers für {symbol}: {e}")
            raise e

    def fetch_min_amount_tradable(self, symbol: str) -> float:
        if not self.markets: return 0.0 
        try:
            if symbol not in self.markets:
                logger.warning(f"Markt {symbol} nicht gefunden. Lade erneut...")
                self.markets = self.exchange.load_markets()
                if symbol not in self.markets:
                    logger.error(f"Markt {symbol} konnte auch nach erneutem Laden nicht gefunden werden.")
                    return 0.0

            min_amount = self.markets[symbol].get('limits', {}).get('amount', {}).get('min')
            if min_amount is None:
                logger.warning(f"Minimale Handelsmenge für {symbol} nicht gefunden. Verwende Fallback 0.0")
                return 0.0
            return float(min_amount)
        except Exception as e:
            logger.error(f"Fehler beim Abrufen der minimalen Handelsmenge für {symbol}: {e}")
            return 0.0


    def amount_to_precision(self, symbol: str, amount: float) -> str:
        if not self.markets: return str(amount) 
        try:
            return self.exchange.amount_to_precision(symbol, amount)
        except Exception as e:
            logger.error(f"Fehler beim Konvertieren der Menge {amount} für {symbol}: {e}")
            return str(amount)


    def price_to_precision(self, symbol: str, price: float) -> str:
        if not self.markets: return str(price) 
        try:
            return self.exchange.price_to_precision(symbol, price)
        except Exception as e:
            logger.error(f"Fehler beim Konvertieren des Preises {price} für {symbol}: {e}")
            return str(price)

    def fetch_balance_usdt(self):
        if not self.markets: return 0.0
        try:
            params = {'marginCoin': 'USDT', 'productType': 'USDT-FUTURES'} # productType hinzugefügt
            balance = self.exchange.fetch_balance(params=params)
            usdt_balance = 0.0

            # Verschiedene Strukturen prüfen
            if 'USDT' in balance and 'free' in balance['USDT'] and balance['USDT']['free'] is not None:
                 usdt_balance = float(balance['USDT']['free'])
            elif 'info' in balance and isinstance(balance['info'], list):
                for asset_info in balance['info']:
                    if asset_info.get('marginCoin') == 'USDT':
                        usdt_balance = float(asset_info.get('available', 0.0))
                        break
            elif 'info' in balance and isinstance(balance['info'], dict) and 'USDT' in balance['info']:
                 usdt_balance = float(balance['info']['USDT'].get('available', 0.0))
            
            # Fallback auf 'equity' wenn 'available' fehlt (kann bei Unified Accounts vorkommen)
            if usdt_balance == 0.0 and 'info' in balance and isinstance(balance['info'], list):
                 for asset_info in balance['info']:
                    if asset_info.get('marginCoin') == 'USDT' and 'equity' in asset_info:
                        usdt_balance = float(asset_info.get('equity', 0.0))
                        logger.debug("Verwende 'equity' als Fallback für Kontostand.")
                        break

            # Fallback auf total, wenn free/available/equity nicht gefunden
            if usdt_balance == 0.0 and 'total' in balance and 'USDT' in balance['total']:
                usdt_balance = float(balance['total']['USDT'])
                logger.debug("Verwende 'total' als Fallback für Kontostand.")

            logger.info(f"Verfügbares USDT-Guthaben: {usdt_balance:.2f}")
            return usdt_balance

        except ccxt.AuthenticationError as e:
            logger.critical(f"Authentifizierungsfehler beim Abrufen des Kontostands: {e}. API-Keys prüfen!")
            return 0.0
        except Exception as e:
            logger.error(f"Fehler beim Abrufen des Kontostands: {e}", exc_info=True)
            return 0.0

    # --- Order & Positions Management Methoden ---

    def fetch_order(self, id: str, symbol: str):
        if not self.markets: return None
        try:
            params = {'productType': 'USDT-FUTURES'}
            return self.exchange.fetch_order(id, symbol, params=params)
        except ccxt.OrderNotFound:
            logger.warning(f"Order {id} für {symbol} nicht gefunden.")
            return None
        except Exception as e:
            logger.error(f"Fehler beim Abrufen von Order {id} für {symbol}: {e}")
            raise e

    def fetch_open_orders(self, symbol: str):
        if not self.markets: return []
        try:
            params = {'stop': False, 'productType': 'USDT-FUTURES'}
            return self.exchange.fetch_open_orders(symbol, params=params)
        except Exception as e:
            logger.error(f"Fehler beim Abrufen offener Orders für {symbol}: {e}")
            return []

    def fetch_open_trigger_orders(self, symbol: str):
        if not self.markets: return []
        try:
            params = {'stop': True, 'productType': 'USDT-FUTURES'}
            return self.exchange.fetch_open_orders(symbol, params=params)
        except Exception as e:
            logger.error(f"Fehler beim Abrufen offener Trigger-Orders für {symbol}: {e}")
            return []

    def fetch_position_tpsl_orders(self, symbol: str):
        """Separate Bitget-Order-Kategorie ("Position TP/SL", planType='profit_loss'/
        'loss_plan'/'profit_plan') -- taucht NICHT in fetch_open_trigger_orders()
        auf (das nutzt implizit nur planType='normal_plan'). Live beobachtet
        2026-09-06: ein manuell ueber Bitgets "TP/SL"-Tab gesetzter Stop war fuer
        fetch_open_trigger_orders() komplett unsichtbar -- fuer den Naked-Position-
        Check (siehe check_naked_position() in trade_manager.py) muss diese
        Kategorie SEPARAT abgefragt werden, sonst zaehlt ein vom User manuell
        gesetzter Schutz faelschlich als "keine SL vorhanden"."""
        if not self.markets: return []
        try:
            params = {'stop': True, 'planType': 'profit_loss', 'productType': 'USDT-FUTURES'}
            return self.exchange.fetch_open_orders(symbol, params=params)
        except Exception as e:
            logger.error(f"Fehler beim Abrufen von Position-TP/SL-Orders für {symbol}: {e}")
            return []

    def fetch_position_tpsl_history(self, symbol: str, since_ms: int = None):
        """{orderId: planStatus} der Position-TP/SL-Kategorie (u.a. an Entries
        gehaengte Band-SLs, planType 'loss_plan'). planStatus z.B. 'executed'
        (ausgeloest) oder 'cancelled'."""
        return self.fetch_plan_history_status(symbol, 'profit_loss', since_ms)

    def fetch_plan_history_status(self, symbol: str, plan_type: str = 'normal_plan', since_ms: int = None):
        """{orderId: planStatus} der Plan-Order-Historie (roher Bitget-Endpoint).
        ccxt 4.3.5 fetchClosedOrders(params={'stop': True}) liefert fuer Bitget-Perps
        IMMER eine leere Liste (live geprueft 2026-10-03, DOGE/MOVR) -- TP-/SL-
        Ausloesungen waren darueber nie erkennbar."""
        if not self.markets: return {}
        try:
            req = {'symbol': self.exchange.market(symbol)['id'], 'productType': 'USDT-FUTURES',
                   'planType': plan_type, 'limit': '100'}
            if since_ms:
                req['startTime'] = str(int(since_ms))
            resp = self.exchange.privateMixGetV2MixOrderOrdersPlanHistory(req)
            rows = (resp.get('data') or {}).get('entrustedList') or []
            return {str(o.get('orderId')): o.get('planStatus') for o in rows}
        except Exception as e:
            logger.error(f"Fehler beim Abrufen der Plan-Historie ({plan_type}) für {symbol}: {e}")
            return {}

    def fetch_closed_trigger_orders(self, symbol: str, limit: int = 20):
        if not self.markets: return []
        try:
            closed_triggers = []
            params = {'stop': True, 'productType': 'USDT-FUTURES'} 
            if self.exchange.has['fetchOrders']:
                all_orders = self.exchange.fetchOrders(symbol, limit=limit*3, params=params)
                closed_triggers = [o for o in all_orders if o.get('stopPrice') is not None and o.get('status') in ['closed', 'canceled']]
            else:
                 logger.warning("fetchOrders wird nicht unterstützt, um geschlossene Trigger zu prüfen.")
                 return []

            closed_triggers.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
            return closed_triggers[:limit]
        except Exception as e:
            logger.error(f"Fehler beim Abrufen geschlossener Trigger-Orders für {symbol}: {e}")
            return []


    def fetch_closed_positions_history(self, since_ms: int, limit: int = 100):
        """Holt ALLE geschlossenen Positionen (realisierter PnL, Entry/Exit,
        Fees, Funding) seit `since_ms` -- ueber alle Symbole des Accounts,
        nicht auf eines beschraenkt. Paginiert per Bitgets 'endId'-Cursor
        (idLessThan), bis keine weiteren Eintraege mehr zurueckkommen oder
        der since_ms-Zeitraum unterschritten wird. Live verifiziert
        2026-09-22 (siehe [[research_ltbbot_live_vs_backtest_2026_09]]) --
        Endpoint: privateMixGetV2MixPositionHistoryPosition."""
        if not self.markets: return []
        all_positions = []
        cursor = None
        try:
            while True:
                params = {'productType': 'USDT-FUTURES', 'limit': limit}
                if cursor:
                    params['idLessThan'] = cursor
                resp = self.exchange.privateMixGetV2MixPositionHistoryPosition(params)
                data = resp.get('data', {}) or {}
                page = data.get('list', []) or []
                if not page:
                    break
                stop = False
                for p in page:
                    if int(p.get('ctime', 0)) < since_ms:
                        stop = True
                        continue
                    all_positions.append(p)
                if stop or len(page) < limit:
                    break
                end_id = data.get('endId')
                if not end_id or end_id == cursor:
                    break
                cursor = end_id
        except Exception as e:
            logger.error(f"Fehler beim Abrufen der Positions-Historie: {e}")
        return all_positions


    def cancel_order(self, id: str, symbol: str):
        if not self.markets: return None
        try:
            params = {'stop': False, 'productType': 'USDT-FUTURES'}
            return self.exchange.cancel_order(id, symbol, params=params)
        except ccxt.OrderNotFound:
            logger.debug(f"Normale Order {id} für {symbol} beim Stornieren nicht gefunden.")
            return None
        except Exception as e:
            logger.error(f"Fehler beim Stornieren der normalen Order {id} für {symbol}: {e}")
            raise e


    def cancel_trigger_order(self, id: str, symbol: str):
        if not self.markets: return None
        try:
            params = {'stop': True, 'productType': 'USDT-FUTURES'}
            return self.exchange.cancel_order(id, symbol, params=params)
        except ccxt.OrderNotFound:
            logger.debug(f"Trigger Order {id} für {symbol} beim Stornieren nicht gefunden.")
            return None
        except Exception as e:
            logger.error(f"Fehler beim Stornieren der Trigger Order {id} für {symbol}: {e}")
            raise e
            
    def cancel_all_orders_for_symbol(self, symbol):
        """Storniert alle offenen Orders (normal und trigger) für ein Symbol."""
        if not self.markets: return 0
        cancelled_count = 0

        # 1. Normale Orders stornieren (stop: False)
        try:
            logger.info(f"Sende Befehl 'cancelAllOrders' (Normal) für {symbol}...")
            self.exchange.cancel_all_orders(symbol, params={'productType': 'USDT-FUTURES', 'stop': False})
            cancelled_count += 1
            time.sleep(0.5) 
        except ccxt.ExchangeError as e:
            if 'Order not found' in str(e) or 'no order to cancel' in str(e).lower() or '22001' in str(e):
                logger.info("Keine normalen Orders zum Stornieren gefunden.")
            else:
                logger.error(f"Fehler beim Stornieren normaler Orders: {e}")
        except Exception as e:
            logger.error(f"Unerwarteter Fehler beim Stornieren normaler Orders: {e}")

        # 2. Trigger Orders stornieren (stop: True)
        try:
            logger.info(f"Sende Befehl 'cancelAllOrders' (Trigger/Stop) für {symbol}...")
            self.exchange.cancel_all_orders(symbol, params={'productType': 'USDT-FUTURES', 'stop': True})
            cancelled_count += 1
            time.sleep(0.5)
        except ccxt.ExchangeError as e:
            if 'Order not found' in str(e) or 'no order to cancel' in str(e).lower() or '22001' in str(e):
                logger.info("Keine Trigger-Orders zum Stornieren gefunden.")
            else:
                logger.error(f"Fehler beim Stornieren von Trigger-Orders: {e}")
        except Exception as e:
            logger.error(f"Unerwarteter Fehler beim Stornieren von Trigger-Orders: {e}")

        return cancelled_count


    def cancel_stale_entry_orders(self, keep_symbols):
        """Kontoweit: Entry-Trigger (normal_plan, tradeSide 'open') auf Symbolen stornieren, die NICHT
        in keep_symbols (active_strategies) stehen. Nach einem Portfolio-/Release-Wechsel laeuft fuer
        diese Symbole kein Prozess mehr, der ihre Kauf-Orders je Zyklus storniert -- sie blieben liegen
        und wurden spaeter gefuellt (API3/VET/XLM 2026-10-07/08). TP/SL (tradeSide 'close') bleiben.
        Rueckgabe: Liste (symbol, orderId) der stornierten Orders."""
        if not self.markets: return []
        by_id = {m.get('id'): s for s, m in self.markets.items() if m.get('swap')}
        # Bitget liefert hoechstens 100 Orders je Seite, die neuesten zuerst. Ohne Blaettern blieben genau
        # die alten Orders unsichtbar (ICP 16.-25.12.2026 bei 162 offenen Orders).
        orders, nach = {}, None
        for _ in range(30):
            params = {'productType': 'USDT-FUTURES', 'planType': 'normal_plan', 'limit': '100'}
            if nach:
                params['idLessThan'] = nach
            data = self.exchange.privateMixGetV2MixOrderOrdersPlanPending(params).get('data') or {}
            seite = data.get('entrustedList') or []
            neu = [o for o in seite if o['orderId'] not in orders]
            orders.update((o['orderId'], o) for o in neu)
            if len(seite) < 100 or not neu:
                break
            nach = data.get('endId') or seite[-1]['orderId']
        cancelled = []
        for o in orders.values():
            sym = by_id.get(o.get('symbol'))
            if o.get('tradeSide') != 'open' or not sym or sym in keep_symbols:
                continue
            self.cancel_trigger_order(o['orderId'], sym)
            cancelled.append((sym, o['orderId']))
        return cancelled

    def fetch_all_open_positions(self):
        """
        Kontoweiter Positions-Fetch OHNE Symbol-Filter -- fuer die Housekeeper-
        Reconciliation in master_runner.py (siehe Kommentar dort): findet auch
        Positionen zu Symbolen, die gerade NICHT in active_strategies stehen
        (z.B. weil der Auto-Optimizer sie diese Woche entfernt hat), damit die
        fuer sie noch aktiven SL/TP-Trigger nicht zu Ghost-Orders werden.
        """
        if not self.markets: return []
        try:
            params = {'productType': 'USDT-FUTURES', 'marginCoin': 'USDT'}
            positions = self.exchange.fetch_positions(params=params)
            open_positions = []
            for p in positions:
                try:
                    size_key = 'contracts' if 'contracts' in p else 'contractSize'
                    contracts_str = p.get(size_key)
                    if contracts_str is not None and abs(float(contracts_str)) > 1e-9:
                        open_positions.append(p)
                except (ValueError, TypeError, KeyError):
                    continue
            return open_positions
        except Exception as e:
            logger.error(f"Fehler beim kontoweiten Abrufen offener Positionen: {e}", exc_info=True)
            return []

    def fetch_open_positions(self, symbol):
        if not self.markets: return []
        try:
            params = {'productType': 'USDT-FUTURES', 'marginCoin': 'USDT'}
            positions = self.exchange.fetch_positions([symbol], params=params)
            open_positions = []
            for p in positions:
                 try:
                     size_key = 'contracts' if 'contracts' in p else 'contractSize'
                     contracts_str = p.get(size_key)
                     if contracts_str is not None and abs(float(contracts_str)) > 1e-9:
                          open_positions.append(p)
                     elif p.get('initialMargin', 0) > 0 or p.get('maintMargin', 0) > 0:
                         if contracts_str is None or abs(float(contracts_str)) <= 1e-9 :
                              logger.warning(f"Position für {symbol} hat Margin > 0 aber Size ≈ 0. Betrachte sie als offen. Details: {p}")
                         open_positions.append(p)
                 except (ValueError, TypeError, KeyError) as e:
                     logger.warning(f"Konnte Positionsgröße nicht prüfen: {e}. Positionsdaten: {p}")
                     continue
            return open_positions
        except Exception as e:
            logger.error(f"Fehler beim Abrufen offener Positionen für {symbol}: {e}", exc_info=True)
            return []


    def close_position(self, symbol: str, side: Optional[str] = None):
        if not self.markets: return None
        try:
            position_list = self.fetch_open_positions(symbol)
            if not position_list:
                logger.warning(f"Keine offene Position zum Schließen für {symbol} gefunden.")
                return None
            position = position_list[0]
            close_side = 'sell' if position['side'] == 'long' else 'buy'
            size_key = 'contracts' if 'contracts' in position else 'contractSize'
            amount = position.get(size_key)
            if amount is None:
                 logger.error(f"Konnte Positionsgröße ('{size_key}') nicht aus Positionsdaten lesen: {position}")
                 return None
            logger.info(f"Schließe {position['side']} Position für {symbol} mit Market Order (Menge: {amount}).")
            return self.place_market_order(symbol, close_side, float(amount), reduce=True)
        except Exception as e:
            logger.error(f"Fehler beim Schließen der Position für {symbol}: {e}")
            raise e


    def set_margin_mode(self, symbol, margin_mode='isolated'):
        if not self.markets: return
        margin_mode_lower = margin_mode.lower()
        if margin_mode_lower not in ['isolated', 'cross']:
            logger.error(f"Ungültiger Margin-Modus: {margin_mode}.")
            return
        try:
            params={'productType': 'USDT-FUTURES', 'marginCoin': 'USDT'}
            self.exchange.set_margin_mode(margin_mode_lower, symbol, params=params)
            logger.info(f"Margin-Modus für {symbol} auf '{margin_mode_lower}' gesetzt.")
        except ccxt.ExchangeError as e:
            if 'Margin mode is the same' in str(e) or 'margin mode is not changed' in str(e).lower() or '40051' in str(e):
                logger.debug(f"Margin-Modus für {symbol} ist bereits '{margin_mode_lower}'.")
            else:
                logger.error(f"Fehler beim Setzen des Margin-Modus für {symbol}: {e}")
        except Exception as e:
            logger.error(f"Unerwarteter Fehler beim Setzen des Margin-Modus für {symbol}: {e}")

    def set_leverage(self, symbol, leverage, margin_mode='isolated'):
        """Hebel fuer BEIDE Seiten. Bitget setzt bei jedem set-leverage-Aufruf Long UND Short auf denselben Wert,
        holdSide wird ignoriert (live geprueft 2026-11-07: 'long' 7 -> Antwort long 7/short 7, danach 'short' 2 ->
        2/2). Einen eigenen Short-Hebel waehlt deshalb der Aufrufer je Zyklus (trade_manager.cycle_leverage)."""
        if not self.markets: return
        try:
            leverage = int(leverage)
            short_lev = leverage
            params = {'productType': 'USDT-FUTURES', 'marginCoin': 'USDT'}

            if margin_mode.lower() == 'isolated':
                params_long = {**params, 'holdSide': 'long'}
                self.exchange.set_leverage(leverage, symbol, params=params_long)
                logger.debug(f"Isolated Leverage für {symbol} (Long) auf {leverage}x gesetzt.")
                time.sleep(0.2)
                params_short = {**params, 'holdSide': 'short'}
                self.exchange.set_leverage(short_lev, symbol, params=params_short)
                logger.debug(f"Isolated Leverage für {symbol} (Short) auf {short_lev}x gesetzt.")
            else: 
                self.exchange.set_leverage(leverage, symbol, params=params)
                logger.debug(f"Cross Leverage für {symbol} auf {leverage}x gesetzt.")
            logger.info(f"Hebel für {symbol} ({margin_mode}) auf {leverage}x gesetzt.")
        except ccxt.ExchangeError as e:
            if 'Leverage not changed' in str(e) or 'leverage is not modified' in str(e).lower() or '40052' in str(e):
                logger.debug(f"Hebel für {symbol} ist bereits {leverage}x.")
            else:
                logger.error(f"Fehler beim Setzen des Hebels für {symbol}: {e}")
        except Exception as e:
            logger.error(f"Unerwarteter Fehler beim Setzen des Hebels für {symbol}: {e}")

    # --- Order Platzierungs Methoden ---

    def place_market_order(self, symbol: str, side: str, amount: float, reduce: bool = False, params={}):
        if not self.markets: return None
        try:
            order_params = {'reduceOnly': reduce, **params} 
            if 'productType' not in order_params: # Sicherstellen, dass productType gesetzt ist
                order_params['productType'] = 'USDT-FUTURES'
            amount_str = self.amount_to_precision(symbol, amount)
            logger.info(f"Platziere Market Order: {side.upper()} {amount_str} {symbol} (Params: {order_params})")
            return self.exchange.create_order(symbol, 'market', side, float(amount_str), params=order_params)
        except ccxt.InsufficientFunds as e:
            logger.error(f"Nicht genügend Guthaben für Market Order {side} {amount} {symbol}: {e}")
            raise e
        except Exception as e:
            logger.error(f"Fehler beim Platzieren der Market Order für {symbol}: {e}", exc_info=True)
            raise e

    def place_limit_order(self, symbol: str, side: str, amount: float, price: float, reduce: bool = False, params={}):
        if not self.markets: return None
        try:
            order_params = {'reduceOnly': reduce, **params}
            if 'productType' not in order_params:
                order_params['productType'] = 'USDT-FUTURES'
            amount_str = self.amount_to_precision(symbol, amount)
            price_str = self.price_to_precision(symbol, price)
            logger.info(f"Platziere Limit Order: {side.upper()} {amount_str} {symbol} @ {price_str} (Params: {order_params})")
            return self.exchange.create_order(symbol, 'limit', side, float(amount_str), float(price_str), params=order_params)
        except Exception as e:
            logger.error(f"Fehler beim Platzieren der Limit Order für {symbol}: {e}", exc_info=True)
            raise e

    # =========================================================================
    # HIER IST DIE KORREKTUR FÜR TRIGGER MARKET ORDERS (TP/SL)
    # WIR KOPIEREN DIE LOGIK VON JAEGERBOT/TITANBOT
    # =========================================================================
    def place_trigger_market_order(self, symbol: str, side: str, amount: float, trigger_price: float, reduce: bool = False, params={}):
        """Platziert eine Trigger-Market Order (Stop Market oder Take Profit Market)."""
        if not self.markets: return None
        try:
            amount_str = self.amount_to_precision(symbol, amount)
            trigger_price_str = self.price_to_precision(symbol, trigger_price)

            # *** KORREKTUR: Vereinfachte Params, basierend auf JaegerBot/TitanBot ***
            # Wir übergeben NUR 'triggerPrice' und 'reduceOnly'. 
            # ccxt wandelt 'triggerPrice' intern in 'stopPrice' um.
            # KEIN 'planType' oder 'triggerType' hier!
            order_params = {
                'triggerPrice': trigger_price_str,
                'reduceOnly': reduce,
                **params # Fügt zusätzliche Params hinzu, z.B. productType falls nötig
            }
            
            # Stelle sicher, dass productType für Bitget vorhanden ist
            if 'productType' not in order_params:
                 order_params['productType'] = 'USDT-FUTURES'

            logger.info(f"Platziere Trigger Market Order: {side.upper()} {amount_str} {symbol}, Params: {order_params}")
            order = self.exchange.create_order(symbol, 'market', side, float(amount_str), params=order_params)
            return order

        except ccxt.ExchangeError as e:
            logger.error(f"Börsenfehler beim Platzieren der Trigger Market Order für {symbol}: {e}", exc_info=True)
            raise e
        except Exception as e:
            logger.error(f"Allgemeiner Fehler beim Platzieren der Trigger Market Order für {symbol}: {e}", exc_info=True)
            raise e

    # =========================================================================
    # HIER IST DIE KORREKTUR FÜR TRIGGER LIMIT ORDERS (ENTRY)
    # =========================================================================
    def place_trigger_limit_order(self, symbol: str, side: str, amount: float, trigger_price: float, price: float, reduce: bool = False, params={},
                                  stop_loss_price: float = None):
        """Platziert eine Trigger-Limit Order.

        stop_loss_price: an die Entry-Order GEHAENGTER Stop-Loss (Bitget
        stopLossTriggerPrice). Bitget legt ihn erst beim Fill als 'loss_plan'
        (Kategorie profit_loss) ueber genau die gefuellte Menge an -- vorher
        existiert er nicht und kann daher nicht ins Leere zuenden. Live
        verifiziert 2026-10-03 (DOGE, ccxt 4.3.5, hedge_mode)."""
        if not self.markets: return None
        try:
            amount_str = self.amount_to_precision(symbol, amount)
            trigger_price_str = self.price_to_precision(symbol, trigger_price)
            price_str = self.price_to_precision(symbol, price) # Limit Preis nach Trigger

            # *** KORREKTUR: Dieselbe vereinfachte Logik ***
            # Wir übergeben NUR 'triggerPrice' und 'reduceOnly'.
            # Der Unterschied ist, dass der 'type' in create_order 'limit' ist.
            order_params = {
                'triggerPrice': trigger_price_str,
                'reduceOnly': reduce,
                **params
            }
            if stop_loss_price is not None:
                order_params['stopLossTriggerPrice'] = self.price_to_precision(symbol, stop_loss_price)
                order_params['stopLossTriggerType'] = 'mark_price'

            if 'productType' not in order_params:
                 order_params['productType'] = 'USDT-FUTURES'

            logger.info(f"Platziere Trigger Limit Order: {side.upper()} {amount_str} {symbol}, Params: {order_params}, Limit: {price_str}")
            order = self.exchange.create_order(symbol, 'limit', side, float(amount_str), float(price_str), params=order_params)
            return order
        except Exception as e:
            logger.error(f"Fehler beim Platzieren der Trigger Limit Order für {symbol}: {e}", exc_info=True)
            raise e

    # --- Implizite Methoden (Trailing Stop) ---
    # Diese Funktion wird vom ltbtbot nicht verwendet, aber wir lassen sie drin,
    # da sie im Original-Code war (und von Jaeger/Titan kopiert wurde).
    def place_trailing_stop_order(self, symbol, side, amount, activation_price, callback_rate_decimal, params={}):
        if not self.markets: return None
        try:
            market_id = self.exchange.market(symbol)['id']
            margin_coin = 'USDT'

            if side.lower() == 'sell': api_side = 'close_long'
            elif side.lower() == 'buy': api_side = 'close_short'
            else: raise ValueError(f"Ungültiger 'side' für Trailing Stop: {side}")

            api_callback_rate_str = str(callback_rate_decimal * 100.0)

            # Diese Params SIND korrekt für TSL (planType='trailing_stop')
            api_params = {
                'symbol': market_id,
                'marginCoin': margin_coin,
                'planType': 'trailing_stop', 
                'side': api_side,
                'size': str(self.amount_to_precision(symbol, amount)),
                'triggerPrice': str(self.price_to_precision(symbol, activation_price)), 
                'rangeRate': api_callback_rate_str, 
                **params
            }

            logger.info(f"Sende impliziten TSL-Aufruf: private_mix_post_plan_place_plan mit Params: {api_params}")
            response = self.exchange.private_mix_post_plan_place_plan(api_params)
            logger.info(f"TSL-Antwort von Bitget API: {response}")
            return response
        except AttributeError as e:
            logger.error(f"Implizite Methode für Trailing Stop nicht gefunden: {e}")
            raise ccxt.NotSupported("Trailing Stop via impliziter Methode nicht verfügbar.")
        except Exception as e:
            logger.error(f"Kritischer Fehler beim Aufruf der impliziten TSL-Methode: {e}", exc_info=True)
            raise e


def drop_incomplete_last_candle(df: pd.DataFrame) -> pd.DataFrame:
    """
    Entfernt die letzte Kerze, falls sie zum Abrufzeitpunkt noch nicht abgeschlossen ist.
    Bitget liefert bei fetch_recent_ohlcv() die gerade laufende Kerze live mit. Der Live-
    Cron laeuft alle 15 Min, deutlich oefter als die 6h-Strategie-Kerze -- ohne diesen Fix
    berechnet calculate_indicators_and_signals() die Envelope-Baender teils auf einer noch
    wandernden Kerze statt der letzten abgeschlossenen. Trade-Level-Rekonstruktion der 14
    echten Live-Trades (2026-08-25, siehe ltbbot/WALKFORWARD_AUDIT_2026-08.md Abschnitt 2c)
    bestaetigte das fuer Trades mit spuerbarer Intracandle-Bewegung (>=2%) sehr klar (bester
    simulierter Live-Tick traf den echten Fill-Preis auf 0.01-0.06% genau, die fixe
    Referenz auf 1-3% daneben).

    Kerzendauer wird aus dem Abstand der letzten zwei Zeilen abgeleitet (kein Timeframe-
    String-Parsing noetig) -- dadurch automatisch ein No-Op fuer historische Backtest-/
    Analyse-Dataframes, die ohnehin nur abgeschlossene Kerzen enthalten (gleiches Muster
    wie bugfix-dnabot-incomplete-candle-signal, 2026-08-25).
    """
    if df is None or len(df) < 2:
        return df
    candle_interval = df.index[-1] - df.index[-2]
    now = pd.Timestamp.now(tz='UTC')
    if now < df.index[-1] + candle_interval:
        return df.iloc[:-1]
    return df


class PapierExchange(Exchange):
    """Papier-Zwilling (settings.json "echtgeld": {"aktiv": true, "zwilling": true}): gleiche Schnittstelle wie
    Exchange, Kerzen/Kurse/Maerkte oeffentlich von Bitget, Buchung in artifacts/papier (utils/papier_boerse.py:
    Konto + Orderbuch, Trigger-Limit-Einstiege mit angehaengtem SL ('loss_plan'), TP-Trigger, Trailing, abgerechnet
    ueber 1m-Kerzen). Es geht nie eine Order an Bitget -- kein Schluessel noetig.
    Der trade_manager fragt an einigen Stellen das ccxt-Objekt direkt ab (exchange.exchange.fetch_positions /
    fetchClosedOrders / fetchOrders) -- diese drei Methoden liefern hier ebenfalls Papierdaten."""
    papier = True

    _signiert = False       # nur oeffentliche Abfragen, kein Uhr-Offset noetig
    MAERKTE_GUELTIG_S = 6 * 3600

    def __init__(self, ordner, start, name='Zwilling'):
        self._maerkte_ordner = os.path.abspath(ordner)
        super().__init__({'name': name})
        from ltbbot.utils.papier_boerse import PapierBoerse
        self.boerse = PapierBoerse(ordner, start, self.exchange)
        self.exchange.fetch_positions = self._ccxt_positionen
        self.exchange.fetchClosedOrders = lambda symbol=None, since=None, limit=None, params={}: \
            self._ccxt_erledigt(symbol, limit)
        self.exchange.fetchOrders = lambda symbol=None, since=None, limit=None, params={}: \
            self._ccxt_erledigt(symbol, limit)

    def _maerkte_laden(self):
        """Maerkte aus einem gemeinsamen Zwischenspeicher (6 h): jeder Strategie-Prozess des Zwillings luede sonst
        ~3 s lang alle Bitget-Maerkte neu (~70 Prozesse je Runde = ~3,5 min, Runde dauerte >15 min, 2026-12-09)."""
        import json
        pfad = os.path.join(self._maerkte_ordner, 'maerkte_cache.json')
        try:
            if time.time() - os.path.getmtime(pfad) < self.MAERKTE_GUELTIG_S:
                with open(pfad, encoding='utf-8') as f:
                    gespeichert = json.load(f)
                if gespeichert:
                    return self.exchange.set_markets(gespeichert)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.info(f"Maerkte-Zwischenspeicher nicht nutzbar ({type(e).__name__}) -- lade neu.")
        maerkte = self.exchange.load_markets()
        try:
            os.makedirs(self._maerkte_ordner, exist_ok=True)
            tmp = f"{pfad}.{os.getpid()}.tmp"
            with open(tmp, 'w', encoding='utf-8') as f:
                # nur Perpetual-Swaps (alles, was der Bot handelt) -- haelt den Speicher klein und schnell
                json.dump({k: v for k, v in maerkte.items() if v.get('swap')}, f, separators=(',', ':'), default=str)
            os.replace(tmp, pfad)
        except (OSError, TypeError, ValueError) as e:
            logger.info(f"Maerkte-Zwischenspeicher nicht geschrieben: {e}")
        return maerkte

    # --- Hilfen
    def _menge(self, symbol, amount):
        return float(self.exchange.amount_to_precision(symbol, amount))

    def _preis(self, symbol, price):
        return float(self.exchange.price_to_precision(symbol, price))

    @staticmethod
    def _sl_kategorie(x):
        return x.get('plan') in ('loss_plan', 'profit_plan', 'pos_loss', 'pos_profit')

    def _ccxt_positionen(self, symbols=None, params={}):
        # Mit Symbolen nur diese abrechnen: die Position eines Symbols haengt nur von dessen Orders ab. Vorher rechnete
        # jede Einzelabfrage alle ~52 Symbole ab (je ein Bitget-Kerzenabruf), 8-10x je Strategie-Lauf (2026-12-19).
        # boerse.positionen(symbol) rechnet selbst ab (vorher zusaetzlich abrechnen() -> alles doppelt).
        ps = [p for sym in dict.fromkeys(symbols) for p in self.boerse.positionen(sym)] if symbols \
            else self.boerse.positionen()
        out = []
        for p in ps:
            try:
                kurs = self.boerse.kurs(p['symbol'])
            except Exception:
                kurs = None
            out.append(self.boerse.ccxt_position(p, kurs))
        return out

    def _ccxt_erledigt(self, symbol, limit):
        """Erledigte/stornierte Plan-Orders (Trigger, Trigger-Limit, Trailing, angehaengte SLs), neueste zuerst."""
        self.boerse.abrechnen(symbol)
        xs = [x for x in self.boerse.o['orders'] if (symbol is None or x['symbol'] == symbol)
              and x['status'] != 'open' and (x['typ'] != 'market' and (x.get('plan') or x['typ'] == 'trailing'))]
        xs.sort(key=lambda x: x.get('ende_ms') or x['erstellt_ms'], reverse=True)
        return [self.boerse.ccxt_order(x) for x in xs[:int(limit or 100)]]

    def _offen(self, symbol, wahl):
        self.boerse.abrechnen(symbol)
        return [self.boerse.ccxt_order(x) for x in self.boerse.o['orders']
                if x['symbol'] == symbol and x['status'] == 'open' and wahl(x)]

    # --- Konto / Abfragen
    def fetch_balance_usdt(self):
        frei = self.boerse.frei()
        logger.info(f"PAPIER: freies Guthaben {frei:.2f} USDT")
        return frei

    def fetch_order(self, id, symbol):
        x = self.boerse.order(id)
        return self.boerse.ccxt_order(x) if x else None

    def fetch_open_orders(self, symbol):
        return self._offen(symbol, lambda x: x['typ'] == 'limit')

    def fetch_open_trigger_orders(self, symbol):
        return self._offen(symbol, lambda x: x['typ'] in ('trigger', 'trigger_limit', 'trailing')
                           and not self._sl_kategorie(x))

    def fetch_position_tpsl_orders(self, symbol):
        return self._offen(symbol, lambda x: x['typ'] == 'trigger' and self._sl_kategorie(x))

    def fetch_plan_history_status(self, symbol, plan_type='normal_plan', since_ms=None):
        """Wie Bitgets Plan-Historie: 'executed' sobald ausgeloest (Trigger-Limit auch, wenn das Limit danach
        noch nicht gefuellt ist), 'cancelled' wenn vorher storniert. Kategorie profit_loss = angehaengte SLs."""
        self.boerse.abrechnen(symbol)
        out = {}
        for x in self.boerse.o['orders']:
            if x['symbol'] != symbol or x['typ'] == 'market' or not (x.get('plan') or x['typ'] == 'trailing'):
                continue
            if (plan_type == 'profit_loss') != self._sl_kategorie(x):
                continue
            if since_ms and (x.get('ende_ms') or x['erstellt_ms']) < since_ms:
                continue
            if x['status'] == 'closed' or x.get('ausgeloest_ms'):
                out[str(x['id'])] = 'executed'
            elif x['status'] == 'canceled':
                out[str(x['id'])] = 'cancelled'
            else:
                out[str(x['id'])] = 'live'
        return out

    def fetch_closed_trigger_orders(self, symbol, limit=20):
        return self._ccxt_erledigt(symbol, limit)

    def fetch_closed_positions_history(self, since_ms, limit=100):
        return []

    def fetch_all_open_positions(self):
        return self._ccxt_positionen()

    def fetch_open_positions(self, symbol):
        return self._ccxt_positionen([symbol])

    # --- Stornieren
    def cancel_order(self, id, symbol):
        return {'id': id} if self.boerse.stornieren(id) else None

    def cancel_trigger_order(self, id, symbol):
        return {'id': id} if self.boerse.stornieren(id) else None

    def cancel_all_orders_for_symbol(self, symbol):
        n = self.boerse.stornieren_alle(symbol)
        logger.info(f"PAPIER: {n} Order(s) fuer {symbol} storniert.")
        return 2

    def cancel_stale_entry_orders(self, keep_symbols):
        weg = []
        for x in list(self.boerse.offene_orders()):
            if not x['reduce'] and x['typ'] != 'market' and x['symbol'] not in keep_symbols:
                if self.boerse.stornieren(x['id']):
                    weg.append((x['symbol'], x['id']))
        return weg

    def close_position(self, symbol, side=None):
        n = self.boerse.schliessen(symbol, side)
        return {'geschlossen': n} if n else None

    # --- Einstellungen
    def set_margin_mode(self, symbol, margin_mode='isolated'):
        return None

    def set_leverage(self, symbol, leverage, margin_mode='isolated'):
        self.boerse.setze_hebel(symbol, int(leverage))
        logger.info(f"PAPIER: Hebel fuer {symbol} auf {int(leverage)}x gesetzt.")

    # --- Orders
    def place_market_order(self, symbol, side, amount, reduce=False, params={}):
        try:
            menge = self._menge(symbol, amount)
            x = self.boerse.market(symbol, side, menge, reduce=reduce)
            logger.info(f"PAPIER Market: {side} {menge} {symbol} @ {x['fill_px']:.6g} reduce={reduce}")
            return self.boerse.ccxt_order(x)
        except ValueError as e:
            if 'Guthaben' in str(e):
                raise ccxt.InsufficientFunds(str(e))
            raise ccxt.InvalidOrder(str(e))

    def place_limit_order(self, symbol, side, amount, price, reduce=False, params={}):
        try:
            x = self.boerse.limit(symbol, side, self._menge(symbol, amount), self._preis(symbol, price), reduce=reduce)
            logger.info(f"PAPIER Limit: {side} {x['amount']} {symbol} @ {x['preis']:.6g} reduce={reduce}")
            return self.boerse.ccxt_order(x)
        except ValueError as e:
            raise ccxt.InvalidOrder(str(e))

    def place_trigger_market_order(self, symbol, side, amount, trigger_price, reduce=False, params={}):
        try:
            x = self.boerse.trigger(symbol, side, self._menge(symbol, amount), self._preis(symbol, trigger_price),
                                    reduce=reduce)
            logger.info(f"PAPIER Trigger-Market: {side} {x['amount']} {symbol} @ {x['trigger']:.6g} reduce={reduce}")
            return self.boerse.ccxt_order(x)
        except ValueError as e:
            raise ccxt.InvalidOrder(str(e))

    def place_trigger_limit_order(self, symbol, side, amount, trigger_price, price, reduce=False, params={},
                                  stop_loss_price=None):
        try:
            x = self.boerse.trigger(symbol, side, self._menge(symbol, amount), self._preis(symbol, trigger_price),
                                    reduce=reduce, limit_preis=self._preis(symbol, price),
                                    sl_anhang=self._preis(symbol, stop_loss_price) if stop_loss_price else None)
            logger.info(f"PAPIER Trigger-Limit: {side} {x['amount']} {symbol} Trigger {x['trigger']:.6g} "
                        f"Limit {x['preis']:.6g} SL {x.get('sl_anhang')}")
            return self.boerse.ccxt_order(x)
        except ValueError as e:
            raise ccxt.InvalidOrder(str(e))

    def place_trailing_stop_order(self, symbol, side, amount, activation_price, callback_rate_decimal, params={}):
        try:
            x = self.boerse.trailing(symbol, side, self._menge(symbol, amount), self._preis(symbol, activation_price),
                                     float(callback_rate_decimal))
            logger.info(f"PAPIER Trailing: {side} {x['amount']} {symbol} ab {x['aktivierung']:.6g} "
                        f"Rueckzug {x['rueckzug'] * 100:.2f} %")
            return {'code': '00000', 'data': {'orderId': x['id']}}
        except ValueError as e:
            raise ccxt.InvalidOrder(str(e))
