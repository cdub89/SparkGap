"""log_level: what "normal" leaves out of the log, and the window counts that don't need it."""

import json
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import sparkgap

DECODES = (
    ("ITILA raw %.1f kHz cost=%.2f%s%s: %r", 7030.1, 0.4, "", "", "CQ K1ABC"),
    ("ITILA raw %.1f kHz bf=%.2f t=%.2f-%.2f%s: %r", 7030.2, 9.0, 0.1, 0.4, "", "CQ"),
    ("ITILA scan %.1f kHz: %s %d WPM (raw: %s)", 7030.2, "K1ABC", 22, "CQ K1ABC"),
    ("ITILA cost-gate %.1f kHz: dropped raw (cost=%.2f > %.2f)", 7030.1, 999.0, 100.0),
    ("DCW4 raw %.1f kHz%s: %r", 7030.1, "", "CQ K1ABC"),
    ("DCW4 word %.2f kHz t0=%.2f t1=%.2f lag=%.1f lvl=%s wpm=%s: %r", 7030.1, 1, 2, 3, 4, 5, "CQ"),
    ("RTTY %s @ %.1f kHz (%.0f dB): %s", "40m", 7040.0, 12.0, "CQ K1ABC"),
    ("%s %s p%d: %s", "FT8", "40m", 0, "000000 +13.0 -0.16 2609 ~  CX3JY VE3GLN FN25"),
    ("%s %s p%d: not spotted (no call to spot): %s", "FT4", "40m", 0, "TNX 73"),
)
KEPT = (
    ("*** SPOT: %10.1f  %-12s  %+d dB  %s  [%s] ***", 7074.1, "K1ABC", 3, "FT8", "CQ K1ABC FN42"),
    ("spot rule holds (%s, last %d min): %s", "itila2", 10, "gate 3 12"),
    ("CHORUS held %s %.1f: DeepCW alone, no second voice in %d s", "K1ABC", 7030.1, 90),
    ("FT8 cycle done: %d spots across %d bands%s", 8, 1, ""),
    ("FT8 %s rx%d: short snapshot, skip", "40m", 1),
    ("RTTY %s: %d candidates, decoding the strongest %d (rtty_max_candidates)", "40m", 9, 8),
    ("Status: %d spots", 3),
)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    monkeypatch.setattr(sparkgap, "_decode_log", sparkgap._DecodeLog())
    caplog.set_level(logging.INFO, logger="sparkgap")
    yield
    sparkgap.log.removeFilter(sparkgap._decode_log)


def _log_all() -> None:
    for fmt, *args in (*DECODES, *KEPT):
        sparkgap.log.info(fmt, *args)
    sparkgap.log.warning(
        "%s %s p%d: %s (FT8/FT4 decodes fail until it runs)", "jt9", "40m", 0, "gone"
    )


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def test_full_is_the_default_and_logs_everything(caplog: pytest.LogCaptureFixture) -> None:
    sparkgap._select_log_level({})
    _log_all()
    assert len(_lines(caplog)) == len(DECODES) + len(KEPT) + 1


def test_normal_leaves_out_decodes_and_keeps_the_rest(caplog: pytest.LogCaptureFixture) -> None:
    sparkgap._select_log_level({"log_level": "normal"})
    _log_all()
    lines = _lines(caplog)
    assert lines.pop(0).startswith("Log level: normal")  # seat.LOG_NORMAL
    assert lines.pop().startswith("jt9 40m p0: gone")  # a warning stays
    assert lines == [fmt % tuple(args) for fmt, *args in KEPT]


def test_windows_are_counted_at_both_levels() -> None:
    for level in ("full", "normal"):
        sparkgap._decode_log.windows.clear()
        sparkgap._select_log_level({"log_level": level})
        _log_all()
        assert sparkgap._decode_log.windows == {
            7030: 2
        }  # ITILA raw lines only, as the log's reader counts


def test_an_unknown_level_warns_and_is_full(caplog: pytest.LogCaptureFixture) -> None:
    for level in ("quiet", ["normal"], None):
        caplog.clear()
        sparkgap._select_log_level({"log_level": level})
        assert caplog.records[0].levelname == "WARNING" and repr(level) in _lines(caplog)[0]
        assert not sparkgap._decode_log.normal


@pytest.mark.parametrize("argv, normal", [([], True), (["-v"], False), (["--file", "x.wav"], True)])
def test_live_and_file_mode_take_it_and_verbose_logs_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], normal: bool
) -> None:
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"callsign": "N0CALL", "log_level": "normal"}))

    async def live(_cfg: dict) -> int:
        return 0

    monkeypatch.setattr(sparkgap, "async_main", live)
    monkeypatch.setattr(sparkgap, "run_file_mode", lambda _a, _c: 0)
    monkeypatch.setattr(sparkgap, "_config_path", None)
    monkeypatch.setattr(sys, "argv", ["sparkgap.py", "--config", str(cfg), *argv])
    with pytest.raises(SystemExit) as e:
        sparkgap.main()
    assert e.value.code == 0 and sparkgap._decode_log.normal is normal


def test_the_link_gives_each_receiver_its_own_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    sparkgap._decode_log.windows.update({7030: 5, 7035: 1, 14025: 3})
    me: Any = SimpleNamespace(
        cfg={"sample_rate": 192_000},
        _bins_of=lambda _k: 4,
        _corrected_freq_khz=lambda k: k + 0.1,
        _band_meta=[("40m", 7_090_000, 0), ("20m", 14_090_000, 1), ("15m", 21_090_000, 2)],
    )
    got = sparkgap.SparkGap._link_receivers(me)
    assert [(r["band"], r["windows"]) for r in got] == [("40m", 6), ("20m", 3), ("15m", 0)]


def test_every_decode_line_in_the_code_is_known() -> None:
    # a renamed line would slip back into a normal log
    formats = re.findall(r"log\.info\(\"([^\"]+)\"", Path(sparkgap.__file__).read_text())
    for start in sparkgap.DECODE_LINES:
        assert any(f.startswith(start) for f in formats), start
