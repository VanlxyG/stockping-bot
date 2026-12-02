"""HTTP adapters for StockPing and Telegram. All network waits run outside the event loop."""
import asyncio
import gzip
import json
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class ApiError(Exception):
    def __init__(self, code, detail, retry_after=0):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.retry_after = retry_after


def read_json(response):
    try:
        raw = response.read()
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
    except (HTTPException, EOFError) as exc:
        raise ConnectionError(str(exc)) from exc
    return json.loads(raw)


def request_json(url, *, params=None, body=None, etag=None, timeout=15):
    if params:
        url += "?" + urlencode(params)
    headers = {"User-Agent": "stockping-telegram-bot/1.0", "Accept-Encoding": "gzip"}
    if etag:
        headers["If-None-Match"] = etag
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    try:
        response = urlopen(Request(url, data=data, headers=headers), timeout=timeout)
    except HTTPError as exc:
        with exc:
            if exc.code == 304:
                return None, etag
            try:
                error = read_json(exc)
            except ValueError:
                error = {}
            delay = error.get("parameters", {}).get("retry_after") or exc.headers.get("Retry-After", 0)
            raise ApiError(exc.code, error.get("description") or error.get("error") or exc.reason,
                           int(delay) if str(delay).isdigit() else 0) from None
    except HTTPException as exc:
        raise ConnectionError(str(exc)) from exc
    except URLError as exc:
        raise ConnectionError(str(exc.reason)) from None
    with response:
        return read_json(response), response.headers.get("ETag")


class StockPing:
    root = "https://stockping.meowvps.com/v1"

    async def get(self, path, **kwargs):
        return await asyncio.to_thread(request_json, self.root + path, **kwargs)

    async def merchants(self):
        obj, _ = await self.get("/merchants")
        return obj["merchants"]

    async def online(self, merchant):
        obj, _ = await self.get("/status/" + quote(merchant, safe=""))
        return obj["online"]

    async def catalog(self, merchant, etag=None):
        obj, tag = await self.get("/products", params={"merchant": merchant}, etag=etag)
        return (obj["products"] if obj is not None else None), tag

    async def product(self, pid):
        obj, _ = await self.get("/products/" + quote(pid, safe=":"))
        return obj

    async def events(self, since=None, wait=0):
        params = {"limit": 1} if since is None else {"since": since, "wait": wait, "limit": 1000}
        obj, _ = await self.get("/events", params=params, timeout=wait + 15)
        return obj


class Telegram:
    def __init__(self, token):
        self.root = "https://api.telegram.org/bot" + token + "/"

    async def call(self, method, **body):
        obj, _ = await asyncio.to_thread(request_json, self.root + method, body=body,
                                         timeout=body.get("timeout", 0) + 15)
        if not obj["ok"]:
            raise ApiError(obj["error_code"], obj["description"], obj.get("parameters", {}).get("retry_after", 0))
        return obj["result"]
