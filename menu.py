import json

from clients import ApiError


PAGE = 8


def price_text(p):
    price = p.get("price") or {}
    if price.get("text"):
        return price["text"]
    return " ".join(str(price[k]) for k in ("amount", "currency", "cycle")
                    if price.get(k) is not None) or "价格未提供"


def details(p):
    stock = {"in_stock": "现货", "preorder": "预订", "sold_out": "售罄", "unknown": "未知"}
    lines = [p["merchant_name"] + " · " + p["name"], p.get("spec_text") or "规格未提供",
             price_text(p) + " · " + stock.get(p["status"], "未知")]
    if p.get("stock_qty") is not None:
        lines.append("商家公布余量：" + str(p["stock_qty"]))
    return "\n".join(lines)


class Menu:
    def __init__(self, db, stock, tg, owner, sync):
        self.db, self.stock, self.tg = db, stock, tg
        self.owner, self.sync = owner, sync

    async def view(self, mid, text, choices):
        rows = [[{"text": label, "callback_data": self.db.button(*action)}]
                for label, action in choices]
        body = dict(chat_id=self.owner, text=text, reply_markup={"inline_keyboard": rows})
        if mid is None:
            await self.tg.call("sendMessage", **body)
        else:
            try:
                await self.tg.call("editMessageText", message_id=mid, **body)
            except ApiError as exc:
                if exc.code != 400 or "message is not modified" not in str(exc):
                    raise

    async def page(self, mid, title, choices, action, page, extra=()):
        last = max(0, (len(choices) - 1) // PAGE)
        page = min(page, last)
        rows = choices[page * PAGE:(page + 1) * PAGE]
        if page:
            rows.append(("‹ 上一页", [*action, page - 1]))
        if page < last:
            rows.append(("下一页 ›", [*action, page + 1]))
        await self.view(mid, f"{title}（{page+1}/{last+1}）", [*rows, *extra])

    async def update(self, update):
        callback = update.get("callback_query")
        msg = callback.get("message", {}) if callback else update.get("message", {})
        author = callback["from"] if callback else msg.get("from", {})
        chat = msg.get("chat", {})
        if author.get("id") != self.owner or chat.get("id") != self.owner or chat.get("type") != "private":
            return
        if callback:
            try:
                await self.tg.call("answerCallbackQuery", callback_query_id=callback["id"])
            except ApiError as exc:
                if exc.code != 400:
                    raise
            action = self.db.action(callback.get("data", ""))
            await self.show(msg["message_id"], action or ["home"])
            return
        text = msg.get("text", "").strip()
        if not text:
            return
        if text == "/test":
            await self.tg.call("sendMessage", chat_id=self.owner, text="【测试】VPS 补货 Bot 私聊通知正常。")
        elif text == "/subscriptions":
            await self.show(None, ["subs", 0])
        elif text.startswith("/"):
            await self.show(None, ["home"])
        elif self.db.get("search_scope"):
            merchant, line = json.loads(self.db.get("search_scope"))
            await self.show(None, ["products", merchant, line, text, 0])
        else:
            await self.show(None, ["home"])

    async def show(self, mid, action):
        await self._render(mid, action)
        if action[0] != "search":
            self.db.set("search_scope", "")

    async def _render(self, mid, action):
        name, *args = action
        home = ("主菜单", ["home"])
        if name == "home":
            await self.view(mid, "VPS 库存通知 · 只提醒现货", [
                ("选择商家", ["merchants", 0]), ("我的订阅", ["subs", 0])])
        elif name == "merchants":
            entries = sorted(await self.stock.merchants(), key=lambda m: m["name"].casefold())
            choices = [(f'{m["name"]} · {m["products"]} 款' + ("" if m["online"] else " · 源站离线"),
                        ["merchant", m["id"], 0]) for m in entries]
            await self.page(mid, "选择商家", choices, ["merchants"], args[0], [home])
        elif name == "merchant":
            merchant, page = args
            entry = next((m for m in await self.stock.merchants() if m["id"] == merchant), None)
            if not entry:
                await self.view(mid, "商家已从目录移除。", [home])
                return
            choices = [(f'产品线 {line["id"]} · {line["products"]} 款',
                        ["products", merchant, str(line["id"]), "", 0]) for line in entry["lines"]]
            await self.page(mid, entry["name"] + " · 产品线", choices, ["merchant", merchant], page, [
                ("所有套餐", ["products", merchant, None, "", 0]), ("搜索套餐", ["search", merchant, None]),
                ("订阅此商家新品", ["add", "merchant", merchant, merchant]), home])
        elif name == "search":
            await self.view(mid, "请发送套餐名或规格关键词，例如 HKG 或 2G。", [home])
            self.db.set("search_scope", json.dumps(args))
        elif name == "products":
            merchant, line, query, page = args
            products, _ = await self.stock.catalog(merchant)
            choices = []
            for p in products:
                fields = " ".join([p["name"], p.get("spec_text") or "", p["id"]]).casefold()
                if (line is None or str(p["line"]) == line) and query.casefold() in fields:
                    choices.append((p["name"] + " · " + price_text(p), ["detail", merchant, p["id"]]))
            extra = [("搜索套餐", ["search", merchant, line])]
            if line is not None:
                extra.append(("订阅此产品线新品", ["add", "line", merchant, line]))
            extra += [("返回商家", ["merchant", merchant, 0]), home]
            title = merchant + (f" · 产品线 {line}" if line is not None else "") + f" · {len(choices)} 款"
            await self.page(mid, title, choices, ["products", merchant, line, query], page, extra)
        elif name == "detail":
            merchant, pid = args
            p = await self.stock.product(pid)
            await self.view(mid, details(p) + "\n套餐 ID：" + pid, [("订阅此套餐补货", ["add", "product", merchant, pid]),
                                             ("返回套餐", ["products", merchant, str(p["line"]), "", 0]), home])
        elif name == "add":
            kind, merchant, target = args
            # Serialize subscription baselines with scheduled catalog scans.
            async with self.sync:
                if not await self.stock.online(merchant):
                    await self.view(mid, "商家监控离线，恢复后再订阅，以便正确记录当前库存。", [home])
                    return
                seq = (await self.stock.events())["next"]
                products, _ = await self.stock.catalog(merchant)
                label = merchant if kind == "merchant" else f"{merchant} · 产品线 {target}"
                message = "已订阅新品，从现在开始留意首次出现且有现货的套餐。"
                if kind == "product":
                    p = next((p for p in products if p["id"] == target), None)
                    if p is None:
                        await self.view(mid, "套餐已从当前目录移除。", [home])
                        return
                    label = p["merchant_name"] + " · " + p["name"]
                    message = "已订阅补货。当前状态\n" + details(p)
                self.db.subscribe(kind, merchant, target, label, products, seq)
            await self.view(mid, message, [("我的订阅", ["subs", 0]), home])
        elif name == "subs":
            items = self.db.subscriptions()
            *scope, page = args
            category = scope[0] if scope else "all"
            choices = [(("套餐补货" if sub["kind"] == "product" else "新品") + " · " + sub["label"],
                        ["manage", sub["sid"]]) for sub in items
                       if category == "all" or (sub["kind"] == "product") == (category == "product")]
            filters = [("只看套餐补货", ["subs", "product", 0]),
                       ("只看新品", ["subs", "new", 0])] if items else []
            await self.page(mid, "我的订阅" if choices else "暂无订阅", choices, ["subs", *scope], page, [*filters, home])
        elif name == "manage":
            sub = next((s for s in self.db.subscriptions() if s["sid"] == args[0]), None)
            choices = [] if sub is None else [("取消订阅", ["remove", args[0]])]
            await self.view(mid, sub["label"] if sub else "这项订阅已取消。", [
                *choices, ("返回我的订阅", ["subs", 0])])
        elif name == "remove":
            self.db.unsubscribe(args[0])
            await self.show(mid, ["subs", 0])
