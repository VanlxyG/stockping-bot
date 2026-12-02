"""Subscriptions, stock transitions, and pending notifications share one SQLite transaction."""
import json
import sqlite3
from datetime import datetime


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS subscriptions (
                sid INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL, merchant TEXT NOT NULL, target TEXT NOT NULL,
                label TEXT NOT NULL, start_seq INTEGER NOT NULL, UNIQUE(kind, merchant, target)
            );
            CREATE TABLE IF NOT EXISTS observations (
                sid INTEGER NOT NULL REFERENCES subscriptions ON DELETE CASCADE,
                pid TEXT NOT NULL, status TEXT NOT NULL, waiting_new INTEGER NOT NULL,
                stamp REAL NOT NULL, PRIMARY KEY(sid, pid)
            );
            CREATE TABLE IF NOT EXISTS notices (
                nid INTEGER PRIMARY KEY AUTOINCREMENT,
                sid INTEGER NOT NULL REFERENCES subscriptions ON DELETE CASCADE,
                pid TEXT NOT NULL, kind TEXT NOT NULL, ts TEXT NOT NULL, UNIQUE(sid, pid)
            );
            CREATE TABLE IF NOT EXISTS buttons (bid INTEGER PRIMARY KEY, action TEXT NOT NULL UNIQUE);
        """)

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, str(value)))

    def subscriptions(self, merchant=None):
        if merchant is None:
            return self.db.execute("SELECT * FROM subscriptions ORDER BY sid").fetchall()
        return self.db.execute("SELECT * FROM subscriptions WHERE merchant=?", (merchant,)).fetchall()

    @staticmethod
    def matches(sub, p):
        return sub["merchant"] == p["merchant"] and (
            sub["kind"] == "merchant"
            or (sub["kind"] == "line" and sub["target"] == str(p["line"]))
            or (sub["kind"] == "product" and sub["target"] == p["id"])
        )

    def subscribe(self, kind, merchant, target, label, baseline, seq):
        if kind == "product" and not any(p["id"] == target for p in baseline):
            raise ValueError("套餐已从当前目录移除")
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO subscriptions(kind,merchant,target,label,start_seq) VALUES (?,?,?,?,?)",
                (kind, merchant, target, label, seq))
            if not cursor.rowcount:
                return
            sub = dict(sid=cursor.lastrowid, kind=kind, merchant=merchant, target=target)
            for p in baseline:
                if self.matches(sub, p):
                    self.db.execute("INSERT INTO observations VALUES (?,?,?,?,?)",
                                    (sub["sid"], p["id"], p["status"], 0, timestamp(p["last_checked"])))

    def unsubscribe(self, sid):
        with self.db:
            self.db.execute("DELETE FROM subscriptions WHERE sid=?", (sid,))

    def _observe(self, sub, p, at, restock=False):
        key = (sub["sid"], p["id"])
        old = self.db.execute("SELECT * FROM observations WHERE sid=? AND pid=?", key).fetchone()
        stamp = timestamp(at)
        if old and stamp < old["stamp"]:
            return
        status = p["status"]
        waiting_new = old["waiting_new"] if old else sub["kind"] != "product"
        previous = old["status"] if old else "unknown"
        if status == "unknown":
            status = previous
        elif status != "in_stock":
            self.db.execute("DELETE FROM notices WHERE sid=? AND pid=?", key)
        elif waiting_new or (sub["kind"] == "product" and previous != "in_stock"
                             and (restock or previous in ("sold_out", "preorder"))):
            self.db.execute("INSERT OR IGNORE INTO notices(sid,pid,kind,ts) VALUES (?,?,?,?)",
                            (*key, "new" if waiting_new else "restock", at))
            waiting_new = False
        # An unchanged snapshot cannot say whether a sellout/restock cycle occurred
        # since the last transition. Let delayed events in that interval through.
        transition_stamp = old["stamp"] if old and status == previous else stamp
        self.db.execute("INSERT OR REPLACE INTO observations VALUES (?,?,?,?,?)",
                        (*key, status, int(waiting_new), transition_stamp))

    def events(self, batch, next_seq):
        cursor = int(self.get("stock_cursor", 0))
        with self.db:
            for event in batch:
                seq = event["seq"]
                if seq <= cursor:
                    continue
                p = event["product"]
                cursor = seq
                if p is None:
                    continue
                # StockPing attaches the current product even to a historical event.
                if event["type"] == "soldout":
                    p = {**p, "status": "sold_out"}
                elif p.get("last_change") and timestamp(p["last_change"]) > timestamp(event["ts"]):
                    continue
                for sub in self.subscriptions(p["merchant"]):
                    if seq > sub["start_seq"] and self.matches(sub, p):
                        self._observe(sub, p, event["ts"], restock=event["type"] == "restock")
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('stock_cursor',?)",
                            (str(max(cursor, next_seq)),))

    def snapshot(self, merchant, products):
        subs = self.subscriptions(merchant)
        with self.db:
            for p in products:
                for sub in subs:
                    if self.matches(sub, p):
                        self._observe(sub, p, p["last_checked"])

    def pending(self):
        groups = {}
        for row in self.db.execute("""
                SELECT n.*, s.merchant FROM notices n JOIN subscriptions s USING(sid) ORDER BY nid"""):
            note = groups.setdefault(row["pid"], dict(pid=row["pid"], merchant=row["merchant"],
                                     kind=row["kind"], ts=row["ts"], ids=[]))
            if row["kind"] == "new":
                note["kind"] = "new"
            note["ids"].append(row["nid"])
        return list(groups.values())

    def acknowledge(self, note):
        with self.db:
            self.db.executemany("DELETE FROM notices WHERE nid=?", ((i,) for i in note["ids"]))

    def button(self, *action):
        payload = json.dumps(action, ensure_ascii=False, separators=(",", ":"))
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO buttons(action) VALUES (?)", (payload,))
        return str(self.db.execute("SELECT bid FROM buttons WHERE action=?", (payload,)).fetchone()[0])

    def action(self, key):
        row = self.db.execute("SELECT action FROM buttons WHERE bid=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None


def timestamp(value):
    return datetime.fromisoformat(value).timestamp()
