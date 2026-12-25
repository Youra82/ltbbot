"""Ruecksicht auf die Livebots waehrend der automatischen Portfolio-Optimierung (Mini-PC, 25.12.2026).

Alle 15 Minuten starten die Bots je Strategie einen Prozess; fuer ~4 Minuten sind dann nur wenige hundert MB frei.
Der Optimierer ueberlebte das, solange er klein war, und starb, sobald die 1m-Mark-Kerzen im Speicher lagen.
Aktiv nur mit LTBBOT_SCHONEN=1 (setzt auto_optimizer_scheduler.py); sonst tut hier nichts etwas."""
import ctypes
import os
import tempfile
import time

import numpy as np

TAKT_S = 900
VORLAUF_S = 20         # so lange vor dem Takt schon anhalten
NACHLAUF_S = 240       # so lange nach dem Takt noch warten
MINDEST_FREI_MB = 1500
MAX_WARTEN_S = 600     # je Aufruf; danach weiter, sonst kaeme der Lauf bei dauerhaft wenig Speicher nie ans Ende


def aktiv():
    return os.environ.get('LTBBOT_SCHONEN') == '1'


def _frei_mb():
    try:
        with open('/proc/meminfo') as f:
            for z in f:
                if z.startswith('MemAvailable:'):
                    return int(z.split()[1]) // 1024
    except OSError:
        pass
    return None


def im_takt(jetzt_s):
    s = jetzt_s % TAKT_S
    return s < NACHLAUF_S or s >= TAKT_S - VORLAUF_S


def speicher_zurueckgeben():
    """Freigegebenen Heap wirklich ans System zurueckgeben (glibc behaelt ihn sonst)."""
    try:
        ctypes.CDLL('libc.so.6').malloc_trim(0)
    except (OSError, AttributeError):
        pass


def warten():
    """Waehrend des 15-Min-Takts und bei knappem Speicher anhalten."""
    if not aktiv():
        return
    t0, gewartet = time.time(), False
    while time.time() - t0 < MAX_WARTEN_S:
        frei = _frei_mb()
        if not im_takt(time.time()) and (frei is None or frei >= MINDEST_FREI_MB):
            return
        if not gewartet:
            speicher_zurueckgeben()
            gewartet = True
        time.sleep(5)


def zuerst_opfern():
    """Reicht der Speicher trotzdem nicht, soll das System den Optimierer beenden, nie einen Livebot."""
    if aktiv():
        try:
            with open('/proc/self/oom_score_adj', 'w') as f:
                f.write('800')
        except OSError:
            pass


def auslagern(werte, ordner):
    """Array in eine (namenlose) Temp-Datei legen: das System darf die Seiten bei Speichernot aus dem RAM werfen und
    liest sie spaeter wieder ein. Gleiche Werte. Die Datei verschwindet mit dem Prozess, auch nach einem Abbruch."""
    if not aktiv():
        return werte
    with tempfile.TemporaryFile(dir=ordner) as f:
        werte.T.tofile(f)                                     # je Spalte zusammenhaengend
        f.flush()
        os.fsync(f.fileno())                                  # nur geschriebene Seiten sind sofort verwerfbar
        return np.memmap(f, dtype=werte.dtype, mode='r', shape=werte.shape, order='F')
