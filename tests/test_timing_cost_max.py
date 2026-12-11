"""The cost gate's limit follows the decoder's cost scale: 30 for itila2b, 100 for itila
and itila2."""
import pytest

import sparkgap


@pytest.mark.parametrize(("decoder", "limit"),
                         [("itila", 100.0), ("itila2", 100.0), ("itila2b", 30.0)])
def test_limit_per_decoder(monkeypatch: pytest.MonkeyPatch, decoder: str, limit: float) -> None:
    monkeypatch.setattr(sparkgap, "_itila_lib_path", sparkgap._ITILA_LIBS[decoder])
    assert sparkgap._timing_cost_max() == limit
