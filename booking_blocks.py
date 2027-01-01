"""Manual customer booking restrictions, checked before any reservation side effect."""
import json
import hashlib
import secrets
import ipaddress
import re
import unicodedata
from datetime import datetime, timezone, timedelta

PUBLIC_MESSAGE = '現在お客様のご予約はお取りできません。'


class BookingBlocked(ValueError):
    pass


def schema(c):
    # Do not use executescript: callers may already hold a booking transaction.
    c.execute('''CREATE TABLE IF NOT EXISTS customer_booking_blocks(
        customer_id INTEGER PRIMARY KEY, active INTEGER NOT NULL DEFAULT 0,
        reason TEXT NOT NULL DEFAULT '', identifiers TEXT NOT NULL DEFAULT '[]',
        version INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS customer_booking_block_audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER NOT NULL,
        active INTEGER NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL,
        created_at TEXT NOT NULL)''')


    c.execute("""CREATE TABLE IF NOT EXISTS booking_attempts(
        id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, created_at TEXT NOT NULL,
        name TEXT, phone TEXT, email TEXT, visit_at TEXT, area TEXT, party INTEGER,
        matched TEXT, browser TEXT, network TEXT, submission TEXT, reservation_id INTEGER, review TEXT DEFAULT '', notified INTEGER DEFAULT 0)""")
    c.execute("CREATE INDEX IF NOT EXISTS attempts_owner ON booking_attempts(customer_id,id)")
    c.execute("CREATE INDEX IF NOT EXISTS attempts_age ON booking_attempts(created_at)")


def phone_key(value):
    digits = re.sub(r'[^0-9]', '', unicodedata.normalize('NFKC', str(value or '')))
    if digits.startswith('0081'):
        digits = '0' + digits[4:]
    elif digits.startswith('81') and len(digits) in (11, 12):
        digits = '0' + digits[2:]
    return digits if 9 <= len(digits) <= 15 else ''


def keys(phone='', email=''):
    result = set()
    number = phone_key(phone)
    address = unicodedata.normalize('NFKC', str(email or '')).strip().casefold()
    if number:
        result.add('phone:' + number)
    if re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', address):
        result.add('email:' + address)
    return result


def state(c, customer_id):
    row = c.execute('SELECT * FROM customer_booking_blocks WHERE customer_id=?', (customer_id,)).fetchone()
    result = {'active': False, 'reason': '', 'version': 0, 'updated_at': '', 'identifier_count': 0}
    if row:
        result.update(active=bool(row['active']), reason=row['reason'], version=row['version'],
                      updated_at=row['updated_at'], identifier_count=len(json.loads(row['identifiers'])))
    result['history'] = [dict(r) for r in c.execute('''SELECT active,reason,actor,created_at
        FROM customer_booking_block_audit WHERE customer_id=? ORDER BY id DESC LIMIT 30''', (customer_id,))]
    return result


def annotate(c, rows):
    flags = {r['customer_id']: bool(r['active']) for r in c.execute('SELECT customer_id,active FROM customer_booking_blocks')}
    suspects = {a[0]:a[1] for a in c.execute("""SELECT r.customer_id,a.customer_id FROM booking_attempts a
        JOIN reservations r ON r.id=a.reservation_id JOIN customer_booking_blocks b ON b.customer_id=a.customer_id
        WHERE a.review='pending' AND b.active=1 AND r.customer_id!=a.customer_id ORDER BY a.id""")}
    for row in rows:
        row['suspect_owner'] = suspects.get(row['id'])
        row['booking_blocked'] = flags.get(row['id'], False)
    return rows


def retain_contacts(c, customer):
    """Keep restricted contacts even when staff subsequently edits the profile."""
    block = c.execute('SELECT * FROM customer_booking_blocks WHERE customer_id=?', (customer['id'],)).fetchone()
    if block and block['active']:
        identifiers = set(json.loads(block['identifiers'])) | keys(customer['phone'], customer['email'])
        c.execute('UPDATE customer_booking_blocks SET identifiers=? WHERE customer_id=?',
                  (json.dumps(sorted(identifiers)), customer['id']))


def set_state(c, customer_id, data):
    if not isinstance(data, dict) or set(data) != {'active', 'reason', 'version'}:
        raise ValueError('入力内容を確認してください')
    if type(data['active']) is not bool or type(data['version']) is not int or data['version'] < 0:
        raise ValueError('予約拒否の設定を確認してください')
    reason = data['reason']
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise ValueError('登録・解除の理由を1〜1,000文字で入力してください')
    customer = c.execute('SELECT * FROM customers WHERE id=?', (customer_id,)).fetchone()
    if not customer:
        raise ValueError('顧客が見つかりません')
    before = c.execute('SELECT * FROM customer_booking_blocks WHERE customer_id=?', (customer_id,)).fetchone()
    version = before['version'] if before else 0
    if version != data['version']:
        raise ValueError('別の操作で更新されています。顧客情報を開き直してください')
    identifiers = set(json.loads(before['identifiers'])) if before else set()
    identifiers.update(keys(customer['phone'], customer['email']))
    for row in c.execute('SELECT phone,email FROM reservations WHERE customer_id=?', (customer_id,)):
        identifiers.update(keys(row['phone'], row['email']))
    now = datetime.now(timezone.utc).isoformat()
    c.execute('''INSERT INTO customer_booking_blocks(customer_id,active,reason,identifiers,version,updated_at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(customer_id) DO UPDATE SET active=excluded.active,
        reason=excluded.reason,identifiers=excluded.identifiers,version=excluded.version,updated_at=excluded.updated_at''',
        (customer_id, int(data['active']), reason.strip(), json.dumps(sorted(identifiers)), version + 1, now))
    c.execute('''INSERT INTO customer_booking_block_audit(customer_id,active,reason,actor,created_at)
        VALUES(?,?,?,?,?)''', (customer_id, int(data['active']), reason.strip(), '管理画面', now))
    return state(c, customer_id)


def ensure_allowed(c, phone='', email='', customer_id=None, staff=False):
    incoming = keys(phone, email)
    for block in c.execute('''SELECT b.*,c.phone,c.email FROM customer_booking_blocks b
            JOIN customers c ON c.id=b.customer_id WHERE b.active=1'''):
        identifiers = set(json.loads(block['identifiers'])) | keys(block['phone'], block['email'])
        if (customer_id is not None and block['customer_id'] == customer_id) or incoming & identifiers:
            message = ('予約拒否対象のお客様です。顧客管理で理由を確認してください。'
                       if staff else PUBLIC_MESSAGE)
            error = BookingBlocked(message)
            error.owner = block['customer_id']
            error.matched = '・'.join(label for prefix,label in [('phone:', '電話番号'), ('email:', 'メール')]
                                      if any(k.startswith(prefix) for k in incoming & identifiers))
            raise error

def purge(c):
    c.execute("DELETE FROM booking_attempts WHERE created_at < strftime('%Y-%m-%dT%H:%M:%S','now','-90 days')")


def record(c, error, data, headers, rid=None):
    # Only after an actual contact match. Never use network or cookie for blocking.
    token = re.search(r'(?:^|;\s*)__Host-ts_attempt=([a-f0-9]{32})(?:;|$)', headers.get('Cookie',''))
    browser = token[1] if token else secrets.token_hex(16)
    def tag(s):
        return hashlib.sha256(s.encode()).hexdigest()[:32]
    try:
        addr = ipaddress.ip_address(headers.get('X-Forwarded-For','').split(',')[-1].strip())
        network = str(ipaddress.ip_network((addr,24 if addr.version == 4 else 48),strict=False)) if addr.is_global else ''
    except ValueError:
        network = ''
    fields = [str(data.get(k,'')).strip()[:254] for k in ('guest_name','phone','email','date','time','seating_area','party_size')]
    name,phone,email,day,clock,area,party = fields
    submission = tag(json.dumps([data.get('request_id'),fields]))
    with c:
        c.execute('BEGIN IMMEDIATE')
        if rid is not None:
            if not token or c.execute('SELECT 1 FROM booking_attempts WHERE reservation_id=?',(rid,)).fetchone():
                return {}
            row = c.execute("""SELECT guest_name,phone,email,visit_at,seating_area,party_size FROM reservations
                WHERE id=? AND created_at>=?""",(rid,(datetime.now(timezone.utc)-timedelta(minutes=2)).isoformat())).fetchone()
            if not row:
                return {}
            name,phone,email,visit,area,party = tuple(row)
            candidates = list(c.execute("""SELECT DISTINCT a.customer_id FROM booking_attempts a
                JOIN customer_booking_blocks b ON b.customer_id=a.customer_id WHERE b.active=1
                AND a.browser=? AND a.reservation_id IS NULL AND a.review!='dismissed'
                AND a.created_at>=strftime('%Y-%m-%dT%H:%M:%S','now','-90 days')
                AND NOT EXISTS(SELECT 1 FROM booking_attempts d WHERE d.customer_id=a.customer_id
                    AND d.browser=a.browser AND d.review='dismissed' AND d.id>a.id)""",(tag(browser),)))
            if len(candidates)!=1:
                return {}
            error = BookingBlocked()
            error.owner = candidates[0][0]
            error.matched = '同一ブラウザ'
        else:
            visit = day+' '+clock
        if not c.execute('SELECT 1 FROM customer_booking_blocks WHERE customer_id=? AND active=1',(error.owner,)).fetchone():
            return {}
        if not c.execute("""SELECT 1 FROM booking_attempts WHERE customer_id=? AND submission=?
                AND created_at >= strftime('%Y-%m-%dT%H:%M:%S','now','-60 seconds')""",
                (error.owner,submission)).fetchone():
            c.execute("""INSERT INTO booking_attempts(customer_id,created_at,name,phone,email,visit_at,area,party,
                      matched,browser,network,submission,reservation_id,review) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (error.owner,datetime.now(timezone.utc).isoformat(),name,phone,email,visit,
                       area,party,error.matched,tag(browser),network,submission,rid,'pending' if rid else ''))
    return {'Set-Cookie':'__Host-ts_attempt='+browser+'; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=7776000'}


def attempts(c, owner, before):
    where = "customer_id=? AND created_at >= strftime('%Y-%m-%dT%H:%M:%S','now','-90 days')"
    total = c.execute('SELECT count(*) FROM booking_attempts WHERE '+where,(owner,)).fetchone()[0]
    rows = [dict(r) for r in c.execute("""SELECT id,created_at,name,phone,email,visit_at,area,party,matched,substr(browser,1,10) AS browser,network,review,reservation_id,
            (SELECT customer_id FROM reservations WHERE id=booking_attempts.reservation_id) AS profile
            FROM booking_attempts WHERE """+where+" AND id<? ORDER BY id DESC LIMIT 21",(owner,before))]
    return dict(total=total,rows=rows[:20],more=len(rows)>20)

def notify(c, concierge, base):
    owner = concierge.setting(c,'owner')
    if not concierge.owner_notifications.OWNER_ID.fullmatch(owner or ''):
        return
    for a in c.execute("""SELECT * FROM booking_attempts WHERE notified=0 AND review IN ('','pending')
            AND created_at>=strftime('%Y-%m-%dT%H:%M:%S','now','-24 hours') ORDER BY id LIMIT 20""").fetchall():
        status = ('ブラックリスト該当疑い・要確認（自動拒否なし） 予約 #'+str(a['reservation_id'])
                  if a['reservation_id'] else 'ブラックリスト・Web予約拒否')
        body = f"【{status}】\n顧客ID {a['customer_id']} ／ {a['matched']}一致\n希望 {a['visit_at']}　{a['party']}名\n{base.rstrip('/')}/customers?customer_id={a['customer_id']}&attempts=1"
        concierge.enqueue(c,owner,[concierge.text_message(body,False)],channel='owner',kind='booking-attempt')
        c.execute('UPDATE booking_attempts SET notified=1 WHERE id=?',(a['id'],))


def review(c, owner, data):
    choice = data.get('choice')
    row = c.execute("""SELECT a.*, b.identifiers FROM booking_attempts a JOIN customer_booking_blocks b
        ON b.customer_id=a.customer_id WHERE a.customer_id=? AND a.id=? AND b.active=1
        AND a.review IN ('','pending')""",(owner,int(data['id']))).fetchone()
    if not row or choice not in ('confirmed','dismissed'):
        raise ValueError('履歴を開き直してください')
    if choice=='confirmed':
        ids = set(json.loads(row['identifiers'])) | keys(row['phone'],row['email'])
        now = datetime.now(timezone.utc).isoformat()
        c.execute('UPDATE customer_booking_blocks SET identifiers=?,version=version+1,updated_at=? WHERE customer_id=?',
                  (json.dumps(sorted(ids)),now,owner))
        c.execute('INSERT INTO customer_booking_block_audit(customer_id,active,reason,actor,created_at) VALUES(?,1,?,?,?)',
                  (owner,'本人確認済み・予約試行 #'+str(row['id'])+' の連絡先を追加','管理画面',now))
    c.execute('UPDATE booking_attempts SET review=? WHERE id=?',(choice,row['id']))


def duplicate_groups(rows):
    contacts={}
    for row in rows:
        for key in keys(row['phone'],row['email']):
            if key.startswith('phone:') and len(set(key[6:]))==1:
                continue
            contacts.setdefault(key,[]).append(row['id'])
    return {k:sorted(v) for k,v in contacts.items() if len(v)>1}


def duplicate_labels(rows):
    labels={}
    for key,ids in duplicate_groups(rows).items():
        labels.setdefault(tuple(ids),[]).append(key.split(':',1)[0])
    by_id={r['id']:r for r in rows}
    for ids,fields in labels.items():
        by_id[ids[0]].setdefault('duplicate_groups',[]).append({'ids':list(ids),'fields':sorted(fields)})


def duplicate_day(now):
    local=now.astimezone(timezone(timedelta(hours=9)))
    return local.date().isoformat() if local.hour>=12 else None


def notify_duplicates(c,bot,base,day):
    import hashlib,json
    owner=bot.setting(c,'owner')
    if not bot.owner_notifications.OWNER_ID.fullmatch(owner or ''):
        return
    c.execute('BEGIN IMMEDIATE')
    with c:
        c.execute("""CREATE TABLE IF NOT EXISTS customer_duplicate_alerts(
            fingerprint TEXT PRIMARY KEY, members TEXT NOT NULL, delivery TEXT NOT NULL)""")
        c.execute("CREATE TABLE IF NOT EXISTS duplicate_daily_check(id INTEGER PRIMARY KEY, day TEXT NOT NULL)")
        prior=c.execute("SELECT day FROM duplicate_daily_check WHERE id=1").fetchone()
        if not day or (prior and prior[0]>=day):return
        if not prior:
            # Preserve the most recent notification day across the schedule migration.
            sent=c.execute("""SELECT date(MAX(created),'unixepoch','+9 hours')
                              FROM concierge_outbox WHERE kind='customer-duplicates'""").fetchone()
            if sent and sent[0]==day:
                c.execute("INSERT INTO duplicate_daily_check VALUES(1,?)",(day,))
                return
        c.execute("INSERT OR REPLACE INTO duplicate_daily_check VALUES(1,?)",(day,))
        old={r[0]:(json.loads(r[1]),r[2]) for r in c.execute(
            'SELECT fingerprint,members,delivery FROM customer_duplicate_alerts')}
        groups=duplicate_groups(c.execute('SELECT id,phone,email FROM customers'))
        changed={}
        current={}
        for key,ids in groups.items():
            stamp=hashlib.sha256(key.encode()).hexdigest()
            current[stamp]=ids
            previous,delivery=old.get(stamp,([],None))
            if not set(ids).issubset(previous):
                changed.setdefault(tuple(ids),set()).add('電話番号' if key.startswith('phone:') else 'メールアドレス')
            elif ids!=previous:
                c.execute('UPDATE customer_duplicate_alerts SET members=? WHERE fingerprint=?',(json.dumps(ids),stamp))
        for stamp in old.keys()-current.keys():
            c.execute('DELETE FROM customer_duplicate_alerts WHERE fingerprint=?',(stamp,))
        if not changed:return
        lines=['【顧客台帳・重複候補】',f'新たに連絡先が一致した組み合わせが{len(changed)}組あります。']
        for ids,fields in list(changed.items())[:8]:
            lines.append('・'+'／'.join(sorted(fields))+'一致　'+'、'.join('#'+str(i) for i in ids[:5])+(' ほか' if len(ids)>5 else ''))
        if len(changed)>8:lines.append(f'ほか{len(changed)-8}組')
        lines.extend(['共有連絡先の可能性があります。統合前にご確認ください。',
                      (base or 'https://tsukiya-reservation.onrender.com').rstrip('/')+'/customers#duplicates'])
        out=bot.enqueue(c,owner,[bot.text_message('\n'.join(lines),False)],channel='owner',kind='customer-duplicates')
        for stamp,ids in current.items():
            if not set(ids).issubset(old.get(stamp,([],None))[0]):
                c.execute('INSERT OR REPLACE INTO customer_duplicate_alerts VALUES(?,?,?)',(stamp,json.dumps(ids),out))
    return out,len(changed)
