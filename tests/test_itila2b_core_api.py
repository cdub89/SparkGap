"""itila2b decoder core through its exports: the known-call set swapped, input that is no number,
windows outside the length limits, the speed range ends and a word too short for a power."""
import ctypes as ct
import math
from collections.abc import Iterator

import numpy as np
import pytest
from test_itila2b_core import DIT_20WPM, RATE_HZ, TEXT, P, _decode_runs, _env, _feed, _runs, lib

MAX_ENV = 16_384          # samples: itila2b_core.c's longest window
NO_COST = 999.0
WPM_MIN, WPM_MAX = 8.0, 35.0
KNOWN_BONUS = 6.0


@pytest.fixture
def dec() -> Iterator[int]:
    h = lib.itila_create(RATE_HZ, 100.0)
    yield h
    lib.itila_free(h)


def _borderline_k1vut() -> list[tuple[int, int]]:
    """CQ CQ DE K1VUT K1VUT K with the V-U gap of the first K1VUT stretched to 4.4 dits."""
    u = DIT_20WPM
    runs = _runs("CQ CQ DE K1VUT K1VUT K", u, 3 * u, u, 3 * u, 7 * u)
    marks = 0
    for i, (is_mark, _) in enumerate(runs):
        marks += is_mark
        if marks == 32 and is_mark:                           # CQ CQ DE = 19 marks, K 1 V = 13
            runs[i + 1] = (0, int(4.4 * u))
            break
    return runs


def _known(calls: bytes | None, bonus: float = KNOWN_BONUS) -> int:
    return lib.itila_set_known_calls(calls, len(calls) if calls else 0, bonus)


def test_known_calls_swapped_twice_still_give_the_bonus() -> None:
    """Each swap frees the set before the last; the third set read after it is the one in force."""
    runs = _borderline_k1vut()
    try:
        assert _known(None) == 0
        plain = _decode_runs(runs)
        assert "K1VUT K1VUT" not in plain
        assert _known(b"W1AW") == 1
        # a repeat and a 15-letter line dropped
        assert _known(b"K1VUT\nW1AW\nK1VUT\r\nTOOLONGCALLSIGN") == 2
        assert "K1VUT K1VUT" in _decode_runs(runs)
        assert _known(b"K1VUT") == 1                                    # frees the W1AW set
        assert "K1VUT K1VUT" in _decode_runs(runs)
        # no bonus: the set is cleared
        assert _known(b"K1VUT", 0.0) == 0
        assert _decode_runs(runs) == plain
    finally:
        _known(None)


def test_nan_and_inf_samples_read_as_zero() -> None:
    u = DIT_20WPM
    env = _env(_runs(TEXT, u, 3 * u, u, 3 * u, 7 * u))
    bad = np.arange(150, len(env), 97)                       # gaps and marks alike
    odd, zero = env.copy(), env.copy()
    odd[bad] = np.resize([np.nan, np.inf, -np.inf], len(bad))
    zero[bad] = 0.0
    got = []
    for x in (odd, zero):
        h = lib.itila_create(RATE_HZ, 100.0)
        try:
            text = _feed(h, np.ascontiguousarray(x))
            got.append((text, lib.itila_get_wpm(h), lib.itila_get_last_cost(h)))
        finally:
            lib.itila_free(h)
    assert got[0] == got[1]
    assert got[0][0] == TEXT


@pytest.mark.parametrize("n", [RATE_HZ - 1, MAX_ENV + 1])
def test_a_window_under_1_s_or_over_max_env_gives_no_text(dec: int, n: int) -> None:
    u = DIT_20WPM
    env = _env(_runs(TEXT + " " + TEXT + " " + TEXT, u, 3 * u, u, 3 * u, 7 * u), tail_s=40.0)
    assert len(env) > MAX_ENV
    assert _feed(dec, np.ascontiguousarray(env[:n])) == ''
    assert lib.itila_get_last_cost(dec) == NO_COST
    assert _feed(dec, np.ascontiguousarray(env[:MAX_ENV])).startswith(TEXT)


@pytest.mark.parametrize("wpm", [WPM_MIN, WPM_MAX])
def test_keying_at_the_ends_of_the_speed_range_decodes(dec: int, wpm: float) -> None:
    u = 1.2 * RATE_HZ / wpm
    env = _env(_runs(TEXT, u, 3 * u, u, 3 * u, 7 * u))
    assert _feed(dec, env) == TEXT
    assert lib.itila_get_wpm(dec) == pytest.approx(wpm, rel=0.05)


def test_a_one_dit_word_has_no_power(dec: int) -> None:
    """E is a single dit: too few key-down samples for a power (mark_power), so NAN."""
    u = DIT_20WPM
    text = "CQ DE WX7V E WX7V K"
    env = _env(_runs(text, u, 3 * u, u, 3 * u, 7 * u))
    pw = np.ascontiguousarray(env ** 2)
    r = lib.itila_feed_pow(dec, env.ctypes.data_as(P), pw.ctypes.data_as(P), len(env), 7030.0, 1.5)
    assert r.decode() == text
    out = (ct.c_double * 8)()
    assert lib.itila2_get_word_pow(dec, out, 8) == 6
    assert math.isnan(out[3])
    assert all(0.8 < out[i] < 1.3 for i in (0, 1, 2, 4, 5))
