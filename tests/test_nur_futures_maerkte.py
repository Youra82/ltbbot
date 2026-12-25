"""25.12.2026: Strategie-Prozesse laden nur Futures-Maerkte (Speicher/Tempo). Ohne Netz und ohne Orders."""
import os
import sys

import ccxt
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from ltbbot.utils.exchange import Exchange, nur_futures_maerkte


@pytest.mark.parametrize('form', [['spot', 'swap'], {'types': ['spot', 'swap'], 'uta': False}])
def test_beide_ccxt_formen(form):
    ex = ccxt.bitget()
    ex.options['fetchMarkets'] = form
    nur_futures_maerkte(ex)
    neu = ex.options['fetchMarkets']
    assert neu == (['swap'] if isinstance(form, list) else {'types': ['swap'], 'uta': False})
    assert ex.has['fetchCurrencies'] is False
    assert ccxt.bitget().has['fetchCurrencies'] is not False          # andere Instanzen bleiben unberuehrt


def test_bot_fragt_keine_spot_daten_ab(monkeypatch):
    urls = []

    def fetch(self, url, method='GET', headers=None, body=None):
        urls.append(url)
        assert method == 'GET'
        return {'code': '00000', 'msg': 'success', 'requestTime': 1, 'data': {'serverTime': '1'} if 'time' in url else []}
    monkeypatch.setattr(ccxt.bitget, 'fetch', fetch)
    Exchange({'apiKey': 'a', 'secret': 'b', 'password': 'c'})
    assert any('mix/market/contracts' in u and 'USDT-FUTURES' in u for u in urls)
    assert not [u for u in urls if '/spot/public/symbols' in u or '/spot/public/coins' in u or '/margin/' in u]
