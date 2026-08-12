"""
Shared enums and the NumberOrInf sentinel pattern.

Design mirrors solon_stratgey_framework/solon_strategy (StrategyType, Side,
InstrumentType, the "inf" sentinel for unbounded profit/loss) so the shape of
this engine's output is familiar/portable if it's ever wired into the wider
Solon ecosystem - but nothing here imports that package.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal, Union

NumberOrInf = Union[float, Literal["inf"]]


class StrategyType(str, Enum):
    SHORT_PUT = "SHORT_PUT"
    SHORT_CALL = "SHORT_CALL"
    LONG_CALL = "LONG_CALL"
    LONG_PUT = "LONG_PUT"
    BULL_CALL_SPREAD = "BULL_CALL_SPREAD"
    BEAR_PUT_SPREAD = "BEAR_PUT_SPREAD"
    BULL_PUT_SPREAD = "BULL_PUT_SPREAD"
    BEAR_CALL_SPREAD = "BEAR_CALL_SPREAD"
    STRADDLE = "STRADDLE"
    SHORT_STRADDLE = "SHORT_STRADDLE"
    STRANGLE = "STRANGLE"
    SHORT_STRANGLE = "SHORT_STRANGLE"
    IRON_CONDOR = "IRON_CONDOR"
    IRON_BUTTERFLY = "IRON_BUTTERFLY"

    # Rate structures. These are not directional bets - they lend or borrow
    # USD, and are judged on the interest rate they imply rather than on a
    # profit target. See engine/financing.py.
    LONG_BOX = "LONG_BOX"
    SHORT_BOX = "SHORT_BOX"
    CONVERSION = "CONVERSION"
    REVERSAL = "REVERSAL"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class InstrumentType(str, Enum):
    CALL = "CALL"
    PUT = "PUT"


class ExecutionPriceType(str, Enum):
    BID = "BID"
    ASK = "ASK"


class Moneyness(str, Enum):
    DEEP_ITM = "DeepITM"
    ITM = "ITM"
    ATM = "ATM"
    OTM = "OTM"
    DEEP_OTM = "DeepOTM"


def is_inf(value: NumberOrInf) -> bool:
    return value == "inf"


def to_float_or_none(value: NumberOrInf):
    return None if is_inf(value) else float(value)


def safe_rr(max_profit: NumberOrInf, max_loss: NumberOrInf):
    """Risk/reward ratio = max_profit / max_loss, with the same 'inf' sentinel
    handling as solon_strategy.models.safe_rr."""
    if is_inf(max_profit) and is_inf(max_loss):
        return "inf"
    if is_inf(max_profit):
        return "inf"
    if is_inf(max_loss):
        return 0.0
    ml = float(max_loss)
    mp = float(max_profit)
    if ml <= 0:
        return "inf" if mp > 0 else None
    return mp / ml
