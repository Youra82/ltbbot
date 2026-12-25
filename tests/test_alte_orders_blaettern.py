"""Housekeeper muss alle Seiten der offenen Trigger-Orders sehen (Bitget: hoechstens 100 je Seite)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src'))
from ltbbot.utils.exchange import Exchange


class Boerse:
    def __init__(self, orders):
        self.orders, self.abfragen = orders, 0

    def privateMixGetV2MixOrderOrdersPlanPending(self, p):
        self.abfragen += 1
        rest = [o for o in self.orders if 'idLessThan' not in p or int(o['orderId']) < int(p['idLessThan'])]
        seite = rest[:int(p.get('limit', 100))]
        return {'data': {'entrustedList': seite or None, 'endId': seite[-1]['orderId'] if seite else None}}


def _lauf(orders, keep):
    e = Exchange.__new__(Exchange)
    e.markets = {f'{c}/USDT:USDT': {'id': f'{c}USDT', 'swap': True} for c in ('AAA', 'ICP')}
    e.exchange, weg = Boerse(orders), []
    e.cancel_trigger_order = lambda oid, sym: weg.append((sym, oid))
    return e.cancel_stale_entry_orders(keep), weg, e.exchange.abfragen


def _o(i, coin, seite='open'):
    return {'orderId': str(i), 'symbol': f'{coin}USDT', 'tradeSide': seite}


def test_alte_orders_auf_seite_zwei_werden_storniert():
    orders = [_o(i, 'AAA') for i in range(1000, 841, -1)] + [_o(3, 'ICP'), _o(2, 'ICP'), _o(1, 'ICP', 'close')]
    erg, weg, n = _lauf(orders, {'AAA/USDT:USDT'})
    assert erg == weg == [('ICP/USDT:USDT', '3'), ('ICP/USDT:USDT', '2')]   # 'close' (SL/TP) bleibt
    assert n == 2


def test_grenzfaelle_enden():
    assert _lauf([], set()) == ([], [], 1)
    erg, _, n = _lauf([_o(i, 'AAA') for i in range(200, 0, -1)], {'AAA/USDT:USDT'})
    assert erg == [] and n == 3
