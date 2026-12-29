"""Live quotes: Yahoo Finance's quote WebSocket, fanned out to StreamQuotes calls.

The gRPC server is synchronous, so the one upstream socket lives on an asyncio
loop of its own, on a daemon thread. Each StreamQuotes call holds a
``Subscription``: a thread-safe queue the loop fills with its tickers' quotes.
"""

import asyncio
import contextlib
import logging
import queue
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Protocol, Self

import grpc
import yfinance as yf
from google.protobuf.timestamp_pb2 import Timestamp
from yfinance_grpc.v1alpha1 import ticker_pb2

from yfinance_grpc_server.convert import safe_float, safe_int, safe_str
from yfinance_grpc_server.errors import RpcError

logger = logging.getLogger(__name__)

Quote = ticker_pb2.StreamQuotesResponse

# Quotes a slow stream may fall behind by before its oldest are dropped.
_QUEUE_LIMIT = 1024


class QuoteSocket(Protocol):
    """The part of ``yf.AsyncWebSocket`` the hub uses."""

    def subscribe(self, symbols: list[str]) -> Awaitable[None]: ...
    def unsubscribe(self, symbols: list[str]) -> Awaitable[None]: ...
    def listen(self, message_handler: Callable[[dict[str, Any]], Any]) -> Awaitable[None]: ...
    def close(self) -> Awaitable[None]: ...


def _yahoo_socket() -> QuoteSocket:
    return yf.AsyncWebSocket(verbose=False)


def quote_from_pricing(pricing: dict[str, Any]) -> ticker_pb2.StreamQuotesResponse | None:
    """Convert one PricingData update, as yfinance decodes it, into a quote.

    yfinance hands over ``MessageToDict`` output: int64 fields arrive as strings
    and zero fields are absent. Returns None for an update it could not decode.
    """
    ticker = safe_str(pricing.get("id"))
    if not ticker:
        return None
    quote = ticker_pb2.StreamQuotesResponse(
        ticker=ticker,
        price=safe_float(pricing.get("price")),
        currency=safe_str(pricing.get("currency")),
        exchange=safe_str(pricing.get("exchange")),
        change=safe_float(pricing.get("change")),
        change_percent=safe_float(pricing.get("change_percent")),
        previous_close=safe_float(pricing.get("previous_close")),
        open=safe_float(pricing.get("open_price")),
        day_high=safe_float(pricing.get("day_high")),
        day_low=safe_float(pricing.get("day_low")),
        day_volume=safe_int(pricing.get("day_volume")),
        bid=safe_float(pricing.get("bid")),
        ask=safe_float(pricing.get("ask")),
    )
    if millis := safe_int(pricing.get("time")):
        quote.time.CopyFrom(Timestamp(seconds=millis // 1000, nanos=millis % 1000 * 1_000_000))
    return quote


class Subscription:
    """One StreamQuotes call's quotes. Close it, or use it as a context manager."""

    def __init__(self, hub: "QuoteHub", tickers: frozenset[str]) -> None:
        self.tickers = tickers
        self._hub = hub
        self._queue: queue.Queue[Quote] = queue.Queue(_QUEUE_LIMIT)

    def get(self, timeout: float) -> Quote | None:
        """The next quote, or None if none arrives within ``timeout`` seconds."""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def put(self, quote: Quote) -> None:
        while True:
            try:
                self._queue.put_nowait(quote)
                return
            except queue.Full:
                # A stream that can't keep up wants the newest prices, not the oldest.
                with contextlib.suppress(queue.Empty):
                    self._queue.get_nowait()

    def close(self) -> None:
        self._hub._unsubscribe(self)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class QuoteHub:
    """One upstream quote socket shared by every open StreamQuotes call.

    The socket follows the union of the open calls' tickers, subscribing a
    ticker when its first call opens and unsubscribing it when its last one
    closes. A call joining a ticker that is already followed starts with the
    ticker's last quote. When the socket fails, the hub opens another and
    subscribes it to everything followed.
    """

    def __init__(
        self,
        connect: Callable[[], QuoteSocket] = _yahoo_socket,
        max_streams: int = 5,
        reconnect_delay: float = 3.0,
    ) -> None:
        self._connect = connect
        self._max_streams = max_streams
        self._reconnect_delay = reconnect_delay
        self._lock = threading.Lock()
        self._subscriptions: set[Subscription] = set()
        self._followers: Counter[str] = Counter()
        self._last: dict[str, Quote] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._task: asyncio.Task[None] | None = None
        self._socket: QuoteSocket | None = None
        # The current socket's subscribe-and-listen; cancelled to drop the socket.
        self._session: asyncio.Task[None] | None = None
        self._session_failed = False
        self._followed: asyncio.Event | None = None
        # yfinance's socket connects on first use, unguarded: one call at a time.
        self._calls: asyncio.Lock | None = None

    def subscribe(self, tickers: Iterable[str]) -> Subscription:
        """Open a subscription to ``tickers``, case-insensitively.

        Raises RESOURCE_EXHAUSTED when ``max_streams`` are already open.
        """
        subscription = Subscription(self, frozenset(t.upper() for t in tickers))
        with self._lock:
            if len(self._subscriptions) >= self._max_streams:
                raise RpcError(
                    grpc.StatusCode.RESOURCE_EXHAUSTED,
                    f"server is at its limit of {self._max_streams} open quote streams",
                )
            self._subscriptions.add(subscription)
            new = sorted(t for t in subscription.tickers if self._followers[t] == 0)
            self._followers.update(subscription.tickers)
            for ticker in sorted(subscription.tickers):
                if last := self._last.get(ticker):
                    subscription.put(last)
            loop = self._start()
        if new:
            asyncio.run_coroutine_threadsafe(self._upstream("subscribe", new), loop)
        return subscription

    def close(self) -> None:
        """Close the upstream socket and stop the hub's loop. Open calls get no more quotes."""
        with self._lock:
            loop, thread = self._loop, self._thread
            self._loop = self._thread = None
        if loop is None or thread is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), loop).result(timeout=5)
        except Exception:
            logger.warning("Closing the quote socket failed", exc_info=True)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        if not thread.is_alive():
            loop.close()

    async def _shutdown(self) -> None:
        if self._session is not None:
            self._session.cancel()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def _unsubscribe(self, subscription: Subscription) -> None:
        with self._lock:
            if subscription not in self._subscriptions:
                return
            self._subscriptions.discard(subscription)
            self._followers.subtract(subscription.tickers)
            gone = sorted(t for t in subscription.tickers if self._followers[t] <= 0)
            for ticker in gone:
                del self._followers[ticker]
                self._last.pop(ticker, None)
            loop = self._loop
        if gone and loop is not None:
            asyncio.run_coroutine_threadsafe(self._upstream("unsubscribe", gone), loop)

    def _start(self) -> asyncio.AbstractEventLoop:
        """The hub's loop, started on first use. Call with the lock held."""
        if self._loop is None:
            loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=loop.run_forever, name="quote-hub", daemon=True)
            self._thread.start()
            asyncio.run_coroutine_threadsafe(self._run(), loop)
            self._loop = loop
        return self._loop

    async def _upstream(self, action: str, tickers: list[str]) -> None:
        if self._followed is not None:
            self._followed.set()
        socket, session = self._socket, self._session
        # With no socket, _run subscribes to everything followed once it has one.
        if socket is None or session is None:
            return
        with self._lock:
            idle = not self._followers
        if idle:
            # An idle socket goes quiet without saying so; open a fresh one when needed.
            session.cancel()
            return
        assert self._calls is not None
        try:
            async with self._calls:
                if self._socket is not socket:
                    return
                await getattr(socket, action)(tickers)
        except Exception:
            # yfinance hides a dead connection from listen(), so a failed call is
            # the sign to replace it.
            logger.warning("Quote socket %s %s failed; replacing it", action, tickers, exc_info=True)
            self._session_failed = True
            session.cancel()

    async def _run(self) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._task = task
        self._followed = asyncio.Event()
        self._calls = asyncio.Lock()
        while True:
            with self._lock:
                followed = bool(self._followers)
            if not followed:
                self._followed.clear()
                await self._followed.wait()
                continue
            socket = self._connect()
            self._socket, self._session_failed = socket, False
            self._session = asyncio.ensure_future(self._listen(socket))
            failed = True
            try:
                await self._session
                logger.warning("Quote socket closed; reconnecting")
            except asyncio.CancelledError:
                if task.cancelling():
                    raise
                failed = self._session_failed
            except Exception:
                logger.warning("Quote socket failed; reconnecting", exc_info=True)
            finally:
                self._socket = self._session = None
                try:
                    await socket.close()
                except Exception:
                    logger.debug("Closing the quote socket failed", exc_info=True)
            if failed:
                await asyncio.sleep(self._reconnect_delay)

    async def _listen(self, socket: QuoteSocket) -> None:
        assert self._calls is not None
        async with self._calls:
            with self._lock:
                followed = sorted(self._followers)
            if followed:
                await socket.subscribe(followed)
        await socket.listen(self._dispatch)

    def _dispatch(self, pricing: dict[str, Any]) -> None:
        quote = quote_from_pricing(pricing)
        if quote is None:
            return
        with self._lock:
            if quote.ticker not in self._followers:
                return
            self._last[quote.ticker] = quote
            for subscription in self._subscriptions:
                if quote.ticker in subscription.tickers:
                    subscription.put(quote)
