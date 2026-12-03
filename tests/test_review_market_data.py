import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import threading
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from adapters import public_data


class ReviewMarketDataTests(IsolatedAsyncioTestCase):
    def setUp(self):
        public_data.CACHE.clear()
        self.addCleanup(public_data.CACHE.clear)

    async def test_snapshots_share_per_symbol_reads_and_leave_event_loop_free(self):
        thread = threading.get_ident()
        repo_reads = []

        def read(symbol):
            repo_reads.append((symbol, threading.get_ident()))
            return {"symbol": symbol, "price": 7}

        with patch.object(public_data, "_yahoo_chart", side_effect=read):
            sorted_result, reversed_result = await asyncio.gather(
                public_data.market_snapshot(["ONE", "TWO"]),
                public_data.market_snapshot(["TWO", "ONE"]),
            )

        self.assertEqual(sorted(symbol for symbol, _ in repo_reads), ["ONE", "TWO"])
        self.assertTrue(all(worker != thread for _, worker in repo_reads))
        self.assertEqual([quote["symbol"] for quote in sorted_result["quotes"]], ["ONE", "TWO"])
        self.assertEqual([quote["symbol"] for quote in reversed_result["quotes"]], ["TWO", "ONE"])

    async def test_pro_refreshes_quotes_a_builder_can_reuse(self):
        public_data.CACHE["quote:ONE"] = (time.monotonic() - 600, {"symbol": "ONE", "price": 5})
        with patch.object(public_data, "_yahoo_chart", return_value={"symbol": "ONE", "price": 7}) as read:
            builder = await public_data.market_snapshot(["ONE"], ttl_seconds=900)
            pro = await public_data.market_snapshot(["ONE"], ttl_seconds=300)
        self.assertEqual(builder["quotes"][0]["price"], 5)
        self.assertEqual(pro["quotes"][0]["price"], 7)
        read.assert_called_once_with("ONE")

    async def test_missing_3m_returns_unknown_without_a_5y_to_30y_substitution(self):
        sample = {"quotes": [{"symbol": "^FVX", "price": 5}, {"symbol": "^TYX", "price": 4}]}
        with patch.object(public_data, "market_snapshot", new=AsyncMock(return_value=sample)):
            result = await public_data.yield_curve()
        self.assertEqual(result["flags"], {"flat_within_10bps": None, "inverted_3m_vs_long": None})

    async def test_news_window_excludes_old_future_and_undated_headlines(self):
        now = datetime.now(timezone.utc)
        sample = [{"title": title, "link": "", "published": published} for title, published in [
            ("old rally", format_datetime(now - timedelta(hours=2))),
            ("new fall", format_datetime(now - timedelta(minutes=5))),
            ("future profit", (now + timedelta(days=1)).isoformat()),
            ("undated growth", ""),
        ]]
        with patch.object(public_data, "_feeds_sync", return_value=sample):
            result = await public_data.news_sentiment(hours=1)
        self.assertEqual(result["items_considered"], 1)
        self.assertEqual(result["avg_sentiment"], -1.0)
        self.assertEqual([item["title"] for item in result["items"]], ["new fall"])


def test_unfulfilled_checkout_tiers_rejected_before_provider(monkeypatch):
    from fastapi.testclient import TestClient
    from main import app

    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    with TestClient(app) as client:
        for response in (client.post("/checkout/institutional"), client.post("/checkout/bundle"),
                         client.get("/pay/institutional"), client.get("/pay/bundle")):
            assert response.status_code == 404
        assert client.get("/bundle").status_code == 200
        assert "buyBundle" not in client.get("/bundle").text
