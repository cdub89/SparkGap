"""itila2b scanner, tone lock: a blank and a restore are events on the bin's envelope ring, applied
as each window is copied.  Every window reads as the old in-place edits made it: a blank holds the
sample before it, a restore puts the samples back at float precision, a blank after a window is
taken reaches only the windows after it, and a blank past TL_SAVE is skipped.  The scanner's tone
lock functions are static, so the test builds tests/itila2b_scanner_shim.c, which includes
itila2b_scanner.c and wraps them."""
import ctypes as ct
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parent.parent
SHIM_SRC = REPO / "tests" / "itila2b_scanner_shim.c"
P, VP, LL = ct.POINTER(ct.c_double), ct.c_void_p, ct.c_longlong

TL_SAVE = 3_000        # samples a held over may blank
OVER_WORDS = 24        # TL_OVER_WORDS
ENV_CAP = 15_000       # SC_ENV_CAP


@pytest.fixture(scope="session")
def shim(tmp_path_factory: pytest.TempPathFactory) -> ct.CDLL:
    gcc = shutil.which("gcc") or ""
    if not gcc:
        pytest.skip("gcc not found")
    crt = subprocess.run([gcc, "-print-file-name=crtfastmath.o"], check=False, capture_output=True,
                         text=True).stdout.strip()
    out = tmp_path_factory.mktemp("shim") / "libitila2b_scanner_shim.so"
    cmd = [gcc, "-O3", "-ffast-math", "-shared", "-fPIC", "-pthread", f"-I{REPO}", "-o", str(out),
           str(SHIM_SRC), "-lm"] + ([crt] if Path(crt).is_file() else [])
    subprocess.run(cmd, check=True)
    lib = ct.CDLL(str(out))
    lib.shim_sc.restype = VP
    lib.shim_sc_free.argtypes = [VP]
    lib.shim_blanked.restype = ct.c_ulonglong
    lib.shim_blanked.argtypes = [VP]
    lib.shim_bin.restype = VP
    for name in ("shim_bin_free", "shim_prepare", "shim_restore"):
        getattr(lib, name).argtypes = [VP]
    lib.shim_tail.restype = lib.shim_tot.restype = LL
    lib.shim_tail.argtypes = lib.shim_tot.argtypes = [VP]
    lib.shim_push.argtypes = [VP, P, ct.c_int]
    lib.shim_consume.argtypes = [VP, ct.c_int]
    lib.shim_blank.argtypes = [VP, LL, LL, ct.c_int]
    lib.shim_flush.argtypes = [VP, VP]
    lib.shim_window.argtypes = [VP, LL, ct.c_int, P]
    return lib


class InPlace:
    """The envelope as the scanner kept it before the events: blanks written into the buffer, the
    originals saved as floats (TL_SAVE of them) and written back, last word first, on a restore."""

    def __init__(self) -> None:
        self.buf: dict[int, float] = {}
        self.tail = self.tot = 0
        self.saved: list[float] = []
        self.words: list[tuple[int, int, int]] = []
        self.kept = False
        self.blanked = 0

    def push(self, v: np.ndarray) -> None:
        for x in v:
            self.buf[self.tot] = float(x)
            self.tot += 1

    def consume(self, n: int) -> None:
        for k in range(self.tail, self.tail + n):
            del self.buf[k]
        self.tail += n

    def blank(self, k0: int, k1: int, wide: bool) -> None:
        k1, k0, s0 = min(k1, self.tot), max(k0, self.tail + 1), -1
        if k0 < k1 and not wide and len(self.saved) + k1 - k0 <= TL_SAVE:
            s0, hold = len(self.saved), self.buf[k0 - 1]
            for k in range(k0, k1):
                self.saved.append(float(np.float32(self.buf[k])))
                self.buf[k] = hold
        self.words.append((k0, k1, s0))

    def restore(self) -> None:
        for k0, k1, s0 in reversed(self.words):
            if s0 >= 0:
                for k in range(max(k0, self.tail), k1):
                    self.buf[k] = self.saved[s0 + k - k0]
        self.words = [(k0, k1, -1) for k0, k1, _ in self.words]
        self.kept = True

    def flush(self) -> None:
        if not self.kept:
            self.blanked += sum(s0 >= 0 for _, _, s0 in self.words)
        self.words, self.saved, self.kept = [], [], False

    def window(self, a: int, n: int) -> np.ndarray:
        return np.array([self.buf[k] for k in range(a, a + n)])


class Both:
    """The scanner's bin through the shim and the in-place model, driven alike."""

    def __init__(self, lib: ct.CDLL) -> None:
        self.lib, self.sc, self.b, self.m = lib, lib.shim_sc(), lib.shim_bin(), InPlace()
        lib.shim_prepare(self.b)

    def close(self) -> None:
        self.lib.shim_bin_free(self.b)
        self.lib.shim_sc_free(self.sc)

    def push(self, v: np.ndarray) -> None:
        v = np.ascontiguousarray(v, dtype=np.float64)
        self.lib.shim_push(self.b, v.ctypes.data_as(P), len(v))
        self.m.push(v)

    def consume(self, n: int) -> None:
        self.lib.shim_consume(self.b, n)
        self.m.consume(n)
        self.lib.shim_prepare(self.b)

    def blank(self, k0: int, k1: int, wide: bool = False) -> None:
        self.lib.shim_blank(self.b, k0, k1, int(wide))
        self.m.blank(k0, k1, wide)
        self.lib.shim_prepare(self.b)          # as each block of the scanner starts

    def restore(self) -> None:
        self.lib.shim_restore(self.b)
        self.m.restore()

    def flush(self) -> None:
        self.lib.shim_flush(self.sc, self.b)
        self.m.flush()
        assert self.lib.shim_blanked(self.sc) == self.m.blanked

    def window(self, a: int, n: int) -> np.ndarray:
        out = np.empty(n)
        self.lib.shim_window(self.b, a, n, out.ctypes.data_as(P))
        want = self.m.window(a, n)
        assert np.array_equal(out.view(np.uint64), want.view(np.uint64)), (a, n)
        return out


@pytest.fixture
def both(shim: ct.CDLL):
    b = Both(shim)
    b.push(np.arange(1.0, 201.0) + 0.1)
    yield b
    b.close()


def test_a_blank_holds_the_sample_before_it(both: Both) -> None:
    both.blank(50, 60)
    w = both.window(0, 200)
    assert (w[50:60] == w[49]).all() and w[60] == 61.1


def test_a_restore_puts_the_samples_back_at_float_precision(both: Both) -> None:
    both.blank(50, 60)
    both.blank(58, 70)                             # overlaps the first: held at its hold value
    assert (both.window(0, 200)[58:70] == 50.1).all()
    both.restore()
    w = both.window(0, 200)
    assert np.array_equal(w[50:70], np.float32(np.arange(51.0, 71.0) + 0.1).astype(np.float64))
    assert w[70] == 71.1


def test_a_blank_after_a_window_is_taken_reaches_only_the_next(both: Both) -> None:
    first = both.window(0, 100)
    both.blank(90, 120)                            # across the window's end, after it was copied
    both.consume(100)
    assert first[95] == 96.1
    w = both.window(100, 100)
    assert (w[:20] == 90.1).all() and w[20] == 121.1
    both.blank(95, 110)                            # starts before the tail: from the sample after it
    w = both.window(100, 100)
    assert (w[1:10] == w[0]).all()


def test_a_blank_past_tl_save_is_skipped(both: Both) -> None:
    both.push(np.arange(201.0, 4001.0))
    both.blank(10, 10 + TL_SAVE - 5)
    both.blank(TL_SAVE + 20, TL_SAVE + 30)         # 10 more do not fit: left alone
    both.blank(TL_SAVE + 40, TL_SAVE + 45)         # 5 do
    w = both.window(0, 4000)
    assert w[TL_SAVE + 25] == TL_SAVE + 26 and w[TL_SAVE + 42] == w[TL_SAVE + 39]
    both.flush()
    assert both.lib.shim_blanked(both.sc) == 2
    both.blank(TL_SAVE + 100, TL_SAVE + 120)       # a new over: room again
    assert both.window(0, 4000)[TL_SAVE + 110] == w[TL_SAVE + 99]


def test_a_wide_over_and_an_empty_range_are_not_blanked(both: Both) -> None:
    both.blank(20, 30, wide=True)
    both.blank(250, 260)                           # past the newest sample
    both.blank(40, 40)
    w = both.window(0, 200)
    assert np.array_equal(w, np.arange(1.0, 201.0) + 0.1)


@pytest.mark.parametrize("seed", range(12))
def test_random_edits_read_as_in_place_edits(shim: ct.CDLL, seed: int) -> None:
    """Pushes, windows taken, blanks (overlapping, clamped, past TL_SAVE), restores and flushes in
    random order, through more than three turns of the ring."""
    rng = np.random.default_rng(seed)
    b = Both(shim)
    try:
        b.push(rng.standard_normal(300))
        words, kept = 0, False
        while b.m.tot < 3 * ENV_CAP + 5_000:
            op = rng.integers(0, 10)
            held = b.m.tot - b.m.tail
            if op <= 2:
                b.push(rng.standard_normal(int(rng.integers(1, 400))))
            elif op == 3 and held > 2_000:
                b.consume(int(rng.integers(1, held - 500)))
            elif op <= 6 and not kept and words < OVER_WORDS:
                k0 = int(rng.integers(b.m.tail - 20, b.m.tot + 5))
                long = rng.random() < 0.2
                b.blank(k0, k0 + int(rng.integers(1, 900 if long else 60)), bool(rng.random() < 0.05))
                words += 1
            elif op == 7 and words and not kept:
                b.restore()
                kept = True
            elif op == 8:
                b.flush()
                words, kept = 0, False
            else:
                a = int(rng.integers(b.m.tail, b.m.tot))
                b.window(a, int(rng.integers(1, b.m.tot - a + 1)))
            if b.m.tot - b.m.tail > ENV_CAP - 500:
                b.consume(5_000)
        b.window(b.m.tail, b.m.tot - b.m.tail)
        b.flush()
    finally:
        b.close()
