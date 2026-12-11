"""itila2b decoder core, stage by stage: overs and levelling, the two-level fit, the gate, the
commit cut, the model bank, the timing cost and the speed limits.  The stages are static, so the
test builds tests/itila2b_core_shim.c, which includes itila2b_core.c and wraps them."""
import ctypes as ct
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parent.parent
SHIM_SRC = REPO / "tests" / "itila2b_core_shim.c"
P = ct.POINTER(ct.c_double)
PI = ct.POINTER(ct.c_int)

# itila2b_core.c's constants
RATE_HZ = 200
BLK = 100
LEVEL_JUMP = 4.0
REST_MIN_BLK = 4
SEP_MIN = 2.3
GATE_RATE_MIN = 300.0
ONE_CLASS_MARKS = 20
CARRY_MAX = 4000
COST_MIN_N = 5
COST_SCALE = 10.0
COST_SD = 0.22
NO_COST = 999.0
WPM_MIN, WPM_MAX = 8.0, 35.0
N_CLS, N_BANK = 5, 2
C_DIT, C_DAH, C_GE, C_GL, C_GW = range(N_CLS)

DIT_20WPM = 12            # samples
IDLE = 300                # samples: past idle_len (6 letter gaps, 216) at 20 WPM
MORSE = {
    'A': '.-', 'C': '-.-.', 'D': '-..', 'E': '.', 'H': '....', 'K': '-.-', 'N': '-.', 'Q': '--.-',
    'M': '--', 'O': '---', 'S': '...', 'T': '-', 'V': '...-', 'W': '.--', 'X': '-..-', 'R': '.-.',
    'U': '..-', 'Y': '-.--',
    '0': '-----', '3': '...--', '4': '....-', '5': '.....', '7': '--...'}


@pytest.fixture(scope="session")
def shim(tmp_path_factory: pytest.TempPathFactory) -> ct.CDLL:
    gcc = shutil.which("gcc") or ""
    if not gcc:
        pytest.skip("gcc not found")
    crt = subprocess.run([gcc, "-print-file-name=crtfastmath.o"], capture_output=True,
                         text=True).stdout.strip()
    out = tmp_path_factory.mktemp("shim") / "libitila2b_shim.so"
    cmd = [gcc, "-O3", "-ffast-math", "-shared", "-fPIC", "-pthread", f"-I{REPO}", "-o", str(out),
           str(SHIM_SRC), "-lm"] + ([crt] if Path(crt).is_file() else [])
    subprocess.run(cmd, check=True)
    lib = ct.CDLL(str(out))
    lib.shim_model_start.argtypes = [ct.c_double, ct.c_int, P, P]
    lib.shim_find_overs.argtypes = [P, ct.c_int, PI, PI, P, P]
    lib.shim_level_flat.argtypes = [P, ct.c_int, ct.c_int, ct.c_int, ct.c_double, ct.c_double, P]
    lib.shim_fit_levels.restype = ct.c_double
    lib.shim_fit_levels.argtypes = [P, ct.c_int, P]
    lib.shim_gate.argtypes = [P, ct.c_int, PI, PI, PI, ct.c_int, P, P]
    lib.shim_commit_cut.argtypes = [PI, PI, PI, ct.c_int, ct.c_int]
    lib.shim_carry_model.argtypes = [P, P, PI, P, P, ct.c_int, PI, PI]
    lib.shim_timing_cost.restype = ct.c_double
    lib.shim_timing_cost.argtypes = [PI, PI, PI, PI, ct.c_int, P, P]
    lib.shim_fit_runs.argtypes = [PI, PI, ct.c_int, ct.c_double, P, P]
    lib.itila_create.restype = ct.c_void_p
    lib.itila_create.argtypes = [ct.c_int, ct.c_double]
    lib.itila_feed.restype = ct.c_char_p
    lib.itila_feed.argtypes = [ct.c_void_p, P, ct.c_int, ct.c_double, ct.c_double]
    lib.itila_free.argtypes = [ct.c_void_p]
    return lib


def _d(x: np.ndarray) -> ct._Pointer:
    return x.ctypes.data_as(P)


def _i(x: np.ndarray) -> ct._Pointer:
    return x.ctypes.data_as(PI)


def _ints(xs: list[int]) -> np.ndarray:
    return np.ascontiguousarray(xs, dtype=np.int32)


def _segs(text: str, dit: float = DIT_20WPM,
          ratios: tuple[float, ...] = (1, 3, 1, 3, 7)) -> list[tuple[int, int]]:
    """(class, samples) of text keyed with these ratios to the dit, no gap before or after."""
    dur = [max(2, round(dit * r)) for r in ratios]
    out: list[tuple[int, int]] = []
    for wi, w in enumerate(text.split()):
        if wi:
            out.append((C_GW, dur[C_GW]))
        for ci, ch in enumerate(w):
            if ci:
                out.append((C_GL, dur[C_GL]))
            for ei, el in enumerate(MORSE[ch]):
                if ei:
                    out.append((C_GE, dur[C_GE]))
                cls = C_DIT if el == '.' else C_DAH
                out.append((cls, dur[cls]))
    return out


def _keying(text: str, dit: float = DIT_20WPM) -> np.ndarray:
    return np.concatenate([np.full(d, float(c < C_GE)) for c, d in _segs(text, dit)])


def _env(key: np.ndarray, seed: int = 0) -> np.ndarray:
    hiss = 0.02 * np.random.default_rng(seed).standard_normal(len(key))
    return np.ascontiguousarray(np.abs(0.01 + key + hiss))


def _marks(key: np.ndarray) -> list[tuple[int, int]]:
    edges = np.flatnonzero(np.diff(np.r_[0.0, (key > 0).astype(float), 0.0]))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist(), strict=True))


def _model(shim: ct.CDLL, dit: float = DIT_20WPM, start: int = 0) -> tuple[np.ndarray, np.ndarray]:
    mu, sd = np.zeros(N_CLS), np.zeros(N_CLS)
    assert shim.shim_model_start(dit, start, _d(mu), _d(sd)) == 0
    return mu, sd


def _overs(shim: ct.CDLL, raw: np.ndarray) -> tuple[list[tuple[int, int, float]], float]:
    a, b, lev, noise = (ct.c_int * 64)(), (ct.c_int * 64)(), (ct.c_double * 64)(), ct.c_double()
    n = shim.shim_find_overs(_d(raw), len(raw), a, b, lev, ct.byref(noise))
    assert n > 0
    return [(a[k], b[k], lev[k]) for k in range(n)], noise.value


def _decode(shim: ct.CDLL, env: np.ndarray) -> str:
    h = shim.itila_create(RATE_HZ, 100.0)
    try:
        return shim.itila_feed(h, _d(env), len(env), 7030.0, 1.5).decode()
    finally:
        shim.itila_free(h)


def _pad_to_block(key: np.ndarray, lead_blocks: int = 2) -> np.ndarray:
    """Zeros before key so that it ends on a block edge."""
    return np.concatenate([np.zeros(lead_blocks * BLK + (-len(key)) % BLK), key])


# ---------------------------------------------------------------- overs and levelling

def test_a_slow_12_db_fade_is_one_over_and_comes_out_level(shim: ct.CDLL) -> None:
    key = np.concatenate([np.zeros(200), _keying("CQ CQ DE WX7V WX7V K TEST"), np.zeros(400)])
    marks = _marks(key)
    span = np.clip((np.arange(len(key)) - marks[0][0]) / (marks[-1][1] - marks[0][0]), 0.0, 1.0)
    # 12 dB down over the keying, smoothly
    raw = _env(key * 4.0 ** -span)
    overs, noise = _overs(shim, raw)
    live = [o for o in overs if o[2] > 0.0]
    assert len(live) == 1
    a, b, level = live[0]
    assert a <= marks[0][0] and marks[-1][1] <= b
    y = np.zeros(len(raw))
    assert shim.shim_level_flat(_d(raw), len(raw), a, b, level, noise, _d(y)) == 0
    first, last = marks[0], marks[-1]
    assert np.median(raw[last[0]:last[1]]) < 0.3 * np.median(raw[first[0]:first[1]])
    heights = [np.median(y[m0:m1]) / level for m0, m1 in marks]
    # every element at the over's level
    assert min(heights) > 0.9 and max(heights) < 1.1
    gaps = np.concatenate([y[m1:n0] for (_, m1), (n0, _) in zip(marks, marks[1:], strict=False)])
    assert np.percentile(gaps, 95) < 0.25 * level


def test_a_step_over_level_jump_held_two_blocks_starts_another_over(shim: ct.CDLL) -> None:
    weak = _pad_to_block(_keying("CQ CQ DE WX7V WX7V K"))
    # 14 dB up, more than LEVEL_JUMP
    strong = 5.0 * _keying("TEST DE K3ECT K3ECT K")
    # quiet under OVER_GAP_BLK
    gap = np.zeros(2 * BLK - DIT_20WPM)
    raw = _env(np.concatenate([weak, gap, strong, np.zeros(400)]))
    overs, _ = _overs(shim, raw)
    live = [o for o in overs if o[2] > 0.0]
    assert len(live) == 2
    assert live[1][2] / live[0][2] > LEVEL_JUMP
    # the edge falls in the quiet between
    assert len(weak) <= live[1][0] <= len(weak) + len(gap)


def test_one_block_out_of_line_is_a_fade_not_another_over(shim: ct.CDLL) -> None:
    key = _pad_to_block(_keying("CQ CQ DE WX7V WX7V K TEST DE K3ECT"))
    lift = np.ones(len(key))
    mid = (len(key) // 2) // BLK * BLK
    # one block 14 dB up, then back
    lift[mid:mid + BLK] = 5.0
    raw = _env(np.concatenate([key * lift, np.zeros(400)]))
    overs, _ = _overs(shim, raw)
    assert len([o for o in overs if o[2] > 0.0]) == 1


@pytest.mark.parametrize("quiet_blocks, n_overs", [(REST_MIN_BLK, 3), (REST_MIN_BLK - 1, 2)])
def test_a_quiet_stretch_of_rest_min_blocks_is_an_over_of_its_own(shim: ct.CDLL, quiet_blocks: int,
                                                                   n_overs: int) -> None:
    a = _pad_to_block(_keying("CQ CQ DE WX7V WX7V K"))
    b = _keying("WX7V DE K3ECT K3ECT K")
    raw = _env(np.concatenate([a, np.zeros(quiet_blocks * BLK), b, np.zeros(400)]))
    overs, _ = _overs(shim, raw)
    assert len(overs) == n_overs
    assert overs[0][2] > 0.0 and overs[-1][2] > 0.0
    if n_overs == 3:                       # the rest, less half a block to each neighbour
        assert overs[1] == (len(a) + BLK // 2, len(a) + quiet_blocks * BLK - BLK // 2, 0.0)
    else:                                  # a short rest is split between its neighbours
        assert overs[0][1] == overs[1][0] == len(a) + quiet_blocks * BLK // 2


def _two_senders(weak_first: bool) -> tuple[np.ndarray, int, tuple[int, int], str]:
    """Two senders 14 dB apart, three dits between, the step's block edge inside the first
    sender's last dah.  Returns the envelope, that edge, the dah and the text without spaces."""
    if weak_first:
        t1, t2 = "CQ DE WX7V K", "TEST DE K3ECT K3ECT"
    else:
        t1, t2 = "CQ DE K3ECT K", "TEST DE WX7V WX7V"
    k1, k2 = _keying(t1), _keying(t2)
    if not weak_first:
        k1 = 5.0 * k1
    else:
        k2 = 5.0 * k2
    d0, d1 = _marks(k1)[-1]
    # weak first: the edge 18 samples into the dah (the strong sender fills the next block);
    # strong first: 8 samples before its end (too few for the next block's level)
    into = 18 if weak_first else d1 - d0 - 8
    lead = 2 * BLK + (-(d0 + into)) % BLK
    key = np.concatenate([np.zeros(lead), k1, np.zeros(3 * DIT_20WPM), k2, np.zeros(400)])
    return _env(key), lead + d0 + into, (lead + d0, lead + d1), (t1 + t2).replace(" ", "")


@pytest.mark.parametrize("weak_first", [
    False,
    pytest.param(True, marks=pytest.mark.xfail(strict=True, reason=(
        "over edge inside the weak sender's last dah: the stub in the strong over is under "
        "ELEM_FLOOR and reads as a gap, K comes out D (core 635, 711; HIW-b open question 11)"))),
])
def test_an_over_edge_inside_a_mark_keeps_the_mark_whole(shim: ct.CDLL, weak_first: bool) -> None:
    raw, edge, dah, text = _two_senders(weak_first)
    overs, _ = _overs(shim, raw)
    assert [o[1] for o in overs if dah[0] < o[1] < dah[1]] == [edge]        # the case under test
    assert _decode(shim, raw).replace(" ", "") == text


# ---------------------------------------------------------------- two-level fit

def test_fit_levels_separates_clean_keying(shim: ct.CDLL) -> None:
    sigma = 0.05
    key = _keying("CQ CQ DE WX7V WX7V K")
    y = np.ascontiguousarray(key + sigma * np.random.default_rng(1).standard_normal(len(key)))
    llr = np.empty(len(y))
    sep = shim.shim_fit_levels(_d(y), len(y), _d(llr))
    assert sep == pytest.approx(1.0 / sigma, rel=0.05)
    assert np.mean((llr > 0) == (key > 0)) > 0.999


@pytest.mark.parametrize("seed", range(5))
def test_fit_levels_on_noise_stays_under_sep_min(shim: ct.CDLL, seed: int) -> None:
    z = np.random.default_rng(seed).standard_normal((2, 6000))
    y = np.ascontiguousarray(np.hypot(z[0], z[1]))                          # the envelope of noise
    llr = np.empty(len(y))
    assert 0.0 < shim.shim_fit_levels(_d(y), len(y), _d(llr)) < SEP_MIN


def test_fit_levels_on_flat_input_is_silence(shim: ct.CDLL) -> None:
    y = np.ones(1000)
    llr = np.empty(len(y))
    assert shim.shim_fit_levels(_d(y), len(y), _d(llr)) == 0.0
    assert np.all(llr == -1.0)


# ---------------------------------------------------------------- gate

def _gate(shim: ct.CDLL, segs: list[tuple[int, int]], llr_per_sample: list[float]) -> list[int]:
    """gate_stretches on segs, each mark at its own LLR per sample (gaps at minus it), standard
    model at 20 WPM.  Returns the classes after the gate."""
    a, b, cls, llr = [], [], [], []
    t = 0
    for (c, d), x in zip(segs, llr_per_sample, strict=True):
        a.append(t)
        b.append(t + d)
        cls.append(c)
        llr += [x if c < C_GE else -x] * d
        t += d
    mu, sd = _model(shim)
    cl = _ints(cls)
    lv = np.ascontiguousarray(llr)
    ok = shim.shim_gate(_d(lv), len(lv), _i(_ints(a)), _i(_ints(b)), _i(cl), len(cls),
                        _d(mu), _d(sd))
    assert ok == 0
    return cl.tolist()


def _stretch(text: str) -> list[tuple[int, int]]:
    return [(C_GW, IDLE)] + _segs(text) + [(C_GW, IDLE)]


def test_gate_silences_a_stretch_under_gate_rate_min_and_keeps_the_next(shim: ct.CDLL) -> None:
    """At 1 nat per sample marks earn at most 200 nats a second and every duration density here is
    negative, so the first stretch is under GATE_RATE_MIN; the second, at 10, is far over it."""
    first, second = _stretch("CQ DE WX7V"), _segs("TEST K") + [(C_GW, IDLE)]
    segs = first + second
    out = _gate(shim, segs, [1.0] * len(first) + [10.0] * len(second))
    assert all(c == C_GW for c in out[:len(first)])
    assert out[len(first):] == [c for c, _ in second]


@pytest.mark.parametrize("text, gated", [
    ("5555", True),            # 20 marks, all dits
    ("0000", True),            # 20 marks, all dahs
    ("555H", False),           # 19 marks: under ONE_CLASS_MARKS
    ("5554", False),           # 20 marks, one a dah: not under ONE_CLASS_FRAC of them
])
def test_gate_one_class_rule(shim: ct.CDLL, text: str, gated: bool) -> None:
    segs = _stretch(text)
    out = _gate(shim, segs, [10.0] * len(segs))
    n_mark = sum(c < C_GE for c, _ in segs)
    assert n_mark == (19 if text == "555H" else ONE_CLASS_MARKS)
    assert (out == [C_GW] * len(segs)) == gated
    if not gated:
        assert out == [c for c, _ in segs]


# ---------------------------------------------------------------- commit cut

def _cut(shim: ct.CDLL, segs: list[tuple[int, int, int]], n: int) -> int:
    a, b, c = (_ints([s[k] for s in segs]) for k in range(3))
    return shim.shim_commit_cut(_i(a), _i(b), _i(c), len(segs), n)


def _seq(start: int, *segs: tuple[int, int]) -> list[tuple[int, int, int]]:
    out, t = [], start
    for c, d in segs:
        out.append((t, t + d, c))
        t += d
    return out


def test_commit_cut_at_the_window_end_when_it_ends_in_a_word_gap(shim: ct.CDLL) -> None:
    segs = _seq(0, (C_DAH, 36), (C_GW, 84), (C_DIT, 12), (C_GW, 1868))
    assert _cut(shim, segs, 2000) == 2000


def test_commit_cut_mid_way_through_the_last_word_gap(shim: ct.CDLL) -> None:
    segs = _seq(0, (C_DAH, 36), (C_GW, 84), (C_DIT, 12), (C_GW, 84), (C_DIT, 12), (C_GL, 36),
                (C_DAH, 36))
    # not the later letter gap
    assert _cut(shim, segs, 300) == (132 + 216) // 2


def test_commit_cut_falls_back_to_the_last_letter_gap(shim: ct.CDLL) -> None:
    segs = _seq(0, (C_DAH, 36), (C_GL, 36), (C_DIT, 12), (C_GE, 12), (C_DIT, 12), (C_GL, 36),
                (C_DAH, 36))
    assert _cut(shim, segs, 180) == (108 + 144) // 2


def _dits_to(t: int, n: int) -> list[tuple[int, int, int]]:
    """Dits and element gaps from t to the window end n."""
    out = []
    while t < n:
        out.append((t, min(t + DIT_20WPM, n), C_DIT if len(out) % 2 == 0 else C_GE))
        t = out[-1][1]
    return out


@pytest.mark.parametrize("back, cut", [(0, 2000), (1, 6000)])
def test_commit_cut_looks_back_no_further_than_carry_max(shim: ct.CDLL, back: int,
                                                         cut: int) -> None:
    """A word gap whose middle is CARRY_MAX before the end is used; one sample further back, nothing
    is: the whole window is carried."""
    n, mid = 6000, 6000 - CARRY_MAX - back
    segs = [(0, mid - 42, C_DAH), (mid - 42, mid + 42, C_GW)] + _dits_to(mid + 42, n)
    assert _cut(shim, segs, n) == cut


def test_commit_cut_takes_a_letter_gap_when_the_word_gap_is_too_far_back(shim: ct.CDLL) -> None:
    n, mid = 6000, 6000 - CARRY_MAX - 1
    tail = _dits_to(mid + 42, n)
    k = max(i for i, g in enumerate(tail[:-1]) if g[2] == C_GE)
    a, b, _ = tail[k]
    tail[k] = (a, b, C_GL)
    assert _cut(shim, [(0, mid - 42, C_DAH), (mid - 42, mid + 42, C_GW)] + tail, n) == (a + b) // 2


def test_commit_cut_of_no_keying_is_the_window_end(shim: ct.CDLL) -> None:
    assert _cut(shim, [], 1234) == 1234


# ---------------------------------------------------------------- model bank

class Bank:
    def __init__(self, shim: ct.CDLL) -> None:
        self.shim = shim
        self.mu = np.zeros((N_BANK, N_CLS))
        self.sd = np.zeros((N_BANK, N_CLS))
        self.n = ct.c_int(0)

    def carry(self, m: tuple[np.ndarray, np.ndarray], src: int, at: np.ndarray,
              updated: np.ndarray) -> None:
        mu, sd = (np.ascontiguousarray(x) for x in m)
        ok = self.shim.shim_carry_model(_d(self.mu), _d(self.sd), ct.byref(self.n), _d(mu), _d(sd),
                                        src, _i(at), _i(updated))
        assert ok == 0

    def dits(self) -> list[float]:
        return [round(float(np.exp(self.mu[k, C_DIT])), 6) for k in range(self.n.value)]


def _fresh_at(n_bank: int) -> tuple[np.ndarray, np.ndarray]:
    return _ints([k if k < n_bank else -1 for k in range(N_BANK)]), _ints([0] * N_BANK)


def test_a_new_sender_takes_a_free_bank_place(shim: ct.CDLL) -> None:
    bank = Bank(shim)
    at, up = _fresh_at(0)
    bank.carry(_model(shim, 12.0), -1, at, up)
    assert bank.dits() == [12.0]
    at, up = _fresh_at(1)
    # half the speed: not the same sender
    bank.carry(_model(shim, 24.0), -1, at, up)
    assert bank.dits() == [12.0, 24.0]
    assert at.tolist() == [0, -1]


def test_a_model_replaces_the_one_it_came_from_and_goes_last(shim: ct.CDLL) -> None:
    bank = Bank(shim)
    for dit in (12.0, 24.0):
        at, up = _fresh_at(bank.n.value)
        bank.carry(_model(shim, dit), -1, at, up)
    at, up = _fresh_at(2)
    bank.carry(_model(shim, 13.0), 0, at, up)                               # refitted from place 0
    assert bank.dits() == [24.0, 13.0]
    assert at.tolist() == [1, 0] and up.tolist() == [1, 0]


def test_the_same_sender_with_no_source_replaces_its_model(shim: ct.CDLL) -> None:
    bank = Bank(shim)
    for dit in (12.0, 24.0):
        at, up = _fresh_at(bank.n.value)
        bank.carry(_model(shim, dit), -1, at, up)
    at, up = _fresh_at(2)
    # within a prior spread of 24
    bank.carry(_model(shim, 25.0), -1, at, up)
    assert bank.dits() == [12.0, 25.0]


def test_a_full_bank_drops_the_model_read_longest_ago(shim: ct.CDLL) -> None:
    bank = Bank(shim)
    for dit in (12.0, 24.0):
        at, up = _fresh_at(bank.n.value)
        bank.carry(_model(shim, dit), -1, at, up)
    at, up = _fresh_at(2)
    bank.carry(_model(shim, 6.0), -1, at, up)                               # a third sender
    assert bank.dits() == [24.0, 6.0]
    assert at.tolist() == [-1, 0]


def test_a_second_model_from_one_source_replaces_it_only_when_the_same_sender(
        shim: ct.CDLL) -> None:
    bank = Bank(shim)
    for dit in (12.0, 24.0):
        at, up = _fresh_at(bank.n.value)
        bank.carry(_model(shim, dit), -1, at, up)
    at, up = _fresh_at(2)
    bank.carry(_model(shim, 13.0), 0, at, up)
    # same source, another sender
    bank.carry(_model(shim, 6.0), 0, at, up)
    assert bank.dits() == [13.0, 6.0]


# ---------------------------------------------------------------- timing cost

def _cost(shim: ct.CDLL, segs: list[tuple[int, int]], mdl: list[int] | None = None) -> float:
    a, b, t = [], [], 0
    for _, d in segs:
        a.append(t)
        b.append(t + d)
        t += d
    mu, sd = _model(shim)
    m = _ints(mdl if mdl is not None else [0] * len(segs))
    cls = _ints([c for c, _ in segs])
    return shim.shim_timing_cost(_i(_ints(a)), _i(_ints(b)), _i(cls), _i(m), len(segs),
                                 _d(mu), _d(sd))


def _expected_cost(segs: list[tuple[int, int]]) -> float:
    centres = [DIT_20WPM * r for r in (1, 3, 1, 3, 7)]
    z = [(np.log(d) - np.log(centres[c])) / COST_SD for k, (c, d) in enumerate(segs)
         if c < C_GW and not (c == C_GL and k in (0, len(segs) - 1))]
    return COST_SCALE * float(np.mean(np.square(z)))


def test_timing_cost_of_too_little_keying_is_no_cost(shim: ct.CDLL) -> None:
    segs = [(C_DIT, 12), (C_GE, 12), (C_DAH, 36), (C_GE, 12)]
    assert len(segs) < COST_MIN_N and _cost(shim, segs) == NO_COST


@pytest.mark.parametrize("text", ["5 S H", "0 M O"])
def test_timing_cost_of_one_mark_class_is_no_cost(shim: ct.CDLL, text: str) -> None:
    assert _cost(shim, _segs(text)) == NO_COST


def test_timing_cost_of_keying_on_the_centres_is_zero(shim: ct.CDLL) -> None:
    assert _cost(shim, _segs("CQ DE WX7V")) == 0.0


def test_timing_cost_of_clean_keying_is_under_10(shim: ct.CDLL) -> None:
    rng = np.random.default_rng(4)
    jitter = [float(np.exp(0.08 * rng.standard_normal())) for _ in range(64)]
    keyed = zip(_segs("CQ DE WX7V K"), jitter, strict=False)
    segs = [(c, max(2, round(d * j))) for (c, d), j in keyed]
    # end letter gaps and word gaps: not timed
    segs = [(C_GL, 50)] + segs + [(C_GW, 500), (C_GL, 5)]
    cost = _cost(shim, segs)
    assert cost == pytest.approx(_expected_cost(segs), rel=1e-9)
    assert 0.0 < cost < 10.0


def test_timing_cost_skips_segments_without_a_model(shim: ct.CDLL) -> None:
    segs = _segs("CQ DE WX7V")
    off = [(c, d + 5) for c, d in segs]
    assert _cost(shim, segs + off, [0] * len(segs) + [1] * len(off)) == 0.0


# ---------------------------------------------------------------- speed limits

def _fit_dit_wpm(shim: ct.CDLL, wpm: float) -> float:
    """WPM of the dit the sender model fits to standard keying at wpm, ideal evidence."""
    segs = [(C_GW, IDLE)] + _segs("CQ CQ DE WX7V WX7V K", 1.2 * RATE_HZ / wpm) + [(C_GW, IDLE)]
    mark = _ints([int(c < C_GE) for c, _ in segs])
    dur = _ints([d for _, d in segs])
    mu, sd = np.zeros(N_CLS), np.zeros(N_CLS)
    assert shim.shim_fit_runs(_i(mark), _i(dur), len(segs), 4.0, _d(mu), _d(sd)) > 0
    return 1.2 * RATE_HZ / float(np.exp(mu[C_DIT]))


@pytest.mark.parametrize("wpm", [WPM_MIN, 20.0, WPM_MAX])
def test_the_fitted_dit_follows_the_sender_inside_the_range(shim: ct.CDLL, wpm: float) -> None:
    assert _fit_dit_wpm(shim, wpm) == pytest.approx(wpm, rel=0.05)


@pytest.mark.parametrize("wpm", [5.0, 6.0, 45.0, 50.0])
def test_the_fitted_dit_stays_inside_wpm_min_to_wpm_max(shim: ct.CDLL, wpm: float) -> None:
    got = _fit_dit_wpm(shim, wpm)
    assert WPM_MIN - 1e-6 <= got <= WPM_MAX + 1e-6
    assert got == pytest.approx(WPM_MIN if wpm < WPM_MIN else WPM_MAX, rel=1e-6)
