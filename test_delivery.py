import asyncio
from http.client import IncompleteRead
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bot import Bot
from clients import ApiError, request_json
from state import Store
from test_bot import product


class TransportTests(unittest.TestCase):
    def test_interrupted_http_body_can_be_retried_by_worker(self):
        response = MagicMock()
        response.read.side_effect = IncompleteRead(b"{", 20)
        with patch("clients.urlopen", return_value=response), self.assertRaises(ConnectionError):
            request_json("https://example.com/products")


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db = Store(":memory:")
        self.addCleanup(db.close)
        self.api, self.tg = AsyncMock(), AsyncMock()
        self.bot = Bot(db, self.api, self.tg, 42)
        self.db = db
        self.p = product()
        self.api.online.return_value = True
        self.api.product.return_value = self.p
        self.api.events.return_value = {"next": 1, "events": []}
        self.api.catalog.return_value = ([self.p], '"catalog"')
        self.api.merchants.return_value = [
            {"id": "dmit", "name": "DMIT", "products": 1, "online": True,
             "lines": [{"id": "31", "products": 1}]}]

    def queue_stock(self):
        self.db.subscribe("product", "dmit", self.p["id"], "Tiny", [self.p], 1)
        self.p["status"] = "in_stock"
        self.db.snapshot("dmit", [self.p])
        return self.db.pending()[0]

    async def send_text(self, text, uid=42):
        await self.bot.menu.update({"message": {"chat": {"id": uid, "type": "private"},
                                               "from": {"id": uid}, "text": text}})

    async def click(self, label):
        buttons = self.tg.call.call_args.kwargs["reply_markup"]["inline_keyboard"]
        token = next(b["callback_data"] for row in buttons for b in row if b["text"].startswith(label))
        self.assertLessEqual(len(token.encode()), 64)
        await self.bot.menu.update({"callback_query": {"id": "cb", "from": {"id": 42}, "data": token,
                                    "message": {"message_id": 1, "chat": {"id": 42, "type": "private"}}}})

    async def test_private_menu_search_subscribe_notify_cancel(self):
        await self.send_text("/start", 99)
        self.tg.call.assert_not_awaited()
        await self.send_text("/start")
        await self.click("选择商家")
        await self.click("DMIT")
        await self.click("搜索套餐")
        self.api.catalog.side_effect = [ConnectionError("offline"), ([self.p], None)]
        with self.assertRaises(ConnectionError):
            await self.send_text("TINY")
        await self.send_text("TINY")
        self.api.catalog.side_effect = None
        await self.click("LAX.AS3")
        await self.click("订阅此套餐补货")
        self.assertEqual(self.db.pending(), [])
        self.p["status"] = "in_stock"
        self.db.snapshot("dmit", [self.p])
        await self.bot.deliver(self.db.pending()[0])
        alert = self.tg.call.call_args.kwargs
        self.assertEqual(alert["chat_id"], 42)
        self.assertIn("【补货】", alert["text"])
        self.assertIn("北京时间", alert["text"])
        self.assertEqual(alert["reply_markup"]["inline_keyboard"][0][0]["url"], self.p["url"])
        await self.send_text("/subscriptions")
        await self.click("套餐补货")
        await self.click("取消订阅")
        self.assertEqual(self.db.subscriptions(), [])
        await self.send_text("/test")
        self.assertIn("【测试】", self.tg.call.call_args.kwargs["text"])

    async def test_recovery_skips_expired_and_rearms_exact_subscription(self):
        note = self.queue_stock()
        self.api.online.return_value = False
        self.assertFalse(await self.bot.deliver(note))
        self.api.online.return_value = True
        self.p["status"] = "sold_out"
        await self.bot.deliver(note)
        self.tg.call.assert_not_awaited()
        self.assertEqual(self.db.pending(), [])
        self.p["status"] = "in_stock"
        self.db.snapshot("dmit", [self.p])
        await self.bot.deliver(self.db.pending()[0])
        self.tg.call.assert_awaited_once()

    async def test_delivery_failure_rechecks_latest_status_before_retry(self):
        note = self.queue_stock()
        self.tg.call.side_effect = ApiError(429, "Too Many Requests", 5)
        with self.assertRaises(ApiError):
            await self.bot.deliver(note)
        self.assertEqual(self.db.pending(), [note])
        self.p["status"] = "preorder"
        await self.bot.deliver(note)
        self.assertEqual(self.db.pending(), [])
        self.tg.call.assert_awaited_once()

    async def test_canceled_while_revalidating_is_not_sent(self):
        note = self.queue_stock()
        async def cancel(_):
            self.db.unsubscribe(self.db.subscriptions()[0]["sid"])
            return self.p
        self.api.product.side_effect = cancel
        await self.bot.deliver(note)
        self.tg.call.assert_not_awaited()

    async def test_live_product_from_a_later_sale_does_not_revive_old_notice(self):
        note = self.queue_stock()
        self.p["last_change"] = "2026-12-02T10:05:00+08:00"
        self.p["last_checked"] = "2026-12-02T10:06:00+08:00"
        await self.bot.deliver(note)
        self.tg.call.assert_not_awaited()
        self.db.events([
            dict(seq=2, product=self.p, type="soldout", ts="2026-12-02T10:04:00+08:00"),
            dict(seq=3, product=self.p, type="restock", ts=self.p["last_change"])], 3)
        await self.bot.deliver(self.db.pending()[0])
        self.tg.call.assert_awaited_once()

    async def test_product_line_new_ignores_other_lines(self):
        await self.send_text("/start")
        await self.click("选择商家")
        await self.click("DMIT")
        await self.click("产品线 31")
        await self.click("订阅此产品线新品")
        self.db.snapshot("dmit", [dict(self.p, id="elsewhere", line="other", status="in_stock")])
        self.assertEqual(self.db.pending(), [])
        self.p = dict(self.p, id="dmit:new", status="in_stock")
        self.db.snapshot("dmit", [self.p])
        self.api.product.return_value = self.p
        await self.bot.deliver(self.db.pending()[0])
        self.assertIn("【新品现货】", self.tg.call.call_args.kwargs["text"])

    async def test_fresh_install_starts_from_tail_without_historical_notifications(self):
        calls = []
        async def events(since=None, wait=0):
            calls.append((since, wait))
            if len(calls) == 1:
                return {"next": 99, "events": [{"historical": "unused"}]}
            if len(calls) == 2:
                return {"next": 99, "events": []}
            raise asyncio.CancelledError
        self.api.events.side_effect = events
        with self.assertRaises(asyncio.CancelledError):
            await self.bot.watch_events()
        self.assertEqual(calls, [(None, 0), (99, 0), (99, 30)])
        self.assertEqual(self.db.get("stock_cursor"), "99")
        self.assertEqual(self.db.pending(), [])
