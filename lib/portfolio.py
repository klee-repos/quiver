"""Pure portfolio math for the drift check: weight drift and the no-trade dead-band.

No I/O, no broker, no LLM. From a holding's market value, the account equity and its target
weight, decides whether the name is outside its band.

This module is on the SIZING side of the decision wall: like lib.sizing it never imports the
broker.
"""

from __future__ import annotations


def weight_drift(current_mv: float, equity: float, target_weight_pct: float) -> float:
    """Signed drift in WEIGHT POINTS: (current weight %) - (target weight %).

    Negative => underweight (room to buy); positive => overweight (room to trim).
    Returns 0.0 when equity is unknown (<=0) so a degenerate snapshot never trades.
    """
    if equity <= 0:
        return 0.0
    current_weight = current_mv / equity * 100.0
    return current_weight - target_weight_pct


def needs_rebalance(drift_pct: float, band_pct: float) -> bool:
    """True only when |drift| exceeds the no-trade dead-band (strictly outside)."""
    return abs(drift_pct) > band_pct


def resolve_band_pct(per_name_band: float, weight_pct: float, default_band_pct: float) -> float:
    """The effective no-trade dead-band for one holding, in weight points.

    The per-name band when set (>0), else ``default_band_pct``; always capped at
    ``weight*0.5`` so the band stays inside the target weight. A weight of 0 gives band 0,
    so a name targeted at 0% is trimmed to EXACTLY 0.
    """
    band = float(per_name_band or 0.0)
    if band <= 0.0:
        band = float(default_band_pct or 0.0)
    band = min(band, weight_pct * 0.5)
    return max(0.0, band)
