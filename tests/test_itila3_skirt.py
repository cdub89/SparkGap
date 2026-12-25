"""itila3 spawn: a strong signal's keying opens no bin beside it; a weak station there gets one."""

import ctypes as ct
import math
from pathlib import Path

import numpy as np
import pytest

LIB = Path(__file__).resolve().parent.parent / "libitila3_scanner.so"
SR = 48_000
CENTER_HZ = 7_038_000.0
STRONG_HZ = 2_000.0
WEAK_HZ = STRONG_HZ + 110.0
FFT = 4096  # as sparkgap.py passes it: a scan every 21.3 ms


def _keying(dit_s: float, secs: float, seed: int) -> np.ndarray:
    """Random dits and dahs with letter and word gaps, 0 or 1 a sample, hard-keyed."""
    rng = np.random.default_rng(seed)
    units: list[int] = []
    while len(units) * dit_s < secs:
        units += [1] * int(rng.choice([1, 3])) + [0] * int(
            rng.choice([1, 3, 7], p=[0.65, 0.25, 0.1])
        )
    return np.repeat(np.array(units, float), int(dit_s * SR))[: int(secs * SR)]


def _opened(strong: np.ndarray, weak: np.ndarray, weak_hz: float = WEAK_HZ) -> dict[float, float]:
    """Bins a strong signal and a weak one open, by amplitude: Hz off centre, when it opened, s."""
    if not LIB.exists():
        pytest.skip("libitila3_scanner.so not built")
    lib = ct.CDLL(str(LIB))
    d = ct.POINTER(ct.c_double)
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int,
                                    ct.c_int, ct.c_double, ct.c_double, ct.c_double, d, ct.c_int, d]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    lib.itila_sc_feed_iq.argtypes = [ct.c_void_p, d, d, ct.c_int]
    lib.itila_sc_list_bins.argtypes = [ct.c_void_p, d, ct.c_int]
    sc = lib.itila_sc_create(SR, CENTER_HZ, 32, 12.0, 6000, FFT, 50.0,
                             CENTER_HZ + 1_000.0, CENTER_HZ + 3_000.0, None, 0, None)
    assert sc
    blk = 1024
    rng = np.random.default_rng(5)
    f = (ct.c_double * 32)()
    seen: dict[float, float] = {}
    try:
        for pos in range(0, len(strong) - blk, blk):
            t = (pos + np.arange(blk)) / SR
            z = math.sqrt(1e-5 / 2) * (rng.standard_normal(blk) + 1j * rng.standard_normal(blk))
            z = z + strong[pos:pos + blk] * np.exp(2j * math.pi * STRONG_HZ * t)
            z = z + weak[pos:pos + blk] * np.exp(2j * math.pi * weak_hz * t)
            i, q = np.ascontiguousarray(z.real), np.ascontiguousarray(z.imag)
            lib.itila_sc_feed_iq(sc, i.ctypes.data_as(d), q.ctypes.data_as(d), blk)
            for k in range(lib.itila_sc_list_bins(sc, f, 32)):
                seen.setdefault(f[k] - CENTER_HZ, (pos + blk) / SR)
        return seen
    finally:
        lib.itila_sc_free(sc)


def _weak_opened(db: float, weak_hz: float = WEAK_HZ) -> float | None:
    """When a steady weak signal, db under a strong one that stops at 2 s, got its bin."""
    t = np.arange(4 * SR) / SR
    weak = np.full(len(t), 0.05 * 10 ** (-db / 20))
    seen = _opened(0.05 * (t < 2.0), weak, weak_hz)
    return min((s for x, s in seen.items() if abs(x - weak_hz) <= 60), default=None)


def test_the_tail_of_a_strong_dit_opens_no_bin_beside_it() -> None:
    t = np.arange(2 * SR) / SR
    strong = 0.05 * (t < 1.0)
    tail = 0.05 * 10 ** (-28 / 20) * ((t >= 1.0) & (t < 1.09))  # 90 ms, 28 dB down, as it ends
    off = list(_opened(strong, tail))
    assert len(off) == 1 and abs(off[0] - STRONG_HZ) <= 30, off


def test_a_weak_station_beside_a_strong_one_still_gets_a_bin() -> None:
    strong, weak = _keying(0.048, 60.0, 1), _keying(0.06, 60.0, 2)
    off = list(_opened(0.05 * strong, 0.05 * 10 ** (-25 / 20) * weak))
    assert any(abs(x - WEAK_HZ) <= 30 for x in off), off


@pytest.mark.parametrize("db", [25.0, 35.0])
def test_a_caller_beside_a_strong_station_waits_only_until_it_stops(db: float) -> None:
    """A known cost: no bin while the strong one holds its key; one within half a second after."""
    at = _weak_opened(db)
    assert at is not None and 2.0 < at <= 2.5, at


@pytest.mark.parametrize(("db", "weak_hz"), [(15.0, STRONG_HZ + 130.0), (25.0, STRONG_HZ + 200.0)])
def test_a_caller_nearer_in_strength_or_further_off_does_not_wait(
    db: float, weak_hz: float
) -> None:
    at = _weak_opened(db, weak_hz)
    assert at is not None and at < 1.0, at
