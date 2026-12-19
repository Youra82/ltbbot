"""Papier-Zwilling waehrend einer Optimierung (identische Datei in stbot, zerobot, dnabot und ltbbot; mbot hat die
Entsprechung in src/mbot/v2/handel.kerzenschluss_offen).

Laeuft die Optimierung eines Bots (Marke .*_in_progress), setzt die Zwillingsrunde aus, damit der MiniPC nicht
doppelt belastet wird. Die naechtlichen Optimierer laufen aber ueber Kerzenschluesse (00:00 UTC u. a.); bisher
verpasste der Zwilling dort Signale, die Echtgeld handelte (19.12.2026: stbot-Signale verfielen nach 20 min,
zerobot/dnabot werteten nur die letzte Kerze verspaetet aus). Darum laufen waehrend einer Optimierung nur die
Strategien, deren Kerze gerade frisch geschlossen hat -- die uebrigen setzen weiter aus.
"""
import re
import time

_EINHEIT_S = {'m': 60, 'h': 3600, 'd': 86400, 'w': 604800}


def frischer_kerzenschluss(timeframe, frisch_min, jetzt_s=None) -> bool:
    """Schloss die letzte Kerze dieses Timeframes vor hoechstens frisch_min Minuten (UTC-Raster wie Bitget)?
    Unbekanntes Timeframe-Format -> True (lieber laufen als ein Signal verpassen)."""
    m = re.fullmatch(r'(\d+)([mhdw])', str(timeframe).strip())
    if not m:
        return True
    sek = int(m.group(1)) * _EINHEIT_S[m.group(2)]
    jetzt_s = time.time() if jetzt_s is None else jetzt_s
    versatz = 4 * 86400 if m.group(2) == 'w' else 0      # Wochenkerzen beginnen montags, die Epoche ist ein Donnerstag
    return (jetzt_s - versatz) % sek <= frisch_min * 60


def waehrend_optimierung(befehle, frisch_min, jetzt_s=None):
    """befehle = [(name, timeframe, cmd)] -> nur die mit frischem Kerzenschluss."""
    return [b for b in befehle if frischer_kerzenschluss(b[1], frisch_min, jetzt_s)]
