import unittest
import tempfile
from pathlib import Path

from state import Store


def product(pid="dmit:253", status="sold_out", stamp="2026-12-02T10:00:00+08:00"):
    return dict(id=pid, merchant="dmit", merchant_name="DMIT", line="31",
                name="LAX.AS3.Pro.TINY", status=status, last_checked=stamp,
                spec_text="1C2G20GB", price={"text": "$11.90/月"}, stock_qty=None,
                url="https://example.com/buy")


class StockTests(unittest.TestCase):
    def setUp(self):
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)

    def test_exact_subscription_waits_for_stock_and_deduplicates(self):
        p = product()
        self.db.subscribe("product", "dmit", p["id"], p["name"], [p], 100)
        self.assertEqual(self.db.pending(), [])
        p = product(status="in_stock", stamp="2026-12-02T10:02:00+08:00")
        event = dict(seq=101, product=p, ts=p["last_checked"], type="restock", id=p["id"])
        self.db.events([event], 101)
        self.db.events([event], 101)
        self.db.snapshot("dmit", [p])
        self.assertEqual([(n["pid"], n["kind"]) for n in self.db.pending()],
                         [("dmit:253", "restock")])

    def test_historical_soldout_contains_present_day_in_stock_product(self):
        first = product(status="in_stock")
        self.db.subscribe("product", "dmit", first["id"], "tiny", [first], 10)
        now = product(status="in_stock", stamp="2026-12-02T10:03:00+08:00")
        now["last_change"] = "2026-12-02T10:02:00+08:00"
        self.db.snapshot("dmit", [now])
        self.db.events([
            dict(seq=11, product=now, ts="2026-12-02T10:01:00+08:00", type="soldout"),
            dict(seq=12, product=now, ts=now["last_change"], type="restock")], 12)
        self.assertEqual(len(self.db.pending()), 1)
        self.assertEqual(self.db.pending()[0]["ts"], now["last_change"])

    def test_new_scopes_and_exact_subscription_merge_after_preorder(self):
        old = product()
        for kind, target in [("merchant", "dmit"), ("line", "31")]:
            self.db.subscribe(kind, "dmit", target, target, [old], 10)
        new = product("dmit:new", "preorder")
        self.db.snapshot("dmit", [old, new])
        self.db.subscribe("product", "dmit", new["id"], "new", [new], 10)
        self.assertEqual(self.db.pending(), [])
        old["status"] = new["status"] = "in_stock"
        self.db.snapshot("dmit", [old, new])
        notice, = self.db.pending()
        self.assertEqual((notice["pid"], notice["kind"], len(notice["ids"])), ("dmit:new", "new", 3))
        self.db.acknowledge(notice)
        self.db.snapshot("dmit", [old, new])
        self.assertEqual(self.db.pending(), [])

    def test_unsubscribe_cancels_queued_alert_and_resubscribe_sets_baseline(self):
        self.db.subscribe("line", "dmit", "31", "line", [], 10)
        p = product(status="in_stock")
        self.db.snapshot("dmit", [p])
        self.assertEqual(len(self.db.pending()), 1)
        self.db.unsubscribe(self.db.subscriptions()[0]["sid"])
        self.db.subscribe("line", "dmit", "31", "line", [p], 20)
        self.db.events([dict(seq=19, product=p, ts=p["last_checked"], type="restock")], 20)
        self.db.snapshot("dmit", [p])
        self.assertEqual(self.db.pending(), [])

    def test_database_restart_retains_subscription_cursor_and_notice(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "stock.sqlite3"
            db = Store(path)
            p = product()
            db.subscribe("product", "dmit", p["id"], "tiny", [p], 1)
            p["status"] = "in_stock"
            event = dict(seq=2, product=p, ts=p["last_checked"], type="restock")
            db.events([event], 2)
            db.close()
            db = Store(path)
            try:
                self.assertEqual(db.get("stock_cursor"), "2")
                self.assertEqual(len(db.subscriptions()), 1)
                notice, = db.pending()
                db.acknowledge(notice)
                db.events([event], 2)
                self.assertEqual(db.pending(), [])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
