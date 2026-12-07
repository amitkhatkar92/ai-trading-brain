"""
Dhan Broker Adapter
====================
Wraps DhanHQ SDK for order routing, portfolio queries, and market data.

Docs: https://dhanhq.co/docs/v2/
Install: pip install dhanhq
"""

from __future__ import annotations
from typing import Any, Dict, List, Optional

from utils import get_logger

log = get_logger(__name__)

# ── Broker failure-type constants ─────────────────────────────────────────────
# Set on self._last_failure_type after every place_order / place_sl_order call.
# OrderManager._place_entry_with_retry() reads this to decide whether retrying
# is safe (EXCEPTION/REJECTED) or ambiguous (MALFORMED/EMPTY — must not retry
# blindly because Dhan may have already accepted the order).
BROKER_ACCEPTED           = "BROKER_ACCEPTED"
BROKER_REJECTED           = "BROKER_REJECTED"           # explicit API rejection
BROKER_RESPONSE_MALFORMED = "BROKER_RESPONSE_MALFORMED"  # non-dict / wrong shape
BROKER_RESPONSE_EMPTY     = "BROKER_RESPONSE_EMPTY"      # None or empty string
BROKER_EXCEPTION          = "BROKER_EXCEPTION"           # Python exception in SDK call


def _extract_oms_error_detail(data: Dict[str, Any]) -> str:
    """
    DTA-BROKER-REJECT-DETAIL-001: Dhan's V2 order-book response carries the
    real rejection reason in omsErrorCode/omsErrorDescription, but this was
    never extracted anywhere in the reconciliation path -- every REJECTED
    order surfaced detail=None downstream. Defensive: also checks a couple
    of other plausibly-named fields in case Dhan varies the schema by
    endpoint. Never raises; returns "" if nothing usable is found.
    """
    try:
        code = str(data.get("omsErrorCode", "") or "").strip()
        desc = str(data.get("omsErrorDescription", "") or "").strip()
        if not desc:
            desc = str(data.get("errorMessage", "") or data.get("remarks", "") or "").strip()
        if not code and not desc:
            return ""
        if code and desc:
            return f"{code}: {desc}"
        return code or desc
    except Exception:
        return ""



class DhanBroker:
    """
    DhanHQ adapter.
    Requires client_id and access_token from DhanHQ developer console.
    """

    def __init__(self, client_id: str, access_token: str):
        self.client_id          = client_id
        self.access_token       = access_token
        self._dhan              = None
        self._connected         = False
        self._last_failure_type = ""   # set by every place_order / place_sl_order call
        self._last_failure_detail = ""  # DTA-BROKER-DIAG-001: the actual errorCode/remarks/exception text
        self._connect()

    def _connect(self):
        try:
            from dhanhq import dhanhq as _DhanHQ
            try:
                from dhanhq import DhanContext  # v2.1+
                ctx        = DhanContext(self.client_id, self.access_token)
                self._dhan = _DhanHQ(ctx)
            except ImportError:
                self._dhan = _DhanHQ(self.client_id, self.access_token)
            self._connected = True
            log.info("[DhanBroker] Connected.")
        except ImportError:
            log.warning("[DhanBroker] dhanhq not installed — running in SIMULATION mode.")
        except Exception as exc:
            log.error("[DhanBroker] Connection failed: %s", exc)

    def reload_token(self, new_token: str) -> bool:
        """
        Hot-swap the Dhan access token used for ORDER PLACEMENT, without
        restarting the process. Mirrors data_feeds.dhan_feed.DhanFeed's own
        reload_token() -- closes a real production gap where the daily
        token-refresh automation (DTA-001/DTA-002) only ever refreshed the
        data-feed client, leaving this order-placement client on a stale,
        expired daily-session token (observed live as Dhan error DH-901
        "Invalid_Authentication" on every real order attempt once the
        process had been running across a token-rotation boundary).

        Returns True if the reconnect succeeds (self._connected == True).
        Never raises; never places/modifies/cancels an order.
        """
        new_token = (new_token or "").strip()
        if not new_token:
            return False
        self.access_token = new_token
        self._connected   = False
        self._dhan        = None
        self._connect()
        return self._connected

    # ─────────────────────────────────────────────────────────────────────────
    # SHARED RESPONSE VALIDATOR
    # ─────────────────────────────────────────────────────────────────────────

    def _validate_order_response(
        self, response: Any, security_id: str, endpoint: str
    ) -> Optional[str]:
        """
        Validate a Dhan order-placement response and extract the orderId.

        Sets self._last_failure_type to one of the BROKER_* constants before
        returning so callers can distinguish failure categories without parsing
        log messages.

        Returns the orderId string on success, None on any failure.  Never raises.

        Failure classifications:
          BROKER_RESPONSE_EMPTY    — response is None or an empty / whitespace string
          BROKER_RESPONSE_MALFORMED — non-dict, or dict with wrong structure
          BROKER_REJECTED          — dict carries an explicit Dhan error/rejection
          BROKER_ACCEPTED          — valid orderId extracted
        """
        # ── Empty / None response ────────────────────────────────────────────
        if response is None or response == "" or (
            isinstance(response, str) and not response.strip()
        ):
            self._last_failure_type = BROKER_RESPONSE_EMPTY
            self._last_failure_detail = f"empty_response repr={response!r}"
            log.error(
                "[DhanBroker] %s %s: BROKER_RESPONSE_EMPTY — "
                "received %r (type=%s); Dhan may have accepted the order — "
                "check dashboard before retrying.",
                endpoint, security_id, response, type(response).__name__,
            )
            return None

        # ── Non-dict response (e.g. plain string, bytes, list) ───────────────
        if not isinstance(response, dict):
            self._last_failure_type = BROKER_RESPONSE_MALFORMED
            self._last_failure_detail = f"non_dict_response type={type(response).__name__} repr={str(response)[:200]}"
            log.error(
                "[DhanBroker] %s %s: BROKER_RESPONSE_MALFORMED — "
                "type=%s repr=%r; Dhan may have accepted the order — "
                "check dashboard before retrying.",
                endpoint, security_id,
                type(response).__name__, str(response)[:200],
            )
            return None

        # ── Explicit Dhan API rejection inside a dict ────────────────────────
        _status = str(response.get("status", "")).lower()
        _error_code = response.get("errorCode") or response.get("error_code")
        if _status in ("failure", "error", "failed") or _error_code:
            self._last_failure_type = BROKER_REJECTED
            self._last_failure_detail = (
                f"status={_status} errorCode={_error_code} "
                f"remarks={str(response.get('remarks', ''))[:200]}"
            )
            log.error(
                "[DhanBroker] %s %s: BROKER_REJECTED — status=%s "
                "errorCode=%s remarks=%s",
                endpoint, security_id, _status, _error_code,
                str(response.get("remarks", ""))[:200],
            )
            return None

        # ── data field must be a dict ────────────────────────────────────────
        _data = response.get("data")
        if not isinstance(_data, dict):
            self._last_failure_type = BROKER_RESPONSE_MALFORMED
            self._last_failure_detail = f"data_field_not_dict type={type(_data).__name__} response={str(response)[:200]}"
            log.error(
                "[DhanBroker] %s %s: BROKER_RESPONSE_MALFORMED — "
                "data field is %r (type=%s); full response=%r",
                endpoint, security_id,
                _data, type(_data).__name__, str(response)[:200],
            )
            return None

        # ── orderId must be present and non-empty ────────────────────────────
        _order_id = _data.get("orderId")
        if not _order_id:
            self._last_failure_type = BROKER_REJECTED
            self._last_failure_detail = f"orderId_missing data={str(_data)[:200]}"
            log.error(
                "[DhanBroker] %s %s: BROKER_REJECTED — "
                "orderId missing or empty in data; data=%r",
                endpoint, security_id, str(_data)[:200],
            )
            return None

        self._last_failure_type = BROKER_ACCEPTED
        self._last_failure_detail = ""
        log.info(
            "[DhanBroker] %s %s: BROKER_ACCEPTED order_id=%s",
            endpoint, security_id, _order_id,
        )
        return str(_order_id)

    # ─────────────────────────────────────────────
    # ORDER PLACEMENT
    # ─────────────────────────────────────────────

    def place_order(self, security_id: str, exchange_segment: str,
                    transaction_type: str, quantity: int,
                    price: float = 0.0, order_type: str = "MARKET",
                    product_type: str = "INTRADAY") -> Optional[str]:
        """
        transaction_type:  "BUY" | "SELL"
        order_type:        "MARKET" | "LIMIT" | "STOP_LOSS" | "STOP_LOSS_MARKET"
        product_type:      "INTRADAY" | "CNC" | "MARGIN" | "MTF"
        exchange_segment:  "NSE_EQ" | "BSE_EQ" | "NSE_FNO"
        """
        if not self._connected or self._dhan is None:
            log.info("[DhanBroker] [SIM] PLACE ORDER %s %s qty=%d @ %.2f",
                     transaction_type, security_id, quantity, price)
            return f"SIM_DHAN_{security_id}_{transaction_type}"

        try:
            response = self._dhan.place_order(
                security_id       = security_id,
                exchange_segment  = exchange_segment,
                transaction_type  = transaction_type,
                quantity          = quantity,
                order_type        = order_type,
                product_type      = product_type,
                price             = price,
            )
        except Exception as exc:
            self._last_failure_type = BROKER_EXCEPTION
            self._last_failure_detail = f"exception={exc}"
            log.error(
                "[DhanBroker] place_order BROKER_EXCEPTION %s "
                "txn=%s qty=%d order_type=%s: %s",
                security_id, transaction_type, quantity, order_type, exc,
            )
            return None

        return self._validate_order_response(response, security_id, "place_order")

    def place_sl_order(self, symbol: str, exchange: str, transaction_type: str,
                       quantity: int, trigger_price: float, price: float,
                       product_type: str = "INTRADAY") -> Optional[str]:
        """
        Place a stop-loss order for an open position.

        symbol:           bare NSE symbol (e.g. "TATASTEEL") — resolved via DHAN_SECURITY_MAP
        exchange:         "NSE" (resolved to NSE_EQ / segment internally)
        transaction_type: "BUY" | "SELL"
        trigger_price:    stop trigger level (exchange activates order at this price)
        price:            limit price (slightly worse than trigger — ensures fill)
        product_type:     must match the position's own entry product_type — Dhan
                           rejects/mismatches an SL order placed against a CNC
                           holding with productType=INTRADAY (DTA-CARRY-CNC-001).

        SIM-safe: returns SIM_SL_* string when not connected.
        Returns None if symbol not in DHAN_SECURITY_MAP (safe — software SL still active).
        """
        if not self._connected or self._dhan is None:
            log.info("[DhanBroker] [SIM] SL_ORDER %s %s qty=%d trigger=%.2f",
                     transaction_type, symbol, quantity, trigger_price)
            return f"SIM_SL_{symbol}_{transaction_type}"
        from data_feeds.dhan_feed import DHAN_SECURITY_MAP as _DSM
        _sym = str(symbol).upper().replace(".NS", "").replace(".BO", "")
        _meta = _DSM.get(_sym)
        if not _meta:
            # Same dynamic-map fallback OrderManager._broker_place() uses: the static map hand-covers ~90
            # names, the live universe is ~570. Without this IRCTC (and any expanded-universe name) was
            # entered but could never get a broker-side stop (confirmed 2026-12-07).
            try:
                from data_feeds import get_feed_manager
                _meta = get_feed_manager().dhan._extra_map.get(_sym)
            except Exception:
                _meta = None
        if not _meta:
            log.error(
                "[DhanBroker] [MISSING_DHAN_MAPPING] SL order for %s blocked — "
                "not in DHAN_SECURITY_MAP. Software SL still active via monitor.",
                symbol,
            )
            return None

        try:
            response = self._dhan.place_order(
                security_id      = _meta["security_id"],
                exchange_segment = _meta["segment"],
                transaction_type = transaction_type,
                quantity         = quantity,
                order_type       = "STOP_LOSS",
                product_type     = product_type,
                price            = price,
                trigger_price    = trigger_price,
            )
        except Exception as exc:
            self._last_failure_type = BROKER_EXCEPTION
            self._last_failure_detail = f"exception={exc}"
            log.error(
                "[DhanBroker] place_sl_order BROKER_EXCEPTION %s "
                "txn=%s qty=%d trigger=%.2f: %s",
                symbol, transaction_type, quantity, trigger_price, exc,
            )
            return None

        order_id = self._validate_order_response(
            response, _meta["security_id"], "place_sl_order"
        )
        if order_id:
            log.info("[DhanBroker] SL order BROKER_ACCEPTED order_id=%s  symbol=%s trigger=%.2f",
                     order_id, symbol, trigger_price)
        return order_id

    def cancel_order(self, order_id: str) -> bool:
        if not self._connected or self._dhan is None:
            log.info("[DhanBroker] [SIM] CANCEL %s", order_id)
            return True
        try:
            self._dhan.cancel_order(order_id=order_id)
            return True
        except Exception as exc:
            log.error("[DhanBroker] Cancel failed %s: %s", order_id, exc)
            return False

    def get_working_stop_orders(self) -> List[Dict[str, Any]]:
        """Today's still-working SELL stop-loss orders (read-only). Empty list on any failure."""
        if not self._connected or self._dhan is None:
            return []
        try:
            response = self._dhan.get_order_list()
            rows = response.get("data", []) if isinstance(response, dict) else (response or [])
            return [
                {"order_id": str(r.get("orderId", "")), "security_id": str(r.get("securityId", "")),
                 "symbol": str(r.get("tradingSymbol", "")), "quantity": int(r.get("quantity", 0) or 0),
                 "trigger_price": float(r.get("triggerPrice", 0) or 0)}
                for r in rows if isinstance(r, dict)
                and str(r.get("orderType", "")).upper() in ("STOP_LOSS", "STOP_LOSS_MARKET")
                and str(r.get("transactionType", "")).upper() == "SELL"
                and str(r.get("orderStatus", "")).upper() in ("PENDING", "TRIGGER_PENDING", "TRANSIT", "OPEN")
            ]
        except Exception as exc:
            log.warning("[DhanBroker] get_working_stop_orders failed: %s", exc)
            return []

    def get_positions(self) -> Dict[str, Any]:
        if not self._connected or self._dhan is None:
            return {}
        return self._dhan.get_positions()

    def get_portfolio(self) -> Dict[str, Any]:
        if not self._connected or self._dhan is None:
            return {}
        return self._dhan.get_holdings()

    def get_fund_limits(self) -> Dict[str, Any]:
        """Return Dhan's current available-funds snapshot; never raises."""
        if not self._connected or self._dhan is None:
            return {}
        try:
            response = self._dhan.get_fund_limits()
            return response if isinstance(response, dict) else {}
        except Exception as exc:
            log.warning("[DhanBroker] get_fund_limits failed: %s", exc)
            return {}

    def calculate_multi_order_margin(
        self,
        orders: List[Dict[str, Any]],
        include_positions: bool = False,
        include_orders: bool = False,
    ) -> Dict[str, Any]:
        """Calculate combined order margin through Dhan's read-only API."""
        if not self._connected or self._dhan is None or not orders:
            return {}
        payload = {
            "includePosition": include_positions,
            "includeOrders": include_orders,
            "dhanClientId": self.client_id,
            "scripList": orders,
        }
        try:
            response = self._dhan.dhan_http.post(
                "/margincalculator/multi", payload
            )
            return response if isinstance(response, dict) else {}
        except Exception as exc:
            log.warning("[DhanBroker] multi-order margin calculation failed: %s", exc)
            return {}

    def get_order_status(self, order_id: str) -> Dict[str, Any]:
        """Return fill status for order_id (ARCH-004 LIVE-003/004: fill reconciliation).
        Returns dict with status, filled_qty, avg_fill_price, remaining_qty.
        Safe to call in paper mode — returns SIM sentinel.

        FIX (rejection-attribution audit, 2026-09-08): the dhanhq SDK's
        internal _parse_response() calls .get('errorCode') on Dhan's error
        response body assuming it is always a dict — for some order_ids Dhan
        returns a JSON array on error, which raises
        AttributeError("'list' object has no attribute 'get'") deep inside
        the third-party library, before it ever returns to us. That is NOT
        fixable from our side. Instead, on any failure of get_order_by_id(),
        fall back to get_order_list() (a different endpoint, always a
        successful 200 response listing today's orders) and find this
        order_id client-side — the same reconciliation data, via a path
        that doesn't hit the SDK's buggy error-parsing branch."""
        if not self._connected or self._dhan is None:
            return {"status": "SIM", "filled_qty": 0, "avg_fill_price": 0.0, "remaining_qty": 0}
        try:
            resp = self._dhan.get_order_by_id(order_id=order_id)
            data = resp.get("data", {}) if isinstance(resp, dict) else {}
            if not data:
                raise ValueError("get_order_by_id returned no data")
            # V2 Order Book uses filledQty / averageTradedPrice (not tradedQty / tradedPrice)
            return {
                "status":          data.get("orderStatus", "UNKNOWN"),
                "filled_qty":      int(data.get("filledQty", data.get("tradedQty", 0)) or 0),
                "avg_fill_price":  float(data.get("averageTradedPrice", data.get("tradedPrice", 0.0)) or 0.0),
                "remaining_qty":   int(data.get("remainingQuantity", 0) or 0),
                "order_id":        order_id,
                # DTA-BROKER-REJECT-DETAIL-001: Dhan's own rejection-reason
                # fields, never previously extracted -- every REJECTED order
                # surfaced detail=None downstream even though Dhan sends this.
                "oms_error_detail": _extract_oms_error_detail(data),
            }
        except Exception as exc:
            log.warning(
                "[DhanBroker] get_order_by_id failed for %s: %s \u2014 "
                "trying get_order_list() fallback.", order_id, exc,
            )
            return self._get_order_status_via_list_fallback(order_id)

    def _get_order_status_via_list_fallback(self, order_id: str) -> Dict[str, Any]:
        """Fallback reconciliation path — searches get_order_list() (today's
        full order book) for order_id client-side. Never raises; returns {}
        on any failure, matching get_order_status()'s existing fail-safe
        contract (callers already treat an empty dict as unreconciled)."""
        try:
            resp = self._dhan.get_order_list()
            if isinstance(resp, dict):
                orders = resp.get("data", []) or []
            elif isinstance(resp, list):
                orders = resp
            else:
                orders = []
            for o in orders:
                if not isinstance(o, dict):
                    continue
                if str(o.get("orderId", "")) == str(order_id):
                    return {
                        "status":          o.get("orderStatus", "UNKNOWN"),
                        "filled_qty":      int(o.get("filledQty", o.get("tradedQty", 0)) or 0),
                        "avg_fill_price":  float(o.get("averageTradedPrice", o.get("tradedPrice", 0.0)) or 0.0),
                        "remaining_qty":   int(o.get("remainingQuantity", 0) or 0),
                        "order_id":        order_id,
                        "oms_error_detail": _extract_oms_error_detail(o),
                    }
            log.warning(
                "[DhanBroker] order_id %s not found in get_order_list() fallback either \u2014 "
                "reconciliation unavailable this cycle.", order_id,
            )
            return {}
        except Exception as exc2:
            log.warning("[DhanBroker] get_order_list() fallback also failed for %s: %s", order_id, exc2)
            return {}

    def get_fill_details(self, order_id: str) -> Dict[str, Any]:
        """
        Canonical fill-detail query for fill reconciliation (matches DhanFeed interface).
        Delegates to get_order_status() — no new Dhan API calls.
        Never raises; fails safe (never assumes FILLED on error).
        """
        result: Dict[str, Any] = {
            "status":                "API_ERROR",
            "broker_order_id":       order_id,
            "requested_price":       0.0,
            "actual_fill_price":     0.0,
            "filled_quantity":       0,
            "requested_qty":         0,
            "order_status_raw":      "",
            "fill_timestamp":        "",
            "reconciliation_source": "DHAN_BROKER",
        }
        try:
            raw = self.get_order_status(order_id)
            if not raw:
                return result
            raw_status = str(raw.get("status", "")).upper()
            if raw_status == "SIM":
                result["status"] = "SIM"
                return result
            # Map Dhan raw statuses to canonical values (same mapping as DhanFeed)
            if raw_status in ("TRADED", "COMPLETE", "FULLY_EXECUTED", "FILLED"):
                canonical = "FILLED"
            elif raw_status in ("PARTIALLY_TRADED", "PART_TRADED", "PARTIAL",
                                "PARTIALLY_FILLED"):
                canonical = "PARTIALLY_FILLED"
            elif raw_status in ("REJECTED", "INVALID_REQUEST"):
                canonical = "REJECTED"
            elif raw_status in ("CANCELLED", "CANCELED", "EXPIRED"):
                canonical = "CANCELLED"
            elif raw_status in ("PENDING", "TRANSIT", "OPEN",
                                "TRIGGER_PENDING", "UNKNOWN"):
                canonical = "PENDING"
            else:
                canonical = "PENDING"  # fail safe — never assume filled
            avg_price = float(raw.get("avg_fill_price", 0.0) or 0.0)
            result.update({
                "status":            canonical,
                "actual_fill_price": avg_price if canonical in (
                    "FILLED", "PARTIALLY_FILLED") else 0.0,
                "filled_quantity":   int(raw.get("filled_qty", 0) or 0),
                "order_status_raw":  raw_status,
                # DTA-BROKER-REJECT-DETAIL-001: surfaced only, never invented.
                "detail":            raw.get("oms_error_detail", "") or "",
            })
        except Exception as exc:
            log.warning("[DhanBroker] get_fill_details failed %s: %s", order_id, exc)
        return result
