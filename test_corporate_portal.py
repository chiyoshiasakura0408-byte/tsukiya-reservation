import tempfile, unittest, uuid, threading, json, http.client
from pathlib import Path
from datetime import datetime, timedelta
import run as app
import corporate as cp


class Portal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = app.DB, app.ADMIN_TOKEN

        def reset():
            app.DB, app.ADMIN_TOKEN = old

        self.addCleanup(reset)
        app.DB = Path(tmp.name) / "test.db"
        app.ADMIN_TOKEN = uuid.uuid4().hex
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        self.cookies = {}
        today = datetime.now(cp.JST).date()
        self.day = next(
            str(today + timedelta(days=i))
            for i in range(4, 366)
            if app.bookable_course(today + timedelta(days=i))
            and (today + timedelta(days=i)).weekday() == 2
        )
        for i in (1, 2):
            key = self.api(
                0, "create", name="Test " + str(i), email=f"desk{i}@example.invalid"
            )["key"]
            self.api(i, "login", key=key)
        self.key = self.api(0, "invite", id=1)["key"]

    def api(self, user, op, expect=200, **x):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        headers = {
            "Content-Type": "application/json",
            "X-Department": "1",
            "Cookie": self.cookies.get(user, ""),
        }
        if not user:
            headers["x-admin-token"] = app.ADMIN_TOKEN
        conn.request(
            "POST",
            "/api/corporate",
            json.dumps(dict(staff=not user, op=op, **x)),
            headers,
        )
        r = conn.getresponse()
        if r.getheader("Set-Cookie"):
            self.cookies[user] = r.getheader("Set-Cookie").split(";")[0]
        data = json.loads(r.read())
        conn.close()
        self.assertEqual(r.status, expect, data)
        return data

    def book(self, n, seat, clock="18:00", **kw):
        a = self.api(1, "slots", day=self.day, party=n)["slots"]
        s = next(i for i in a if i["seat"] == seat and i["clock"] == clock)
        return dict(
            s,
            day=self.day,
            party=n,
            guest="Test",
            phone="09000000000",
            agree=True,
            note="",
            nonce=str(uuid.uuid4()),
            pay=kw.get("pay", "当日払い"),
        )

    def test_visibility(self):
        self.assertTrue(self.api(1, "home")["invited"])
        self.assertFalse(self.api(2, "home")["invited"])
        with app.con() as c:
            c.execute("UPDATE corp_dept SET expires=0 WHERE id=1")
        self.assertFalse(self.api(1, "home")["invited"])
        self.api(1, "redeem", expect=400, key=self.key)
        key=self.api(0,"invite",id=1)["key"]
        self.api(1,"redeem",key=key)
        self.assertFalse(self.api(1,"home")["invited"])
        self.api(1,"book",**self.book(4,"PRIVATE1"))
        self.api(0,"revoke",id=1)
        self.assertEqual(self.api(1,"home")["requests"],[])
        self.assertEqual(len(self.api(0,"home")["requests"]),1)

    def test_isolation(self):
        self.assertFalse(self.api(1, "home")["benefit"])
        self.api(1, "slots", expect=400, day=self.day, party=3)
        self.api(2, "redeem", expect=400, key=self.key)
        self.api(1, "redeem", key=self.key)
        self.api(1, "redeem", expect=400, key=self.key)
        self.api(1, "credit", id=1, approved=True, expect=400)
        self.api(0, "revoke", id=1)
        self.assertFalse(self.api(1, "home")["benefit"])
        self.api(0, "suspend", id=1)
        self.api(1, "home", expect=401)

    def test_private(self):
        self.api(1, "redeem", key=self.key)
        self.assertFalse(self.book(3, "PRIVATE1")["free"])
        x = self.book(4, "PRIVATE1", pay="請求書払い")
        self.assertTrue(x["extended"] and x["free"])
        self.api(1, "book", expect=400, **x)
        self.api(0, "credit", id=1, approved=True)
        self.api(1, "book", expect=400, **dict(x, amount=1))
        self.api(1, "book", **x)
        self.api(1, "book", **x)
        self.api(
            1, "book", expect=400, **dict(x, nonce=str(uuid.uuid4()), clock="20:30")
        )
        self.assertEqual(len(self.api(1, "home")["requests"]), 1)
        self.assertEqual(self.api(2, "home")["requests"], [])

    def test_charter(self):
        self.api(1, "redeem", key=self.key)
        x = self.book(6, "CHARTER", "17:30")
        self.assertTrue(x["free"] and not x["extended"])
        self.api(1, "book", expect=400, **dict(x, seat="COUNTER"))
        self.api(1, "book", expect=400, **dict(x, party=5))
        i = self.api(1, "book", **x)["id"]
        self.assertEqual(self.api(1, "home")["requests"][0]["state"], "要確認")
        self.api(0, "suggest", id=i, clock="18:30")
        self.api(1, "accept", id=i)
        self.assertEqual(self.api(1, "home")["requests"][0]["state"], "予約確定")
        self.assertFalse(
            any(
                s["seat"] == "COUNTER" and s["clock"] == "18:00"
                for s in self.api(1, "slots", day=self.day, party=2)["slots"]
            )
        )

    def test_approval_conflict(self):
        self.api(1, "redeem", key=self.key)
        i = self.api(1, "book", **self.book(4, "PRIVATE2", "17:30"))["id"]
        self.api(1, "book", **self.book(4, "PRIVATE2"))
        self.api(0, "approve", id=i, expect=400)
        self.api(0, "deny", id=i)
