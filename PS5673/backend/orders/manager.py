"""
Order Manager
Handles order placement, monitoring, and execution
"""
import time
from typing import Optional, Dict, Tuple
from datetime import datetime

from backend.core.config import Config
from backend.core.constants import (
    TRANSACTION_BUY, TRANSACTION_SELL,
    ORDER_STATUS_COMPLETE, ORDER_STATUS_CANCELLED,
    ORDER_STATUS_REJECTED, ORDER_STATUS_OPEN,
    LIQUIDCASE_SYMBOL,      # ✅ FIX: was missing — caused NameError in smart_buy
)
from backend.utils.logger import get_logger

logger = get_logger(__name__)


class PostSellError(RuntimeError):
    """
    Raised when the ETF buy fails AFTER LIQUIDCASE has already been sold.
    Executor must NOT allow_retry=True — LIQUIDCASE is gone, cash is in account
    and will fund the next natural execution cycle without re-selling LIQUIDCASE.
    """


class OrderUncertainError(PostSellError):
    """An order may still be live or filled. The caller must NOT place another."""


class OrderManager:
    """Manages order placement and monitoring"""
    
    def __init__(self, auth_manager):
        self.auth = auth_manager
    
    def place_order(
        self,
        symbol: str,
        transaction_type: str,
        quantity: int,
        order_type: str = None,
        price: Optional[float] = None,
        product: str = None,         # 'CNC' for delivery, 'MIS' for intraday
        variety: str = None,         # 'regular' default
        trigger_price: Optional[float] = None,  # for SL orders
    ) -> Tuple[Optional[str], str]:
        """
        Place an order with Zerodha.

        Args:
            symbol:           Trading symbol
            transaction_type: BUY or SELL
            quantity:         Quantity to trade
            order_type:       MARKET / LIMIT / SL / SL-M
            price:            Limit price (required for LIMIT/SL)
            product:          CNC (delivery) or MIS (intraday margin). Defaults to Config.PRODUCT_TYPE
            variety:          regular / amo / co. Defaults to Config.ORDER_VARIETY
            trigger_price:    Trigger price for SL orders

        Returns:
            Tuple of (order_id, message)
        """
        if order_type is None:
            order_type = Config.ORDER_TYPE
        if product is None:
            product = Config.PRODUCT_TYPE
        if variety is None:
            variety = Config.ORDER_VARIETY
        
        try:
            # Check dry run mode
            if Config.is_dry_run():
                logger.warning(f"DRY RUN: Would place {transaction_type} order: {quantity} x {symbol}")
                return "DRY_RUN_ORDER_ID", "Dry run - order not placed"
            
            # Prepare order payload
            payload = {
                'exchange':        Config.EXCHANGE,
                'tradingsymbol':   symbol,
                'transaction_type':transaction_type,
                'quantity':        quantity,
                'product':         product,
                'order_type':      order_type,
                'validity':        'DAY',
                'tag':             f'etf_bot_{int(time.time())}'
            }
            if price and order_type in ['LIMIT', 'SL']:
                payload['price'] = round(float(price), 2)
            if trigger_price and order_type in ['SL', 'SL-M']:
                payload['trigger_price'] = round(float(trigger_price), 2)
            
            # Place order
            logger.info(f"Placing {order_type} {transaction_type} order: {quantity} x {symbol}")
            
            # Zerodha web OMS requires form-encoded body with explicit Content-Type.
            # Without it the requests Session may send multipart/form-data which triggers
            # the "Incorrect api_key or access_token" rejection even with a valid enctoken.
            response = self.auth.session.post(
                f"{Config.ZERODHA_API_BASE}/oms/orders/{variety}",
                data=payload,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                timeout=(4, 10)
            )
            
            if response.status_code == 200:
                result = response.json()
                if result.get('status') == 'success':
                    order_id = result.get('data', {}).get('order_id')
                    logger.info(f"✓ Order placed. ID: {order_id}")
                    return str(order_id), "Success"
                else:
                    # Zerodha returns error in 'message' field
                    error_msg = result.get('message') or result.get('error_type') or 'Order rejected by Zerodha'
                    logger.error(f"✗ Order rejected: {error_msg} | Full response: {result}")

                    # ── AMO auto-retry ─────────────────────────────────────────────
                    # Outside market hours, variety='regular' orders fail with
                    # "could not be converted to After Market Order (AMO)".
                    # Automatically retry as variety='amo' so the order queues for
                    # the next session without requiring user intervention.
                    if variety != 'amo' and 'after market order' in error_msg.lower():
                        logger.info(f"↩ Retrying as AMO for {payload.get('tradingsymbol')} ...")
                        amo_response = self.auth.session.post(
                            f"{Config.ZERODHA_API_BASE}/oms/orders/amo",
                            data=payload,
                            headers={'Content-Type': 'application/x-www-form-urlencoded'},
                            timeout=(4, 10)
                        )
                        if amo_response.status_code == 200:
                            amo_result = amo_response.json()
                            if amo_result.get('status') == 'success':
                                order_id = amo_result.get('data', {}).get('order_id')
                                logger.info(f"✓ AMO order placed. ID: {order_id}")
                                return str(order_id), "AMO"
                            else:
                                amo_err = amo_result.get('message') or 'AMO retry also failed'
                                logger.error(f"✗ AMO retry rejected: {amo_err}")
                                return None, amo_err
                        else:
                            logger.error(f"✗ AMO retry HTTP {amo_response.status_code}")
                    # ── end AMO auto-retry ─────────────────────────────────────────

                    return None, error_msg
            else:
                # Non-200: try to extract Zerodha's error body
                try:
                    err_body  = response.json()
                    error_msg = err_body.get('message') or err_body.get('error') or f"HTTP {response.status_code}"
                except Exception:
                    error_msg = f"HTTP {response.status_code}: {response.text[:200]}"
                logger.error(f"✗ Order placement HTTP error: {error_msg}")
                return None, error_msg
                
        except Exception as e:
            logger.error(f"Error placing order: {e}")
            return None, str(e)
    
    def place_buy_order(self, symbol: str, quantity: int) -> Tuple[Optional[str], str]:
        """Place a BUY order"""
        return self.place_order(symbol, TRANSACTION_BUY, quantity)
    
    def place_sell_order(self, symbol: str, quantity: int) -> Tuple[Optional[str], str]:
        """Place a SELL order"""
        return self.place_order(symbol, TRANSACTION_SELL, quantity)
    
    def get_order_status(self, order_id: str) -> Optional[Dict]:
        """
        Get status of an order
        
        Args:
            order_id: Order ID
            
        Returns:
            Order status dict or None
        """
        try:
            if Config.is_dry_run() and order_id == "DRY_RUN_ORDER_ID":
                return {
                    'order_id': order_id,
                    'status': ORDER_STATUS_COMPLETE,
                    'message': 'Dry run order'
                }
            
            response = self.auth.session.get(
                f"{Config.ZERODHA_API_BASE}/oms/orders",
                timeout=(4, 10)
            )
            
            if response.status_code == 200:
                orders = response.json().get('data', [])
                
                for order in orders:
                    if str(order.get('order_id')) == str(order_id):
                        return {
                            'order_id': order_id,
                            'status': order.get('status'),
                            'symbol': order.get('tradingsymbol'),
                            'transaction_type': order.get('transaction_type'),
                            'quantity': order.get('quantity'),
                            'filled_quantity': order.get('filled_quantity', 0),
                            'pending_quantity': order.get('pending_quantity', 0),
                            'average_price': order.get('average_price'),
                            'order_timestamp': order.get('order_timestamp'),
                            'exchange_timestamp': order.get('exchange_timestamp'),
                            'status_message': order.get('status_message', '')
                        }
                
                logger.warning(f"Order {order_id} not found")
                return None
            else:
                logger.error(f"Failed to fetch orders: HTTP {response.status_code}")
                return None
                
        except Exception as e:
            logger.error(f"Error fetching order status: {e}")
            return None
    
    def monitor_order(self, order_id: str, max_wait: int = 30) -> bool:
        """
        Monitor an order until completion
        
        Args:
            order_id: Order ID to monitor
            max_wait: Maximum seconds to wait
            
        Returns:
            True if order completed successfully, False otherwise
        """
        logger.info(f"Monitoring order {order_id}...")
        
        if Config.is_dry_run() and order_id == "DRY_RUN_ORDER_ID":
            logger.info("✓ Dry run order completed")
            return True
        
        waited = 0
        while waited < max_wait:
            order_status = self.get_order_status(order_id)
            
            if order_status:
                status = order_status.get('status')
                filled_qty = order_status.get('filled_quantity', 0)
                pending_qty = order_status.get('pending_quantity', 0)
                
                logger.debug(f"Order {order_id}: {status} | Filled: {filled_qty} | Pending: {pending_qty}")
                
                if status == ORDER_STATUS_COMPLETE:
                    avg_price = order_status.get('average_price', 0)
                    symbol = order_status.get('symbol', '')
                    logger.info(f"✓ Order COMPLETE: {symbol} @ ₹{avg_price}")
                    return True
                elif status in [ORDER_STATUS_CANCELLED, ORDER_STATUS_REJECTED]:
                    msg = order_status.get('status_message', '')
                    logger.error(f"✗ Order {status}: {msg}")
                    return False
            
            time.sleep(1)
            waited += 1
        
        logger.warning(f"Order monitoring timeout after {max_wait}s — doing final status check")
        # Order may have completed just after the polling window closed.
        # One extra check before declaring failure to avoid false orphan errors.
        for _ in range(3):
            time.sleep(2)
            final_status = self.get_order_status(order_id)
            if final_status:
                status = final_status.get('status')
                if status == ORDER_STATUS_COMPLETE:
                    avg_price = final_status.get('average_price', 0)
                    symbol    = final_status.get('symbol', '')
                    logger.info(f"✓ Order COMPLETE (caught after timeout): {symbol} @ ₹{avg_price}")
                    return True
                elif status in [ORDER_STATUS_CANCELLED, ORDER_STATUS_REJECTED]:
                    msg = final_status.get('status_message', '')
                    logger.error(f"✗ Order {status} (confirmed after timeout): {msg}")
                    return False
        logger.error(f"Order {order_id} still not complete after {max_wait + 6}s — giving up")
        return False
    
    def has_buy_today(self, symbol: str) -> Optional[bool]:
        """
        True if today's Zerodha order book already has a CNC BUY for symbol
        that is filled (fully or partly) or still live. None if it could not
        be checked, in which case the caller should not buy.

        The order book survives restarts and is shared by every running copy
        of the bot, unlike the in-memory guards.
        """
        if Config.is_dry_run():
            return False
        try:
            r = self.auth.session.get(f"{Config.ZERODHA_API_BASE}/oms/orders", timeout=(4, 10))
            if r.status_code != 200:
                return None
            for o in r.json()['data'] or []:
                if (o.get('tradingsymbol') == symbol
                        and o.get('transaction_type') == 'BUY'
                        and o.get('product') == 'CNC'
                        and (o.get('status') not in ('REJECTED', 'CANCELLED')
                             or int(o.get('filled_quantity') or 0) > 0)):
                    return True
            return False
        except Exception as e:
            logger.warning(f"Could not check today's orders for {symbol}: {e}")
            return None

    def get_open_buy_orders(self) -> list:
        """Fetch all open/pending BUY orders blocking margin."""
        try:
            r = self.auth.session.get(f"{Config.ZERODHA_API_BASE}/oms/orders", timeout=(4, 10))
            if r.status_code != 200:
                return []
            return [o for o in r.json().get('data', [])
                    if o.get('transaction_type') == 'BUY'
                    and o.get('status') in ('OPEN', 'TRIGGER PENDING', 'AMO REQ RECEIVED')]
        except Exception as e:
            logger.warning(f"Could not fetch open orders: {e}")
            return []

    def cancel_open_buy_orders(self) -> int:
        """Cancel all open BUY orders to free blocked margin."""
        cancelled = 0
        for o in self.get_open_buy_orders():
            oid = o.get('order_id')
            sym = o.get('tradingsymbol')
            variety = o.get('variety', Config.ORDER_VARIETY)
            try:
                r = self.auth.session.delete(
                    f"{Config.ZERODHA_API_BASE}/oms/orders/{variety}/{oid}", timeout=(4, 10))
                if r.status_code == 200:
                    logger.info(f"[smart_buy] Cancelled open BUY {oid} ({sym}) to free margin")
                    cancelled += 1
            except Exception as e:
                logger.warning(f"[smart_buy] Error cancelling {oid}: {e}")
        return cancelled

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an order"""
        try:
            if Config.is_dry_run():
                logger.warning(f"DRY RUN: Would cancel order {order_id}")
                return True
            
            response = self.auth.session.delete(
                f"{Config.ZERODHA_API_BASE}/oms/orders/{Config.ORDER_VARIETY}/{order_id}",
                timeout=(4, 10)
            )
            
            if response.status_code == 200:
                result = response.json()
                if result.get('status') == 'success':
                    logger.info(f"✓ Order {order_id} cancelled")
                    return True
            
            logger.error(f"✗ Failed to cancel order {order_id}")
            return False
            
        except Exception as e:
            logger.error(f"Error cancelling order: {e}")
            return False
    
    def get_available_cash(self) -> float:
        """
        Fetch live available cash balance from Zerodha margins API.

        Returns 0.0 on error so callers always get a safe numeric value.

        ✅ FIX: raises RuntimeError with a clear message on HTTP 403 (market
        closed / token issue) so callers can surface it to the user instead of
        silently treating it as zero cash and attempting a LIQUIDCASE sell.
        """
        try:
            if Config.is_dry_run():
                return 999999.0   # unlimited in dry-run

            response = self.auth.session.get(
                f"{Config.ZERODHA_API_BASE}/oms/user/margins",
                timeout=(4, 10)
            )
            if response.status_code == 403:
                # ✅ FIX: surface 403 explicitly — happens when market is closed
                # or the enctoken has expired, rather than returning 0 and
                # letting the bot try (and fail) to sell LIQUIDCASE.
                try:
                    msg = response.json().get('message') or 'Session expired or market closed'
                except Exception:
                    msg = 'Session expired or market closed'
                raise RuntimeError(f"Zerodha rejected margin request (HTTP 403): {msg}")

            if response.status_code != 200:
                logger.warning(f"get_available_cash: HTTP {response.status_code}")
                return 0.0

            margins  = response.json()
            equity   = margins.get('data', {}).get('equity', {})
            avail    = equity.get('available', {})
            live_bal    = float(avail.get('live_balance', 0))
            net_bal     = float(avail.get('cash', 0))
            adhoc_bal   = float(avail.get('adhoc_margin', 0))
            opening_bal = float(avail.get('opening_balance', 0))

            # ── Which field to use ────────────────────────────────────────────
            # live_balance: includes pledged collateral/securities margin.
            #               Suitable for F&O/MIS but NOT for CNC delivery buys —
            #               Zerodha will NOT allow collateral to fund fresh CNC
            #               purchases, causing "Insufficient funds" rejections even
            #               when live_balance appears high enough.
            #
            # cash (net_bal): settled cash balance only — this is the true liquid
            #                 cash available for CNC (delivery) purchases.
            #                 May be 0 before market open until recalculated.
            #
            # Rule: prefer cash (net_bal) for CNC accuracy.
            # Fall back to live_balance, then opening_balance if both are zero.
            if net_bal > 0:
                cash = net_bal
            elif live_bal > 0:
                cash = live_bal
            else:
                cash = opening_bal

            logger.info(
                f"Available cash: live=₹{live_bal:,.2f} net(cash)=₹{net_bal:,.2f} "
                f"opening=₹{opening_bal:,.2f} adhoc=₹{adhoc_bal:,.2f} → using ₹{cash:,.2f}"
            )
            return cash
        except RuntimeError:
            raise   # let the caller (smart_buy) propagate this to the UI
        except Exception as e:
            logger.error(f"Error fetching available cash: {e}")
            return 0.0

    def smart_buy(
        self,
        buy_symbol: str,
        buy_quantity: int,
        buy_price_estimate: float,
        realtime_manager,
        portfolio_tracker,
        buy_order_type: str = 'MARKET',
        buy_limit_price: float = None,
        buy_product: str = None,
        cash_reserve: float = 0.0,
    ) -> bool:
        """
        Smart buy: use available cash first; only sell LIQUIDCASE for the shortfall.

        Flow:
          1. Get live available cash from Zerodha.
          2. If cash >= full cost  → attempt direct buy (no LIQUIDCASE sell).
                                     If the broker rejects/doesn't fill it anyway
                                     (real-time margin disagreed with our cash
                                     estimate), fall through to step 3 instead
                                     of giving up.
          3. If 0 < cash < cost, or step 2 failed → sell enough LIQUIDCASE to
                                     cover the gap, then buy the ETF.
          4. If cash = 0          → sell full LIQUIDCASE amount first, then buy.

        Args:
            buy_symbol:         ETF/stock to buy.
            buy_quantity:       Number of units.
            buy_price_estimate: Estimated price (used for cost calculation).
            realtime_manager:   For LIQUIDCASE LTP lookup.
            portfolio_tracker:  For LIQUIDCASE qty lookup.
            buy_order_type:     MARKET or LIMIT.
            buy_limit_price:    Limit price (if LIMIT).
            buy_product:        CNC / MIS. None = Config default.
        """
        import math

        exec_price = buy_limit_price if (buy_order_type == 'LIMIT' and buy_limit_price) else buy_price_estimate
        total_cost = exec_price * buy_quantity

        # ── Step 1: check available cash ──────────────────────────────────
        # ✅ FIX: get_available_cash now raises RuntimeError on 403 — let it
        # propagate so the UI shows "Zerodha rejected margin request: market closed"
        # instead of silently falling through to a LIQUIDCASE sell that also fails.
        avail_cash_raw = self.get_available_cash()
        avail_cash = max(0.0, avail_cash_raw - cash_reserve)
        logger.info(
            f"smart_buy {buy_quantity} × {buy_symbol} @ ₹{exec_price:.2f} "
            f"(cost ₹{total_cost:,.2f}) | Available cash: ₹{avail_cash_raw:,.2f} "
            f"(spendable after ₹{cash_reserve:.0f} reserve: ₹{avail_cash:,.2f})"
        )

        # ── Step 2: cash appears to fully cover cost → attempt direct buy ──
        # NOTE: our `avail_cash` estimate (settled cash from get_available_cash)
        # can disagree with Zerodha's real-time RMS margin check — e.g. when
        # other open orders are blocking margin, or the margins API lags the
        # live engine. If the broker rejects/doesn't fill the direct buy
        # despite our cash looking sufficient, DON'T give up — fall through
        # to the LIQUIDCASE-funded path below instead of raising, so the
        # weekly/tier buy still gets funded rather than being skipped.
        if avail_cash >= total_cost:
            logger.info(
                f"✅ Cash appears sufficient (₹{avail_cash:,.2f} >= ₹{total_cost:,.2f}) — "
                f"attempting direct buy of {buy_quantity} × {buy_symbol} first"
            )
            try:
                order_id, msg = self.place_order(
                    buy_symbol, 'BUY', buy_quantity,
                    order_type=buy_order_type,
                    price=buy_limit_price,
                    product=buy_product,
                )
            except RuntimeError:
                raise  # pre-flight failure (e.g. HTTP 403 / auth) — not a margin issue, propagate as before

            direct_buy_failed_reason = None
            if order_id:
                if self.monitor_order(order_id):
                    logger.info(f"✓ Direct buy complete: {buy_quantity} × {buy_symbol}")
                    portfolio_tracker.sync()
                    return True
                else:
                    terminal = ('COMPLETE', 'CANCELLED', 'REJECTED')
                    status = self.get_order_status(order_id)
                    if not status or status.get('status') not in terminal:
                        self.cancel_order(order_id)
                        time.sleep(1)
                        status = self.get_order_status(order_id)
                    if not status or status.get('status') not in terminal:
                        raise OrderUncertainError(
                            f"Buy order {order_id} for {buy_symbol} could not be confirmed "
                            f"or cancelled. Not placing another. Check Kite."
                        )
                    filled = int(status.get('filled_quantity') or 0)
                    if filled > 0 or status.get('status') == 'COMPLETE':
                        logger.warning(
                            f"Order {order_id} filled {filled}/{buy_quantity} {buy_symbol}. "
                            f"Not placing another."
                        )
                        portfolio_tracker.sync()
                        return True
                    direct_buy_failed_reason = status.get('status_message', '') or "order did not complete"
            else:
                direct_buy_failed_reason = msg or "order placement failed"
                # A network timeout can lose the reply to an accepted order.
                if self.has_buy_today(buy_symbol) is not False:
                    raise OrderUncertainError(
                        f"Buy of {buy_symbol} may have reached Zerodha ({direct_buy_failed_reason}). "
                        f"Not placing another. Check Kite."
                    )

            logger.warning(
                f"⚠️ Direct buy of {buy_symbol} failed despite cash appearing sufficient "
                f"(₹{avail_cash:,.2f} >= ₹{total_cost:,.2f}): {direct_buy_failed_reason}. "
                f"Falling back to LIQUIDCASE-funded buy instead of giving up."
            )
            # Treat the full cost as a shortfall so Step 3 below sells enough
            # LIQUIDCASE to fund the whole purchase, then retries the buy.
            avail_cash = 0.0

        # ── Step 3: partial/no cash — sell (the remaining) shortfall from LIQUIDCASE ──
        shortfall = total_cost - avail_cash
        liq_price = realtime_manager.get_ltp(LIQUIDCASE_SYMBOL) if realtime_manager else None
        if not liq_price or liq_price <= 0:
            raise RuntimeError("Cannot get LIQUIDCASE price for shortfall calculation")

        # ✅ FIX: add 2% buffer to shortfall to account for:
        # 1. LIQUIDCASE MARKET sell executing slightly below LTP
        # 2. MON100/ETF price moving up between calculation and order placement
        # 3. Zerodha margins API lag causing available cash to appear lower
        liq_to_sell = math.ceil((shortfall * 1.08) / liq_price)
        liq_held    = portfolio_tracker.liquidcase_quantity

        if liq_to_sell > liq_held:
            raise RuntimeError(
                f"Insufficient LIQUIDCASE: shortfall ₹{shortfall:,.2f} needs "
                f"{liq_to_sell} units but only {liq_held} held"
            )

        if avail_cash > 0:
            logger.info(
                f"💡 Partial cash (₹{avail_cash:,.2f}) + LIQUIDCASE shortfall "
                f"(₹{shortfall:,.2f} → {liq_to_sell} units)"
            )
        else:
            logger.info(
                f"💡 No cash — selling {liq_to_sell} LIQUIDCASE (₹{liq_to_sell*liq_price:,.2f}) "
                f"to fund full buy of ₹{total_cost:,.2f}"
            )

        # Cancel open BUY orders to free blocked margin before LIQUIDCASE sell
        _ncancelled = self.cancel_open_buy_orders()
        if _ncancelled:
            logger.info(f"[smart_buy] Cancelled {_ncancelled} open BUY order(s) to free margin")
            import time as _t; _t.sleep(2)

        # Sell LIQUIDCASE for the shortfall (CNC — delivery sell)
        # ✅ FIX: was hardcoded MARKET ("always market for LIQUIDCASE sell")
        # on the assumption LIQUIDCASE is always liquid enough. That's no
        # longer holding — the exchange has started rejecting it outright:
        # "MARKET orders are blocked for illiquid ETFs... enable market
        # protection" — the same mechanism seen earlier for EMBASSY-RR/
        # NXST-RR, just now hitting LIQUIDCASE itself. Every retry then hit
        # this same pre-flight rejection every 2s (MARKET_DATA_REFRESH_INTERVAL),
        # with no successful sell ever reaching the exchange.
        # Switch to LIMIT using top_bid (best bid) — the correct SELL-side
        # convention used everywhere else in this codebase — so the sell is
        # still marketable (fills at the real, better bid) without being
        # rejected as a bare MARKET order. Falls back to LTP - a small
        # buffer only if depth isn't available.
        _liq_top_bid = realtime_manager.get_top_bid(LIQUIDCASE_SYMBOL) if (realtime_manager and hasattr(realtime_manager, 'get_top_bid')) else None
        if _liq_top_bid and _liq_top_bid > 0:
            _liq_sell_price = round(float(_liq_top_bid), 2)
            _liq_src = "top_bid from depth"
        else:
            _liq_sell_price = round(liq_price * 0.995, 2)  # 0.5% below LTP — marketable fallback
            _liq_src = f"depth unavailable, fell back to LTP ₹{liq_price:.2f} - 0.5%"
        logger.info(f"[smart_buy] LIQUIDCASE sell LIMIT ₹{_liq_sell_price:.2f} ({_liq_src})")

        liq_oid, liq_msg = self.place_order(
            LIQUIDCASE_SYMBOL, 'SELL', liq_to_sell,
            order_type='LIMIT', price=_liq_sell_price,
            product='CNC',
        )
        if not liq_oid:
            raise RuntimeError(f"LIQUIDCASE sell failed: {liq_msg}")

        liq_status = self.get_order_status(liq_oid)
        if not self.monitor_order(liq_oid):
            sm = liq_status.get('status_message', '') if liq_status else ''
            raise RuntimeError(f"LIQUIDCASE sell did not complete: {sm}")

        logger.info(f"✓ LIQUIDCASE sell complete: {liq_to_sell} units @ ₹{liq_price:.2f}")

        # ── Wait for Zerodha to credit sale proceeds into available cash ──────
        # Zerodha does NOT update available margin instantly after a CNC sell.
        # Placing the ETF buy too quickly causes "Insufficient funds" even though
        # the LIQUIDCASE was sold successfully.  Poll until cash reflects the
        # full cost of the ETF buy (up to 45s), then add a small safety pause.
        #
        # FIX: compare against total_cost (what the buy actually needs) rather
        # than a computed floor from the pre-sale balance — the old floor could
        # be satisfied before Zerodha's OMS had actually credited the margin,
        # because the margins API and the OMS margin engine update independently.
        import time as _time
        # ── Poll live_balance (not net_bal/cash) ─────────────────────────────
        # After a CNC sell, Zerodha updates live_balance intraday to reflect
        # sale proceeds — but net_bal/cash only updates at T+1 settlement.
        # get_available_cash() uses net_bal so it never sees intraday proceeds.
        # We poll live_balance directly here so the poll actually converges.
        # Threshold: live_balance must cover total_cost + cash_reserve (raw).
        _poll_wait  = 0
        _poll_limit = 90
        _last_cash  = avail_cash
        _need       = total_cost + cash_reserve   # raw cash needed (no reserve deducted)

        def _fetch_live_balance():
            try:
                r = self.auth.session.get(
                    f"{Config.ZERODHA_API_BASE}/oms/user/margins", timeout=(4, 10)
                )
                if r.status_code != 200:
                    return None
                avail = r.json().get("data", {}).get("equity", {}).get("available", {})
                lb = float(avail.get("live_balance", 0) or 0)
                nb = float(avail.get("cash", 0) or 0)
                # live_balance reflects intraday CNC proceeds; cash does not.
                return lb if lb > 0 else nb
            except Exception:
                return None

        while _poll_wait < _poll_limit:
            _time.sleep(2)
            _poll_wait += 2
            refreshed = _fetch_live_balance()
            if refreshed is not None:
                _last_cash = refreshed
                logger.debug(
                    f"[smart_buy] Margin poll {_poll_wait}/{_poll_limit}s: "
                    f"live_balance=₹{refreshed:,.2f} (need ≥ ₹{_need:,.2f})"
                )
                if refreshed >= _need:
                    logger.info(
                        f"✅ Margin updated after {_poll_wait}s: "
                        f"₹{refreshed:,.2f} ≥ ₹{_need:,.2f} — proceeding to buy"
                    )
                    break
        else:
            # Poll timed out — one final check
            refreshed = _fetch_live_balance()
            if refreshed is not None:
                _last_cash = refreshed
            if _last_cash < _need:
                raise PostSellError(
                    f"Margin not credited after {_poll_limit}s: "
                    f"live_balance ₹{_last_cash:,.2f} < required ₹{_need:,.2f}. "
                    f"LIQUIDCASE was sold ({liq_to_sell} units) — cash should credit shortly."
                )
            logger.warning(
                f"⚠️ Margin poll timed out at {_poll_limit}s but live_balance "
                f"₹{_last_cash:,.2f} now covers ₹{_need:,.2f} — proceeding to buy"
            )
        # ─────────────────────────────────────────────────────────────────────
        # After LIQUIDCASE sell + margin poll (up to 90s), the limit price
        # captured before the poll is stale — market has moved.
        # Recalculate qty using fresh LTP after 90s poll — price may have moved
        _fresh_ltp = realtime_manager.get_ltp(buy_symbol) if realtime_manager else None
        if _fresh_ltp and _fresh_ltp > 0 and _fresh_ltp != exec_price:
            _safe_cash = max(0.0, (_last_cash or total_cost) - cash_reserve)
            # ✅ FIX: _safe_cash alone is the WHOLE account's available cash
            # after the LIQUIDCASE sell credited — not this transaction's
            # budget. Dividing by that let a Rs25k-budgeted buy balloon to
            # whatever the account's total free cash could afford at the
            # new price (e.g. 19 shares / Rs66.7k when the original budget
            # was Rs25k), because nothing capped it back down to what this
            # specific transaction was ever supposed to spend.
            # Fix: also cap by what the ORIGINAL total_cost (this
            # transaction's intended spend) affords at the new price, and
            # take whichever constraint is tighter. This lets qty correctly
            # shrink when price rose (staying within the original budget)
            # or grow when price fell (still capped at the original budget,
            # not expanded to use leftover account cash for a bigger buy
            # than was ever authorized).
            _budget_capped_qty = max(1, int(total_cost / _fresh_ltp))
            _cash_capped_qty   = max(1, int(_safe_cash / _fresh_ltp))
            _fresh_qty = min(_budget_capped_qty, _cash_capped_qty)
            if _fresh_qty != buy_quantity:
                logger.info(
                    f"[smart_buy] Price moved ₹{exec_price:.2f}→₹{_fresh_ltp:.2f} — "
                    f"qty {buy_quantity}→{_fresh_qty} "
                    f"(budget cap {_budget_capped_qty} @ orig. budget ₹{total_cost:,.2f}, "
                    f"cash cap {_cash_capped_qty} @ avail ₹{_safe_cash:,.2f})"
                )
                buy_quantity = _fresh_qty

        # ✅ FIX: previously this forced order_type to MARKET unconditionally
        # ("guaranteed fill"), which silently ignored the configured LIMIT
        # order type. Several symbols (EMBASSY-RR, NXST-RR, and other
        # illiquid REIT/InvIT scrips) have plain MARKET orders blocked
        # outright by the exchange — "MARKET orders are blocked for
        # EMBASSY-RR... Try placing MARKET order with market protection
        # enabled" — so forcing MARKET here doesn't just violate the LIMIT
        # setting, it actively fails, orphaning the LIQUIDCASE sale.
        # Instead: if LIMIT was requested, keep it LIMIT but refresh the
        # price using current top_ask (best offer) — the same "top offer
        # for BUY orders" convention used everywhere else in the codebase
        # (executor.py LIQUIDCASE buy, intraday_engine.py dip-buy/weekday-buy)
        # — since the original limit price is stale after the margin-poll
        # delay. Falls back to fresh LTP + a small buffer only if market
        # depth isn't available.
        if buy_order_type == 'LIMIT':
            _actual_order_type = 'LIMIT'
            _top_ask = realtime_manager.get_top_ask(buy_symbol) if (realtime_manager and hasattr(realtime_manager, 'get_top_ask')) else None
            if _top_ask and _top_ask > 0:
                _actual_limit_price = round(float(_top_ask), 2)
                _src = f"top_ask from depth"
            else:
                _limit_buffer_pct = 0.005  # 0.5% above LTP — marketable, near-guaranteed fill
                _base_price = _fresh_ltp if (_fresh_ltp and _fresh_ltp > 0) else exec_price
                _actual_limit_price = round(_base_price * (1 + _limit_buffer_pct), 2)
                _src = f"depth unavailable, fell back to LTP ₹{_base_price:.2f} + {_limit_buffer_pct*100:.1f}% buffer"
            logger.info(
                f"[smart_buy] Refreshing stale LIMIT price after LIQUIDCASE sell: "
                f"₹{buy_limit_price} → ₹{_actual_limit_price:.2f} ({_src})"
            )
        else:
            _actual_order_type  = 'MARKET'
            _actual_limit_price = None

        buy_oid, buy_msg = self.place_order(
            buy_symbol, 'BUY', buy_quantity,
            order_type=_actual_order_type,
            price=_actual_limit_price,
            product=buy_product,
        )
        if not buy_oid:
            logger.error(
                f"🚨 ORPHAN: LIQUIDCASE sold but {buy_symbol} BUY failed: {buy_msg}"
            )
            # LIQUIDCASE already sold — raise PostSellError so executor does NOT retry
            raise PostSellError(f"Buy failed after LIQUIDCASE sell: {buy_msg}")

        buy_status = self.get_order_status(buy_oid)
        if not self.monitor_order(buy_oid, max_wait=60):
            sm = buy_status.get('status_message', '') if buy_status else ''
            logger.error(f"🚨 ORPHAN: {buy_symbol} buy incomplete after LIQUIDCASE sell")
            # LIQUIDCASE already sold — raise PostSellError so executor does NOT retry
            raise PostSellError(f"Buy order did not complete after LIQUIDCASE sell: {sm}")

        logger.info(f"✓ smart_buy complete: {buy_quantity} × {buy_symbol} @ ₹{exec_price:.2f}")
        portfolio_tracker.sync()
        return True

    def smart_sell(
        self,
        symbol: str,
        quantity: int,
        portfolio_tracker,
        sell_order_type: str = 'MARKET',
        sell_limit_price: float = None,
        sell_product: str = None,
    ) -> Tuple[bool, str]:
        """
        Sell `quantity` of `symbol` directly (no swap leg needed — proceeds
        land as free cash). Used by IntradayEngine's partial profit-take
        harvest sell.

        Returns:
            (success, message) — success=True only if the order reached
            COMPLETE status with the broker. Never raises; all failure paths
            are returned as (False, reason) so callers can safely do
            `success, msg = smart_sell(...)`.
        """
        try:
            logger.info(f"smart_sell {quantity} × {symbol} [{sell_order_type}]")

            sell_oid, sell_msg = self.place_order(
                symbol, 'SELL', quantity,
                order_type=sell_order_type,
                price=sell_limit_price,
                product=sell_product,
            )
            if not sell_oid:
                err = f"Sell order rejected: {sell_msg}"
                logger.error(f"✗ smart_sell failed: {err}")
                return False, err

            if not self.monitor_order(sell_oid):
                status = self.get_order_status(sell_oid)
                sm = status.get('status_message', '') if status else ''
                err = f"Sell order did not complete: {sm}" if sm else f"Sell order {sell_oid} timed out"
                logger.error(f"✗ smart_sell failed: {err}")
                return False, err

            logger.info(f"✓ smart_sell complete: {quantity} × {symbol}")
            try:
                portfolio_tracker.sync()
            except Exception as e:
                logger.warning(f"smart_sell: portfolio sync failed (non-fatal): {e}")
            return True, "Success"

        except Exception as e:
            logger.error(f"Error in smart_sell: {e}", exc_info=True)
            return False, str(e)

    def check_margin_availability(self, symbol: str, quantity: int, price: float) -> tuple[bool, str]:
        """
        Check if there's enough margin to execute a BUY order for CNC
        
        Args:
            symbol: Symbol to buy
            quantity: Quantity to buy
            price: Estimated price per unit
            
        Returns:
            Tuple of (is_available: bool, message: str)
        """
        try:
            # CNC (delivery) orders require 100% of order value — no leverage
            required_value = quantity * price
            
            response = self.auth.session.get(
                f"{Config.ZERODHA_API_BASE}/oms/user/margins",
                timeout=(4, 10)
            )
            
            if response.status_code != 200:
                return False, f"Failed to fetch margin data: HTTP {response.status_code}"
            
            margins_data = response.json()
            avail_data = margins_data.get('data', {}).get('equity', {}).get('available', {})
            net_bal     = float(avail_data.get('cash', 0))
            live_bal    = float(avail_data.get('live_balance', 0))
            opening_bal = float(avail_data.get('opening_balance', 0))
            available_margin = net_bal if net_bal > 0 else (live_bal if live_bal > 0 else opening_bal)
            
            if available_margin < required_value:
                msg = f"Insufficient funds: Need ₹{required_value:.2f}, have ₹{available_margin:.2f}"
                logger.warning(msg)
                return False, msg
            
            logger.info(f"✓ Funds check passed: ₹{available_margin:.2f} available, ₹{required_value:.2f} needed")
            return True, "OK"
            
        except Exception as e:
            error_msg = f"Error checking margin: {e}"
            logger.error(error_msg)
            return False, error_msg
    
    def _wait_for_margin_and_resize(
        self,
        sell_order_id: str,
        sell_symbol: str,
        buy_symbol: str,
        buy_quantity: int,
        buy_price_estimate: float,
        poll_limit: int = 45,
        cash_reserve: float = 0.0,
    ) -> Tuple[int, Optional[float]]:
        """
        Poll live_balance after a sell leg until it covers the intended buy,
        then return a (possibly downsized) buy_quantity that the account can
        actually afford right now.

        Why this exists: execute_swap() used to fire the buy leg ~0.5s after
        the sell fill, assuming sale proceeds are credited to usable margin
        instantly. They aren't — Zerodha's margins/RMS engine lags the fill
        by several seconds. That caused the buy leg (e.g. 1107 LIQUIDCASE)
        to be rejected as "Insufficient funds" even though the sell (e.g. 35
        BSE) had just completed and the cash was genuinely on its way.

        This mirrors the live_balance poll already proven out in smart_buy(),
        with one addition: if the poll times out, we don't blindly fire the
        original (possibly oversized) quantity — we resize it down to
        whatever margin is actually available, so a slow credit degrades to
        a smaller successful buy instead of a hard rejection.

        Returns:
            (buy_quantity, buy_price_estimate) — quantity may be reduced;
            price is echoed back unchanged (present for symmetry/future use).
        """
        target_value = buy_quantity * buy_price_estimate + cash_reserve
        logger.info(
            f"[execute_swap] Waiting for margin credit from sell {sell_order_id} "
            f"before buying {buy_quantity} {buy_symbol} "
            f"(needs ≥ ₹{target_value:,.2f}, incl. ₹{cash_reserve:,.2f} reserve)..."
        )

        def _fetch_live_balance():
            try:
                r = self.auth.session.get(
                    f"{Config.ZERODHA_API_BASE}/oms/user/margins", timeout=(4, 10)
                )
                if r.status_code != 200:
                    return None
                avail = r.json().get("data", {}).get("equity", {}).get("available", {})
                lb = float(avail.get("live_balance", 0) or 0)
                nb = float(avail.get("cash", 0) or 0)
                return lb if lb > 0 else nb
            except Exception:
                return None

        waited = 0
        last_seen = 0.0
        while waited < poll_limit:
            time.sleep(2)
            waited += 2
            refreshed = _fetch_live_balance()
            if refreshed is not None:
                last_seen = refreshed
                logger.debug(
                    f"[execute_swap] Margin poll {waited}/{poll_limit}s: "
                    f"live_balance=₹{refreshed:,.2f} (need ≥ ₹{target_value:,.2f})"
                )
                if refreshed >= target_value:
                    logger.info(
                        f"✅ Margin credited after {waited}s: "
                        f"₹{refreshed:,.2f} ≥ ₹{target_value:,.2f} — proceeding with full buy"
                    )
                    return buy_quantity, buy_price_estimate

        # Poll timed out — resize the buy to whatever margin is actually
        # available now, rather than firing the original oversized order
        # into a near-certain rejection.
        final_balance = _fetch_live_balance()
        if final_balance is not None:
            last_seen = final_balance

        if last_seen >= target_value:
            return buy_quantity, buy_price_estimate

        affordable_qty = int(max(0.0, last_seen - cash_reserve) // buy_price_estimate) if buy_price_estimate > 0 else 0
        if affordable_qty <= 0:
            logger.warning(
                f"⚠️ Margin poll timed out at {poll_limit}s and live_balance "
                f"₹{last_seen:,.2f} can't buy even 1 {buy_symbol} @ ₹{buy_price_estimate:.2f}. "
                f"Proceeding with original quantity — expect a broker rejection; "
                f"the failure will surface as a PostSellError for retry next cycle."
            )
            return buy_quantity, buy_price_estimate

        logger.warning(
            f"⚠️ Margin poll timed out at {poll_limit}s: live_balance ₹{last_seen:,.2f} "
            f"< needed ₹{target_value:,.2f} — resizing buy {buy_quantity} → {affordable_qty} "
            f"{buy_symbol} to fit what's actually available (rest will be picked up on a "
            f"later cycle once the remaining proceeds settle)."
        )
        return affordable_qty, buy_price_estimate

    def execute_swap(
        self,
        sell_symbol: str,
        sell_quantity: int,
        buy_symbol: str,
        buy_quantity: int,
        buy_price_estimate: float = None,
        sell_price_estimate: float = None,
        buy_order_type: str = 'MARKET',
        buy_limit_price: float = None,
        sell_order_type: str = 'MARKET',
        sell_limit_price: float = None,
        buy_product: str = None,     # None = use Config default (CNC). Set 'MIS' for intraday
        sell_product: str = None,    # None = use Config default (CNC). Set 'MIS' for intraday
        cash_reserve: float = 0.0,   # ✅ FIX: honored during the post-sell margin poll/resize
    ) -> bool:
        """
        Execute atomic swap: Sell -> Buy

        CRITICAL: Pre-flight check is SWAP-DIRECTION AWARE
        - SELL→BUY (ETF→LIQUIDCASE): Sell proceeds fund buy, minimal margin needed
        - BUY→SELL (LIQUIDCASE→ETF): Need upfront margin for buy

        Args:
            sell_symbol:      Symbol to sell
            sell_quantity:    Quantity to sell
            buy_symbol:       Symbol to buy
            buy_quantity:     Quantity to buy
            buy_price_estimate:  Estimated buy price (for pre-flight)
            sell_price_estimate: Estimated sell price (for pre-flight)
            buy_order_type:   'MARKET' or 'LIMIT' for the buy leg
            buy_limit_price:  Limit price for buy leg (required if LIMIT)
            sell_order_type:  'MARKET' or 'LIMIT' for the sell leg
            sell_limit_price: Limit price for sell leg (required if LIMIT)

        Returns:
            True if swap successful, False otherwise
        """
        logger.info(f"Executing SWAP: Sell {sell_quantity} {sell_symbol} -> Buy {buy_quantity} {buy_symbol}")
        
        # Pre-flight check: Swap-direction aware margin validation
        if buy_price_estimate and buy_price_estimate > 0:
            buy_value = buy_quantity * buy_price_estimate
            
            if sell_symbol != LIQUIDCASE_SYMBOL and buy_symbol == LIQUIDCASE_SYMBOL:
                # SELL→BUY: ETF to LIQUIDCASE (sell proceeds fund the buy)
                logger.info(f"[SWAP PRE-FLIGHT] ETF→LIQUIDCASE swap detected")
                
                if sell_price_estimate and sell_price_estimate > 0:
                    sell_value = sell_quantity * sell_price_estimate
                    
                    if sell_value >= buy_value * 0.95:
                        logger.info(f"✓ Swap feasible: Sell proceeds ₹{sell_value:.2f} covers buy ₹{buy_value:.2f}")
                    else:
                        logger.error(f"✗ SWAP ABORTED: Sell proceeds ₹{sell_value:.2f} insufficient for buy ₹{buy_value:.2f}")
                        logger.error(f"⚠️  Pre-flight check failed. NO orders placed.")
                        return False
                else:
                    logger.warning(f"⚠️  Sell price not provided, proceeding without exact pre-flight check")
                    
            elif sell_symbol == LIQUIDCASE_SYMBOL and buy_symbol != LIQUIDCASE_SYMBOL:
                # LIQUIDCASE→ETF swap: LIQUIDCASE sell proceeds fund the ETF buy
                logger.info(f"[SWAP PRE-FLIGHT] LIQUIDCASE→ETF swap detected")
                
                if sell_price_estimate and sell_price_estimate > 0:
                    sell_value = sell_quantity * sell_price_estimate
                    
                    if sell_value >= buy_value * 0.95:
                        logger.info(f"✓ Swap feasible: LIQUIDCASE proceeds ₹{sell_value:.2f} covers ETF buy ₹{buy_value:.2f}")
                    else:
                        logger.error(f"✗ SWAP ABORTED: LIQUIDCASE proceeds ₹{sell_value:.2f} insufficient for ETF buy ₹{buy_value:.2f}")
                        logger.error(f"⚠️  Pre-flight check failed. NO orders placed.")
                        return False
                else:
                    logger.warning(f"⚠️  Sell price not provided, proceeding without pre-flight check")
            else:
                logger.warning(f"⚠️  Non-standard swap ({sell_symbol}→{buy_symbol}), proceeding with caution")
        
        # Step 1: Sell
        logger.info(f"[SWAP STEP 1/4] Placing {sell_order_type} SELL order: {sell_quantity} {sell_symbol}")
        sell_order_id, sell_msg = self.place_order(sell_symbol, TRANSACTION_SELL, sell_quantity,
            order_type=sell_order_type, price=sell_limit_price, product=sell_product)

        if sell_order_id is None:
            err = f"Sell order rejected by Zerodha: {sell_msg}"
            logger.error(f"✗ SWAP FAILED at Step 1: {err}")
            raise RuntimeError(err)

        logger.info(f"[SWAP STEP 2/4] SELL order placed, ID: {sell_order_id}. Monitoring...")

        # Monitor sell order
        sell_status = self.get_order_status(sell_order_id)
        if not self.monitor_order(sell_order_id):
            status_msg = sell_status.get('status_message', '') if sell_status else ''
            err = f"Sell order did not complete: {status_msg}" if status_msg else f"Sell order {sell_order_id} timed out"
            logger.error(f"✗ SWAP FAILED at Step 2: {err}")
            raise RuntimeError(err)
        
        logger.info(f"✓ [SWAP STEP 2/4] Sell leg completed: {sell_order_id}")

        # ── Margin-credit poll before the buy leg ──────────────────────────
        # ✅ FIX: a bare 0.5s sleep here assumed Zerodha credits CNC sale
        # proceeds into usable margin almost instantly. It doesn't — the
        # margins/RMS engine can lag several seconds behind the sell fill,
        # so the very next buy attempt (e.g. 1107 LIQUIDCASE right after
        # selling 35 BSE) gets rejected as "Insufficient funds" even though
        # the sale genuinely succeeded and the cash is on its way.
        # smart_buy() already solves this correctly elsewhere in this file
        # by polling live_balance — reuse the same approach here so
        # execute_swap() doesn't orphan the sell leg on a timing race.
        buy_quantity, buy_limit_price = self._wait_for_margin_and_resize(
            sell_order_id=sell_order_id,
            sell_symbol=sell_symbol,
            buy_symbol=buy_symbol,
            buy_quantity=buy_quantity,
            buy_price_estimate=(buy_limit_price if buy_limit_price else buy_price_estimate),
            cash_reserve=cash_reserve,
        )

        # Step 2: Buy (with one retry — sell is already done, must not leave cash unparked)
        logger.info(f"[SWAP STEP 3/4] Placing {buy_order_type} BUY order: {buy_quantity} {buy_symbol}")
        buy_order_id, buy_msg = self.place_order(buy_symbol, TRANSACTION_BUY, buy_quantity,
            order_type=buy_order_type, price=buy_limit_price, product=buy_product)

        if buy_order_id is None:
            logger.warning(f"⚠️  BUY placement failed ({buy_msg}), retrying once in 3s...")
            time.sleep(3)
            buy_order_id, buy_msg = self.place_order(buy_symbol, TRANSACTION_BUY, buy_quantity,
                order_type=buy_order_type, price=buy_limit_price, product=buy_product)

        if buy_order_id is None:
            err = f"Buy order rejected by Zerodha: {buy_msg}"
            logger.error(
                f"🚨 ORPHAN SWAP: {sell_quantity} {sell_symbol} SOLD (id={sell_order_id}) "
                f"but {buy_quantity} {buy_symbol} BUY FAILED. Cash is unparked. Manual intervention required."
            )
            # ✅ FIX: raise PostSellError (not RuntimeError) — the sell leg
            # already completed, so the caller (executor.py) must NOT retry
            # the sell (the shares are gone; retrying it just produces a
            # second "Insufficient stock holding, Holding quantity: 0"
            # rejection). PostSellError signals "resume with a buy-only
            # retry next cycle", mirroring how smart_buy() already handles
            # this same failure mode on the BUY-signal side.
            raise PostSellError(err)

        logger.info(f"[SWAP STEP 4/4] BUY order placed, ID: {buy_order_id}. Monitoring...")

        # Monitor buy order
        buy_status = self.get_order_status(buy_order_id)
        if not self.monitor_order(buy_order_id):
            # ✅ FIX: same reasoning as above — sell already completed, so
            # this must be a PostSellError, not a plain RuntimeError.
            status_msg = buy_status.get('status_message', '') if buy_status else ''
            err = f"Buy order not completed: {status_msg}" if status_msg else f"Buy order {buy_order_id} timed out"
            logger.error(
                f"🚨 ORPHAN SWAP: {sell_quantity} {sell_symbol} SOLD (id={sell_order_id}) "
                f"but {buy_quantity} {buy_symbol} BUY INCOMPLETE (id={buy_order_id}). Manual intervention required."
            )
            raise PostSellError(err)
        
        logger.info(f"✓ [SWAP STEP 4/4] Buy leg completed: {buy_order_id}")
        logger.info(f"✓ SWAP COMPLETE: {sell_symbol} -> {buy_symbol}")
        return True
