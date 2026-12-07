"""owner_listed: an unlisted call sent twice in its own CQ group owns its frequency at once,
so its later sign-off (DE call call AR) counts, with one text per window as with two
(WD8KRV, CWT 40m 10-08)."""

from spot_rule import RepeatSpotRule

FREQ = 7058.3


def _rule() -> RepeatSpotRule:
    return RepeatSpotRule(lambda c: 2, cq_groups=True, lockon=True, owner_listed=True,
                          listed=lambda c: False,
                          lock_idle_s=600.0)   # the seats run spot_rule_lock_idle_s 600


def _feed(rule: RepeatSpotRule, key: int, text: str, now: float) -> list:
    return list(rule.feed(rule.window_id(1, key, now), FREQ, text, now, None, None))


def test_a_doubled_call_owns_its_frequency() -> None:
    rule = _rule()
    _feed(rule, 1, "NST TEST DE WD8KRV WD8KRV AR", 0.0)
    assert rule.owner(FREQ, 1.0) == "WD8KRV"


def test_a_single_copy_still_owns_nothing() -> None:
    rule = _rule()
    _feed(rule, 1, "TEST DE WD8KRV AR", 0.0)
    assert rule.owner(FREQ, 1.0) is None


def test_the_owners_sign_off_then_counts() -> None:
    rule = _rule()
    _feed(rule, 1, "NST TEST DE WD8KRV WD8KRV AR", 0.0)
    spots = _feed(rule, 2, "DE WD8KRV WD8KRV AR E", 370.0)
    assert [c for c, _ in spots] == ["WD8KRV"]
