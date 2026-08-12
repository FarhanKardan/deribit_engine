from engine.strategies.bear_call_spread import BearCallSpreadStrategy
from engine.strategies.bear_put_spread import BearPutSpreadStrategy
from engine.strategies.bull_call_spread import BullCallSpreadStrategy
from engine.strategies.bull_put_spread import BullPutSpreadStrategy
from engine.strategies.iron_butterfly import IronButterflyStrategy
from engine.strategies.iron_condor import IronCondorStrategy
from engine.strategies.long_call import LongCallStrategy
from engine.strategies.long_put import LongPutStrategy
from engine.strategies.short_call import ShortCallStrategy
from engine.strategies.short_put import ShortPutStrategy
from engine.strategies.short_straddle import ShortStraddleStrategy
from engine.strategies.box_spread import LongBoxStrategy, ShortBoxStrategy
from engine.strategies.short_strangle import ShortStrangleStrategy
from engine.strategies.straddle import StraddleStrategy
from engine.strategies.strangle import StrangleStrategy

ALL_STRATEGY_CLASSES = [
    ShortPutStrategy,
    ShortCallStrategy,
    LongCallStrategy,
    LongPutStrategy,
    BullCallSpreadStrategy,
    BearPutSpreadStrategy,
    BullPutSpreadStrategy,
    BearCallSpreadStrategy,
    StraddleStrategy,
    ShortStraddleStrategy,
    StrangleStrategy,
    ShortStrangleStrategy,
    IronCondorStrategy,
    IronButterflyStrategy,
    LongBoxStrategy,
    ShortBoxStrategy,
]

__all__ = [cls.__name__ for cls in ALL_STRATEGY_CLASSES] + ["ALL_STRATEGY_CLASSES"]
