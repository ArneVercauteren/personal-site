import pytest

from paper_trading.costs import CostModel
from paper_trading.sizing import schedule


def test_separate_sleeves_and_liquidity():
    cfg = CostModel.from_spec({"commission_bps": 5, "slippage_bps": 5, "spread_ref_price": 50})
    plan = schedule(
        {"A": 0.1, "B": 0.3}, {"B": 0.2, "C": 0.2},
        {"A": 10, "B": 50, "C": 100}, {"B": 1000}, {"B": 0.01}, 2, cfg,
    )
    assert plan["linear"] == pytest.approx(0.00175)
    assert plan["slices"] == [
        [0.25, 0, 0, 0.02], [0.75, 0.5, 1000, 0.01], [0, 0.5, 0, 0.02],
    ]
    with pytest.raises(ValueError):
        schedule({}, {}, {}, None, None, 1, cfg)
