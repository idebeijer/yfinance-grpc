"""Tests for StreamQuotes: Yahoo's quote WebSocket fanned out over gRPC."""

import asyncio
import time
from collections.abc import Callable, Iterator
from typing import Any

import grpc
import pytest
from yfinance_grpc.v1alpha1 import ticker_pb2, ticker_pb2_grpc

from yfinance_grpc_server.quotes import QuoteHub, quote_from_pricing
from yfinance_grpc_server.server import build_server

WAIT = 5.0

# A PricingData update as yfinance's AsyncWebSocket hands it to its handler:
# MessageToDict output, so int64 fields are strings and zero fields are absent.
AAPL_UPDATE = {
    "id": "AAPL",
    "price": 255.31,
    "time": "1767022200000",
    "currency": "USD",
    "exchange": "NMS",
    "quote_type": 8,
    "market_hours": 1,
    "change_percent": -0.21,
    "day_volume": "23456789",
    "day_high": 256.0,
    "day_low": 254.1,
    "change": -0.54,
    "open_price": 255.0,
    "previous_close": 255.85,
    "price_hint": "2",
}


class TestQuoteFromPricing:
    def test_a_yahoo_update_becomes_a_quote(self):
        quote = quote_from_pricing(AAPL_UPDATE)

        assert quote is not None
        assert quote.ticker == "AAPL"
        assert quote.price == pytest.approx(255.31)
        assert quote.time.seconds == 1_767_022_200
        assert (quote.currency, quote.exchange) == ("USD", "NMS")
        assert quote.change == pytest.approx(-0.54)
        assert quote.change_percent == pytest.approx(-0.21)
        assert quote.previous_close == pytest.approx(255.85)
        assert quote.open == pytest.approx(255.0)
        assert (quote.day_high, quote.day_low) == (pytest.approx(256.0), pytest.approx(254.1))
        assert quote.day_volume == 23_456_789
        assert (quote.bid, quote.ask) == (0, 0)

    def test_fields_yahoo_leaves_out_are_zero(self):
        quote = quote_from_pricing({"id": "EURUSD=X", "price": 1.0412, "time": "1767022200000"})

        assert quote is not None
        assert quote.price == pytest.approx(1.0412)
        assert quote == ticker_pb2.StreamQuotesResponse(ticker="EURUSD=X", price=quote.price, time=quote.time)

    def test_an_update_yfinance_could_not_decode_is_skipped(self):
        assert quote_from_pricing({"error": "bad message", "raw_base64": "AAAA"}) is None


class FakeSocket:
    """Stands in for yfinance's AsyncWebSocket: the same four coroutines."""

    def __init__(self, upstream: "FakeUpstream") -> None:
        self.upstream = upstream
        self.subscribed: set[str] = set()
        self.handler: Callable[[dict[str, Any]], Any] | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.dropped = asyncio.Event()
        self.closed = False
        self.connected = False
        self.connects = 0

    async def _connect(self) -> None:
        # Like yfinance: connect on first use, unguarded against a second caller.
        if not self.connected:
            self.connects += 1
            await asyncio.sleep(0.2)
            self.connected = True

    async def subscribe(self, symbols: list[str]) -> None:
        await self._connect()
        if self.upstream.dead:
            raise ConnectionError("keepalive ping timeout")
        self.subscribed.update(symbols)

    async def unsubscribe(self, symbols: list[str]) -> None:
        await self._connect()
        self.subscribed.difference_update(symbols)

    async def listen(self, message_handler: Callable[[dict[str, Any]], Any]) -> None:
        self.loop = asyncio.get_running_loop()
        self.handler = message_handler
        self.dropped = asyncio.Event()
        await self.dropped.wait()
        raise ConnectionError("socket dropped")

    async def close(self) -> None:
        self.closed = True


class FakeUpstream:
    """Yahoo's side: every socket the hub opened, and a way to push updates."""

    def __init__(self) -> None:
        self.sockets: list[FakeSocket] = []
        # Yahoo stopped answering: subscribing fails, while listening hears nothing.
        self.dead = False

    def connect(self) -> FakeSocket:
        self.dead = False
        socket = FakeSocket(self)
        self.sockets.append(socket)
        return socket

    @property
    def socket(self) -> FakeSocket:
        return self.sockets[-1]

    def subscribed(self) -> set[str]:
        return set(self.sockets[-1].subscribed) if self.sockets else set()

    def wait_until(self, condition: Callable[[], bool]) -> None:
        deadline = time.monotonic() + WAIT
        while not condition():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.01)

    def wait_subscribed(self, tickers: set[str]) -> None:
        self.wait_until(lambda: self.subscribed() == tickers and self.socket.handler is not None)

    def push(self, ticker: str, price: float) -> None:
        socket = self.socket
        assert socket.loop is not None
        assert socket.handler is not None
        update = {"id": ticker, "price": price, "time": "1767022200000"}
        socket.loop.call_soon_threadsafe(socket.handler, update)

    def drop(self) -> None:
        socket = self.socket
        assert socket.loop is not None
        socket.loop.call_soon_threadsafe(socket.dropped.set)


@pytest.fixture
def upstream() -> FakeUpstream:
    return FakeUpstream()


@pytest.fixture
def stub(upstream: FakeUpstream) -> Iterator[ticker_pb2_grpc.TickerServiceStub]:
    hub = QuoteHub(connect=upstream.connect, max_streams=2, reconnect_delay=0.01)
    server = build_server(max_workers=4, quotes=hub)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
        yield ticker_pb2_grpc.TickerServiceStub(channel)
    server.stop(None)
    hub.close()


def stream(stub: ticker_pb2_grpc.TickerServiceStub, *tickers: str) -> Any:
    return stub.StreamQuotes(ticker_pb2.StreamQuotesRequest(tickers=tickers), timeout=WAIT)


def prices(call: Any, count: int) -> list[tuple[str, float]]:
    return [(quote.ticker, pytest.approx(quote.price)) for _, quote in zip(range(count), call, strict=False)]


class TestStreamQuotes:
    def test_each_stream_gets_only_its_own_tickers(self, stub, upstream):
        apple = stream(stub, "AAPL")
        both = stream(stub, "AAPL", "MSFT")
        upstream.wait_subscribed({"AAPL", "MSFT"})

        upstream.push("MSFT", 460.5)
        upstream.push("AAPL", 255.3)

        assert prices(apple, 1) == [("AAPL", 255.3)]
        assert prices(both, 2) == [("MSFT", 460.5), ("AAPL", 255.3)]

    def test_a_late_joiner_starts_with_the_last_quote(self, stub, upstream):
        first = stream(stub, "AAPL")
        upstream.wait_subscribed({"AAPL"})
        upstream.push("AAPL", 255.3)
        assert prices(first, 1) == [("AAPL", 255.3)]

        late = stream(stub, "aapl")

        assert prices(late, 1) == [("AAPL", 255.3)]

    def test_closing_a_stream_unsubscribes_what_no_other_stream_follows(self, stub, upstream):
        apple = stream(stub, "AAPL")
        both = stream(stub, "AAPL", "MSFT")
        upstream.wait_subscribed({"AAPL", "MSFT"})

        both.cancel()

        upstream.wait_subscribed({"AAPL"})
        upstream.push("AAPL", 255.3)
        assert prices(apple, 1) == [("AAPL", 255.3)]

    def test_a_dropped_socket_is_replaced_and_resubscribed(self, stub, upstream):
        both = stream(stub, "AAPL", "MSFT")
        upstream.wait_subscribed({"AAPL", "MSFT"})
        dropped = upstream.socket

        upstream.drop()

        upstream.wait_until(lambda: upstream.socket is not dropped)
        upstream.wait_subscribed({"AAPL", "MSFT"})
        upstream.push("MSFT", 460.5)
        assert prices(both, 1) == [("MSFT", 460.5)]

    def test_streams_past_the_limit_are_refused(self, stub, upstream):
        open_streams = [stream(stub, "AAPL"), stream(stub, "MSFT")]
        upstream.wait_subscribed({"AAPL", "MSFT"})

        with pytest.raises(grpc.RpcError) as refused:
            next(stream(stub, "NVDA"))

        assert refused.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
        assert len(open_streams) == 2

    def test_the_socket_closes_while_nothing_is_followed(self, stub, upstream):
        first = stream(stub, "AAPL")
        upstream.wait_subscribed({"AAPL"})
        idle = upstream.socket

        first.cancel()

        upstream.wait_until(lambda: idle.closed)
        later = stream(stub, "MSFT")
        upstream.wait_until(lambda: upstream.socket is not idle)
        upstream.wait_subscribed({"MSFT"})
        upstream.push("MSFT", 460.5)
        assert prices(later, 1) == [("MSFT", 460.5)]

    def test_a_socket_that_fails_to_subscribe_is_replaced(self, stub, upstream):
        apple = stream(stub, "AAPL")
        upstream.wait_subscribed({"AAPL"})
        silent = upstream.socket
        upstream.dead = True

        both = stream(stub, "AAPL", "MSFT")

        upstream.wait_until(lambda: upstream.socket is not silent)
        upstream.wait_subscribed({"AAPL", "MSFT"})
        upstream.push("MSFT", 460.5)
        assert prices(both, 1) == [("MSFT", 460.5)]
        assert apple.is_active()

    def test_a_socket_connects_once_however_fast_streams_open(self, stub, upstream):
        streams = [stream(stub, "AAPL"), stream(stub, "MSFT")]

        upstream.wait_subscribed({"AAPL", "MSFT"})

        assert [socket.connects for socket in upstream.sockets] == [1]
        assert len(streams) == 2

    @pytest.mark.parametrize("tickers", [(), ("AAPL MSFT",), ("",)])
    def test_a_stream_needs_one_symbol_per_ticker(self, stub, tickers):
        with pytest.raises(grpc.RpcError) as refused:
            next(stream(stub, *tickers))

        assert refused.value.code() == grpc.StatusCode.INVALID_ARGUMENT
