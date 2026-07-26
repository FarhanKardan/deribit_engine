"""
Decides which instruments are worth streaming.

Deribit lists ~870 BTC options at once. Subscribing to all of them at 100ms
is a large, continuous message volume for data the engine mostly never looks
at: strategies only consider `max_strikes_per_side` strikes around the money
inside the configured DTE bounds, so a 200k-strike call with spot at 66k is
parsed, mapped into a pydantic model and thrown away, forever.

The filter therefore has to be *wider* than what strategies use, not equal to
it. If it ever became the binding constraint it would silently change which
opportunities exist - a data-plumbing setting quietly altering trading
behaviour is exactly the kind of coupling worth avoiding.

Measured against the live BTC book (870 instruments, spot ~64.3k) to pick the
default rather than guess:

    filter    instruments kept    binds on the strategy window?
    +/-10%       314  (36%)       yes
    +/-20%       466  (54%)       yes
    +/-25%       508  (58%)       yes
    +/-35%       582  (67%)       no
    off          870 (100%)       no

The strategies scan the ~20 strikes nearest the money per expiry, and on the
widest-spaced expiries that reaches 31% from spot. So +/-35% is the tightest
window that still clears the strategy's own reach with margin - and the
honest saving is roughly a third of the message volume, not the order of
magnitude a glance at "870 instruments vs 10 strikes" suggests. Most of those
870 are already within a plausible trading range; it is the far wings that go.

The window follows spot, which raises a second problem: a single boundary
means a strike sitting on it is added and dropped on every sync as spot
jitters across. Two bands (add at 35%, keep at 45%) give the decision
hysteresis. Ongoing subscribe/unsubscribe operations, same live book:

    spot path                    one band    two bands
    +/-1% oscillation x20            268            2
    +/-0.3% jitter x60               120            2
    +/-2% swings x20                 508           14
    sustained +15% trend             104           86
    -20% crash then recovery         428          254

Noise is essentially eliminated while a genuine trend still does the real
work it has to - which is exactly the split worth having.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional


def _dte(expiry_yyyymmdd: str, today: Optional[date] = None) -> Optional[int]:
    try:
        expiry = date(
            int(expiry_yyyymmdd[:4]), int(expiry_yyyymmdd[4:6]), int(expiry_yyyymmdd[6:8])
        )
    except (ValueError, IndexError):
        return None
    return (expiry - (today or datetime.now(timezone.utc).date())).days


@dataclass(frozen=True)
class SubscriptionFilter:
    """`None` on any field disables that check. An all-`None` filter keeps
    everything, which is the pre-filtering behaviour."""

    strike_range_pct: Optional[float] = 0.35
    """Band for *adding* a strike: within +/- this fraction of spot. 0.35 is
    deliberately generous next to the ~10-strikes-per-side the strategies
    actually scan (see the measurements above)."""

    keep_range_pct: Optional[float] = 0.45
    """Band for *keeping* a strike already streaming - wider than the add
    band on purpose.

    Without this gap the subscription set flips on the exact boundary, so
    spot oscillating around a strike re-subscribes and re-drops it every
    sync. Measured against the live BTC book, a +/-1% wobble over 10 syncs
    cost 128 subscribe/unsubscribe operations to end up exactly where it
    started. The dead zone between the two bands absorbs that: an instrument
    has to travel a real distance, not jitter, before it changes state."""

    min_dte: Optional[int] = 0
    max_dte: Optional[int] = 400
    """No hysteresis needed on DTE: time only runs one way, so an expiry
    crosses each bound exactly once and can never flap back."""

    def __post_init__(self):
        if (
            self.strike_range_pct is not None
            and self.keep_range_pct is not None
            and self.keep_range_pct < self.strike_range_pct
        ):
            raise ValueError(
                f"keep_range_pct ({self.keep_range_pct}) must be >= strike_range_pct "
                f"({self.strike_range_pct}); a narrower keep band would drop instruments "
                f"the moment they were added"
            )

    @classmethod
    def unfiltered(cls) -> "SubscriptionFilter":
        return cls(strike_range_pct=None, keep_range_pct=None, min_dte=None, max_dte=None)

    @property
    def is_active(self) -> bool:
        return any(v is not None for v in (self.strike_range_pct, self.min_dte, self.max_dte))

    def matches(
        self,
        meta,
        spot: Optional[float],
        today: Optional[date] = None,
        *,
        already_streaming: bool = False,
    ) -> bool:
        """`meta` is an InstrumentMeta (strike + expiry_yyyymmdd).

        `already_streaming` selects the wider keep band, which is what makes
        the decision hysteretic rather than a knife edge."""
        if self.min_dte is not None or self.max_dte is not None:
            dte = _dte(meta.expiry_yyyymmdd, today)
            if dte is None:
                # Unparseable expiry: keep it. Dropping instruments because of
                # a formatting surprise would be a silent data loss; the
                # strategy layer already handles an unknown DTE safely.
                return True
            if self.min_dte is not None and dte < self.min_dte:
                return False
            if self.max_dte is not None and dte > self.max_dte:
                return False

        limit = self.keep_range_pct if already_streaming else self.strike_range_pct
        if limit is not None:
            # Without a spot price there is nothing to measure distance
            # against, so keep everything rather than guess.
            if spot and spot > 0:
                if abs(meta.strike - spot) / spot > limit:
                    return False

        return True
