"""RBN known calls (rbn_known.py): counts per day, own spotter left out, cache, missing days."""

import io
import itertools
import json
import threading
import urllib.error
import zipfile
from datetime import date
from email.message import Message
from pathlib import Path

from rbn_known import (
    CACHE_VERSION,
    _write,
    base_call,
    busts,
    day_counts,
    known_calls,
    read_archive,
    refresh,
    skimmer_counts,
    spotter,
)

HEADER = "callsign,de_pfx,de_cont,freq,band,dx,dx_pfx,dx_cont,mode,db,date,speed,tx_mode\n"


def _nap(seconds: float) -> None:
    del seconds


def _row(spotter: str, dx: str, mode: str = "CW", khz: float = 7030.0, at: str = "00:00:00") -> str:
    return f"{spotter},K,NA,{khz},40m,{dx},K,NA,CQ,20,2026-10-13 {at},20,{mode}\n"


def _zip(rows: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("20261013.csv", HEADER + "".join(rows))
    return buf.getvalue()


def test_base_call_is_the_operator_call() -> None:
    assert base_call("PJ2/AG3I") == "AG3I"
    assert base_call("ag3i/p") == "AG3I"
    assert base_call("K1ABC") == "K1ABC"


def test_day_counts_distinct_skimmers_without_our_own() -> None:
    spots = read_archive(_zip([_row("W2NNN", "K1ABC"), _row("W2NNN", "K1ABC"), _row("VE3EID", "K1ABC/P"),
                               _row("WX7V/5", "K1ABC"), _row("WX7V/5", "WA8VZ"), _row("W2NNN", "K1RT", "RTTY")]))
    assert day_counts(spots, "WX7V")[0] == {"K1ABC": 2}


def test_spotter_is_the_operator_behind_a_node() -> None:
    assert spotter("WF8Z-2") == spotter("WF8Z-#") == spotter("WF8Z") == "WF8Z"
    assert spotter("WX7V/5") == "WX7V"


def test_day_counts_own_nodes_left_out_and_one_operators_nodes_once() -> None:
    spots = read_archive(_zip([_row("WF8Z-2", "OK2PDE"), _row("KM3T-2", "K1ABC"), _row("KM3T-5", "K1ABC"),
                               _row("W1NT-6", "K1ABC")]))
    assert day_counts(spots, "WF8Z")[0] == {"K1ABC": 2}


def test_read_archive_yields_the_cw_spots_only() -> None:
    data = _zip([_row("W2NNN", "K1ABC/P"), _row("W2NNN", "K1RT", "RTTY"), _row("", "K1ABC"), _row("W2NNN", ""),
                 "(4 rows)\n"])
    assert list(read_archive(data)) == [("W2NNN", "K1ABC/P", "7030.0", "2026-10-13 00:00:00")]


def test_known_calls_need_enough_skimmers_on_one_day() -> None:
    from collections import Counter
    days = [(Counter({"K1ABC": 10, "W1AW": 9, "T5T": 12}), {"K1ABC", "W1AW"}), (Counter({"W1AW": 9, "T5T": 9}), {"W1AW", "T5T"})]
    assert known_calls(days) == {"K1ABC"}                 # T5T: 12 on one day, together on another


def test_refresh_caches_days_and_skips_unpublished(tmp_path: Path) -> None:
    fetched: list[date] = []

    def fetch(day: date) -> bytes:
        fetched.append(day)
        if day == date(2026, 10, 13):
            raise urllib.error.HTTPError("u", 404, "Not Found", Message(), None)
        return _zip([_row(f"SK{i}", "K1ABC") for i in range(10)] + [_row("SK0", "W1AW")])

    assert refresh(tmp_path, "WX7V", today=date(2026, 10, 14), fetch=fetch,
                   sleep=_nap) == {"K1ABC"}
    assert len(fetched) == 7
    assert refresh(tmp_path, "WX7V", today=date(2026, 10, 14), fetch=fetch,
                   sleep=_nap) == {"K1ABC"}
    assert fetched[7:] == [date(2026, 10, 13)]           # only the missing day is tried again
    assert (tmp_path / "rbn_known.txt").read_text().splitlines()[1:] == ["K1ABC"]


def test_refresh_refetches_a_damaged_day_and_stops_when_offline(tmp_path: Path) -> None:
    good = _zip([_row(f"SK{i}", "K1ABC") for i in range(10)])
    refresh(tmp_path, "WX7V", today=date(2026, 10, 14), fetch=lambda day: good,
            sleep=_nap)
    (tmp_path / f"20261010_WX7V_v{CACHE_VERSION}.calls").write_text("K1ABC\t10")      # cut off mid-line
    fetched: list[date] = []

    def offline(day: date) -> bytes:
        fetched.append(day)
        raise OSError("network unreachable")

    assert refresh(tmp_path, "WX7V", today=date(2026, 10, 15), fetch=offline,
                   sleep=_nap) == {"K1ABC"}
    assert fetched == [date(2026, 10, 14)]               # first failure: no more tries this start


def test_refresh_window_is_configurable_paced_and_kept(tmp_path: Path) -> None:
    pauses: list[float] = []
    good = _zip([_row(f"SK{i}", "K1ABC") for i in range(10)])
    refresh(tmp_path, "WX7V", days=40, today=date(2026, 10, 14), fetch=lambda day: good,
            sleep=pauses.append)
    assert len(list(tmp_path.glob("*.calls"))) == 40     # not pruned at KEEP_DAYS (30)
    assert len(pauses) == 39                             # between downloads, not before the first


def test_refresh_stops_when_rbn_refuses_and_skips_a_truncated_day(tmp_path: Path) -> None:
    import http.client
    fetched: list[date] = []

    def refusing(day: date) -> bytes:
        fetched.append(day)
        if day == date(2026, 10, 13):
            raise http.client.IncompleteRead(b"PK")
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", Message(), None)

    assert refresh(tmp_path, "WX7V", today=date(2026, 10, 14), fetch=refusing,
                   sleep=_nap) == set()
    assert fetched == [date(2026, 10, 13), date(2026, 10, 12)]   # stops at the refusal


def test_two_writers_sharing_the_cache_never_collide(tmp_path: Path) -> None:
    """Two SparkGap copies refreshing one rbn_known_dir at once (two replays started together)."""
    path = tmp_path / "rbn_known.txt"
    texts = ("A\t1\n" * 500, "B\t2\n" * 500)
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def writer(text: str) -> None:
        start.wait()
        try:
            for _ in range(300):
                _write(path, text)
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(t,)) for t in texts]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert path.read_text() in texts
    assert [p.name for p in tmp_path.iterdir()] == ["rbn_known.txt"]


def _together(rows: list[str], own: str = "WF8Z") -> set[str]:
    return day_counts(read_archive(_zip(rows)), own)[1]


def test_a_bust_never_heard_by_three_together_is_not_known(tmp_path: Path) -> None:
    """T5T of TEST, CQWW (cdub89/SparkGap#93): 12 skimmers on 26 frequencies, never more than 2 together."""
    t5t = [_row(f"SK{i % 12}", "T5T", khz=7001.0 + 2 * (i // 2), at=f"{i // 2:02d}:00:00") for i in range(52)]
    runner = [_row(f"SK{i}", "K1ABC", khz=7030.0 + 0.1 * (i % 3), at=f"10:0{i % 9}:00") for i in range(12)]
    day = _zip(t5t + runner)
    counts, together = day_counts(read_archive(day), "WF8Z")
    assert counts == {"T5T": 12, "K1ABC": 12} and together == {"K1ABC"}
    assert known_calls([(counts, together)], drop_busts=True, keep=lambda c: True) == {"K1ABC"}   # nor by MASTER.SCP
    got = refresh(tmp_path, "WF8Z", days=1, today=date(2026, 10, 14), fetch=lambda d: day, sleep=_nap)
    assert got == {"K1ABC"}
    assert skimmer_counts(tmp_path, "WF8Z", 1, today=date(2026, 10, 14)) == counts   # clip_busts sees every call


def test_together_counts_operators_and_not_our_own() -> None:
    assert _together([_row(c, "K1ABC") for c in ("W1NT-2", "W1NT-6", "W1NT-8", "KM3T")]) == set()
    assert _together([_row(c, "K1ABC") for c in ("WF8Z-1", "W1NT", "KM3T")]) == set()
    assert _together([_row(c, "K1ABC") for c in ("W3LPL", "W1NT", "KM3T")]) == {"K1ABC"}
    assert _together([_row("W3LPL", "K1ABC/P"), _row("W1NT", "K1ABC"), _row("KM3T", "W4/K1ABC")]) == {"K1ABC"}


def test_together_limits_are_1_khz_and_10_minutes_between_all_three() -> None:
    def three(khz: tuple[float, ...] = (7030.0,) * 3, at: tuple[str, ...] = ("12:00:00",) * 3) -> bool:
        rows = [_row(f"SK{i}", "K1ABC", khz=f, at=t) for i, (f, t) in enumerate(zip(khz, at, strict=True))]
        found = {bool(_together([rows[i] for i in order])) for order in itertools.permutations(range(3))}
        assert len(found) == 1                            # whatever the order of the rows
        return found.pop()

    assert three(khz=(7029.1, 7029.6, 7030.1))            # exactly 1 kHz, over a kHz and a half-kHz edge
    assert not three(khz=(7029.1, 7029.6, 7030.11))
    assert not three(khz=(7029.1, 7030.0, 7030.9))        # the outer two are 1.8 kHz apart
    assert three(at=("11:55:00", "12:00:00", "12:05:00"))  # exactly 10 minutes, over the hour
    assert not three(at=("11:55:00", "12:00:00", "12:05:01"))
    assert not three(at=("11:51:00", "12:00:00", "12:09:00"))


def test_a_spot_with_no_usable_frequency_or_time_counts_but_is_not_together() -> None:
    rows = [_row("W3LPL", "K1ABC"), _row("W1NT", "K1ABC"), _row("KM3T", "K1ABC", at="xx"),
            _row("K9IMM", "K1ABC").replace("7030.0", "nan")]
    counts, together = day_counts(read_archive(_zip(rows)), "")
    assert counts == {"K1ABC": 4} and together == set()


def test_days_cached_before_the_together_check_are_fetched_once(tmp_path: Path) -> None:
    good = _zip([_row(f"SK{i}", "K1ABC") for i in range(10)])
    fetched: list[date] = []
    for back in range(1, 8):
        (tmp_path / f"{date(2026, 10, 14 - back):%Y%m%d}_WF8Z_v2.calls").write_text("T5T\t12\n")
    for _ in range(2):
        assert refresh(tmp_path, "WF8Z", today=date(2026, 10, 14), fetch=lambda d: fetched.append(d) or good,
                       sleep=_nap) == {"K1ABC"}
    assert len(fetched) == 7
    cached = tmp_path / f"20261013_WF8Z_v{CACHE_VERSION}.calls"
    assert cached.read_text() == "K1ABC\t10\t1\n"


def test_busts_many_skimmers_share() -> None:
    """Counts as on 11-08 (SS weekend): K5MVSS is K5MV with SS glued on, AA3N one edit from AA3B."""
    from collections import Counter
    day = Counter({"K5MV": 141, "K5MVSS": 27, "AA3B": 184, "AA3N": 24, "AA3T": 27, "W1AW": 12, "W1AX": 40,
                   "K1ABC": 50, "K1ABD": 30})
    assert busts(day) == {"K5MVSS", "AA3N", "AA3T"}       # W1AW: W1AX not 5x; K1ABD: K1ABC not 5x


def test_drop_busts_keeps_a_listed_call_and_a_day_it_stood_alone() -> None:
    from collections import Counter
    sat_counts = Counter({"AA3B": 184, "AA3N": 24, "AA3T": 27, "K5MV": 141, "K5MVSS": 27})
    sat, sun = (sat_counts, set(sat_counts)), (Counter({"AA3T": 15}), {"AA3T"})                      # AA3T without AA3B: on the air itself
    assert known_calls([sat, sun]) == {"AA3B", "AA3N", "AA3T", "K5MV", "K5MVSS"}
    assert known_calls([sat, sun], drop_busts=True) == {"AA3B", "AA3T", "K5MV"}
    assert known_calls([sat], drop_busts=True, keep={"AA3N"}.__contains__) == {"AA3B", "AA3N", "K5MV"}


def test_refresh_drop_busts_writes_its_own_list(tmp_path: Path) -> None:
    rows = [_row(f"S{i}", "K5MV") for i in range(60)] + [_row(f"S{i}", "K5MVSS") for i in range(11)]
    calls = refresh(tmp_path, "WF8Z", days=1, today=date(2026, 11, 9), fetch=lambda d: _zip(rows), sleep=_nap,
                    drop_busts=True)
    assert calls == {"K5MV"}
    assert (tmp_path / "rbn_known_nobusts.txt").read_text().startswith("# RBN known calls")
    assert json.loads((tmp_path / "downloads.json").read_text())["rbn_known_nobusts.txt"]["what"] == "calls"
    assert refresh(tmp_path, "WF8Z", days=1, today=date(2026, 11, 9), sleep=_nap) == {"K5MV", "K5MVSS"}


def _bcn_row(spotter: str, dx: str, khz: float, mode: str = "BEACON") -> str:
    return f"{spotter},K,NA,{khz},10m,{dx},K,NA,{mode},20,2026-10-13 00:00:00,14,CW\n"


def test_day_beacons_places_each_beacon_at_its_median_without_our_own() -> None:
    from rbn_known import day_beacons
    rows = [_bcn_row(f"SK{i}", "AG8Y/B", 28281.0 + 0.1 * (i % 2)) for i in range(4)]
    rows += [_bcn_row("WF8Z-1", "AG8Y/B", 28071.0)] * 5          # our own spots (an image) never place it
    rows += [_bcn_row(f"SK{i}", "N0ONE/B", 28250.0) for i in range(2)]   # 2 skimmers: not placed
    rows += [_bcn_row(f"SK{i}", "K1ABC", 28030.0, mode="CQ") for i in range(9)]
    assert day_beacons(_zip(rows), "WF8Z") == {"AG8Y@10m": 28281.1}


def test_refresh_writes_the_beacons_seen_and_backfills_cached_days(tmp_path: Path) -> None:
    data = _zip([_row(f"SK{i}", "K1ABC") for i in range(10)]
                + [_bcn_row(f"SK{i}", "AG8Y/B", 28281.0) for i in range(3)])
    refresh(tmp_path, "WF8Z", today=date(2026, 10, 14), fetch=lambda day: data, sleep=_nap)
    assert (tmp_path / "bcn_seen.csv").read_text() == "28281.0,AG8Y\n"
    for f in tmp_path.glob("*.bcn"):
        f.unlink()                                        # days cached before the beacons were kept
    (tmp_path / "bcn_seen.csv").unlink()
    fetched: list[date] = []
    refresh(tmp_path, "WF8Z", today=date(2026, 10, 14), fetch=lambda day: fetched.append(day) or data, sleep=_nap)
    assert len(fetched) == 7 and (tmp_path / "bcn_seen.csv").read_text() == "28281.0,AG8Y\n"
    refresh(tmp_path, "WF8Z", today=date(2026, 10, 14), fetch=lambda day: fetched.append(day) or data, sleep=_nap)
    assert len(fetched) == 7                              # once only


def test_beacon_homes_add_the_beacons_seen_and_listed_beacons_do_not(tmp_path: Path) -> None:
    import spot_rule2
    (tmp_path / "bcn.csv").write_text("28221.0,W1DLO\n")
    (tmp_path / "bcn_seen.csv").write_text("28281.0,AG8Y\n28221.5,W1DLO\n")
    cfg = {"spot_rule_beacons": True, "rbn_known_dir": str(tmp_path)}
    assert spot_rule2.beacon_homes(cfg) == {"W1DLO": (28221.0, 28221.5), "AG8Y": (28281.0,)}
    # beacon treatment and the feeder's beacon type stay on RBN's list alone (K2YY/6, typed BEACON by some
    # skimmers in CQWW, is no beacon)
    assert spot_rule2.listed_beacons(cfg) == {"W1DLO": (28221.0,)}


def test_refresh_without_beacons_fetches_nothing_for_them(tmp_path: Path) -> None:
    # cdub89 on #229: a node with spot_rule_beacons off never reads bcn_seen.csv; its first start fetches no
    # cached day again for beacons
    data = _zip([_row(f"SK{i}", "K1ABC") for i in range(10)] + [_bcn_row(f"SK{i}", "AG8Y/B", 28281.0) for i in range(3)])
    refresh(tmp_path, "WF8Z", today=date(2026, 10, 14), fetch=lambda day: data, sleep=_nap, beacons=False)
    assert not list(tmp_path.glob("*.bcn")) and not (tmp_path / "bcn_seen.csv").exists()
    fetched: list[date] = []
    refresh(tmp_path, "WF8Z", today=date(2026, 10, 14), fetch=lambda day: fetched.append(day) or data, sleep=_nap,
            beacons=False)
    assert fetched == []
