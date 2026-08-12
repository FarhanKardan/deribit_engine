"""
Deribit public REST client.

Narrow on purpose. Prices come from the websocket (see
deribit_realtime_feeder.py); REST covers only the things that are not price
streams:

  * `get_instruments` - the catalogue of which options exist. There is no
    stream for "an expiry was just listed".
  * `get_index_price` - one-off spot, used to bootstrap the subscription
    filter before any ticker has arrived.
  * `get_order_book` - an authoritative top-of-book read immediately before
    sending an order, where the streamed snapshot is a moment old.

This module used to also carry a pandas-based DataProcessor and a
DeribitOptionData orchestrator, left from an earlier REST-polling design.
Both were dead once the websocket feed landed - and carrying pandas for two
calls to `json_normalize` is a heavy dependency for nothing.

Every method here is synchronous (`requests`). Callers on an event loop must
wrap them - `asyncio.to_thread` - or they will stall it; get_instruments
measures ~1.1s for BTC's ~870 options.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import requests

from logger import get_logger

MAINNET_REST_URL = "https://www.deribit.com/api/v2/public/"
TESTNET_REST_URL = "https://test.deribit.com/api/v2/public/"


class DeribitAPIClient:
    def __init__(
        self,
        currency: str = "BTC",
        *,
        testnet: bool = False,
        timeout: float = 10.0,
        index_name: Optional[str] = None,
    ):
        self.base_url = TESTNET_REST_URL if testnet else MAINNET_REST_URL
        self.currency = currency.upper()
        self.index_name = index_name or f"{self.currency.lower()}_usd"
        """Which price index tracks the UNDERLYING.

        It cannot be derived from `currency` for linear markets: those are
        filed under the settlement stablecoin, so a BTC_USDC feeder passes
        currency="USDC" and would look up `usdc_usd` - an index that is, quite
        correctly, 1.0. Feeding a spot of $1 to the subscription filter means
        no strike is ever near the money, so nothing gets subscribed and the
        engine sits at zero cycles looking healthy-ish but blind."""
        self.timeout = timeout
        self.logger = get_logger("DeribitAPIClient")

    def _make_request(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        try:
            response = requests.get(self.base_url + endpoint, params=params, timeout=self.timeout)
            response.raise_for_status()
            return response.json()["result"]
        except (requests.exceptions.RequestException, KeyError, ValueError) as exc:
            self.logger.error(f"REST request to {endpoint} failed: {exc}")
            return None

    def get_instruments(self) -> Optional[List[Dict[str, Any]]]:
        """Live (non-expired) option instruments for this currency."""
        return self._make_request(
            "get_instruments", {"currency": self.currency, "kind": "option", "expired": "false"}
        )

    def get_index_price(self) -> Optional[float]:
        data = self._make_request("get_index_price", {"index_name": self.index_name})
        if data and "index_price" in data:
            return float(data["index_price"])
        self.logger.warning(f"No index price available for {self.index_name}")
        return None

    def get_server_time(self) -> Optional[float]:
        """Deribit's clock, in epoch milliseconds. Used to detect host clock
        drift at startup - see engine/clock.py."""
        data = self._make_request("get_time", {})
        return float(data) if isinstance(data, (int, float)) else None

    def get_order_book(self, instrument_name: str, depth: int = 10) -> Optional[Dict[str, Any]]:
        return self._make_request("get_order_book", {"instrument_name": instrument_name, "depth": depth})

    def instrument_exists(self, instrument_name: str) -> bool:
        """Exact-match availability check.

        Deliberately exact: the previous implementation used a pandas
        substring match, so `BTC-1JAN26-6000-P` would happily report itself
        available on the strength of `BTC-1JAN26-60000-P` existing - a
        pre-trade check that can return true for an instrument that does not
        exist is worse than no check."""
        instruments = self.get_instruments()
        if instruments is None:
            self.logger.error("Could not fetch the instrument list")
            return False
        return any(row.get("instrument_name") == instrument_name for row in instruments)
