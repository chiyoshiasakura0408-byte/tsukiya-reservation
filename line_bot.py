"""LINE webhook connection layer. Does not send messages or process receipts yet."""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import refunds
import line_receipts
import line_reservations
import concierge
import supplies
import staff_faq
import threading
from datetime import datetime, timezone, timedelta

MAX_BODY = 1024 * 1024


def booking_payment_label(status, source, method, paid_by, paid_at, invoice):
    if status != 'CONFIRMED':
        return ''
    if paid_by in ('BANK', 'SQUARE') or paid_at:
        return '決済済み'
    if source == 'DIRECT' and not paid_by and method != 'BANK' and not invoice:
        return '当日精算'
    return ''


def guest_qr_image(db, url, expires):
    from pathlib import Path
    from PIL import Image, ImageDraw
    from reportlab.graphics.barcode.qrencoder import QRCode, QRErrorCorrectLevel
    import line_delivery, uuid, guest_club
    qr=QRCode(None,QRErrorCorrectLevel.M)
    qr.addData(url)
    qr.make()
    size=qr.getModuleCount()
    folder=Path(db).parent/'line-images'
    folder.mkdir(exist_ok=True)
    key=uuid.uuid4().hex
    def render(scale,kind):
        side=(size+8)*scale
        img=Image.new('RGB',(side,side),'white')
        draw=ImageDraw.Draw(img)
        for y in range(size):
            for x in range(size):
                if qr.isDark(y,x):
                    draw.rectangle(((x+4)*scale,(y+4)*scale,(x+5)*scale-1,(y+5)*scale-1),fill='black')
        name=key+'-'+kind+'.jpg'
        img.save(folder/name,quality=98,subsampling=0)
        sig=line_delivery.image_signature(name,expires)
        return guest_club.URL.rsplit('/',1)[0]+f'/line-image/{name}?expires={expires}&sig={sig}'
    return dict(type='image',originalContentUrl=render(16,'original'),previewImageUrl=render(8,'preview'))

def guest_qr_request(c, e, staff_ids, group, jobs):
    msg=e.get('message',{})
    if e['type']!='message' or msg.get('type')!='text' or msg.get('text','').strip()!='同伴予約招待':return False
    src=e.get('source',{})
    if not ((group and src.get('type')=='group' and src.get('groupId')==group) or
            (src.get('type')=='user' and src.get('userId') in staff_ids)):return True
    if not e.get('replyToken'):return True
    import guest_club,time
    expires=int(time.time())+600
    code=guest_club.token(c,'guest-qr','unused',600)
    private = concierge.setting(c,'owner') if src.get('type')=='group' else None
    if private is not None or src.get('type')=='group':
        if not concierge.owner_notifications.OWNER_ID.fullmatch(private or ''):return True
    jobs.append((e['replyToken'],guest_club.URL+'#invite='+code,expires,private))
    return True

def guest_qr_reply(db, reply, url, expires, private=None):
    import line_delivery,logging
    try:
        image=guest_qr_image(db,url,expires)
        clock=datetime.fromtimestamp(expires,line_reservations.JST).strftime('%H:%M')
        messages=[dict(type='text',text=f'同伴予約｜店頭招待　{clock}まで有効（1名限定）\nご本人にのみお見せください。転送はお控えください。最初にSMS認証した番号で、店舗審査なしで登録できます。'),image]
    except Exception:
        logging.error('Could not render guest invitation QR')
        messages=[dict(type='text',text='招待QRを作成できませんでした。管理画面のSMS招待をご利用ください。')]
    try:
        if private:
            line_delivery.api('message/push',dict(to=private,messages=messages))
        else:
            line_delivery.api('message/reply',dict(replyToken=reply,messages=messages))
    except Exception:logging.error('Guest QR reply failed')

def tomorrow_list(c, event, staff_ids, group):
    msg = event.get('message', {})
    if (event.get('type') != 'message' or msg.get('type') != 'text'
            or msg.get('text', '').strip() not in ('あしたの予約', '明日の予約')):
        return False
    src = event.get('source', {})
    if group and src.get('type') == 'group' and src.get('groupId') == group:
        dest = group
    elif src.get('type') == 'user' and src.get('userId') in staff_ids:
        dest = src['userId']
    else:
        return False
    stamp = event.get('timestamp')
    now = datetime.fromtimestamp(stamp / 1000, line_reservations.JST) if stamp else datetime.now(line_reservations.JST)
    day = (now.date() + timedelta(days=1)).isoformat()
    rows = c.execute("""SELECT visit_at, seating_area, guest_name, party_size, status,
            source, payment_method, payment_source, payment_confirmed_at, square_invoice_id
        FROM reservations WHERE substr(visit_at,1,10)=?
        AND status IN ('CONFIRMED','PENDING','INVOICED','ERROR')
        ORDER BY visit_at, seating_area, id""", (day,)).fetchall()
    seats = {'COUNTER':'本店 カウンター', 'PRIVATE1':'別邸 個室①',
             'PRIVATE2':'別邸 個室②', 'PRIVATE3':'別邸 個室③'}
    lines = [f'【明日の予約】{day}', f'{len(rows)}組・{sum(r[3] for r in rows)}名' if rows else 'ご予約はありません。']
    for visit, area, name, count, *payment in rows:
        lines.append(f'{visit[11:16]}　{seats.get(area, area or "席未設定")}\n{name}様　{count}名')
        label = booking_payment_label(*payment)
        if label:
            lines.append('＊' + label)
    line_reservations.notify(c, '\n'.join(lines), dest)
    return True


def connect(db):
    c = sqlite3.connect(db, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute('''CREATE TABLE IF NOT EXISTS line_sources (
        source_id TEXT PRIMARY KEY, source_type TEXT NOT NULL,
        last_seen TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)''')
    c.execute('''CREATE TABLE IF NOT EXISTS line_received_events (
        event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL,
        source_id TEXT, message_type TEXT, received_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS line_connection_state (
        key TEXT PRIMARY KEY, value TEXT NOT NULL)''')
    return c


def receive(db, raw, signature):
    secret = os.getenv('LINE_CHANNEL_SECRET', '').strip()
    if not secret:
        return 503, {'error': 'LINE_CHANNEL_SECRET is not configured'}
    if len(raw) > MAX_BODY:
        return 413, {'error': 'payload too large'}
    expected = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest())
    if not signature or not hmac.compare_digest(expected, signature.encode('utf-8')):
        return 403, {'error': 'invalid signature'}
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get('events'), list):
            raise ValueError()
        events = payload['events']
        for event in events:
            if not isinstance(event, dict) or not isinstance(event.get('webhookEventId'), str) or not event['webhookEventId']:
                raise ValueError()
            if not isinstance(event.get('type'), str):
                raise ValueError()
            if not isinstance(event.get('source', {}), dict) or not isinstance(event.get('message', {}), dict):
                raise ValueError()
    except (ValueError, TypeError, UnicodeDecodeError):
        return 400, {'error': 'invalid payload'}
    now = datetime.now(timezone.utc).isoformat()
    # Initialize the inventory/outbox tables before the webhook transaction.
    inventory = supplies.connect(db)
    inventory.close()
    c = connect(db)
    received = 0
    new_events = []
    try:
        with c:
            # Keep deduplication metadata only; never store chat text, images or reply tokens.
            c.execute("DELETE FROM line_received_events WHERE received_at < datetime('now', '-30 days')")
            for event in events:
                source = event.get('source', {})
                kind = source.get('type')
                source_id = source.get({'group': 'groupId', 'room': 'roomId', 'user': 'userId'}.get(kind, ''))
                if not isinstance(source_id, str):
                    source_id = None
                message_type = event.get('message', {}).get('type')
                if not isinstance(message_type, str):
                    message_type = None
                row = c.execute('INSERT OR IGNORE INTO line_received_events VALUES (?,?,?,?,?)',
                                (event['webhookEventId'], event['type'], source_id, message_type, now))
                if not row.rowcount:
                    continue
                received += 1
                new_events.append(event)
                if source_id and kind in ('group', 'room', 'user'):
                    active = int(event['type'] not in ('leave', 'unfollow'))
                    c.execute('INSERT INTO line_sources VALUES (?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET last_seen=excluded.last_seen, active=excluded.active',
                              (source_id, kind, now, active))
            claimed = register_inventory_mention(c, events)
            claimed.update(e["webhookEventId"] for e in new_events if refunds.line_approval(c, e, now))
            # Question requests are exclusively handled by the internal reply API,
            # never interpreted as receipts, reservations, or inventory commands.
            staff_ids = {concierge.setting(c, 'owner')}
            staff_ids.update(concierge.setting(c, 'inventory_mention_' + key)
                             for key in ('nakagawa', 'yamamoto', 'imamura', 'saya'))
            staff_ids.discard(None)
            staff_ids.discard('')
            # Existing booking, inventory and shift workflows always take priority.
            lookups = {e['webhookEventId'] for e in new_events
                       if tomorrow_list(c, e, staff_ids, __import__('line_delivery').TARGET)}
            qr_jobs=[]
            lookups.update(e['webhookEventId'] for e in new_events
                           if guest_qr_request(c,e,staff_ids,__import__('line_delivery').TARGET,qr_jobs))
            claimed |= lookups
            import vip_liff
            vip_events = {e["webhookEventId"] for e in new_events if e["webhookEventId"] not in lookups and vip_liff.owner_reply(c,e)}
            claimed |= vip_events
            claimed |= line_reservations.ingest(c, raw, signature, {"events":[e for e in new_events if e["webhookEventId"] not in (vip_events | lookups)]})
            claimed |= supplies.ingest(c, events, os.getenv('APP_BASE_URL', '').strip().rstrip('/'))
            faq_events = []
            for e in new_events:
                if e['webhookEventId'] in claimed:
                    continue
                # The finance receiver owns these commands and their reply token.
                # Never let the general staff FAQ claim them before forwarding.
                if line_receipts.is_shift_event(e):
                    continue
                source = e.get('source', {})
                if source.get('type') != 'user':
                    continue
                # Do not seize messages from an active booking-note workflow.
                if source.get('userId') == concierge.setting(c, 'owner'):
                    active_note = c.execute(
                        "SELECT 1 FROM line_note_sessions WHERE actor=? AND destination=? "
                        "AND expires > ? LIMIT 1",
                        (source['userId'], source['userId'], __import__('time').time())
                    ).fetchone()
                    if active_note:
                        continue
                if staff_faq.question_events([e]):
                    faq_events.append(e)
                    claimed.add(e['webhookEventId'])
            staff_questions = staff_faq.question_events(faq_events)
            finance_payload = {**payload, "events": [e for e in events if e["webhookEventId"] not in claimed]}
            finance_raw = json.dumps(finance_payload, ensure_ascii=False).encode() if claimed else raw
            line_receipts.enqueue(c, finance_raw, signature, finance_payload)
            c.execute('INSERT OR REPLACE INTO line_connection_state VALUES (?,?)', ('last_verified_at', now))
    finally:
        c.close()
    for job in qr_jobs:threading.Thread(target=guest_qr_reply,args=(db,*job),daemon=True).start()
    import guest_service
    if staff_questions:
        threading.Thread(target=staff_faq.respond,
                         args=(faq_events, staff_ids, __import__('line_delivery').TARGET, db),
                         daemon=True).start()
    guest_service.receive_stock(db, events)
    concierge.pair_owner(db, events)
    import vip_access
    vip_access.receive_owner_invites(db, events, os.getenv("APP_BASE_URL", "").strip().rstrip("/"))
    return 200, {'ok': True, 'received': received}


def status(db):
    c = connect(db)
    try:
        row = c.execute("SELECT value FROM line_connection_state WHERE key='last_verified_at'").fetchone()
        sources = [dict(r) for r in c.execute('SELECT * FROM line_sources ORDER BY last_seen DESC')]
        return {'webhook_path': '/webhooks/line',
                'secret_configured': bool(os.getenv('LINE_CHANNEL_SECRET', '').strip()),
                'access_token_configured': bool(os.getenv('LINE_CHANNEL_ACCESS_TOKEN', '').strip()),
                'last_verified_at': row['value'] if row else None,
                'sources': sources, 'delivery_enabled': False, 'receipt_import_enabled': False}
    finally:
        c.close()


MENTION_STAFF = (('なかがわさん', 'nakagawa'), ('やまもとさん', 'yamamoto'),
                 ('いまむらさん', 'imamura'), ('さやさん', 'saya'))
MENTION_DAY = '2026-10-21'


def register_inventory_mention(c, events):
    """Owner-authorized, one-day ordered registration; never infer from names."""
    import re, time
    from datetime import timedelta
    claimed = set()
    owner = concierge.setting(c, 'owner')
    group = __import__('line_delivery').TARGET
    state_key = 'inventory_mention_bulk:' + MENTION_DAY
    for event in events:
        src, msg = event.get('source', {}), event.get('message', {})
        if not (owner and src.get('type') == 'group' and src.get('groupId') == group
                and src.get('userId') == owner and msg.get('type') == 'text'):
            continue
        text = msg.get('text', '').strip()
        explicit = next(((name, key) for name, key in MENTION_STAFF
                         if text.startswith('メンション登録 ' + name)), None)
        timestamp = event.get('timestamp')
        event_day = (datetime.fromtimestamp(timestamp / 1000, timezone(timedelta(hours=9))).date().isoformat()
                     if isinstance(timestamp, (int, float)) else '')
        completed = json.loads(concierge.setting(c, state_key, '[]'))
        mentions = msg.get('mention', {}).get('mentionees', [])
        ordered = sorted(mentions, key=lambda m: m.get('index', 0))
        if not explicit and not (event_day == MENTION_DAY and len(completed) < len(MENTION_STAFF) and mentions):
            continue
        eid = event['webhookEventId']
        claimed.add(eid)
        if not c.execute('INSERT OR IGNORE INTO supply_commands VALUES(?,?)', (eid, time.time())).rowcount:
            continue
        people = [m.get('userId') for m in ordered if m.get('type') == 'user' and not m.get('isSelf')]
        count = 1 if explicit else len(MENTION_STAFF) - len(completed)
        valid = (people and len(people) <= count and len(people) == len(mentions)
                 and len(set(people)) == len(people)
                 and all(re.fullmatch(r'U[0-9a-fA-F]{32}', uid or '') for uid in people)
                 and (bool(explicit) or not set(people).intersection(completed)))
        if valid:
            try:
                for uid in people:
                    __import__('line_delivery').api('group/' + group + '/member/' + uid)
            except Exception:
                valid = False
        if valid:
            targets = [explicit] if explicit else MENTION_STAFF[len(completed):len(completed) + len(people)]
            for (name, key), uid in zip(targets, people):
                concierge.put(c, 'inventory_mention_' + key, uid)
            concierge.put(c, 'inventory_mention_group', group)
            if not explicit:
                completed.extend(people)
                concierge.put(c, state_key, json.dumps(completed))
            answer = 'メンション登録済み：' + '、'.join(name for name, _ in targets) + '。'
            if not explicit:
                answer += ('4名全員の登録が完了しました。' if len(completed) == 4
                           else '次は' + MENTION_STAFF[len(completed)][0] + 'を@メンションしてください。')
        else:
            answer = '登録できませんでした。対象者をLINEの候補から@選択してください。@All、重複、名前の文字入力では登録しません。順番は進めていません。'
        supplies.queue(c, 'mention-bind:' + eid, group, [{'type': 'text', 'text': answer}])
    return claimed


def inventory_mention(c, text):
    """Render real mentions only for identities explicitly bound by the owner."""
    import re
    if concierge.setting(c, 'inventory_mention_group') != __import__('line_delivery').TARGET:
        return {'type': 'text', 'text': text}
    escaped = text.replace('{', '{{').replace('}', '}}')
    substitutions = {}
    for name, key in MENTION_STAFF:
        uid = concierge.setting(c, 'inventory_mention_' + key)
        if name in escaped and re.fullmatch(r'U[0-9a-fA-F]{32}', uid):
            escaped = escaped.replace(name, '{' + key + '}')
            substitutions[key] = {'type': 'mention', 'mentionee': {'type': 'user', 'userId': uid}}
    return ({'type': 'textV2', 'text': escaped, 'substitution': substitutions}
            if substitutions else {'type': 'text', 'text': text})
