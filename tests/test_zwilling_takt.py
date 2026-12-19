"""Zwilling waehrend einer Optimierung: nur Strategien mit frischem Kerzenschluss laufen (ohne Netz, ohne Boerse)."""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from zwilling_takt import frischer_kerzenschluss, waehrend_optimierung


def _s(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=timezone.utc).timestamp()


def test_frischer_kerzenschluss_raster_utc():
    assert frischer_kerzenschluss('2h', 20, _s('2026-12-19 00:07'))
    assert frischer_kerzenschluss('2h', 20, _s('2026-12-19 00:20'))
    assert not frischer_kerzenschluss('2h', 20, _s('2026-12-19 00:22'))
    assert not frischer_kerzenschluss('2h', 20, _s('2026-12-19 01:07'))     # 2h-Kerzen schliessen gerade Stunden
    assert frischer_kerzenschluss('6h', 20, _s('2026-12-19 18:07'))
    assert not frischer_kerzenschluss('6h', 20, _s('2026-12-19 08:07'))
    assert frischer_kerzenschluss('4h', 30, _s('2026-12-19 04:22'))
    assert not frischer_kerzenschluss('4h', 30, _s('2026-12-19 04:37'))
    assert frischer_kerzenschluss('15m', 20, _s('2026-12-19 03:52'))        # 15m: jede Runde
    assert frischer_kerzenschluss('1d', 20, _s('2026-12-19 00:07'))
    assert not frischer_kerzenschluss('1d', 20, _s('2026-12-19 08:07'))
    assert frischer_kerzenschluss('1w', 20, _s('2026-12-21 00:07'))          # Montag
    assert not frischer_kerzenschluss('1w', 20, _s('2026-12-19 00:07'))      # Samstag
    assert frischer_kerzenschluss('komisch', 20, _s('2026-12-19 03:37'))     # unbekannt -> laufen


def test_waehrend_optimierung_filtert():
    befehle = [('A (2h)', '2h', ['a']), ('B (6h)', '6h', ['b']), ('C (15m)', '15m', ['c'])]
    assert [b[0] for b in waehrend_optimierung(befehle, 20, _s('2026-12-19 02:07'))] == ['A (2h)', 'C (15m)']
    assert [b[0] for b in waehrend_optimierung(befehle, 20, _s('2026-12-19 00:07'))] == ['A (2h)', 'B (6h)', 'C (15m)']
    assert [b[0] for b in waehrend_optimierung(befehle, 20, _s('2026-12-19 01:37'))] == ['C (15m)']
    assert waehrend_optimierung(befehle[:2], 20, _s('2026-12-19 01:37')) == []
