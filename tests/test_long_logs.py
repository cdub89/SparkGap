# ruff: noqa: F811
"""A receiver's log is read in pieces: the server's first state never waits for hundreds of MB."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

import seat as seat_mod
import sparkgap_ctl as ctl
from seat import LogStats, Seat
from sparkgap_server import Proc, Server
from tests.test_seat import seat  # noqa: F401  (fixture)
from tests.test_server import CODE, server  # noqa: F401  (fixture)

CTL = Path(ctl.__file__)
HEAD = (
    "12:00:00 INFO GUI feed on ws://127.0.0.1:7321/feed, join code ABC-DEF\n"
    "12:00:01 INFO SparkGap LIVE: 40m (7090.000 kHz) rx0, telnet :7300\n"
    "12:00:01 INFO SparkGap LIVE: 20m (14090.000 kHz) rx1, telnet :7300\n"
)
BODY = (
    "12:00:02 INFO *** SPOT:   7030.00  K8TLJ         12 dB  20 WPM  [repeat] ***\n"
    "12:00:03 INFO ITILA raw 7030.0 kHz cost=0.40: 'CQ K8TLJ K8TLJ K'\n"
    "12:00:03 INFO ITILA raw 14030.0 kHz cost=0.40: 'CQ N\u00d8CALL \u2192 \U0001f4fb'\n"
    "12:00:04 INFO *** SPOT:    14074.3  W4VPK         +10 dB  FT8  [CQ W4VPK FM02] ***\n"
    "12:00:05 WARNING connecting again \u00b5\n"
    "12:00:06 ERROR lost \u00e9\n"
)


def _log(s: Seat, name: str, times: int, head: str = HEAD) -> Path:
    path = s.logs / f"{name}_40m_20261227_000000Z.log"
    path.write_text(head + BODY * times, encoding="utf-8")
    return path


def _hpsdr(s: Seat, name: str) -> None:
    path = s.root / "config" / f"{name}.local.json"
    cfg = json.loads(path.read_text())
    cfg.update(sdr_type="hpsdr", bands=["40m", "20m"], sample_rate=192_000)
    path.write_text(json.dumps(cfg))


def _counts(st: LogStats) -> dict:
    return {k: v for k, v in vars(st).items() if k != "size"}


@pytest.mark.parametrize("piece", [1, 7, 64, 1_000])
def test_pieces_count_what_a_full_read_does(tmp_path: Path, piece: int) -> None:
    log = tmp_path / "a.log"
    log.write_bytes(
        (HEAD + BODY * 5).encode() + b"12:00:07 ERROR bad \xff\xe2 byte\n12:00:08 INFO cut"
    )
    whole, parts = LogStats(), LogStats()
    whole.update(log)
    assert not whole.behind and sum(whole.raw_khz.values()) == 10 and whole.n_errors == 6
    parts.update(log, piece)
    while parts.behind:
        parts.update(log, piece)
    assert _counts(parts) == _counts(whole)


def test_a_log_that_grows_while_it_is_read(tmp_path: Path) -> None:
    log = tmp_path / "a.log"
    log.write_text(HEAD + BODY, encoding="utf-8")
    parts = LogStats()
    parts.update(log, 100)
    for cut in (30, 90):  # written in the middle of a line
        text = (BODY * 2).encode()
        with open(log, "ab") as f:
            f.write(text[:cut])
        parts.update(log, 50)
        with open(log, "ab") as f:
            f.write(text[cut:])
    while parts.behind:
        parts.update(log, 50)
    whole = LogStats()
    whole.update(log)
    assert _counts(parts) == _counts(whole) and sum(whole.raw_khz.values()) == 10


def test_one_bound_for_all_the_logs_and_every_start_in_the_first(
    seat: Seat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seat_mod, "LOG_PIECE", 1_000)
    monkeypatch.setattr(seat_mod, "LOG_READ_MAX", 4_000)
    logs = [_log(seat, n, 100) for n in ("dallas1", "dallas2")]
    for n in ("dallas1", "dallas2"):
        _hpsdr(seat, n)
    first = seat.snapshot()["instances"]
    assert sum(seat._stats[log].offset for log in logs) == 4_000
    for i in first:
        assert 0 < i["log_read"] < 100 and i["last_error"] is None  # not whole: not the last one
        assert [r["centre_khz"] for r in i["receiver_list"]] == [7090.0, 14090.0]
    passes = 1
    while seat.read_logs():
        passes += 1
    assert passes >= sum(p.stat().st_size for p in logs) // 4_000
    for i in seat.snapshot()["instances"]:
        assert i["log_read"] is None and i["spots"] == 100 and i["errors"] == 100
        assert [r["windows"] for r in i["receiver_list"]] == [100, 100]
        assert i["last_error"] == "12:00:06 ERROR lost \u00e9"


def test_a_short_log_is_whole_at_once_beside_a_long_one(
    seat: Seat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seat_mod, "LOG_PIECE", 1_000)
    monkeypatch.setattr(seat_mod, "LOG_READ_MAX", 4_000)
    _log(seat, "dallas1", 100)
    _log(seat, "dallas2", 2)
    long, short = seat.snapshot()["instances"]
    assert long["log_read"] is not None and short["log_read"] is None and short["spots"] == 2


def test_start_after_a_restart_with_a_long_log(
    server: Server,
    seat: Seat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sparkgap.sh restart's last step: the copy comes up while its last log is far from read."""
    monkeypatch.setattr(seat_mod, "LOG_PIECE", 1_000)
    monkeypatch.setattr(seat_mod, "LOG_READ_MAX", 1_000)
    _log(seat, "dallas1", 2_000)
    root = seat.root
    (root / "server.json").write_text(json.dumps({"port": server.port, "join_code": CODE}))
    p = subprocess.run(
        [sys.executable, str(CTL), "--root", str(root), "status"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p.returncode == 0 and "stopped, reading its log, " in p.stdout, p.stdout + p.stderr
    p = subprocess.run(
        [sys.executable, str(CTL), "--root", str(root), "start", "dallas1"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p.returncode == 0 and "dallas1: live" in p.stdout, p.stdout + p.stderr


def test_a_long_log_is_read_on_while_nobody_watches(
    server: Server,
    seat: Seat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seat_mod, "LOG_PIECE", 10_000)
    monkeypatch.setattr(seat_mod, "LOG_READ_MAX", 10_000)
    monkeypatch.setattr("sparkgap_server.STATE_EVERY_S", 0.05)
    monkeypatch.setattr("sparkgap_server.LOGS_IDLE_S", 0.05)
    log = _log(seat, "dallas1", 300)
    end = time.monotonic() + 15
    while (st := server.seat._stats.get(log)) is None or st.behind or not st.offset:
        assert time.monotonic() < end, "not read"
        time.sleep(0.05)
    assert st.spots["K8TLJ"] == 300


def test_windows_come_from_the_link_while_it_runs(server: Server, seat: Seat) -> None:
    _hpsdr(seat, "dallas1")
    _log(seat, "dallas1", 3, HEAD + "12:00:00 INFO Log level: normal (no decoded text)\n")
    _hpsdr(seat, "dallas2")
    _log(seat, "dallas2", 3)

    def windows(name: str) -> list[int | None]:
        st = server._linked(seat.status(seat.instance(name)))
        return [r["windows"] for r in st["receiver_list"]]

    assert windows("dallas1") == [None, None] and windows("dallas2") == [
        3,
        3,
    ]  # a normal log has none to count
    for name in ("dallas1", "dallas2"):
        p = Proc(None, {"role": "skimmer", "name": name, "pid": 1})  # type: ignore[arg-type]
        p.status = {
            "receivers": [
                {"band": "40m", "rx": 0, "windows": 41},
                {"band": "20m", "rx": 1, "windows": 0},
            ]
        }
        server.procs[("skimmer", name)] = p
        assert windows(name) == [41, 0]
    server.procs[("skimmer", "dallas2")].status = {
        "receivers": [{"band": "40m", "rx": 0}, {"band": "20m", "rx": 1}]
    }
    assert windows("dallas2") == [3, 3]  # an older receiver's link: the log's
    server.procs.clear()  # no connection behind them: the server goes on and would ping them
