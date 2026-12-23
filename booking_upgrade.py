"""Staff-only transfers and opt-in vacancy alerts. No payment provider calls."""
from datetime import date, timedelta
import re

SEATS = {'COUNTER':'本店 カウンター', 'PRIVATE1':'別邸 個室①', 'PRIVATE2':'別邸 個室②',
         'PRIVATE3':'別邸 個室③', 'TABLE_A':'別邸 テーブルA', 'TABLE_B':'別邸 テーブルB',
         'PRIVATE12':'別邸 個室①＋②'}


def schema(c):
    wait_schema(c)
    c.execute("""CREATE TABLE IF NOT EXISTS checkout_steps(
        reservation_id INTEGER, event TEXT, PRIMARY KEY(reservation_id,event))""")
    c.execute("""CREATE TABLE IF NOT EXISTS staff_transfers(
        id INTEGER PRIMARY KEY, reservation_id INTEGER, changed_at TEXT,
        operator TEXT, old_slot TEXT, new_slot TEXT, notify INTEGER)""")


def transfer(app, c, rid, data):
    """Runs inside the handler's BEGIN IMMEDIATE, with atomic notice enqueue."""
    r = c.execute('SELECT * FROM reservations WHERE id=?', (rid,)).fetchone()
    if (not r or r['status'] != 'CONFIRMED' or r['counter_charter'] or r['vip_through']
            or r['special_meal_count'] is not None or r['duration_minutes'] != 150
            or r['seating_area'] not in ('COUNTER', *app.ROOMS)):
        raise ValueError('通常の確定予約（150分）のみ変更できます')
    if any(k not in data or r[k] != data[k] for k in
           ('updated_at','visit_at','seating_area','party_size','private3_table','amount')):
        raise ValueError('変更があります。再読み込みしてください')
    staff = str(data.get('operator') or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9ぁ-んァ-ヶ一-龥々＿_ー-]{1,24}', staff) or type(data.get('notify')) is not bool:
        raise ValueError('担当者名と通知設定を確認してください')
    dest = str(data.get('destination'))
    clock = str(data.get('clock'))
    day = date.fromisoformat(str(data.get('day')))
    original = date.fromisoformat(r['visit_at'][:10])
    if (day.year != original.year or dest not in SEATS or not app.staff_slot_allowed(day, clock)
            or app.bookable_course_key(day) != app.bookable_course_key(original)):
        raise ValueError('同一コース期間内の未来の枠を選択してください')
    if (app.customer_party.open_balance(c,rid) or app.reservation_changes.summary(c,rid)['additional_unpaid']
            or (r['source']==app.web_checkout.SOURCE and not c.execute(
                "SELECT 1 FROM web_checkouts WHERE reservation_id=? AND state='PAID'",(rid,)).fetchone())):
        raise ValueError('決済・差額の確認が必要です')
    visit = day.isoformat()+'T'+clock
    start = app.parse_dt(visit)
    n = r['party_size']
    for peer in c.execute("""SELECT * FROM reservations WHERE id<>? AND substr(visit_at,1,10)=?
            AND status IN (?,?,?,?) AND (customer_id=? OR (email<>'' AND lower(email)=lower(?))
            OR (phone<>'' AND phone=?))""", (rid,day.isoformat(),*app.ACTIVE_STATUSES,r['customer_id'],r['email'],r['phone'])):
        other, duration = app.private_reservation_window(peer)
        if start < other+timedelta(minutes=duration) and other < start+timedelta(minutes=150):
            raise ValueError('同じお客様の予約と重なります')
    table = app.TABLE_SEATS.get(dest)
    linked = dest=='PRIVATE12'
    area = 'PRIVATE1' if linked else 'PRIVATE3' if table else dest
    if linked and not 5 <= n <= 8:
        raise ValueError('連結席は5〜8名です')
    rnd = (1 if clock=='18:00' else 2) if area=='COUNTER' else None
    if (visit,area,table)==(r['visit_at'],r['seating_area'],r['private3_table']):
        raise ValueError('変更先を選んでください')
    for seat in (('PRIVATE1','PRIVATE2') if linked else (area,)):
        ok, reason = app.availability_check(c,seat,visit,4 if linked else n,rnd,150,
            exclude_id=rid if rnd else None,exclude_ids=(rid,),special_slot=not rnd,
            restore_existing=True,private3_table=table,allow_room_exception=True)
        if not ok:
            raise ValueError(reason)
    old = ('PRIVATE12' if r['seating_area']=='PRIVATE1' and n>=5 else
           {1:'TABLE_A',2:'TABLE_B'}.get(r['private3_table'],r['seating_area']))
    stamp = app.now_iso()
    notices = []
    if data['notify']:
        notices = app.queue_time_notice(c,r,visit)
        if not notices:
            raise ValueError('通知先がありません')
        en = r['booking_language']=='en'
        place = (('Main counter' if rnd else 'Annex, 3-8-7 Nishitenma') if en else
                 SEATS[dest]+('' if rnd else '（西天満3-8-7）'))
        msg = ('Your updated reservation (Japan time)' if en else 'ご予約内容を変更いたしました。')
        body = f"西天満つきや / Tsukiya\n{msg}\n{visit.replace('T',' ')}\n{place}\n{n} "+('guests' if en else '名様')
        c.executemany('UPDATE time_change_notices SET subject=?,body=? WHERE id=?',
            [('Tsukiya | Reservation update' if en else '西天満つきや｜ご予約変更',body,i) for i in notices])
    c.execute('UPDATE reservations SET visit_at=?,seating_area=?,private3_table=?,counter_round=?,updated_at=? WHERE id=?',
              (visit,area,table,rnd,stamp,rid))
    c.execute('INSERT INTO staff_transfers(reservation_id,changed_at,operator,old_slot,new_slot,notify) VALUES(?,?,?,?,?,?)',
              (rid,stamp,staff,r['visit_at']+' '+SEATS[old],visit+' '+SEATS[dest],data['notify']))
    result = {'ok':True,'visit_at':visit}
    if notices:
        result['notice_ids']=notices
    return result


def signal(app, sid, data):
    event = data.get('event')
    if event not in ('sdk','verification','interrupted','resumed','retry','connection'):
        raise ValueError()
    c = app.con()
    try:
        with c:
            s = app.web_checkout.get_session(c,sid,data.get('checkout_secret'))
            c.execute('INSERT OR IGNORE INTO checkout_steps VALUES(?,?)',(s['reservation_id'],event))
        return {'ok':True}
    finally:
        c.close()


import time
import secrets
import hashlib
import smtplib
import ssl
from contextlib import closing
from email.message import EmailMessage
from urllib.parse import urlencode


def wait_schema(c):
    c.execute("""CREATE TABLE IF NOT EXISTS vacancy_queue(
        id INTEGER PRIMARY KEY, day TEXT, clock TEXT, area TEXT, party INTEGER,
        email TEXT, lang TEXT, challenge TEXT UNIQUE, proof TEXT, created REAL, attempts INTEGER DEFAULT 0,
        state TEXT, joined REAL, sent REAL)""")
    c.execute('CREATE INDEX IF NOT EXISTS vacancy_order ON vacancy_queue(state,joined)')


def vacancy(app,c,day,clock,area,n):
    if not app.public_slot_allowed(day,clock) or day > app.datetime.now(app.timezone(app.timedelta(hours=9))).date()+timedelta(days=365):
        raise ValueError('Web受付期間外です / Outside booking window')
    if area=='COUNTER':
        if (app.booking_policy.main_restaurant_closure_reason(day,area) or
            (date(2026,11,24)<=day<=date(2027,3,20) and clock=='20:30')):
            raise ValueError('本店の受付停止枠です / Main dining room closed')
        choices=['COUNTER']
    elif area=='PRIVATE':
        choices=[k for k in (*app.ROOMS,*app.TABLE_SEATS) if app.web_party_allowed(day,k,n)]
    else:
        choices=[]
    if not choices:
        raise ValueError('対応する席がありません / No eligible seating')
    for key in choices:
        room='PRIVATE3' if key in app.TABLE_SEATS else key
        rnd=(1 if clock=='18:00' else 2) if room=='COUNTER' else None
        if app.availability_check(c,room,day.isoformat()+'T'+clock,n,rnd,150,
                                  private3_table=app.TABLE_SEATS.get(key))[0]:
            return key
    return None


def mail(app,email,subject,body):
    msg=EmailMessage()
    msg['From'],msg['To'],msg['Subject']=app.mail_sender(),email,subject
    msg.set_content(body)
    with smtplib.SMTP(app.SMTP_HOST,app.SMTP_PORT,timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(app.SMTP_USER,app.SMTP_PASS)
        smtp.send_message(msg)


def wait(app,x):
    now=time.time()
    with closing(app.con()) as c:
        with c:
            c.execute('BEGIN IMMEDIATE')
            if 'challenge' in x:
                row=c.execute("SELECT * FROM vacancy_queue WHERE challenge=? AND state='verify' AND created>? AND attempts<5",
                              (str(x['challenge']),now-600)).fetchone()
                if not row:
                    raise ValueError('確認コードの期限切れ / Code expired')
                proof=hashlib.sha256((row['challenge']+str(x.get('code'))).encode()).hexdigest()
                if not secrets.compare_digest(proof,row['proof']):
                    c.execute('UPDATE vacancy_queue SET attempts=attempts+1 WHERE id=?',(row['id'],))
                    c.commit()
                    raise ValueError('確認コードが違います / Incorrect code')
                c.execute("UPDATE vacancy_queue SET state='waiting',joined=?,proof=NULL WHERE id=?",(now,row['id']))
                return {'ok':True}
            email=str(x.get('email','')).strip().lower()
            day=date.fromisoformat(str(x.get('day')))
            clock,area,n=x.get('clock'),x.get('area'),x.get('party')
            if (x.get('consent') is not True or type(n)!=int or not 2<=n<=8 or
                len(email)>254 or not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+[.][a-z]{2,63}",email)):
                raise ValueError('入力内容をご確認ください / Check your details')
            if vacancy(app,c,day,clock,area,n):
                raise ValueError('空席があります。カレンダーからご予約ください / Seats available. Please book directly.')
            if (c.execute('SELECT count(*) FROM vacancy_queue WHERE created>?',(now-3600,)).fetchone()[0]>=60
                or c.execute('SELECT count(*) FROM vacancy_queue WHERE email=? AND created>?',(email,now-3600)).fetchone()[0]>=4
                or c.execute("""SELECT 1 FROM vacancy_queue WHERE email=? AND
                    (created>? OR (day=? AND clock=? AND area=? AND state IN ('waiting','sending','sent')))""",
                    (email,now-60,day.isoformat(),clock,area)).fetchone()):
                raise ValueError('登録済み、または時間をおいて再試行してください / Already registered or try later')
            challenge=secrets.token_urlsafe(24)
            code=f'{secrets.randbelow(1000000):06d}'
            proof=hashlib.sha256((challenge+code).encode()).hexdigest()
            lang='en' if x.get('lang')=='en' else 'ja'
            c.execute("""INSERT INTO vacancy_queue(day,clock,area,party,email,lang,challenge,proof,created,state)
                VALUES(?,?,?,?,?,?,?,?,?,'verify')""",(day.isoformat(),clock,area,n,email,lang,challenge,proof,now))
        try:
            mail(app,email,'西天満つきや | Waitlist',f'空席案内 確認コード / Verification code (10 min)  {code}\n{day} {clock} JST')
        except Exception:
            with c:
                c.execute("UPDATE vacancy_queue SET state='verify', proof=NULL WHERE challenge=?",(challenge,))
            raise RuntimeError('Verification unavailable') from None
        return {'challenge':challenge}


def handle_wait(h,app):
    if (not app.APP_BASE_URL or h.headers.get('Origin')!=app.APP_BASE_URL or
        h.headers.get_content_type()!='application/json' or int(h.headers.get('Content-Length','0'))>1500):
        return h.send_json({'error':'Invalid input'},403)
    try:
        data=h.read_json()
        if not isinstance(data,dict):
            raise ValueError()
        result=wait(app,data)
    except ValueError as e:
        return h.send_json({'error':str(e) if ' / ' in str(e) else '入力を確認してください / Invalid input'},400)
    except Exception:
        return h.send_json({'error':'現在ご利用いただけません / Unavailable'},503)
    return h.send_json(result,200,{'Cache-Control':'no-store'})


def offer(app):
    """At most one email per slot per 15 min. No priority hold or charge."""
    now=time.time()
    with closing(app.con()) as c:
        with c:
            c.execute('BEGIN IMMEDIATE')
            cutoff=(app.datetime.now(app.timezone(app.timedelta(hours=9))).date()+timedelta(days=2)).isoformat()
            c.execute("DELETE FROM vacancy_queue WHERE day<? OR (state='verify' AND created<?)",(cutoff,now-3600))
            rows=c.execute("""SELECT * FROM vacancy_queue q WHERE state='waiting' AND NOT EXISTS
              (SELECT 1 FROM vacancy_queue s WHERE s.day=q.day AND s.clock=q.clock AND s.area=q.area
              AND s.sent>?) ORDER BY joined,id""",(now-900,)).fetchall()
            for r in rows:
                try:
                    key=vacancy(app,c,date.fromisoformat(r['day']),r['clock'],r['area'],r['party'])
                except ValueError:
                    continue
                if key:
                    c.execute("UPDATE vacancy_queue SET state='sending',sent=? WHERE id=?",(now,r['id']))
                    break
            else:
                return False
        link=app.APP_BASE_URL+'/book?'+urlencode(dict(date=r['day'],time=r['clock'],party_size=r['party'],area=key,lang=r['lang']))
        details=f"{r['day']} {r['clock']} JST · {r['party']}" + (' guests' if r['lang']=='en' else '名')
        if r['lang']=='en':
            body=f"Seats available · {details}\nSeats are not held. Please check availability and complete payment.\n{link}"
        else:
            body=f"空席が出ました。{details} {SEATS[key]}\nお席の確保はしておりません。空席をご確認のうえ、ご予約と決済をお願いいたします。\n{link}"
        state='review'
        try:
            mail(app,r['email'],'西天満つきや｜空席のご案内 / Availability',body)
            state='sent'
        finally:
            with c:
                c.execute('UPDATE vacancy_queue SET state=? WHERE id=?',(state,r['id']))
        return True


def vacancy_loop(app):
    while True:
        time.sleep(300)
        try:
            offer(app)
        except Exception:
            print('Vacancy check needs review',flush=True)
