# StockPing VPS 补货通知

在 Telegram 私聊里选择商家、产品线或套餐。精确套餐每次补货时提醒，商家和产品线只提醒新出现且可下单的套餐。Bot 在 Linux VPS 上持续运行，需要能向外访问 StockPing 和 Telegram。运行时只依赖 Python 标准库。

## 在 VPS 上启动

1. 在 Telegram 向 [@BotFather](https://t.me/BotFather) 发送 `/newbot` 创建机器人，保存 Token。打开自己刚创建的 Bot，发一次 `/start`，允许它回复私聊消息。
2. 在装有 Git、Docker Engine 和 Compose 插件的 Linux VPS 上克隆仓库并创建配置。私有仓库需要先在这台电脑上登录有读取权限的 GitHub 账号，或配置对应的 SSH 密钥。

   ```sh
   git clone https://github.com/VanlxyG/stockping-bot.git
   cd stockping-bot
   umask 077
   cp .env.example .env
   nano .env
   ```

   如果使用 ZIP 部署包，解压后进入含 `compose.yaml` 的目录，从 `umask 077` 开始执行即可。

   将 `BOT_TOKEN` 填为 BotFather 给你的 Token，`OWNER_USER_ID` 填你自己 Telegram 账号的数字 ID。这个 ID 属于操作 Bot 的人。Token 仅保存在 VPS 的 `.env` 中。

   如果还不知道自己的数字 ID，先填写 Token 并保存，然后在 **Bot 尚未运行**时执行下面的命令。回复中的 `message.from.id` 对应发消息的账号，核对用户名或刚发送的私聊内容后写入 `OWNER_USER_ID`。返回结果为空时，再给自己的 Bot 发一条消息，重试即可。

   ```sh
   . ./.env
   curl -fsS "https://api.telegram.org/bot${BOT_TOKEN}/getUpdates"
   ```

3. 启动服务。

   ```sh
   docker compose up -d --build
   docker compose logs --tail=40 bot
   ```

4. 再次打开 Bot 私聊，发 `/test`，应收到带 **【测试】** 的回复。发 `/start` 进入菜单。若以前对同一个 Token 配置过 webhook，请先在原部署中解除 webhook 并停止其他轮询实例，一个 Token 同时只能有一个更新接收方。

## 选择关注的套餐

- **具体套餐补货**。点「选择商家 → DMIT → 搜索套餐」，输入套餐名、规格关键词或套餐 ID。打开详情核对规格、价格和 ID，再点「订阅此套餐补货」。订阅时会显示当前状态，以后的现货变化才触发提醒。
- **订阅新品**。在商家页选择「订阅此商家新品」，或进入具体产品线后选择「订阅此产品线新品」。启用时把该范围现有的套餐记录下来。以后新出现的套餐首次有现货才提醒，包括先开放预订、后来转为现货的套餐。套餐身份依据上游的稳定 ID，改名沿用原订阅。
- **取消订阅**。发 `/subscriptions`，或点「我的订阅」，选中项目后点「取消订阅」。这个菜单也可以分别筛选套餐补货和新品。Bot 只接受配置的个人账号在私聊中的操作。
- **收到通知**。消息分别标记「补货」和「新品现货」，带名称、规格、价格、计费周期和北京时间。有购买链接会显示「前往购买」按钮，只有商家公布余量时才显示数量。商家、产品线和具体套餐同时命中时合并为一条。

## 时效与恢复

库存事件通过 `/v1/events?since=…&wait=30` 长轮询，有事件就立即返回。对有订阅且在线的商家，目录每 60 秒复查一轮，使用 gzip 和 ETag。这能发现没有独立事件的新品和预订转现货。最终时效取决于商家更新、StockPing 采集及 Telegram 投递。商家离线时暂停通知。

SQLite 保存在 Compose 的 `stockping-data` 命名卷。常规停止和更新用 `docker compose stop`、`docker compose up -d --build`。保留该卷即可保留订阅、事件游标和待通知记录。恢复后先补读事件，再查产品的实时状态，已售罄或已过期的提醒会跳过。

库存事件重放和多项订阅命中均会去重。Telegram 的 `sendMessage` 没有客户端幂等键。若 Telegram 已收下消息，响应却在写入 SQLite 确认前丢失，重试可能产生一条重复消息。这里优先保留补货机会。

## 本地验证

在项目目录运行，使用 Python 3.12 或更高版本。

```sh
python -B -m unittest discover -v
```

[StockPing API 说明](https://stockping.meowvps.com/) · [Telegram Bot API](https://core.telegram.org/bots/api)
