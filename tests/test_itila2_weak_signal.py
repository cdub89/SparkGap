"""itila2_weak_signal options (cdub89/SparkGap#76): strong-window half-dit despeckle, one speed."""

import ctypes
import os
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
DEC = str(ROOT / "libitila2.so")
pytestmark = pytest.mark.skipif(not os.path.exists(DEC), reason="libitila2 not built")
D = ctypes.POINTER(ctypes.c_double)
I32 = ctypes.POINTER(ctypes.c_int)
FLOOR = 0.01
UNIT = 15.0
HALFDIT = 4


@pytest.fixture(scope="module")
def lib() -> ctypes.CDLL:
    so = ctypes.CDLL(DEC)
    so.itila2_test_despeckle.restype = ctypes.c_int
    dbl = ctypes.c_double
    so.itila2_test_despeckle.argtypes = [I32, I32, ctypes.c_int, dbl, D, dbl, ctypes.c_int]
    return so


Runs = list[tuple[int, int]]


def _despeckle(lib: ctypes.CDLL, runs: Runs, raw: np.ndarray | None, opts: int) -> Runs:
    is_mark = (ctypes.c_int * len(runs))(*[r[0] for r in runs])
    dur = (ctypes.c_int * len(runs))(*[r[1] for r in runs])
    rp = None if raw is None else np.ascontiguousarray(raw, dtype=np.float64).ctypes.data_as(D)
    opts = opts if raw is not None else 0
    n = lib.itila2_test_despeckle(is_mark, dur, len(runs), UNIT, rp, FLOOR, opts)
    return [(is_mark[i], dur[i]) for i in range(n)]


def _dits_received_short(gap: int) -> tuple[Runs, np.ndarray]:
    """Six dits, 16 samples decided but 13 at half height; the last two split by gap samples."""
    runs: Runs = [(0, 30)]
    for _ in range(5):
        runs += [(1, 16), (0, 15)]
    runs[-1] = (0, gap)
    runs += [(1, 16), (0, 30)]
    raw = np.full(sum(d for _, d in runs), FLOOR)
    pos = 0
    for is_mark, d in runs:
        if is_mark:
            raw[pos:pos + d] = 1.0
            raw[[pos, pos + 1, pos + d - 1]] = 0.3     # the edges a third-of-peak decision takes in
        pos += d
    return runs, raw


def test_halfdit_cutoff_keeps_a_gap_the_fitted_unit_absorbs(lib: ctypes.CDLL) -> None:
    runs, raw = _dits_received_short(5)
    assert len(_despeckle(lib, runs, raw, 0)) == len(runs) - 2           # 0.4 x 15: absorbed
    assert _despeckle(lib, runs, raw, HALFDIT) == runs                    # 0.4 x 13: kept


def test_halfdit_never_raises_the_cutoff_or_acts_without_dits(lib: ctypes.CDLL) -> None:
    runs, raw = _dits_received_short(4)
    assert _despeckle(lib, runs, raw, HALFDIT) == _despeckle(lib, runs, raw, 0)
    few = [(0, 30), (1, 16), (0, 5), (1, 16), (0, 30)]     # two dits: too few to measure
    flat = np.full(97, FLOOR)
    flat[30:46] = 1.0
    flat[51:67] = 1.0
    flat[[30, 31, 45, 51, 52, 66]] = 0.3
    assert _despeckle(lib, few, flat, HALFDIT) == _despeckle(lib, few, flat, 0)


MORSE = {
    "C": "-.-.", "Q": "--.-", "D": "-..", "E": ".", "W": ".--",
    "X": "-..-", "7": "--...", "V": "...-", "K": "-.-",
}


def _fist_env(dah_units: float, unit: int = 13) -> np.ndarray:
    """200 Hz envelope of a hand-sent CQ, dahs dah_units long (a heavy fist), light noise."""
    out: list[float] = []
    for wi, w in enumerate(("CQ CQ DE WX7V WX7V WX7V K " * 3).split()):
        if wi:
            out += [0.0] * 7 * unit
        for ci, ch in enumerate(w):
            if ci:
                out += [0.0] * 3 * unit
            for ei, el in enumerate(MORSE[ch]):
                if ei:
                    out += [0.0] * int(0.8 * unit)
                out += [1.0] * (unit if el == "." else int(dah_units * unit))
    x = np.array([0.0] * 200 + out + [0.0] * 400)
    x = 0.05 + x + 0.05 * np.random.default_rng(1).standard_normal(len(x))
    return np.ascontiguousarray(x[:6000])


def _feed(env: np.ndarray, opts: int) -> str:
    so = ctypes.CDLL(DEC)
    so.itila_create.restype = ctypes.c_void_p
    so.itila_create.argtypes = [ctypes.c_int, ctypes.c_double]
    so.itila_feed.restype = ctypes.c_char_p
    so.itila_feed.argtypes = [ctypes.c_void_p, D, ctypes.c_int, ctypes.c_double, ctypes.c_double]
    so.itila_free.argtypes = [ctypes.c_void_p]
    so.itila2_set_opts.argtypes = [ctypes.c_void_p, ctypes.c_int]
    h = so.itila_create(200, 100.0)
    try:
        so.itila2_set_opts(h, opts)
        r = so.itila_feed(h, env.ctypes.data_as(D), len(env), 7053.0, 1.5)
        return r.decode() if r else ""
    finally:
        so.itila_free(h)


def test_one_speed_keeps_a_heavy_fist_one_station() -> None:
    env = _fist_env(4.4)  # dah/dit 4.4: the GMM reads two stations
    assert "WX7V" not in _feed(env, 0)
    assert "CQ CQ DE WX7V WX7V WX7V K" in _feed(env, 8)  # itila2_one_speed
