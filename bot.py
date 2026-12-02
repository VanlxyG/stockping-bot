import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from clients import ApiError, StockPing, Telegram
from menu import Menu, details
from state import Store, timestamp


LOG = logging.getLogger("stockping")
BEIJING = timezone(timedelta(hours=8))


def retry_delay(error, default=5):
    return max(default, getattr(error, "retry_after", 0))


class Bot:
    def __init__(self, db, stock, telegram, owner):
        self.db, self.stock, self.tg, self.owner = db, stock, telegram, owner
        self.sync = asyncio.Lock()
        self.menu = Menu(db, stock, telegram, owner, self.sync)
        self.changed = asyncio.Event()
        self.caught_up = asyncio.Event()

    async def watch_events(self):
        self.caught_up.clear()
        cursor = self.db.get("stock_cursor")
        if cursor is None:
            cursor = (await self.stock.events())["next"]
            self.db.set("stock_cursor", cursor)
        while True:
            result = await self.stock.events(int(cursor), 30 if self.caught_up.is_set() else 0)
            async with self.sync:
                self.db.events(result["events"], result["next"])
                cursor = self.db.get("stock_cursor")
            if len(result["events"]) < 1000:
                self.caught_up.set()
            if result["events"]:
                self.changed.set()

    async def watch_catalogs(self):
        await self.caught_up.wait()
        tags = {}
        while True:
            merchants = {s["merchant"] for s in self.db.subscriptions()}
            if merchants:
                online = {m["id"] for m in await self.stock.merchants() if m["online"]}
                for merchant in sorted(merchants & online):
                    try:
                        async with self.sync:
                            products, tag = await self.stock.catalog(merchant, tags.get(merchant))
                            if products is not None:
                                self.db.snapshot(merchant, products)
                                self.changed.set()
                            tags[merchant] = tag
                    except (OSError, ValueError, ApiError) as exc:
                        LOG.warning("catalog %s: %s", merchant, exc)
            await asyncio.sleep(60)

    async def deliver(self, note):
        """Revalidate even on first delivery so a replay never advertises sold-out stock."""
        if not await self.stock.online(note["merchant"]):
            return False
        try:
            p = await self.stock.product(note["pid"])
        except ApiError as exc:
            if exc.code != 404:
                raise
            self.db.acknowledge(note)
            return True
        if timestamp(p["last_checked"]) < timestamp(note["ts"]) or p["status"] == "unknown":
            return False
        if p["status"] != "in_stock":
            self.db.snapshot(note["merchant"], [p])
            self.db.acknowledge(note)
            return True
        if p.get("last_change") and timestamp(p["last_change"]) > timestamp(note["ts"]):
            # This notice belongs to a previous sale. The newer restock has its own event.
            self.db.acknowledge(note)
            return True
        # A cancellation or later stock cycle can arrive while fetching the live product.
        current = next((n for n in self.db.pending() if n["pid"] == note["pid"]), None)
        if current is None or not set(current["ids"]).intersection(note["ids"]):
            return True
        title = "新品现货" if current["kind"] == "new" else "补货"
        when = datetime.fromisoformat(current["ts"]).astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        body = dict(chat_id=self.owner, text=f"【{title}】{details(p)}\n北京时间 {when}")
        if (p.get("url") or "").startswith(("https://", "http://")):
            body["reply_markup"] = {"inline_keyboard": [[{"text": "前往购买", "url": p["url"]}]]}
        await self.tg.call("sendMessage", **body)
        self.db.acknowledge(current)
        return True

    async def send_pending(self):
        await self.caught_up.wait()
        loop = asyncio.get_running_loop()
        retry_at = {}
        while True:
            await self.caught_up.wait()
            self.changed.clear()
            pending = self.db.pending()
            retry_at = {p["pid"]: retry_at[p["pid"]] for p in pending if p["pid"] in retry_at}
            for note in pending:
                if retry_at.get(note["pid"], 0) > loop.time():
                    continue
                try:
                    if not await self.deliver(note):
                        retry_at[note["pid"]] = loop.time() + 30
                except (OSError, ValueError, ApiError) as exc:
                    LOG.warning("delivery %s: %s", note["pid"], exc)
                    retry_at[note["pid"]] = loop.time() + retry_delay(exc)
                    if isinstance(exc, ApiError) and exc.code == 429:
                        await asyncio.sleep(retry_delay(exc))
                        break
            wait = max(0, min(retry_at.values()) - loop.time()) if retry_at else 30
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=min(wait, 30))
            except TimeoutError:
                pass

    async def receive(self):
        offset = int(self.db.get("telegram_offset", 0))
        while True:
            updates = await self.tg.call("getUpdates", offset=offset, timeout=30,
                                         allowed_updates=["message", "callback_query"])
            for update in updates:
                try:
                    await self.menu.update(update)
                except ApiError as exc:
                    if exc.code == 429 or exc.code >= 500:
                        raise
                    LOG.warning("telegram update %s: %s", update["update_id"], exc)
                    if exc.code == 404:
                        await self.tg.call("sendMessage", chat_id=self.owner, text="该项目已移除，请重新打开菜单。")
                offset = update["update_id"] + 1
                self.db.set("telegram_offset", offset)

    async def run(self):
        async def retry(worker):
            while True:
                try:
                    await worker()
                except (OSError, ValueError, ApiError) as exc:
                    LOG.warning("%s: %s", worker.__name__, exc)
                    await asyncio.sleep(retry_delay(exc))
        async with asyncio.TaskGroup() as group:
            for worker in (self.watch_events, self.watch_catalogs, self.send_pending, self.receive):
                group.create_task(retry(worker))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token, owner = os.environ["BOT_TOKEN"], int(os.environ["OWNER_USER_ID"])
    path = Path(os.environ.get("STOCKPING_DB", "data/stockping.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path)
    try:
        LOG.info("Started stock monitor")
        asyncio.run(Bot(store, StockPing(), Telegram(token), owner).run())
    finally:
        store.close()


if __name__ == "__main__":
    main()
