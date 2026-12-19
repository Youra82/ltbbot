"""Papier-Boerse des Zwillings: Aufbewahrung, Neuladen nur bei fremder Aenderung, Abrechnung je Symbol
(2026-12-19, Runde dauerte ~60 min). Ohne Netz: Fake-ccxt mit festem Kurs und ohne Kerzen."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src'))
from ltbbot.utils import papier_boerse as pb
from ltbbot.utils.papier_boerse import PapierBoerse

TAG = 86_400_000
T0 = 1_797_600_000_000


class FakeCcxt:
    """Fester Kurs 100; liefert die abgeschlossenen 1m-Kerzen bis zur (Test-)Uhr."""
    def __init__(self, uhr=None):
        self.kerzen_abrufe, self.uhr = [], uhr

    def fetch_ticker(self, symbol):
        return {'last': 100.0}

    def fetch_ohlcv(self, symbol, tf, since, limit):
        self.kerzen_abrufe.append(symbol)
        bis = self.uhr() if self.uhr else since
        return [[t, 100.0, 100.0, 100.0, 100.0, 1.0] for t in range(since, bis, pb.MIN_MS)][:limit]


class Uhr:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def boerse(tmp_path):
    uhr, ex = Uhr(T0), FakeCcxt()
    b = PapierBoerse(str(tmp_path), 100.0, ex, now_fn=uhr, funding_fn=lambda s, seit=0: [])
    return b, uhr, ex


def _einstieg(b, sym='AAA/USDT:USDT', trigger=90.0):
    return b.trigger(sym, 'buy', 1.0, trigger, limit_preis=trigger)


def test_stornierte_einstiege_nur_2_tage_rest_30_tage(boerse):
    b, uhr, _ = boerse
    alt = _einstieg(b)
    b.stornieren(alt['id'])                                   # storniert, nie ausgeloest -> 2 Tage
    with b.tx():                                              # ausgeloest + storniert -> 30 Tage
        x = dict(alt, id='ausgeloest', status='canceled', ausgeloest_ms=T0, ende_ms=T0)
        sl = dict(alt, id='sl', status='canceled', reduce=True, ende_ms=T0)
        b.o['orders'] += [x, sl]
    offen = _einstieg(b, trigger=80.0)
    uhr.t = T0 + 3 * TAG
    with b.tx():
        pass
    ids = {x['id'] for x in b.o['orders']}
    assert alt['id'] not in ids
    assert {'ausgeloest', 'sl', offen['id']} <= ids
    uhr.t = T0 + 31 * TAG
    with b.tx():
        pass
    assert {x['id'] for x in b.o['orders']} == {offen['id']}   # offene Orders bleiben immer


def test_kein_neuladen_ohne_fremde_aenderung(boerse, monkeypatch):
    b, _, _ = boerse
    _einstieg(b)
    geladen = []
    orig = PapierBoerse._laden
    monkeypatch.setattr(PapierBoerse, '_laden', lambda self: (geladen.append(1), orig(self))[1])
    for _ in range(5):
        with b.tx():
            pass
    assert geladen == []


def test_fremde_aenderung_wird_geladen(boerse, tmp_path):
    b, uhr, ex = boerse
    _einstieg(b)
    andere = PapierBoerse(str(tmp_path), 100.0, ex, now_fn=uhr, funding_fn=lambda s, seit=0: [])
    andere.trigger('BBB/USDT:USDT', 'sell', 2.0, 110.0, limit_preis=110.0)    # zweiter Prozess schreibt
    with b.tx():
        pass
    assert {x['symbol'] for x in b.o['orders']} == {'AAA/USDT:USDT', 'BBB/USDT:USDT'}


def test_fehler_im_vorgang_verwirft_den_speicherstand(boerse):
    b, _, _ = boerse
    _einstieg(b)
    with pytest.raises(RuntimeError):
        with b.tx():
            b.s['cash'] = -999.0                                # halb veraendert, nicht gespeichert
            raise RuntimeError('Abbruch')
    with b.tx():
        pass
    assert b.s['cash'] == pytest.approx(100.0)
    assert json.load(open(b.konto_pfad))['cash'] == pytest.approx(100.0)


def test_positionsabfrage_je_symbol_rechnet_nur_dieses_ab(tmp_path, monkeypatch):
    from ltbbot.utils import exchange as exmod
    uhr = Uhr(T0)
    ex = FakeCcxt(uhr)

    class P(exmod.PapierExchange):
        def __init__(self):                                 # ohne ccxt/Maerkte: nur die Papier-Boerse
            self.boerse = PapierBoerse(str(tmp_path), 100.0, ex, now_fn=uhr, funding_fn=lambda s, seit=0: [])

    p = P()
    for s in ('AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT'):
        p.boerse.trigger(s, 'buy', 1.0, 90.0, limit_preis=90.0)
    uhr.t = T0 + 5 * pb.MIN_MS
    ex.kerzen_abrufe.clear()
    p._ccxt_positionen(['BBB/USDT:USDT'])
    assert ex.kerzen_abrufe == ['BBB/USDT:USDT']
    ex.kerzen_abrufe.clear()
    p._ccxt_positionen()
    assert sorted(ex.kerzen_abrufe) == ['AAA/USDT:USDT', 'CCC/USDT:USDT']    # BBB ist schon geprueft
