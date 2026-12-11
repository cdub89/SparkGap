"""itila2b scanner: each bin's envelope is a ring the feed fills and the decode drains.  A window is
the same whenever it is taken, across the ring's wrap; a full ring drops the newest samples; the
power kept beside it follows the same samples; the Live Monitor keeps the newest."""
import ctypes as ct

import numpy as np
import pytest
from test_itila2b_scanner_decode import CENTER, TONE, VP, P, Scanner

WIN = 6_000
ENV_CAP = 15_000                   # SC_ENV_CAP
POW_CAP = WIN * 3 // 2             # power kept for samples within 1.5 windows of the oldest held
MON_KEEP, MON_TRIM_AT = 8_000, ENV_CAP - 2_000
SECONDS = 190                      # 38,000 samples at 200 Hz: the ring wraps twice


class Windows:
    """Decoder hooks that keep the envelope and power of every window of the bin on the tone."""

    def __init__(self, sc: Scanner) -> None:
        self.env: list[np.ndarray] = []
        self.pow: list[np.ndarray] = []
        self.buf = ct.create_string_buffer(b"")
        self.hooks = [ct.CFUNCTYPE(VP, ct.c_int, ct.c_double)(lambda r, f: 1),
                      ct.CFUNCTYPE(VP, VP, P, ct.c_int, ct.c_double, ct.c_double)(self._feed),
                      ct.CFUNCTYPE(None, VP)(lambda h: None),
                      ct.CFUNCTYPE(ct.c_double, VP)(lambda h: 20.0),
                      ct.CFUNCTYPE(VP, VP, P, P, ct.c_int, ct.c_double, ct.c_double)(self._feed_pow),
                      ct.CFUNCTYPE(ct.c_double, VP)(lambda h: 0.0)]
        sc.hooks = self
        c = [ct.cast(f, VP) for f in self.hooks]
        sc.lib.itila_sc_set_decoder(sc.h, c[0], c[1], c[2], c[3], 1.5)
        sc.lib.itila_sc_set_decoder_pow(sc.h, c[4], c[5])

    @staticmethod
    def _on_tone(f_khz: float) -> bool:
        return abs(f_khz * 1000.0 - (CENTER + TONE)) < 75.0

    def _feed(self, h: int, env: object, n: int, f: float, ev: float) -> int:
        if self._on_tone(f):
            self.env.append(np.ctypeslib.as_array(env, (n,)).copy())
        return ct.addressof(self.buf)

    def _feed_pow(self, h: int, env: object, pw: object, n: int, f: float, ev: float) -> int:
        if self._on_tone(f):
            self.pow.append(np.ctypeslib.as_array(pw, (n,)).copy())
        return self._feed(h, env, n, f, ev)


def _run(decode_at) -> tuple[Windows, int]:
    """A carrier for SECONDS, fed a second at a time; decode after second t when decode_at(t)."""
    sc = Scanner(WIN, snr_marks=True)
    w = Windows(sc)
    sc.lib.itila_sc_env_drops.restype = ct.c_ulonglong
    sc.lib.itila_sc_env_drops.argtypes = [VP]
    try:
        for t in range(1, SECONDS + 1):
            sc.feed([(TONE, 0.02, None)], 1.0)
            if decode_at(t):
                sc.decode()
        return w, sc.lib.itila_sc_env_drops(sc.h)
    finally:
        sc.free()


@pytest.fixture(scope="module")
def every_second() -> tuple[np.ndarray, np.ndarray]:
    """The bin's envelope and power as one stream: drained every second, never near full."""
    w, drops = _run(lambda t: True)
    assert drops == 0 and len(w.env) * WIN > 2 * ENV_CAP
    env, pw = np.concatenate(w.env), np.concatenate(w.pow)
    assert not np.isnan(pw).any()
    return env, pw


def test_windows_are_the_same_whenever_they_are_taken(every_second) -> None:
    """Drained every 50 s (up to 10,000 samples held, past the power's 9,000): the same envelope across
    both wraps; the power the same where kept, NAN for samples that came while 9,000 were held."""
    env, pw = every_second
    w, drops = _run(lambda t: t % 50 == 0)
    e, p = np.concatenate(w.env), np.concatenate(w.pow)
    assert drops == 0 and len(e) >= 4 * WIN
    assert np.array_equal(e, env[:len(e)])
    kept = ~np.isnan(p)
    assert np.array_equal(p[kept], pw[:len(p)][kept]) and (~kept).sum() > 0


def test_a_full_ring_drops_the_newest_samples(every_second) -> None:
    """Not drained for 90 s: the ring keeps its first 15,000 samples and drops the rest until a window
    is taken; the power past 9,000 held is not kept."""
    env, pw = every_second
    w, drops = _run(lambda t: t >= 90)
    assert drops > 0
    e, p = np.concatenate(w.env), np.concatenate(w.pow)
    assert np.array_equal(e[:ENV_CAP], env[:ENV_CAP])
    assert np.array_equal(e[ENV_CAP:], env[ENV_CAP + drops:ENV_CAP + drops + len(e) - ENV_CAP])
    assert np.array_equal(p[:POW_CAP], pw[:POW_CAP]) and np.isnan(p[POW_CAP:ENV_CAP]).all()
    assert np.array_equal(p[ENV_CAP:], pw[ENV_CAP + drops:ENV_CAP + drops + len(p) - ENV_CAP])


def test_the_monitor_keeps_the_newest_samples() -> None:
    """The monitor holds everything until 13,000, then the newest 8,000; a read is the newest `max`
    samples, ending at end_sample, the same samples in every read that holds them, across wraps."""
    sc = Scanner(WIN)
    lib = sc.lib
    lib.itila_sc_monitor_open.restype = ct.c_int
    lib.itila_sc_monitor_open.argtypes = [VP, ct.c_double]
    lib.itila_sc_monitor_read.restype = ct.c_int
    lib.itila_sc_monitor_read.argtypes = [VP, P, ct.c_int, ct.POINTER(ct.c_longlong), P]
    buf, small, end, afc = np.empty(ENV_CAP), np.empty(500), ct.c_longlong(), ct.c_double()
    seen: dict[int, float] = {}
    trims, last, e = 0, 0, 0
    try:
        assert lib.itila_sc_monitor_open(sc.h, CENTER + TONE) == 1
        for _ in range(SECONDS * 2):
            sc.feed([(TONE, 0.02, None)], 0.5)
            n = lib.itila_sc_monitor_read(sc.h, buf.ctypes.data_as(P), ENV_CAP, ct.byref(end), ct.byref(afc))
            e = end.value
            assert n == e if e <= MON_TRIM_AT else MON_KEEP <= n <= MON_TRIM_AT
            trims += n < last
            last = n
            for k, v in zip(range(e - n, e), buf[:n]):
                assert seen.setdefault(k, v) == v
            m = lib.itila_sc_monitor_read(sc.h, small.ctypes.data_as(P), len(small), ct.byref(end), ct.byref(afc))
            assert m == min(n, len(small)) and end.value == e and np.array_equal(small[:m], buf[n - m:n])
        assert e > 2 * ENV_CAP and trims >= 3
    finally:
        sc.free()
