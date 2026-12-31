"""A loopback authority implementing the exercised Sber partner gateway JSON."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sqlite3
from uuid import uuid4

PORT = 8413
PREFIX = "/ecomm/gw/partner/api/v1/"
USERNAMES = {"synthetic-sber-a", "synthetic-sber-b"}
WRITE_KEY = re.compile(r"[a-f0-9]{30}")


class Invalid(ValueError):
    pass


def require(condition):
    if not condition:
        raise Invalid("invalid_fixture_request")


class Store:
    def __init__(self, path):
        self.path = path
        with sqlite3.connect(path) as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS orders (
                    user TEXT NOT NULL, id TEXT NOT NULL, number TEXT NOT NULL, amount INTEGER NOT NULL,
                    status INTEGER NOT NULL, paid INTEGER NOT NULL DEFAULT 0,
                    refunded INTEGER NOT NULL DEFAULT 0, way TEXT NOT NULL DEFAULT 'CARD',
                    PRIMARY KEY (user,id), UNIQUE (user,number)
                );
                CREATE TABLE IF NOT EXISTS refund (
                    user TEXT NOT NULL, intent TEXT NOT NULL, order_id TEXT NOT NULL, amount INTEGER NOT NULL,
                    PRIMARY KEY (user,intent)
                );
                CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER);
                CREATE TABLE IF NOT EXISTS switches (name TEXT PRIMARY KEY);
            """)

    def update(self, action):
        with sqlite3.connect(self.path, timeout=5) as database:
            database.row_factory = sqlite3.Row
            database.execute("BEGIN IMMEDIATE")
            return action(database)

    def switch(self, name):
        self.update(lambda db: db.execute("INSERT OR REPLACE INTO switches VALUES (?)", (name,)))

    def drop_after_commit(self, method):
        self.switch(method)

    def count(self, method):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT value FROM counters WHERE name=?", (method,)).fetchone()
        return row[0] if row is not None else 0

    def phase(self, user, order, state, *, way="CARD"):
        def change(db):
            record = db.execute("SELECT amount FROM orders WHERE user=? AND id=?", (user, order)).fetchone()
            require(record is not None)
            db.execute("UPDATE orders SET status=?,paid=?,way=? WHERE user=? AND id=?",
                       (state, record["amount"] if state == 2 else 0, way, user, order))

        self.update(change)


def bump(db, key):
    db.execute("INSERT INTO counters VALUES (?,1) ON CONFLICT(name) DO UPDATE SET value=value+1", (key,))


def _flag(db, name):
    return db.execute("SELECT 1 FROM switches WHERE name=?", (name,)).fetchone() is not None


def _register(db, user, body, key):
    require(set(body) == {"amount", "currency", "orderNumber", "returnUrl", "failUrl"})
    require(body["currency"] == "643" and body["orderNumber"] == key)
    require(body["returnUrl"].startswith("https://") and body["returnUrl"] == body["failUrl"])
    require(type(body["amount"]) is int and body["amount"] > 0)
    identity = str(uuid4())
    db.execute("INSERT INTO orders (user,id,number,amount,status) VALUES (?,?,?,?,0)",
               (user, identity, body["orderNumber"], body["amount"]))
    bump(db, "payment-committed")
    link = f"https://ecomtest.sberbank.ru/payment/merchants/synthetic/payment_ru.html?mdOrder={identity}"
    code = "0"
    if _flag(db, "register-false"):
        code = False
    if _flag(db, "register-zero-float"):
        code = 0.0
    return {"errorCode": code, "orderId": identity, "formUrl": link}


def _lookup(db, user, query):
    require(set(query) in ({"orderNumber"}, {"orderId"}))
    if "orderId" in query:
        row = db.execute("SELECT * FROM orders WHERE user=? AND id=?", (user, query["orderId"])).fetchone()
    else:
        row = db.execute("SELECT * FROM orders WHERE user=? AND number=?", (user, query["orderNumber"])).fetchone()
    require(row is not None)
    payment_state = "DEPOSITED" if row["status"] == 2 else "REFUNDED"
    if _flag(db, "before-reversed") and row["refunded"] == 0:
        payment_state = "REVERSED"
    if _flag(db, "after-declined") and row["refunded"] > 0:
        payment_state = "DECLINED"
    return {
        "errorCode": "0", "orderNumber": row["number"], "orderStatus": row["status"],
        "currency": "643", "amount": row["amount"], "attributes": [{"name": "mdOrder", "value": row["id"]}],
        "cardAuthInfo": {"paymentWay": row["way"]},
        "paymentAmountInfo": {"approvedAmount": row["paid"], "depositedAmount": row["paid"],
                              "refundedAmount": row["refunded"],
                              "paymentState": payment_state},
    }


def _refund(db, user, body, key):
    require(set(body) == {"orderId", "amount", "jsonParams"})
    require(body["jsonParams"] == {"externalRefundId": key})
    order = db.execute("SELECT paid,refunded,status FROM orders WHERE user=? AND id=?", (user, body["orderId"])).fetchone()
    require(order is not None and order["status"] in {2, 4})
    require(type(body["amount"]) is int and 0 < body["amount"] <= order["paid"] - order["refunded"])
    db.execute("INSERT INTO refund VALUES (?,?,?,?)", (user, key, body["orderId"], body["amount"]))
    total = order["refunded"] + body["amount"]
    db.execute("UPDATE orders SET refunded=?, status=? WHERE user=? AND id=?",
               (total, 4 if total == order["paid"] else 2, user, body["orderId"]))
    bump(db, "refund-committed")
    return {"errorCode": "0"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def do_POST(self):
        try:
            require(self.path.startswith(PREFIX))
            method = self.path.removeprefix(PREFIX)
            length = int(self.headers.get("Content-Length", "0"))
            require(0 < length < 65536)
            body = json.loads(self.rfile.read(length))
            user, password = body.pop("userName"), body.pop("password")
            require(user in USERNAMES and password == "fixture-only")
            key = self.headers.get("x-idempotencyKey")

            def operation(db):
                bump(db, method)
                if method == "getOrderStatusExtended.do":
                    require(key is None)
                    result = _lookup(db, user, body)
                else:
                    require(isinstance(key, str) and WRITE_KEY.fullmatch(key))
                    require(method in {"register.do", "refund.do"})
                    write = _register if method == "register.do" else _refund
                    result = write(db, user, body, key)
                close = db.execute("DELETE FROM switches WHERE name=?", (method,)).rowcount == 1
                return result, close

            value, disconnect = self.server.store.update(operation)
            if disconnect:
                self.connection.shutdown(socket.SHUT_RDWR)
                return
        except (ValueError, KeyError, TypeError, sqlite3.IntegrityError):
            value = {"errorCode": "5"}
        result = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    if not args.db.is_absolute():
        parser.error("--db must be an absolute disposable path")
    with ThreadingHTTPServer(("127.0.0.1", PORT), Handler) as server:
        server.store = Store(args.db)
        server.serve_forever()
