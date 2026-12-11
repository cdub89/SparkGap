"""Known-call prior (built in: the calls RBN heard lately, bonus 3): which calls earn the bonus."""
import rbn_known
import sparkgap


class _Lib:
    """itila_set_known_calls as a recorder."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.bonus = 0.0

        def setter(buf: bytes, n: int, bonus: float) -> int:
            self.calls, self.bonus = buf[:n].decode().split("\n"), bonus
            return len(self.calls)

        self.itila_set_known_calls = setter


def test_short_calls_and_calls_that_start_a_longer_one_earn_no_bonus() -> None:
    got = sparkgap._prior_calls(["AI5I", "AI5IN", "W6T", "W6TI", "k1vut\n", "K1VUT", "N3F", "KD2RSI"])
    assert got == ["AI5IN", "K1VUT", "KD2RSI", "W6TI"]


def test_a_call_inside_another_but_not_at_its_start_keeps_its_bonus() -> None:
    assert sparkgap._prior_calls(["W1AW", "KW1AW"]) == ["KW1AW", "W1AW"]


def test_rbn_list(monkeypatch, tmp_path) -> None:
    lib = _Lib()
    seen = {}

    def refresh(d, own, days, drop_busts=False, keep=None, beacons=True):
        seen.update(d=d, own=own, days=days, drop_busts=drop_busts)
        return {"AI5I", "AI5IN", "K1VUT", "N3F"}

    monkeypatch.setattr(sparkgap, "_get_itila_lib", lambda: lib)
    monkeypatch.setattr(rbn_known, "refresh", refresh)
    cfg = {"rbn_known_dir": str(tmp_path), "callsign": "WF8Z"}
    assert sparkgap._set_known_calls(cfg) == 2
    assert lib.calls == ["AI5IN", "K1VUT"] and lib.bonus == 3.0
    assert seen == {"d": tmp_path, "own": "WF8Z", "days": 7, "drop_busts": True}
