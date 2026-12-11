"""itila2b decoder core: the sender model reads standard, heavy and light fists from their own
timing; noise gives no text; a word across a window edge is carried whole; the API itila2's callers
use is there."""
import ctypes as ct
from pathlib import Path

import numpy as np
import pytest

_LIB = Path(__file__).resolve().parent.parent / "libitila2b.so"
if not _LIB.exists():
    pytest.skip("libitila2b.so not built", allow_module_level=True)
lib = ct.CDLL(str(_LIB))
P = ct.POINTER(ct.c_double)
PI = ct.POINTER(ct.c_int)
lib.itila_create.restype = ct.c_void_p
lib.itila_create.argtypes = [ct.c_int, ct.c_double]
lib.itila_feed.restype = ct.c_char_p
lib.itila_feed.argtypes = [ct.c_void_p, P, ct.c_int, ct.c_double, ct.c_double]
lib.itila_feed_pow.restype = ct.c_char_p
lib.itila_feed_pow.argtypes = [ct.c_void_p, P, P, ct.c_int, ct.c_double, ct.c_double]
lib.itila_free.argtypes = [ct.c_void_p]
lib.itila_get_wpm.restype = ct.c_double
lib.itila_get_wpm.argtypes = [ct.c_void_p]
lib.itila_get_last_cost.restype = ct.c_double
lib.itila_get_last_cost.argtypes = [ct.c_void_p]
lib.itila_get_mark_power.restype = ct.c_double
lib.itila_get_mark_power.argtypes = [ct.c_void_p]
lib.itila2_get_word_pow.argtypes = [ct.c_void_p, P, ct.c_int]
lib.itila_set_known_calls.argtypes = [ct.c_char_p, ct.c_int, ct.c_double]
lib.itila2_set_monitor.argtypes = [ct.c_void_p, ct.c_int, ct.c_char_p, ct.c_double]
lib.itila2_set_opts.argtypes = [ct.c_void_p, ct.c_int]
lib.itila2_stream_step.argtypes = [ct.c_void_p, P, ct.c_int, ct.c_int, ct.c_double, ct.c_char_p,
                                   ct.c_char_p, ct.c_int, PI, P, ct.c_int]
lib.itila2b_test_decode_runs.argtypes = [PI, PI, ct.c_int, ct.c_double, ct.c_char_p, ct.c_int]

RATE_HZ = 200
DIT_20WPM = 12            # samples
NO_COST = 999.0
MORSE = {
    'A': '.-', 'B': '-...', 'C': '-.-.', 'D': '-..', 'E': '.', 'F': '..-.', 'G': '--.',
    'H': '....', 'I': '..', 'J': '.---', 'K': '-.-', 'L': '.-..', 'M': '--', 'N': '-.',
    'O': '---', 'P': '.--.', 'Q': '--.-', 'R': '.-.', 'S': '...', 'T': '-', 'U': '..-',
    'V': '...-', 'W': '.--', 'X': '-..-', 'Y': '-.--', 'Z': '--..', '1': '.----',
    '7': '--...', '3': '...--', '5': '.....', '9': '----.'}


def _runs(text: str, dit: float, dah: float, elem: float, letter: float, word: float,
          jitter: float = 0.0) -> list[tuple[int, int]]:
    """(is_mark, samples) of text keyed with these lengths in samples,
    each spread by jitter (log sd)."""
    rng = np.random.default_rng(1)

    def n(x: float) -> int:
        return max(2, round(x * float(np.exp(jitter * rng.standard_normal()))))
    out: list[tuple[int, int]] = [(0, int(word))]
    for wi, w in enumerate(text.split()):
        if wi:
            out.append((0, n(word)))
        for ci, ch in enumerate(w):
            if ci:
                out.append((0, n(letter)))
            for ei, el in enumerate(MORSE[ch]):
                if ei:
                    out.append((0, n(elem)))
                out.append((1, n(dit if el == '.' else dah)))
    out.append((0, int(word)))
    return out


def _decode_runs(runs: list[tuple[int, int]]) -> str:
    m = (ct.c_int * len(runs))(*[r[0] for r in runs])
    d = (ct.c_int * len(runs))(*[r[1] for r in runs])
    buf = ct.create_string_buffer(2048)
    assert lib.itila2b_test_decode_runs(m, d, len(runs), 4.0, buf, len(buf)) >= 0
    return buf.value.decode()


def _key(runs: list[tuple[int, int]], lead_s: float = 1.0, tail_s: float = 2.0) -> np.ndarray:
    x = [0.0] * int(lead_s * RATE_HZ)
    for is_mark, dur in runs:
        x += [float(is_mark)] * dur
    x += [0.0] * int(tail_s * RATE_HZ)
    return np.array(x)


def _noisy(key: np.ndarray, noise: float = 0.05, seed: int = 0) -> np.ndarray:
    hiss = noise * np.random.default_rng(seed).standard_normal(len(key))
    return np.ascontiguousarray(np.abs(0.02 + key + hiss))


def _env(runs: list[tuple[int, int]], lead_s: float = 1.0, tail_s: float = 2.0) -> np.ndarray:
    return _noisy(_key(runs, lead_s, tail_s))


def _feed(h: int, env: np.ndarray) -> str:
    r = lib.itila_feed(h, env.ctypes.data_as(P), len(env), 7030.0, 1.5)
    return r.decode() if r else ''


@pytest.fixture
def dec():
    h = lib.itila_create(RATE_HZ, 100.0)
    yield h
    lib.itila_free(h)


TEXT = "CQ CQ DE WX7V WX7V K MY NAME IS HUGH"


def test_standard_timing() -> None:
    u = DIT_20WPM
    assert _decode_runs(_runs(TEXT, u, 3 * u, u, 3 * u, 7 * u)) == TEXT


def test_heavy_fist_keeps_short_element_gaps() -> None:
    """Element gaps of 0.6 dit, dahs of 3.5 (WX7V's sideswiper): X, 7 and V stay whole."""
    u = DIT_20WPM
    assert _decode_runs(_runs(TEXT, u, 3.5 * u, 0.6 * u, 4 * u, 10 * u, jitter=0.08)) == TEXT


def test_light_fist_keeps_letters_whole() -> None:
    """Element gaps of 2.2 dits, letter gaps of 5.5 (K3ECT's straight key): M is not T T."""
    u = DIT_20WPM
    assert _decode_runs(_runs(TEXT, u, 3.6 * u, 2.2 * u, 5.5 * u, 12 * u, jitter=0.08)) == TEXT


def test_feed_reads_an_envelope_and_reports(dec) -> None:
    u = DIT_20WPM
    env = _env(_runs(TEXT, u, 3 * u, u, 3 * u, 7 * u))
    assert _feed(dec, env) == TEXT
    assert 18.0 <= lib.itila_get_wpm(dec) <= 22.0
    assert lib.itila_get_last_cost(dec) < 10.0


def test_noise_gives_no_text(dec) -> None:
    env = np.ascontiguousarray(np.abs(0.05 * np.random.default_rng(3).standard_normal(6000)))
    assert _feed(dec, env) == ''
    assert lib.itila_get_last_cost(dec) == NO_COST


def test_a_word_across_the_window_edge_is_carried(dec) -> None:
    u = DIT_20WPM
    env = _env(_runs(TEXT, u, 3 * u, u, 3 * u, 7 * u), tail_s=4.0)
    cut = len(env) // 2
    while env[cut] < 0.5:                    # the edge falls inside a mark
        cut += 1
    first, second = _feed(dec, env[:cut].copy()), _feed(dec, env[cut:].copy())
    assert f"{first} {second}".split() == TEXT.split()


def test_two_senders_each_at_their_own_level_and_timing(dec) -> None:
    """A strong heavy fist, then one 40 dB down with long element gaps, in one window."""
    u = DIT_20WPM
    a = _key(_runs("CQ CQ DE WX7V WX7V K", u, 3.5 * u, 0.6 * u, 4 * u, 10 * u), tail_s=2.5)
    b = _key(_runs("WX7V DE K3ECT K3ECT MY NAME IS HUGH", u, 3.6 * u, 2.2 * u, 5.5 * u, 12 * u),
             lead_s=0.0)
    env = _noisy(np.concatenate([100.0 * a, b]))             # one noise floor under both
    assert _feed(dec, env) == "CQ CQ DE WX7V WX7V K WX7V DE K3ECT K3ECT MY NAME IS HUGH"


def test_feed_pow_gives_a_power_per_word(dec) -> None:
    u = DIT_20WPM
    env = _env(_runs("CQ DE WX7V WX7V K", u, 3 * u, u, 3 * u, 7 * u))
    pw = np.ascontiguousarray(env ** 2)
    r = lib.itila_feed_pow(dec, env.ctypes.data_as(P), pw.ctypes.data_as(P), len(env), 7030.0, 1.5)
    assert r.decode() == "CQ DE WX7V WX7V K"
    assert 0.8 < lib.itila_get_mark_power(dec) < 1.3
    out = (ct.c_double * 16)()
    assert lib.itila2_get_word_pow(dec, out, 16) == 5
    # DE and the calls; CQ and K are too short or fine
    assert all(0.8 < out[i] < 1.3 for i in (1, 2, 3))


def test_stream_step_commits_at_a_word_gap(dec) -> None:
    u = DIT_20WPM
    env = _env(_runs(TEXT, u, 3 * u, u, 3 * u, 7 * u), tail_s=0.0)
    env = np.ascontiguousarray(env[:len(env) - 7 * u - 20])  # the window ends inside HUGH's H
    stable, live = ct.create_string_buffer(512), ct.create_string_buffer(512)
    last, ev = ct.c_int(-1), ct.c_double(0.0)
    cut = lib.itila2_stream_step(dec, env.ctypes.data_as(P), len(env), 0, 1.5, stable, live, 512,
                                 ct.byref(last), ct.byref(ev), -1)
    assert 0 < cut < len(env)
    assert stable.value.decode() == "CQ CQ DE WX7V WX7V K MY NAME IS"
    assert live.value.decode().startswith("HUG")
    assert 0 <= last.value < cut and ev.value > 0.0


def _step(h: int, env: np.ndarray, commit_from: int = 0) -> tuple[int, str, str]:
    stable, live = ct.create_string_buffer(1024), ct.create_string_buffer(1024)
    last, ev = ct.c_int(-1), ct.c_double(0.0)
    env = np.ascontiguousarray(env)
    cut = lib.itila2_stream_step(h, env.ctypes.data_as(P), len(env), commit_from, 1.5, stable, live,
                                 1024, ct.byref(last), ct.byref(ev), -1)
    return cut, stable.value.decode(), live.value.decode()


def test_stream_steps_on_a_sliding_window_follow_a_new_sender(dec) -> None:
    """A heavy fist, then a light one, through a 20 s window in 0.5 s steps: the models are fitted
    again as new keying comes in, so the second sender is read with its own timing."""
    u = DIT_20WPM
    a = _key(_runs("CQ CQ DE WX7V WX7V K", u, 3.5 * u, 0.6 * u, 4 * u, 10 * u), tail_s=2.5)
    b = _key(_runs("WX7V DE K3ECT K3ECT MY NAME IS HUGH", u, 3.6 * u, 2.2 * u, 5.5 * u, 12 * u),
             lead_s=0.0, tail_s=3.0)
    env = _noisy(np.concatenate([a, b]))
    win, hop = 20 * RATE_HZ, RATE_HZ // 2
    texts: list[str] = []
    last = ("", "")
    ends = list(range(4 * RATE_HZ, len(env) + 1, hop))
    for end in ends:
        _, stable, live = _step(dec, env[max(0, end - win):end])
        last = (stable, live)
        texts.append(f"{stable} {live}".strip())
    again = _step(dec, env[max(0, ends[-1] - win):ends[-1]])
    assert again[1:] == last                                 # the same window again: the same text
    assert any("CQ CQ DE WX7V WX7V K" in t for t in texts)
    assert any("WX7V DE K3ECT K3ECT" in t for t in texts)
    assert texts[-1].endswith("K3ECT MY NAME IS HUGH")


def test_monitor_words_and_no_op_options(dec) -> None:
    assert lib.itila2_set_opts(dec, 24) == 0
    assert lib.itila2_set_monitor(dec, 1, b"WX7V\nK3ECT", 4.0) == 0
    assert lib.itila2_set_monitor(dec, 1, None, 0.0) == 0


def test_known_call_bonus_keeps_a_call_whole(dec) -> None:
    """A borderline letter gap inside a known call (itila2's test, same contract)."""
    u = DIT_20WPM
    runs = _runs("CQ CQ DE K1VUT K1VUT K", u, 3 * u, u, 3 * u, 7 * u)
    marks = 0
    for i, (is_mark, _) in enumerate(runs):  # stretch the V-U gap of the first K1VUT
        marks += is_mark
        if marks == 32 and is_mark:                           # CQ CQ DE = 19 marks, K 1 V = 13
            runs[i + 1] = (0, int(4.4 * u))
            break
    lib.itila_set_known_calls(None, 0, 0.0)
    plain = _decode_runs(runs)
    lib.itila_set_known_calls(b"K1VUT", 5, 6.0)
    try:
        assert "K1VUT K1VUT" in _decode_runs(runs)
    finally:
        lib.itila_set_known_calls(None, 0, 0.0)
    assert plain.replace(" ", "") == "CQCQDEK1VUTK1VUTK"
