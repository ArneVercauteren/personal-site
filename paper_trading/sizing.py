"""Inputs for hypothetical dollar sizing, separate from the accepted account."""

from __future__ import annotations

import math


def schedule(weights, target, prices, adv, sigma, multiplier, cfg):
    """Express trades as fractions of the invested sleeves, never of the old NAV.

    For entry, old invested dollars are zero. For reviews the simulator supplies
    the drifting old sleeve and the newly capped target in actual dollars.
    """
    before = sum(weights.values())
    after = sum(target.values())
    if not (after > 0 and math.isfinite(after)):
        raise ValueError("No investable basket for this session")
    inverse = [
        1 / prices[t] for t, w in target.items() if w > 0 and prices.get(t, 0) > 0
    ]
    scale = (
        max(0.1, cfg.spread_ref_price * sum(inverse) / len(inverse))
        if inverse and cfg.spread_ref_price > 0
        else 1
    )
    linear = multiplier * (cfg.commission_bps + cfg.slippage_bps * scale) / 10000
    slices = []
    for t in sorted(set(weights) | set(target)):
        volume = (adv or {}).get(t) or 0
        vol = (sigma or {}).get(t) or 0.02
        slices.append(
            [
                round(weights.get(t, 0) / before, 10) if before else 0,
                round(target.get(t, 0) / after, 10),
                round(volume, 2) if math.isfinite(volume) and volume > 0 else 0,
                round(vol, 9) if math.isfinite(vol) and vol > 0 else 0.02,
            ]
        )
    return {"linear": round(linear, 12), "slices": slices}
