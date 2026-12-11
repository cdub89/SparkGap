"""itila2b scanner on its folded front end: itila_sc_decode_ready copies a keyed tone, a bin's SNR
is the strongest scan peak within 75 Hz, a word too short to measure reads -128, a bin is never
freed under its decode, and AFC follows the tone."""
import ctypes as ct
import math
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest
from test_itila2_snr import _keying

REPO = Path(__file__).resolve().parent.parent
SC_LIB, DEC_LIB = REPO / "libitila2b_scanner.so", REPO / "libitila2b.so"
pytestmark = pytest.mark.skipif(not (SC_LIB.exists() and DEC_LIB.exists()),
                                reason="itila2b libraries not built")

FS = 48_000
CENTER, TONE = 7_030_000.0, 5_000.0
BAND = (7_012_000.0, 7_048_000.0)
BLOCK = FS // 10
NOISE_SD = 1e-3           # per I and Q
CLUSTER_HZ = 75.0         # a scan peak this near a bin is the bin's
WDB_MAX = 15              # word_snr slots in ScDecodeResult
NO_WORD_DB = -128
RESULT_SIZE = 304
P = ct.POINTER(ct.c_double)
VP = ct.c_void_p


class ScDecodeResult(ct.Structure):
    _fields_ = [("f_hz", ct.c_double), ("snr", ct.c_double), ("wpm", ct.c_int),
                ("snr500", ct.c_float), ("text", ct.c_char * 256), ("cost", ct.c_double),
                ("n_words", ct.c_ubyte), ("word_snr", ct.c_byte * WDB_MAX)]


def _lib() -> ct.CDLL:
    lib = ct.CDLL(str(SC_LIB))
    lib.itila_sc_create.restype = VP
    lib.itila_sc_create.argtypes = [ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int,
                                    ct.c_int, ct.c_double, ct.c_double, ct.c_double]
    lib.itila_sc_free.argtypes = [VP]
    lib.itila_sc_feed_iq.argtypes = [VP, P, P, ct.c_int]
    lib.itila_sc_set_fold.restype = ct.c_int
    lib.itila_sc_set_fold.argtypes = [VP, ct.c_int]
    lib.itila_sc_set_afc.restype = ct.c_int
    lib.itila_sc_set_afc.argtypes = [VP, ct.c_int]
    lib.itila_sc_get_afc_hz.restype = ct.c_double
    lib.itila_sc_get_afc_hz.argtypes = [VP, ct.c_double]
    lib.itila_sc_set_snr_marks.restype = ct.c_int
    lib.itila_sc_set_snr_marks.argtypes = [VP, ct.c_int]
    lib.itila_sc_set_decoder.argtypes = [VP, VP, VP, VP, VP, ct.c_double]
    lib.itila_sc_set_cost_fn.argtypes = [VP, VP]
    lib.itila_sc_set_decoder_pow.argtypes = [VP, VP, VP]
    lib.itila_sc_set_word_pow.argtypes = [VP, VP]
    lib.itila_sc_decode_ready.restype = ct.c_int
    lib.itila_sc_decode_ready.argtypes = [VP, ct.c_int, ct.POINTER(ScDecodeResult), ct.c_int]
    lib.itila_sc_bin_count.restype = ct.c_int
    lib.itila_sc_bin_count.argtypes = [VP]
    lib.itila_sc_list_bins.restype = ct.c_int
    lib.itila_sc_list_bins.argtypes = [VP, P, ct.c_int]
    lib.itila_sc_exclude.argtypes = [VP, ct.c_double, ct.c_double, ct.c_double]
    lib.itila_sc_excl_released.restype = ct.c_ulonglong
    lib.itila_sc_excl_released.argtypes = [VP]
    return lib


class Scanner:
    """A folded itila2b scanner at 48 kHz with window win (200 Hz samples)."""

    def __init__(self, win: int, snr_marks: bool = False, noise_sd: float = NOISE_SD,
                 energy_win: int = 4096, fold: int = 1) -> None:
        self.lib, self.win, self.noise_sd = _lib(), win, noise_sd
        self.h = self.lib.itila_sc_create(FS, CENTER, 50, 12.0, win, energy_win, 50.0, *BAND)
        assert self.h
        assert self.lib.itila_sc_set_fold(self.h, fold) == fold
        if snr_marks:
            assert self.lib.itila_sc_set_snr_marks(self.h, 1) == 1
        self.results = (ScDecodeResult * 64)()
        self.hooks: object = None
        self.t = 0
        self.rng = np.random.default_rng(1)

    def feed(self, tones: list[tuple[float, float, np.ndarray | None]], seconds: float) -> None:
        """Feed noise plus tones: (offset from CENTER in Hz, amplitude, keying at FS or None for a
        carrier)."""
        for _ in range(round(seconds * 10)):
            n = np.arange(self.t, self.t + BLOCK)
            z = self.noise_sd * (self.rng.standard_normal(BLOCK)
                                 + 1j * self.rng.standard_normal(BLOCK))
            for f, amp, key in tones:
                on = 1.0 if key is None else key[n % len(key)]
                z = z + amp * on * np.exp(2j * np.pi * f * n / FS)
            i, q = np.ascontiguousarray(z.real), np.ascontiguousarray(z.imag)
            self.lib.itila_sc_feed_iq(self.h, i.ctypes.data_as(P), q.ctypes.data_as(P), BLOCK)
            self.t += BLOCK

    def decode(self) -> list[ScDecodeResult]:
        n = self.lib.itila_sc_decode_ready(self.h, self.win, self.results, len(self.results))
        return [ScDecodeResult.from_buffer_copy(self.results[k]) for k in range(n)]

    def bins(self) -> list[float]:
        f = (ct.c_double * 64)()
        return list(f[:self.lib.itila_sc_list_bins(self.h, f, 64)])

    def free(self) -> None:
        self.lib.itila_sc_free(self.h)


class FakeDecoder:
    """Decoder hooks in Python: every window reads TEXT; word powers as set in word_pow."""

    TEXT = b"TEST"

    def __init__(self, on_feed: Callable[[], None] | None = None) -> None:
        self.on_feed, self.freed, self.made = on_feed, [], 0
        self.mark_pow = 0.0
        self.word_pow: list[float] = []
        self.buf = ct.create_string_buffer(self.TEXT)
        self.create = ct.CFUNCTYPE(VP, ct.c_int, ct.c_double)(self._create)
        self.feed = ct.CFUNCTYPE(VP, VP, P, ct.c_int, ct.c_double, ct.c_double)(self._feed)
        feed_pow = ct.CFUNCTYPE(VP, VP, P, P, ct.c_int, ct.c_double, ct.c_double)
        self.feed_pow = feed_pow(self._feed_pow)
        self.free = ct.CFUNCTYPE(None, VP)(self.freed.append)
        self.wpm = ct.CFUNCTYPE(ct.c_double, VP)(lambda h: 20.0)
        self.mark = ct.CFUNCTYPE(ct.c_double, VP)(lambda h: self.mark_pow)
        self.words = ct.CFUNCTYPE(ct.c_int, VP, P, ct.c_int)(self._words)

    def _create(self, rate: int, lpf: float) -> int:
        self.made += 1
        return 1000 + self.made

    def _feed(self, h: int, env: object, n: int, f_khz: float, ev: float) -> int:
        if self.on_feed:
            self.on_feed()
        return ct.addressof(self.buf)

    def _feed_pow(self, h: int, env: object, pw: object, n: int, f_khz: float, ev: float) -> int:
        return self._feed(h, env, n, f_khz, ev)

    def _words(self, h: int, out: ct._Pointer, mx: int) -> int:
        for k, v in enumerate(self.word_pow[:mx]):
            out[k] = v
        return len(self.word_pow)

    def attach(self, sc: Scanner, pow_hooks: bool = False) -> None:
        # the callbacks live as long as the scanner
        sc.hooks = self
        sc.lib.itila_sc_set_decoder(sc.h, ct.cast(self.create, VP), ct.cast(self.feed, VP),
                                    ct.cast(self.free, VP), ct.cast(self.wpm, VP), 1.5)
        if pow_hooks:
            sc.lib.itila_sc_set_decoder_pow(sc.h, ct.cast(self.feed_pow, VP),
                                            ct.cast(self.mark, VP))
            sc.lib.itila_sc_set_word_pow(sc.h, ct.cast(self.words, VP))


def test_the_result_record_is_304_bytes() -> None:
    assert ct.sizeof(ScDecodeResult) == RESULT_SIZE


@pytest.mark.parametrize("fold", [1, 0])
def test_decode_ready_copies_a_keyed_tone_with_the_itila2b_decoder(fold: int) -> None:
    """Folded (production) and the 12 kHz fallback copy the same text; the fold holds once IQ is
    fed."""
    dec = ct.CDLL(str(DEC_LIB))
    win = 2_000                                                 # 10 s windows
    sc = Scanner(win, fold=fold)
    hooks = (dec.itila_create, dec.itila_feed, dec.itila_free, dec.itila_get_wpm)
    cast = [ct.cast(f, VP) for f in hooks]
    sc.lib.itila_sc_set_decoder(sc.h, *cast, 1.5)
    sc.lib.itila_sc_set_cost_fn(sc.h, ct.cast(dec.itila_get_last_cost, VP))
    key = _keying("CQ TEST DE W1AW W1AW ", 25, FS, 40 * FS)
    got: list[ScDecodeResult] = []
    try:
        for _ in range(32):
            sc.feed([(TONE, 0.05, key)], 1.0)
            got += [r for r in sc.decode() if abs(r.f_hz - (CENTER + TONE)) < CLUSTER_HZ]
        assert sc.lib.itila_sc_set_fold(sc.h, 1 - fold) == fold
    finally:
        sc.free()
    assert len(got) >= 2
    text = " ".join(r.text.decode() for r in got)
    assert "CQ TEST DE W1AW W1AW" in text
    assert all(abs(r.wpm - 25) <= 2 and r.cost < 10.0 and r.snr > 12.0 for r in got)


# energy_win: 11.7 Hz scan bins, so two tones inside 75 Hz of a bin are two peaks
FINE_SCAN = 16_384


Tones = list[tuple[float, float, np.ndarray | None]]


def _snr_by_bin(sc: Scanner, tones: Tones) -> dict[float, list[float]]:
    """Each bin's SNR readings over 2 s, one every 0.1 s (one scan's reading moves a dB or two)."""
    out: dict[float, list[float]] = {}
    for _ in range(20):
        sc.feed(tones, 0.1)
        for r in sc.decode():
            out.setdefault(r.f_hz, []).append(r.snr)
    return out


def test_a_bins_snr_is_the_strongest_scan_peak_within_75_hz() -> None:
    """A bin made on one tone, then two tones 50 Hz either side of it, 20 dB apart: every scan the
    bin reads the strong one, not the weak one, and neither makes a bin."""
    sc = Scanner(20, energy_win=FINE_SCAN)
    FakeDecoder().attach(sc)
    strong, weak = 0.02, 0.002
    try:
        sc.feed([(TONE, strong, None)], 2.0)
        (f_bin,) = sc.bins()
        sc.decode()
        lo, hi = f_bin - CENTER - 50.0, f_bin - CENTER + 50.0
        both = _snr_by_bin(sc, [(lo, strong, None), (hi, weak, None)])
        alone = _snr_by_bin(sc, [(lo, strong, None)])
        weak_only = _snr_by_bin(sc, [(hi, weak, None)])
        assert sc.bins() == [f_bin]
    finally:
        sc.free()
    assert list(both) == list(alone) == list(weak_only) == [f_bin]
    assert float(np.median(both[f_bin])) == pytest.approx(float(np.median(alone[f_bin])), abs=2.0)
    assert min(both[f_bin]) > max(weak_only[f_bin]) + 10.0


def test_a_scan_peak_goes_to_the_nearest_bin() -> None:
    """Two bins 100 Hz apart; a weak tone 60 Hz from the first and 40 Hz from the second, inside
    75 Hz of both: the second reads it, the first keeps its last reading."""
    sc = Scanner(20, energy_win=FINE_SCAN)
    FakeDecoder().attach(sc)
    strong, weak = 0.02, 0.002
    try:
        sc.feed([(TONE, strong, None)], 2.0)
        sc.feed([(TONE, strong, None), (TONE + 100.0, strong, None)], 2.0)
        f1, f2 = sorted(sc.bins())
        assert f2 - f1 == pytest.approx(100.0, abs=5.0)
        before = _snr_by_bin(sc, [(TONE, strong, None), (TONE + 100.0, strong, None)])
        after = _snr_by_bin(sc, [(f1 - CENTER + 60.0, weak, None)])
        assert sorted(sc.bins()) == [f1, f2]
    finally:
        sc.free()
    assert set(after) == {f1, f2}
    # the weak tone's reading
    assert max(after[f2]) < min(before[f2]) - 10.0
    assert set(after[f1]) <= set(before[f1])                                 # no new reading: stale


def test_word_db_reads_minus_128_for_a_word_with_no_power() -> None:
    sc = Scanner(200, snr_marks=True)
    fake = FakeDecoder()
    fake.attach(sc, pow_hooks=True)
    n0 = 2 * NOISE_SD ** 2 / FS                                  # input noise power per Hz
    fake.mark_pow = 1e4 * n0                                    # about 13 dB in 500 Hz
    fake.word_pow = [math.nan, 0.0, fake.mark_pow, 1e30, -1.0, math.inf]
    try:
        sc.feed([(TONE, 0.02, None)], 2.0)
        res = sc.decode()
        fake.word_pow = [fake.mark_pow] * (WDB_MAX + 1)          # more words than the record holds
        sc.feed([(TONE, 0.02, None)], 1.0)
        more = sc.decode()
    finally:
        sc.free()
    assert res and more
    r = res[-1]
    assert math.isfinite(r.snr500)
    assert r.n_words == 6
    expect = [NO_WORD_DB, NO_WORD_DB, math.floor(r.snr500 + 0.5), 127, NO_WORD_DB, NO_WORD_DB]
    assert list(r.word_snr[:6]) == expect
    assert more[-1].n_words == 0


def test_a_bin_is_not_freed_while_its_window_is_decoded() -> None:
    """The decode excludes its own bin and feeds a scan while the lock is released: the sweep skips
    the bin in decode; the next scan after the decode releases it and frees its handle."""
    sc = Scanner(200)
    seen: list[tuple[int, list[int]]] = []

    def evict_under_decode() -> None:
        if seen:
            return
        (f,) = sc.bins()
        sc.lib.itila_sc_exclude(sc.h, f - 10.0, f + 10.0, 60.0)
        sc.feed([(TONE, 0.02, None)], 0.5)                       # several scans
        seen.append((sc.lib.itila_sc_bin_count(sc.h), list(fake.freed)))

    fake = FakeDecoder(evict_under_decode)
    fake.attach(sc)
    try:
        sc.feed([(TONE, 0.02, None)], 2.0)
        assert sc.lib.itila_sc_bin_count(sc.h) == 1
        res = sc.decode()
        assert seen == [(1, [])]
        assert res and res[0].text == FakeDecoder.TEXT
        sc.feed([(TONE, 0.02, None)], 0.2)
        assert sc.lib.itila_sc_bin_count(sc.h) == 0
        assert fake.freed == [1001]
        assert sc.lib.itila_sc_excl_released(sc.h) == 1
    finally:
        sc.free()


@pytest.mark.parametrize("shift", [35.0, -35.0])
def test_afc_settles_on_the_tone(shift: float) -> None:
    """The itila2 AFC test on itila2b's folded front end: 25 WPM dits, then the tone moves."""
    sc = Scanner(6_000, noise_sd=1e-4)
    assert sc.lib.itila_sc_set_afc(sc.h, 1) == 1
    dits = ((np.arange(FS) // int(0.048 * FS)) % 2 == 0).astype(float)
    try:
        sc.feed([(TONE, 0.01, dits)], 15.0)
        (f,) = [b for b in sc.bins() if abs(b - (CENTER + TONE)) < 30.0]
        before = sc.lib.itila_sc_get_afc_hz(sc.h, f)
        sc.feed([(TONE + shift, 0.01, dits)], 10.0)
        after = sc.lib.itila_sc_get_afc_hz(sc.h, f)
    finally:
        sc.free()
    assert abs(before) < 6.0
    assert abs(after - before - shift) < 2.0
