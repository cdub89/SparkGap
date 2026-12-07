"""itila2 half_edges, deep_gaps, despeckle_halfdit (cdub89/SparkGap#76): in-letter gaps survive."""

import ctypes
import os
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
DEC = str(ROOT / "libitila2.so")
pytestmark = pytest.mark.skipif(not os.path.exists(DEC), reason="libitila2 not built")
D = ctypes.POINTER(ctypes.c_double)
I8 = ctypes.POINTER(ctypes.c_int8)
I32 = ctypes.POINTER(ctypes.c_int)
FLOOR = 0.01
UNIT = 15.0
DEEP_GAPS = 2
HALFDIT = 4


@pytest.fixture(scope="module")
def lib() -> ctypes.CDLL:
    so = ctypes.CDLL(DEC)
    so.itila2_test_half_edges.restype = None
    so.itila2_test_half_edges.argtypes = [D, ctypes.c_double, I8, ctypes.c_int]
    so.itila2_test_despeckle.restype = ctypes.c_int
    dbl = ctypes.c_double
    so.itila2_test_despeckle.argtypes = [I32, I32, ctypes.c_int, dbl, D, dbl, ctypes.c_int]
    return so


def _ramp_mark(n: int, a: int, b: int, rise: int) -> np.ndarray:
    """A mark from a to b with linear edges rise samples long, peak 1, on the floor."""
    x = np.full(n, FLOOR)
    for i in range(n):
        up = (i - a) / rise if i < a + rise else 1.0
        down = (b - 1 - i) / rise if i > b - 1 - rise else 1.0
        x[i] = max(FLOOR, min(1.0, up, down)) if a <= i < b else FLOOR
    return x


def _half_edges(lib: ctypes.CDLL, raw: np.ndarray, marks: np.ndarray) -> np.ndarray:
    raw = np.ascontiguousarray(raw, dtype=np.float64)
    m = np.array(marks, dtype=np.int8)               # a copy: the caller keeps its marks
    lib.itila2_test_half_edges(raw.ctypes.data_as(D), FLOOR, m.ctypes.data_as(I8), len(m))
    return m


Runs = list[tuple[int, int]]


def _despeckle(lib: ctypes.CDLL, runs: Runs, raw: np.ndarray | None, opts: int = DEEP_GAPS) -> Runs:
    is_mark = (ctypes.c_int * len(runs))(*[r[0] for r in runs])
    dur = (ctypes.c_int * len(runs))(*[r[1] for r in runs])
    rp = None if raw is None else np.ascontiguousarray(raw, dtype=np.float64).ctypes.data_as(D)
    opts = opts if raw is not None else 0
    n = lib.itila2_test_despeckle(is_mark, dur, len(runs), UNIT, rp, FLOOR, opts)
    return [(is_mark[i], dur[i]) for i in range(n)]


def test_half_edges_moves_edges_in_to_half_height(lib: ctypes.CDLL) -> None:
    raw = _ramp_mark(60, 20, 40, 6)
    third = (raw >= FLOOR + (1 - FLOOR) / 3).astype(np.int8)    # a third-of-peak decision
    got = _half_edges(lib, raw, third)
    on = np.flatnonzero(got)
    assert on[0] > np.flatnonzero(third)[0] and on[-1] < np.flatnonzero(third)[-1]
    assert raw[on[0]] >= FLOOR + 0.5 * (1 - FLOOR) and raw[on[0] - 1] < FLOOR + 0.5 * (1 - FLOOR)


def test_half_edges_never_widens_splits_or_drops_a_mark(lib: ctypes.CDLL) -> None:
    raw = _ramp_mark(80, 20, 60, 4)
    raw[38:41] = 0.3                                            # a dip inside the mark
    marks = np.zeros(80, dtype=np.int8)
    marks[24:56] = 1                                            # inside the half-height edges
    marks[70:72] = 1                                            # two samples: left as they are
    got = _half_edges(lib, raw, marks)
    assert np.array_equal(got[24:56], marks[24:56])
    assert np.array_equal(got[70:72], marks[70:72])
    assert not got[:24].any() and not got[56:70].any()


def test_deep_gap_between_elements_survives_despeckle(lib: ctypes.CDLL) -> None:
    runs = [(0, 30), (1, 45), (0, 5), (1, 15), (0, 30)]   # dah, 5-sample gap (0.33 unit), dit
    raw = np.full(125, FLOOR)
    raw[30:75] = 1.0
    raw[80:95] = 1.0
    assert _despeckle(lib, runs, None) == [(0, 30), (1, 65), (0, 30)]    # today: X reads K
    assert _despeckle(lib, runs, raw) == runs


def test_shallow_or_blip_gaps_are_still_absorbed(lib: ctypes.CDLL) -> None:
    raw = np.full(125, FLOOR)
    raw[30:95] = 1.0
    raw[75:80] = 0.5                                              # a fade dip, not a key-up
    runs = [(0, 30), (1, 45), (0, 5), (1, 15), (0, 30)]
    assert _despeckle(lib, runs, raw) == [(0, 30), (1, 65), (0, 30)]
    one = [(0, 30), (1, 45), (0, 1), (1, 19), (0, 30)]            # one sample: a blip
    deep = np.full(125, FLOOR)
    deep[30:75] = 1.0
    deep[76:95] = 1.0
    assert _despeckle(lib, one, deep) == [(0, 30), (1, 65), (0, 30)]


def test_deep_gap_needs_element_length_marks_on_both_sides(lib: ctypes.CDLL) -> None:
    runs = [(0, 30), (1, 45), (0, 5), (1, 5), (0, 30)]   # a 5-sample mark after it: a speck
    raw = np.full(115, FLOOR)
    raw[30:75] = 1.0
    raw[80:85] = 1.0
    assert _despeckle(lib, runs, raw) == _despeckle(lib, runs, None)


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
