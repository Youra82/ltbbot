"""12/2026: Portfolio-Optimierer starb am Speicher und startete alle ~2 h neu."""
import json
import os
import sys
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path[:0] = [ROOT, os.path.join(ROOT, 'src'), os.path.join(ROOT, 'tests')]

import auto_optimizer_scheduler as sched
import ltbbot.analysis.portfolio_live_sim as pls


@pytest.fixture
def s(tmp_path, monkeypatch):
    for n, f in (('LAST_RUN_FILE', 'last'), ('LAST_FAIL_FILE', 'fail'), ('IN_PROGRESS_FILE', 'prog'),
                 ('TRIGGER_LOG', 'log')):
        monkeypatch.setattr(sched, n, str(tmp_path / f))
    monkeypatch.setattr(sched, 'CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(sched, 'LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sched, '_scan_configs', lambda: [{'symbol': 'A/USDT:USDT', 'timeframe': '1h'}])
    sched.gesendet = []
    monkeypatch.setattr(sched, '_send_telegram', sched.gesendet.append)
    (tmp_path / 'last').write_text((datetime.now() - timedelta(days=9)).isoformat())
    return sched


def _plan(tage_versatz):
    t = datetime.now() + timedelta(days=tage_versatz)
    return {'day_of_week': t.weekday(), 'hour': t.hour, 'minute': 0 if tage_versatz else max(0, t.minute - 1),
            'interval': {'value': 7, 'unit': 'days'}}


def _lauf(s, monkeypatch, rc):
    monkeypatch.setattr(s.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=rc))
    s.run_portfolio_optimization({'send_telegram_on_completion': True}, 'interval')


def test_pause_nach_fehlschlag(s, monkeypatch):
    assert s._is_due(_plan(2)) == (True, 'interval')
    _lauf(s, monkeypatch, -9)
    assert 'Speicher' in s.gesendet[-1]
    assert s._is_due(_plan(2)) == (False, None)
    assert s._is_due(_plan(0)) == (True, 'scheduled')          # fester Termin geht trotzdem
    alt = time.time() - 25 * 3600
    os.utime(s.LAST_FAIL_FILE, (alt, alt))
    assert s._is_due(_plan(2)) == (True, 'interval')


def test_erfolg_loescht_fehlermarke(s, monkeypatch):
    _lauf(s, monkeypatch, 1)
    assert os.path.exists(s.LAST_FAIL_FILE)
    monkeypatch.setattr(s, '_send_end_telegram', lambda e: None)
    _lauf(s, monkeypatch, 0)
    assert not os.path.exists(s.LAST_FAIL_FILE)


def _roh(start, n, luecke=()):
    idx = pd.date_range(start, periods=n, freq='1min', tz='UTC')
    d = pd.DataFrame(np.random.default_rng(1).random((n, 4)), index=idx, columns=['open', 'high', 'low', 'close'])
    return d.drop(d.index[list(luecke)])


@pytest.mark.parametrize('start', ['2026-08-31', '2026-09-01 05:00'])
def test_raster_gleiche_werte_wie_vorher(start):
    a, e = pd.Timestamp('2026-09-01', tz='UTC'), pd.Timestamp('2026-09-02 13:07', tz='UTC')
    roh = _roh(start, 3000, luecke=(1600, 1601, 1700))
    m = pls._auf_raster(roh, a, e)
    assert m.index[0] == roh.loc[a:e].index[0]                 # spaeter Anfang bleibt erkennbar
    for ende in (e, e + pd.Timedelta(minutes=9)):              # Fenster waechst zwischen zwei Laeufen
        grid = pd.date_range(a, ende, freq='1min', inclusive='left')
        pd.testing.assert_frame_equal(m.loc[a:ende].reindex(grid).ffill(), roh.loc[a:e].reindex(grid).ffill())


def test_strat_nutzt_sicht_statt_kopie():
    from test_team_simulator import _synthetic
    from test_rt_mode import rt_params
    m, h = _synthetic('2026-09-01', 10)
    a, e = m.index[0], m.index[-1]
    mark = pls._auf_raster(m, a, e)
    grid = pd.date_range(a, e, freq='1min', inclusive='left')
    st = pls._Strat('x', {'symbol': 'T', 'data': h, 'params': rt_params()}, grid, mark)
    assert np.shares_memory(st.o, mark['open'].to_numpy())


def test_schonung(monkeypatch, tmp_path):
    from ltbbot.utils import schonung as sch
    assert [sch.im_takt(900 * 5 + x) for x in (0, 239, 240, 879, 880)] == [True, True, False, False, True]
    uhr = {'t': 900 * 5 + 30.0}
    monkeypatch.setattr(sch.time, 'time', lambda: uhr['t'])
    monkeypatch.setattr(sch.time, 'sleep', lambda s: uhr.__setitem__('t', uhr['t'] + s))
    monkeypatch.setattr(sch, '_frei_mb', lambda: 5000)
    werte = np.asfortranarray(np.random.default_rng(2).random((500, 4)))
    monkeypatch.delenv('LTBBOT_SCHONEN', raising=False)
    sch.warten()
    assert uhr['t'] == 900 * 5 + 30 and sch.auslagern(werte, str(tmp_path)) is werte      # von Hand: unveraendert
    monkeypatch.setenv('LTBBOT_SCHONEN', '1')
    sch.warten()
    assert uhr['t'] == 900 * 5 + 240                           # bis nach der Spitze gewartet
    monkeypatch.setattr(sch, '_frei_mb', lambda: 200)
    sch.warten()
    assert uhr['t'] == 900 * 5 + 240 + sch.MAX_WARTEN_S        # dauerhaft knapp: begrenzt
    aus = sch.auslagern(werte, str(tmp_path))
    assert isinstance(aus, np.memmap) and np.array_equal(aus, werte)
