"""itila2_weak_signal: one key turns on the measured weak-signal decoder (cdub89/SparkGap#76)."""

from collections.abc import Iterator

import pytest

import sparkgap

KEYS = ("_afc", "_afc_wide", "_adaptive", "_retune")
ONE_SPEED, HALFDIT_STRONG = 8, 16


@pytest.fixture(autouse=True)
def _restore() -> Iterator[None]:
    saved = {k: getattr(sparkgap, k) for k in (*KEYS, "_itila2_opts")}
    yield
    for k, v in saved.items():
        setattr(sparkgap, k, v)


def test_the_key_turns_on_the_whole_set() -> None:
    assert sparkgap._select_weak_signal({"itila2_weak_signal": True})
    assert all(getattr(sparkgap, k) for k in KEYS)
    assert sparkgap._itila2_opts & (ONE_SPEED | HALFDIT_STRONG) == ONE_SPEED | HALFDIT_STRONG


def test_absent_leaves_everything_off() -> None:
    assert not sparkgap._select_weak_signal({})
    assert not any(getattr(sparkgap, k) for k in KEYS)
    assert sparkgap._itila2_opts == 0


def test_the_old_keys_are_not_read() -> None:
    old = {"itila2_adaptive": True, "itila2_retune": True, "itila2_afc_wide": True}
    sparkgap._select_weak_signal(old)
    assert not any(getattr(sparkgap, k) for k in ("_afc_wide", "_adaptive", "_retune"))


def test_afc_alone_still_works() -> None:
    sparkgap._select_weak_signal({"itila2_afc": True})
    assert sparkgap._afc and not sparkgap._afc_wide
