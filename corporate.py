"""Department access and separately redeemable hospitality invitations."""

import hashlib
import json
import re
import secrets
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie

import booking_blocks
import concierge_menu

COOKIE = "__Host-tsukiya-dept"
STANDARD = ("18:00", "20:30")
CLOCKS = tuple(f"{i//2:02}:{i%2*30:02}" for i in range(34, 43))
LABELS = dict(
    COUNTER="本店 カウンター",
    CHARTER="本店 貸切",
    PRIVATE1="別邸 個室①",
    PRIVATE2="別邸 個室②",
    PRIVATE3="別邸 個室③",
)
JST = timezone(timedelta(hours=9))


def require(ok, message="入力内容をご確認ください。"):
    if not ok:
        raise ValueError(message)


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def schema(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS corp_dept(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
      credential TEXT NOT NULL UNIQUE, enabled INTEGER DEFAULT 1, benefit INTEGER DEFAULT 0,
      invitation TEXT, expires INTEGER, invoice INTEGER DEFAULT 0,
      prefs TEXT DEFAULT '[]', updated TEXT);
    CREATE TABLE IF NOT EXISTS corp_session(
      signature TEXT PRIMARY KEY, dept INTEGER, expires INTEGER);
    CREATE TABLE IF NOT EXISTS corp_request(
      id INTEGER PRIMARY KEY, dept INTEGER, nonce TEXT, details TEXT, state TEXT,
      rid INTEGER UNIQUE, proposed TEXT, created TEXT, UNIQUE(dept,nonce));
    CREATE TABLE IF NOT EXISTS corp_log(dept INTEGER, action TEXT, stamp TEXT);
    """)


def one(c, sql, *args):
    row = c.execute(sql, args).fetchone()
    require(row is not None, "対象が見つかりません。")
    return dict(row)


def slot(app, c, d):
    n, seat, clock = d["party"], d["seat"], d["clock"]
    require(type(n) is int and 2 <= n <= 8 and seat in LABELS and clock in CLOCKS)
    day = date.fromisoformat(d["day"])
    require(
        day.isoformat() == d["day"]
        and app.public_slot_allowed(day, "18:00")
        and day <= datetime.now(JST).date() + timedelta(days=365),
        "受付期間外です。",
    )
    charter = seat == "CHARTER"
    area = "COUNTER" if charter else seat
    require(app.web_party_allowed(day, area, n) and (not charter or n >= 6))
    require(seat != "COUNTER" or clock in STANDARD, "通常カウンターは定刻のみです。")
    room = area != "COUNTER"
    long = room and n >= 4
    visit = d["day"] + "T" + clock
    start = datetime.fromisoformat(visit)
    end = "23:00" if long else (start + timedelta(hours=2)).strftime("%H:%M")
    rnd = None if room else (1 if clock < "20:30" else 2)
    duration = app.special_slot_duration(visit, end) if long else 150
    through = long and clock < "20:30"
    unavailable = "このお席はご用意できません。"
    if charter:
        rnd, duration, through = app.counter_charter_slot(c, visit, end, n)
        for number in ([1, 2] if through else [rnd]):
            t = STANDARD[number - 1]
            require(
                app.availability_check(c, area, d["day"] + "T" + t, 8, number, 150)[0],
                unavailable,
            )
    else:
        require(
            app.availability_check(c, area, visit, n, rnd, duration, special_slot=room)[
                0
            ],
            unavailable,
        )
        if through:
            require(
                app.availability_check(
                    c, area, d["day"] + "T18:00", n, None, 300, special_slot=True
                )[0],
                unavailable,
            )
    name, price = app.bookable_course(day)
    return dict(
        visit=visit,
        area=area,
        rnd=rnd,
        duration=duration,
        through=int(through),
        charter=int(charter),
        course=name,
        amount=price * n,
        free=charter or long,
        extended=long,
        approval=clock not in STANDARD,
    )


def confirm(app, c, org, row, d):
    require(org["enabled"] and org["benefit"], "優待資格をご確認ください。")
    require(
        d["pay"] == "当日払い" or (org["invoice"] and d["pay"] == "請求書払い"),
        "請求書払いは審査が必要です。",
    )
    s = slot(app, c, d)
    require(
        s["amount"] == d["amount"] and s["course"] == d["course"],
        "料金が変更されました。再度お申し込みください。",
    )
    booking_blocks.ensure_allowed(c, d["phone"], org["email"])
    now = app.now_iso()
    note = "特別法人・" + org["name"] + "／" + d["pay"] + "／" + LABELS[d["seat"]]
    note += "／所定フリーフロー" if s["free"] else "／法人飲料優待なし"
    note += "／通し" if s["extended"] else "／2時間"
    rid = c.execute(
        """INSERT INTO reservations(source,guest_name,phone,email,visit_at,party_size,
        course_name,amount,seating_area,counter_round,duration_minutes,status,created_at,updated_at,
        guest_note,public_request_id,cancellation_policy_accepted_at,vip_through,counter_charter,vip_seats,confirmation_note)
        VALUES('CORPORATE',?,?,?,?,?,?,?,?,?,?,'CONFIRMED',?,?,?,?,?,?,?,?,?)""",
        (
            d["guest"],
            d["phone"],
            org["email"],
            s["visit"],
            d["party"],
            s["course"],
            s["amount"],
            s["area"],
            s["rnd"],
            s["duration"],
            now,
            now,
            note + " " + d["note"],
            "corp:" + str(row["id"]),
            row["created"],
            s["through"],
            s["charter"],
            json.dumps(list(range(1, 9)) if s["charter"] else []),
            d["pay"],
        ),
    ).lastrowid
    app.link_reservation_customer(c, rid)
    c.execute(
        "UPDATE corp_request SET state='予約確定',rid=? WHERE id=?", (rid, row["id"])
    )
    return rid


def dashboard(c, org):
    admin = org is None
    data = {}
    if admin:
        data["departments"] = [
            dict(x) for x in c.execute("""SELECT id,name,email,enabled,benefit,invoice,
            expires,prefs FROM corp_dept ORDER BY id DESC""")
        ]
    else:
        data.update({k: org[k] for k in ("name", "benefit", "invoice", "prefs")})
        data["invited"] = bool(org["invitation"] and (org["expires"] or 0) > time.time() and not org["benefit"])
        data["courses"] = [
            dict(
                period=concierge_menu.display_period(x),
                name=x["name"],
                price=x["price"],
                description=x["description"],
            )
            for x in concierge_menu.catalog()["courses"]
        ]
    if not admin and not org["benefit"]:
        return dict(data, requests=[])
    rows = c.execute(
        """SELECT q.*,o.name,r.status,r.visit_at,r.party_size,r.seating_area,r.amount,r.counter_charter
        FROM corp_request q JOIN corp_dept o ON o.id=q.dept LEFT JOIN reservations r ON q.rid=r.id
        WHERE ? OR q.dept=? ORDER BY q.state='要確認' DESC,q.id DESC""",
        (admin, None if admin else org["id"]),
    )
    data["requests"] = []
    for row in rows:
        d = json.loads(row["details"])
        if row["rid"]:
            if not row["status"] or row["status"] != "CONFIRMED":
                state = "取消済み" if row["status"] == "CANCELLED" else "店舗確認中"
            else:
                state = "予約確定"
            if row["visit_at"]:
                d.update(
                    day=row["visit_at"][:10],
                    clock=row["visit_at"][11:16],
                    party=row["party_size"],
                    seat="CHARTER" if row["counter_charter"] else row["seating_area"],
                    amount=row["amount"],
                )
        else:
            state = row["state"]
        data["requests"].append(
            dict(
                d,
                id=row["id"],
                rid=row["rid"],
                org=row["name"],
                state=state,
                seat=LABELS.get(d["seat"], "店舗確認"),
                proposed=row["proposed"],
            )
        )
    return data


def action(app, c, op, x, org):
    admin = org is None
    now = app.now_iso()
    if op == "home":
        return dashboard(c, org)
    if admin and op in ("create", "rotate", "suspend", "invite", "revoke", "credit"):
        key = secrets.token_urlsafe(24)
        if op == "create":
            name, email = x["name"].strip(), x["email"].strip().lower()
            require(
                not re.search(r"[<>\x00-\x1f]", name)
                and 0 < len(name) <= 70
                and len(email) <= 254
                and re.fullmatch(r"[a-z0-9._+%-]+@[a-z0-9.-]+[.][a-z]+", email)
            )
            require(
                not c.execute(
                    "SELECT 1 FROM corp_dept WHERE email=?", (email,)
                ).fetchone(),
                "登録済みのメールアドレスです。",
            )
            oid = c.execute(
                "INSERT INTO corp_dept(name,email,credential,updated) VALUES(?,?,?,?)",
                (name, email, digest(key), now),
            ).lastrowid
        else:
            oid = x["id"]
            target = one(c, "SELECT * FROM corp_dept WHERE id=?", oid)
            if op in ("rotate", "suspend"):
                c.execute(
                    "UPDATE corp_dept SET credential=?,enabled=?,invitation=NULL,expires=NULL WHERE id=?",
                    (digest(key), op == "rotate", oid),
                )
                c.execute("DELETE FROM corp_session WHERE dept=?", (oid,))
            if op == "invite":
                require(target["enabled"] and not target["benefit"])
                c.execute(
                    "UPDATE corp_dept SET invitation=?,expires=? WHERE id=?",
                    (digest(key), int(time.time()) + 7 * 86400, oid),
                )
            if op in ("revoke", "suspend"):
                c.execute(
                    "UPDATE corp_request SET state='受付終了' WHERE dept=? AND state IN ('要確認','代替提案中')",
                    (oid,),
                )
            if op == "revoke":
                c.execute(
                    "UPDATE corp_dept SET benefit=0,invitation=NULL,expires=NULL WHERE id=?",
                    (oid,),
                )
            if op == "credit":
                require(type(x["approved"]) is bool)
                c.execute(
                    "UPDATE corp_dept SET invoice=? WHERE id=?", (x["approved"], oid)
                )
        c.execute("INSERT INTO corp_log VALUES(?,?,?)", (oid, op, now))
        return {"key": key} if op in ("invite", "create", "rotate") else {}
    if not admin:
        oid = org["id"]
        if op == "redeem":
            require(
                org["invitation"]
                and org["expires"] > time.time()
                and digest(x["key"].strip()) == org["invitation"],
                "優待招待コードが無効、または期限切れです。",
            )
            c.execute(
                "UPDATE corp_dept SET benefit=1,invitation=NULL,expires=NULL WHERE id=?",
                (oid,),
            )
            c.execute("INSERT INTO corp_log VALUES(?,?,?)", (oid, op, now))
            return {}
        if op == "prefs":
            require(
                isinstance(x["prefs"], list)
                and set(x["prefs"])
                <= set(["季節のコース", "入荷案内", "空席案内", "法人限定案内"])
            )
            c.execute(
                "UPDATE corp_dept SET prefs=?,updated=? WHERE id=?",
                (json.dumps(x["prefs"]), now, oid),
            )
            return {}
        require(org["benefit"], "優待には別途招待が必要です。")
        if op == "slots":
            out = []
            for seat in LABELS:
                for clock in CLOCKS:
                    try:
                        a = slot(app, c, dict(x, seat=seat, clock=clock))
                    except ValueError:
                        continue
                    out.append(dict(a, seat=seat, label=LABELS[seat], clock=clock))
            return {"slots": out}
        if op == "book":
            require(x["agree"] is True and re.fullmatch("[a-f0-9-]{36}", x["nonce"]))
            old = c.execute(
                "SELECT id FROM corp_request WHERE dept=? AND nonce=?",
                (oid, x["nonce"]),
            ).fetchone()
            if old:
                return {"id": old[0]}
            d = {
                k: x[k]
                for k in (
                    "day",
                    "seat",
                    "party",
                    "clock",
                    "guest",
                    "phone",
                    "note",
                    "pay",
                    "course",
                    "amount",
                )
            }
            require(
                all(
                    isinstance(d[k], str) and not re.search(r"[<>\x00-\x1f]", d[k])
                    for k in ("guest", "note")
                )
            )
            require(
                0 < len(d["guest"].strip()) <= 80
                and len(d["note"]) <= 500
                and re.fullmatch(r"[+]?[0-9]{9,15}", d["phone"])
            )
            require(
                d["pay"] == "当日払い" or (org["invoice"] and d["pay"] == "請求書払い")
            )
            a = slot(app, c, d)
            require(a["amount"] == d["amount"] and a["course"] == d["course"])
            booking_blocks.ensure_allowed(c, d["phone"], org["email"])
            qid = c.execute(
                "INSERT INTO corp_request(dept,nonce,details,state,created) VALUES(?,?,?,'要確認',?)",
                (oid, x["nonce"], json.dumps(d), now),
            ).lastrowid
            if not a["approval"]:
                confirm(app, c, org, dict(id=qid, created=now), d)
            return {"id": qid}
    if admin:
        row = one(c, "SELECT * FROM corp_request WHERE id=?", x["id"])
    else:
        row = one(
            c, "SELECT * FROM corp_request WHERE id=? AND dept=?", x["id"], org["id"]
        )
    d = json.loads(row["details"])
    if admin:
        require(row["state"] == "要確認" and op in ("approve", "deny", "suggest"))
        org = one(c, "SELECT * FROM corp_dept WHERE id=?", row["dept"])
        if op == "suggest":
            require(x["clock"] != d["clock"])
            slot(app, c, dict(d, clock=x["clock"]))
            c.execute(
                "UPDATE corp_request SET state='代替提案中',proposed=? WHERE id=?",
                (x["clock"], row["id"]),
            )
            return {}
    else:
        require(
            org["id"] == row["dept"]
            and row["state"] == "代替提案中"
            and op in ("accept", "decline")
        )
        d["clock"] = row["proposed"]
    if op in ("approve", "accept"):
        confirm(app, c, org, row, d)
    else:
        c.execute(
            "UPDATE corp_request SET state=? WHERE id=?",
            ("お断り" if admin else "辞退", row["id"]),
        )
    return {}


def handle(h, app):
    headers = {}
    try:
        require(
            h.headers.get("X-Department") == "1"
            and h.headers.get_content_type() == "application/json"
        )
        require(0 < int(h.headers.get("Content-Length", 0)) <= 8192)
        x = h.read_json()
        op = x["op"]
        cookies = SimpleCookie(h.headers.get("Cookie", ""))
        token = digest(cookies[COOKIE].value if COOKIE in cookies else "")
        with closing(app.con()) as c, c:
            schema(c)
            c.execute("BEGIN IMMEDIATE" if op not in ("home", "slots") else "BEGIN")
            if op == "login":
                key = x["key"].strip()
                require(len(key) == 32, "法人コードをご確認ください。")
                org = one(
                    c,
                    "SELECT id FROM corp_dept WHERE enabled=1 AND credential=?",
                    digest(key),
                )
                raw = secrets.token_urlsafe(32)
                c.execute("DELETE FROM corp_session WHERE expires<=?", (time.time(),))
                c.execute(
                    "INSERT INTO corp_session VALUES(?,?,?)",
                    (digest(raw), org["id"], int(time.time()) + 28800),
                )
                headers["Set-Cookie"] = (
                    COOKIE
                    + "="
                    + raw
                    + "; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800"
                )
                result = {}
            elif op == "logout":
                c.execute("DELETE FROM corp_session WHERE signature=?", (token,))
                headers["Set-Cookie"] = (
                    COOKIE + "=; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
                )
                result = {}
            else:
                org = None
                if x.get("staff") is True:
                    if not h.auth():
                        return h.send_json(
                            {"error": "管理画面にログインしてください。"}, 401
                        )
                else:
                    org = c.execute(
                        "SELECT d.* FROM corp_dept d JOIN corp_session s ON d.id=s.dept WHERE d.enabled=1 AND s.signature=? AND s.expires>?",
                        (token, time.time()),
                    ).fetchone()
                    if not org:
                        return h.send_json(
                            {"error": "法人コードでログインしてください。"}, 401
                        )
                    org = dict(org)
                result = action(app, c, op, x, org)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as e:
        msg = (
            str(e)
            if type(e) == ValueError and str(e).endswith("。")
            else "ご入力内容または空席状況をご確認ください。"
        )
        return h.send_json({"error": msg}, 400)
    return h.send_json(result, headers=headers)


def confirmation(row, venue):
    r = dict(row)
    seat = "CHARTER" if r.get("counter_charter") else r["seating_area"]
    extended = seat.startswith("PRIVATE") and r["party_size"] >= 4
    return (
        f"{r['guest_name']} 様\n\n特別法人ご予約窓口でのご予約を確定いたしました。\n"
        f"受付番号 {r['id']}　{r['visit_at'].replace('T',' ')}（日本時間）\n"
        f"{LABELS.get(seat,'')}　{r['party_size']}名様　{r['course_name']}\n"
        f"お料理代 {r['amount']:,}円　{r.get('confirmation_note') or ''}\n"
        + ("お席の2時間制限はございません。" if extended else "お席は2時間です。")
        + (
            "所定のお飲み物はフリーフローです。"
            if extended or seat == "CHARTER"
            else ""
        )
        + f"\n{venue or ''}\n変更・取消は店舗へご連絡ください。ご来店3日前から当日・無断取消は100％を申し受けます。\n西天満つきや"
    )
