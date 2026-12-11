"""itila2b scanner: itila_sc_create takes no IIR (SOS) arguments, and sparkgap's loader
calls it that way."""
import ctypes as ct
from pathlib import Path

import numpy as np
import pytest

import sparkgap

_LIB = Path(__file__).resolve().parent.parent / "libitila2b_scanner.so"
if not _LIB.exists():
    pytest.skip("libitila2b_scanner.so not built", allow_module_level=True)

SAMPLE_RATE = 96_000
CENTER_HZ = 7_030_000.0
WINDOW_SAMPLES = 6_000
ENERGY_WIN = 4_096


def test_create_takes_nine_arguments() -> None:
    lib = ct.CDLL(str(_LIB))
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int,
                                    ct.c_int, ct.c_double, ct.c_double, ct.c_double]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    h = lib.itila_sc_create(SAMPLE_RATE, CENTER_HZ, 50, 12.0, WINDOW_SAMPLES, ENERGY_WIN, 50.0,
                            7_006_000.0, 7_054_000.0)
    assert h
    lib.itila_sc_free(h)


def test_loader_creates_the_itila2b_scanner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sparkgap, "_scanner_lib_path", str(_LIB))
    monkeypatch.setattr(sparkgap, "_SCANNER_LIBS", {**sparkgap._SCANNER_LIBS, "itila2b": str(_LIB)})
    monkeypatch.setattr(sparkgap, "_scanner_loaded", False)
    unused = np.zeros((3, 6))
    sc = sparkgap._get_itila_scanner(SAMPLE_RATE, CENTER_HZ, 50, 12.0, WINDOW_SAMPLES, ENERGY_WIN,
                                     50.0, 7_006_000.0, 7_054_000.0, unused, unused)
    assert sc is not None
    assert len(sc._lib.itila_sc_create.argtypes) == 9
    sc.free()


@pytest.mark.parametrize("decoder", ["itila2b", "itila2"])
def test_scanner_designs_the_filters_only_where_they_are_taken(
        decoder: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """_ItilaScanner designs no Butterworth (SOS) filters for itila2b's scanner; itila2's get both."""
    import scipy.signal
    got: list[tuple[object, object]] = []
    monkeypatch.setattr(sparkgap, "_scanner_lib_path", sparkgap._SCANNER_LIBS[decoder])
    monkeypatch.setattr(sparkgap, "_get_itila_scanner", lambda *a: got.append(a[-2:]))
    monkeypatch.setattr(sparkgap, "_get_itila_lib", lambda: None)
    if decoder == "itila2b":
        monkeypatch.setattr(scipy.signal, "butter", lambda *a, **k: pytest.fail("butter called"))
    sparkgap._ItilaScanner(SAMPLE_RATE, CENTER_HZ / 1000.0)
    if decoder == "itila2b":
        assert got == [(None, None)]
    else:
        assert [(np.shape(a), np.shape(b)) for a, b in got] == [((3, 6), (3, 6))]


def test_monitor_reads_the_narrow_arm_alone() -> None:
    """The Live Monitor on itila2b: one 100 Hz arm, read without a 200 Hz envelope, copies "RN"."""
    from test_scanner_fft_front import CENTER, FS, _keyed_iq

    from itila2_monitor import Monitor

    dec_path = _LIB.parent / "libitila2b.so"
    if not dec_path.exists():
        pytest.skip("libitila2b.so not built")
    lib = ct.CDLL(str(_LIB))
    lib.itila_sc_create.restype = ct.c_void_p
    lib.itila_sc_create.argtypes = [ct.c_int, ct.c_double, ct.c_int, ct.c_double, ct.c_int,
                                    ct.c_int, ct.c_double, ct.c_double, ct.c_double]
    lib.itila_sc_feed_iq.argtypes = [ct.c_void_p, ct.POINTER(ct.c_double),
                                     ct.POINTER(ct.c_double), ct.c_int]
    lib.itila_sc_free.argtypes = [ct.c_void_p]
    h = lib.itila_sc_create(FS, CENTER, 64, 12.0, WINDOW_SAMPLES, ENERGY_WIN, 50.0,
                            14_000_000.0, 14_070_000.0)
    assert h
    mon = Monitor(lib, h, ct.CDLL(str(dec_path)), ev_thresh=1.5)
    assert len(lib.itila_sc_monitor_read.argtypes) == 5     # one envelope, by the library
    assert mon.open(14_028_063.0 / 1000.0)
    i, q = _keyed_iq(seconds=30.0)
    block, feed = FS // 10, 960
    p = ct.POINTER(ct.c_double)
    for at in range(0, len(i), block):
        for k in range(at, min(at + block, len(i)), feed):
            a, b = i[k:k + feed], q[k:k + feed]
            lib.itila_sc_feed_iq(h, a.ctypes.data_as(p), b.ctypes.data_as(p), len(a))
        mon.feed((at + block) / FS)
    words = " ".join(w.text for w in mon.words if w.commit_utc > 10.0).split()
    assert words and sum(t == "RN" for t in words) >= 0.8 * len(words)
    assert all(w.arm == "narrow" and w.other == "" for w in mon.words)
    mon.close()
    lib.itila_sc_free(h)
