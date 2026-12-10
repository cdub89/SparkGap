"""itila2_weak_signal: one key turns on the measured weak-signal decoder (cdub89/SparkGap#76)."""

from collections.abc import Iterator

import pytest

import sparkgap

ONE_SPEED, HALFDIT_STRONG = 8, 16


@pytest.fixture(autouse=True)
def _restore() -> Iterator[None]:
    saved = {k: getattr(sparkgap, k) for k in ("_afc", "_afc_wide", "_itila2_opts")}
    yield
    for k, v in saved.items():
        setattr(sparkgap, k, v)


def test_the_key_turns_on_the_whole_set() -> None:
    assert sparkgap._select_weak_signal({"itila2_weak_signal": True})
    assert sparkgap._afc and sparkgap._afc_wide
    assert sparkgap._itila2_opts == ONE_SPEED | HALFDIT_STRONG


def test_absent_leaves_everything_off() -> None:
    assert not sparkgap._select_weak_signal({})
    assert not sparkgap._afc and not sparkgap._afc_wide
    assert sparkgap._itila2_opts == 0


def test_afc_alone_still_works() -> None:
    sparkgap._select_weak_signal({"itila2_afc": True})
    assert sparkgap._afc and not sparkgap._afc_wide and sparkgap._itila2_opts == 0
