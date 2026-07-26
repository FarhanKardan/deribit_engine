"""
Pre-trade validation: does this instrument exist, is there liquidity, and is
the size within bounds.

Runs immediately before an order is sent, deliberately against a *fresh* REST
read rather than the streamed snapshot - which is up to a publish interval
old, and stale top-of-book is exactly the wrong thing to bet a live order on.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import Any, Dict, Optional, Tuple

from Data_Feeder.deribit_rest_client import DeribitAPIClient
from config_manager.config import ConfigManager
from logger import get_logger


def _currency_from_instrument(instrument_name: str) -> str:
    """Deribit instrument names are '<CURRENCY>-<EXPIRY>-<STRIKE>-<C|P>'."""
    return instrument_name.split("-")[0].upper() if instrument_name else "BTC"


class OrderValidator:
    def __init__(self, min_volume: float = None, max_volume: float = None, *, testnet: bool = False):
        risk_config = ConfigManager().get_risk_config()
        min_volume = min_volume or risk_config.get("min_acceptable_order_size", 0.1)
        max_volume = max_volume or risk_config.get("max_acceptable_order_size", 1.0)

        self.min_volume = Decimal(str(min_volume))
        self.max_volume = Decimal(str(max_volume))
        self.testnet = testnet
        self.logger = get_logger("order_validator")
        self._clients: Dict[str, DeribitAPIClient] = {}

    def _client(self, currency: str) -> DeribitAPIClient:
        """One client per currency, cached. The currency is derived from the
        instrument name rather than defaulted, because a hardcoded default
        here previously meant BTC orders were validated against the ETH
        instrument list."""
        if currency not in self._clients:
            self._clients[currency] = DeribitAPIClient(currency=currency, testnet=self.testnet)
        return self._clients[currency]

    def check_instrument_availability(self, instrument_name: str, currency: Optional[str] = None) -> bool:
        currency = currency or _currency_from_instrument(instrument_name)
        available = self._client(currency).instrument_exists(instrument_name)
        if not available:
            self.logger.warning(f"{instrument_name} is not listed on Deribit")
        return available

    def validate_order_parameters(
        self, instrument_name: str, amount: float, currency: Optional[str] = None
    ) -> Tuple[bool, str]:
        try:
            currency = currency or _currency_from_instrument(instrument_name)

            if not self.check_instrument_availability(instrument_name, currency):
                return False, f"Instrument {instrument_name} is not available in the market"

            order_book = self._client(currency).get_order_book(instrument_name, depth=1)
            if not order_book:
                return False, "Could not fetch the order book"
            if not order_book.get("bids") or not order_book.get("asks"):
                return False, "No liquidity in the order book"

            if Decimal(str(order_book["bids"][0][1])) == 0 or Decimal(str(order_book["asks"][0][1])) == 0:
                return False, "Zero volume in order book"

            amount_dec = Decimal(str(amount))
            if amount_dec < self.min_volume:
                return False, f"Volume {amount} is below minimum allowed {self.min_volume}"
            if amount_dec > self.max_volume:
                return False, f"Volume {amount} exceeds maximum allowed {self.max_volume}"

            return True, "Validation successful"

        except Exception as exc:
            self.logger.error(f"Error during order validation: {exc}")
            return False, f"Validation error: {exc}"

    def validate_and_prepare_order_params(
        self, instrument_name: str, amount: float, currency: Optional[str] = None
    ) -> Dict[str, Any]:
        is_valid, error_message = self.validate_order_parameters(
            instrument_name, amount, currency or _currency_from_instrument(instrument_name)
        )
        if not is_valid:
            raise ValueError(error_message)

        return {
            "instrument_name": instrument_name,
            "amount": float(Decimal(str(amount)).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)),
        }
