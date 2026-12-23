"""Guest club. Only the phone verified by the server can read or edit its bookings."""
import hashlib, hmac, json, os, re, secrets, time, urllib.request, uuid, logging
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import guest_line as gl

JST=timezone(timedelta(hours=9))
UNIT=132000
RANKS=[0,1,3,5,10]
EXEMPT_RANK=3  # 本指名会員以上
URL='https://tsukiya-reservation.onrender.com/guest'
def now(): return datetime.now(JST).replace(tzinfo=None)
def digest(x): return hashlib.sha256(x.encode()).hexdigest()
GUIDE="""【ご予約】
ご利用開始時は、本日から2週間先（14日先）まで、同時に1件ご予約いただけます。

【ランクアップ】
ご来店実績とご利用金額に応じてランクが上がります。1回のご来店でも複数回分として反映される場合があります。次のランクまでの目安は「会員情報」でご確認ください。
＊あなたは今、「細客」ランクです。

【キャンセルと降格】
キャンセル1回につき1段階下がります。
ご来店日の3日前から、キャンセル料を100％申し受けます。

【ご利用停止】
無断キャンセル1回、またはご来店日の3日前から当日までの直前キャンセルが累計2回に達すると、「痛客」として「出禁」(ご利用停止)となります。"""
WELCOME="まいどおおきに。\n西天満つきやの同伴予約をご利用いただけるようになりました。"

def member_guide(m):
    if gl.rank(m)==5:
        return '【極太客】\n予約可能期間と同時予約件数に上限はございません。同日複数件・当日のご予約も、空席がある限り開始時刻まで承ります。\n\n【キャンセルと降格】'+GUIDE.split('【キャンセルと降格】')[1]
    if gl.rank(m)==4:
        return GUIDE.replace('2週間先（14日先）','60日先').replace('同時に1件','同時に5件').replace('「細客」','「太客会員」').replace('次のランクまでの目安は「会員情報」でご確認ください。','')
    rank=gl.rank(m)
    days,limit=BENEFITS[rank]
    return GUIDE.replace('「細客」', '「'+gl.RANK[rank]+'」').replace('2週間先（14日先）',f'{days}日先').replace('同時に1件',f'同時に{limit}件')

def welcome_line(c,p):
    row=get(c,"""SELECT m.guest_uid,m.credit,m.premium FROM gc_member m JOIN gc_welcome w ON m.phone=w.phone
                WHERE m.phone=? AND m.approval='approved' AND w.queued=0 AND m.guest_uid IS NOT NULL""",p)
    if not row:return
    msg=gl.message(WELCOME+'\n\n'+member_guide(row),[gl.uri('ご予約へ',URL+'#new'),gl.uri('会員情報を見る',URL+'#profile')],'ご利用開始のご案内')
    gl.queue(c,row[0],msg,time.time()+86400)
    c.execute('UPDATE gc_welcome SET queued=1 WHERE phone=?',(p,))

def schema(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS gc_identity(phone TEXT PRIMARY KEY,legal_name TEXT NOT NULL,kana TEXT NOT NULL,area TEXT NOT NULL,agreed REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS gc_link(owner TEXT PRIMARY KEY,code TEXT UNIQUE NOT NULL);
    CREATE TABLE IF NOT EXISTS gc_origin(phone TEXT PRIMARY KEY,source TEXT NOT NULL,owner TEXT);
    CREATE TABLE IF NOT EXISTS gc_application(
      phone TEXT PRIMARY KEY,area TEXT NOT NULL,instagram TEXT NOT NULL,notice TEXT DEFAULT '',attempt REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS gc_application_alert(phone TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS gc_reviews(phone TEXT PRIMARY KEY,k TEXT UNIQUE,sent INTEGER DEFAULT 0,due REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS gc_welcome(phone TEXT PRIMARY KEY,seen INTEGER DEFAULT 0,queued INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS gc_member(phone TEXT PRIMARY KEY,shop TEXT,nickname TEXT,referrer TEXT,uid TEXT UNIQUE,
      visits INTEGER DEFAULT 0,credit INTEGER DEFAULT 0,sales INTEGER DEFAULT 0,late INTEGER DEFAULT 0,
      absent INTEGER DEFAULT 0,last REAL DEFAULT 0,vip INTEGER DEFAULT 0,joined REAL);
    CREATE TABLE IF NOT EXISTS gc_booking(rid INTEGER PRIMARY KEY,phone TEXT,companion TEXT,dislike TEXT,allergy TEXT,
      result TEXT DEFAULT '',settled INTEGER,created REAL);
    CREATE INDEX IF NOT EXISTS gc_phone ON gc_booking(phone,result);
    CREATE TABLE IF NOT EXISTS gc_token(id TEXT PRIMARY KEY,kind TEXT,value TEXT,expires REAL,tries INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS gc_limits(k TEXT,t REAL);
    CREATE INDEX IF NOT EXISTS gc_time ON gc_limits(t);
    CREATE TABLE IF NOT EXISTS gc_notices(rid INTEGER,tag TEXT,delivery TEXT UNIQUE,expires REAL,PRIMARY KEY(rid,tag));
    """)
    if 'premium' not in {r[1] for r in c.execute('PRAGMA table_info(gc_member)')}:
        with c:
            c.execute('BEGIN IMMEDIATE')
            if 'premium' not in {r[1] for r in c.execute('PRAGMA table_info(gc_member)')}:
                c.execute('ALTER TABLE gc_member ADD COLUMN premium INTEGER NOT NULL DEFAULT 0')
    if 'approval' not in {r[1] for r in c.execute('PRAGMA table_info(gc_member)')}:
        with c:
            c.execute("ALTER TABLE gc_member ADD COLUMN approval TEXT NOT NULL DEFAULT 'approved'")
    if 'quota_exempt' not in {r[1] for r in c.execute('PRAGMA table_info(gc_booking)')}:
        with c:
            c.execute('BEGIN IMMEDIATE')
            if 'quota_exempt' not in {r[1] for r in c.execute('PRAGMA table_info(gc_booking)')}:
                c.execute('ALTER TABLE gc_booking ADD COLUMN quota_exempt INTEGER NOT NULL DEFAULT 0')
                c.execute("UPDATE gc_booking SET quota_exempt=1 WHERE result='' AND phone IN (SELECT phone FROM gc_member WHERE credit>=?)",(RANKS[EXEMPT_RANK]*UNIT,))
def init(app):
    with closing(app.con()) as c:
        schema(c)
        gl.schema(c)
def get(c,sql,*p):return c.execute(sql,p).fetchone()
def check(ok,msg='入力内容をご確認ください。'):
    if not ok: raise ValueError(msg)
def clean(v,n,required=True):
    check(isinstance(v,str) and len(v)<=n and not re.search(r'[<>\x00-\x1f]',v))
    check(not required or v.strip())
    return v.strip()
def phone(v):
    p=clean(v,16).replace('-','')
    check(re.fullmatch('0[789]0[0-9]{8}',p),'携帯電話番号をご確認ください。')
    return p
def token(c,kind,value,ttl):
    key=secrets.token_urlsafe(32)
    c.execute('INSERT INTO gc_token VALUES(?,?,?,?,0)',(digest(key),kind,value,time.time()+ttl))
    return key
def lookup(c,kind,key):
    return get(c,'SELECT * FROM gc_token WHERE kind=? AND id=? AND expires>?',kind,digest(key),time.time())
def throttle(c,keys):
    t=time.time()
    c.execute('DELETE FROM gc_limits WHERE t<?',(t-86400,))
    for key,period,n in keys:
        check(get(c,'SELECT COUNT(*) FROM gc_limits WHERE k=? AND t>?',key,t-period)[0]<n,'送信回数の上限です。時間をおいてお試しください。')
    c.executemany('INSERT INTO gc_limits VALUES(?,?)',[(key,t) for key,_,_ in keys])
def line_ready(c):return gl.ready(c)
def line_id():return gl.identity()['basicId']
BENEFITS=((14,1),(21,2),(30,3),(45,4),(60,5),(None,None))

def promotion(c,m):
    if not m['guest_uid'] or blocked(m):return
    fresh=get(c,'SELECT credit,premium FROM gc_member WHERE phone=?',m['phone'])
    i=gl.rank(fresh)
    if i<=gl.rank(m):return
    name=gl.RANK[i]
    days,limit=BENEFITS[i]
    body=f"""本日はご来店ありがとうございました。
本日のご来店により、{name}にランクアップいたしました。

【{name}の特典】
＊本日から{days}日先までご予約いただけます。
＊同時に{limit}件までご予約いただけます（同じ日のお席は1件まで）。"""
    if name=="本指名会員":body+="\n＊優先同伴ご予約枠が適用されます。"
    elif name=="太客会員":body+="\n＊最優先同伴ご予約枠が適用されます。"
    gl.queue(c,m['guest_uid'],gl.message(body,[gl.uri('ご予約へ',URL+'#new'),gl.uri('会員情報を見る',URL+'#profile')],'ランクアップのお知らせ'),time.time()+86400)

def actives(c,p):
    return c.execute("""SELECT r.*,b.phone AS owner,b.companion,b.dislike,b.allergy,b.created AS booked
      FROM gc_booking b JOIN reservations r ON r.id=b.rid WHERE b.phone=? AND b.result='' AND r.status='CONFIRMED'
      ORDER BY r.visit_at ASC,r.id""",(p,)).fetchall()
def active(c,p,rid=None):
    return next((r for r in actives(c,p) if rid is None or r['id']==rid),None)
def eligible(m):
    return m['visits']>=10 and m['sales']>=1300000 and m['last']<time.time()-365*86400 and not blocked(m)
def blocked(m):return m['late']>=2 or m['absent']
def referral(c,m):
    if not m or m['approval']!='approved' or blocked(m):return ''
    p=m['phone']
    row=get(c,'SELECT code FROM gc_link WHERE owner=?',p)
    if not row:
        c.execute('INSERT OR IGNORE INTO gc_link VALUES(?,?)',(p,secrets.token_urlsafe(24)))
        row=get(c,'SELECT code FROM gc_link WHERE owner=?',p)
    return URL+'/apply#ref='+row[0]

def info(c,p,focus=None):
    m=get(c,'SELECT * FROM gc_member WHERE phone=?',p)
    if not m:return {'register':True,'mobile':p}
    if m['approval']!='approved':return {'approval':m['approval']}
    days,limit=BENEFITS[gl.rank(m)]
    books=[]
    for r in actives(c,p):
        books.append(dict(table=r['private3_table'],id=r['id'],day=r['visit_at'][:10],clock=r['visit_at'][11:16],seat=int(r['seating_area']!='COUNTER'),
           party=r['party_size'],amount=r['amount'],course=r['course_name'],reservedFor=r['guest_name'],
           companionNamed=bool(r['companion']) and r['guest_name']==r['companion'],dislike=r['dislike'],allergy=r['allergy'],
           duration=r['duration_minutes'],created=r['booked']*1000))
    b=next((v for v in books if v['id']==focus),books[0] if books else None)
    intro=bool(get(c,'SELECT 1 FROM gc_welcome WHERE phone=? AND seen=0',p))
    return dict(guide=member_guide(m),welcome=WELCOME if intro else '',member=dict(referral=referral(c,m),mobile=p,shop=m['shop'],nickname=m['nickname'],referrer=m['referrer'],linked=bool(m['guest_uid'])),
         state=dict(premium=bool(m["premium"]),book=b,books=books,days=days,limit=limit,count=m['late'],visits=m['visits'],credit=m['credit'],vip=m['vip'],noShow=bool(m['absent'])),line=line_ready(c))
def party(v):
    check(type(v)==int and 2<=v<=8,'2〜8名様でお選びください。')
    return v
TIMES=('18:00','20:30')
class CalendarSeats:
    """One read snapshot per calendar. Never used to accept a booking."""
    def __init__(self,app,c,start,days,exempt):
        from bisect import bisect_left, bisect_right
        from collections import defaultdict
        self.start=start
        self.limit=set()
        self.blocks=set()
        self.used=defaultdict(int)
        self.busy=set()
        self.tables=set()
        self.capacity=app.COUNTER_CAPACITY
        lo=start.isoformat()
        hi=(start+timedelta(days=days)).isoformat()
        if not exempt:
            self.limit={r[0] for r in c.execute("""SELECT substr(r.visit_at,1,10) FROM gc_booking b
                JOIN reservations r ON b.rid=r.id WHERE b.quota_exempt=0
                AND r.status IN ('CONFIRMED','PENDING','INVOICED','ERROR')
                AND substr(r.visit_at,1,10) BETWEEN ? AND ? GROUP BY 1 HAVING COUNT(*)>=2""",(lo,hi))}
        active=app.ACTIVE_STATUSES
        for ds,rnd,through,n in c.execute("""SELECT substr(visit_at,1,10),counter_round,vip_through,
              SUM(CASE WHEN counter_charter=1 THEN 8 ELSE party_size END) FROM reservations
              WHERE seating_area='COUNTER' AND status IN (?,?,?,?) AND substr(visit_at,1,10) BETWEEN ? AND ?
              GROUP BY 1,2,3""",(*active,lo,hi)):
            for i,t in enumerate(TIMES,1):
                if through==1 or rnd==i:self.used[ds+'T'+t]+=n or 0
        for ds,t,room,n in c.execute("""SELECT visit_date,time_text,seating_area,COUNT(DISTINCT seat_number)
              FROM seat_blocks WHERE visit_date BETWEEN ? AND ? GROUP BY 1,2,3""",(lo,hi)):
            if room=='COUNTER':self.used[ds+'T'+t]+=n
            else:self.blocks.add((room,ds+'T'+t))
        slots=[datetime.fromisoformat((start+timedelta(days=i)).isoformat()+'T'+t)
               for i in range(1,days+1) for t in TIMES]
        duration=timedelta(minutes=150)
        for row in c.execute("""SELECT seating_area,visit_at,duration_minutes,vip_through,private3_table,party_size FROM reservations
              WHERE seating_area IN (?,?,?) AND status IN (?,?,?,?) AND substr(visit_at,1,10)<=?
              AND (substr(visit_at,1,10)>=? OR duration_minutes>1440)""",(*app.ROOMS,*active,hi,lo)):
            begin,minutes=app.private_reservation_window(row)
            end=begin+timedelta(minutes=minutes)
            if end<=slots[0]:continue
            for at in slots[bisect_right(slots,begin-duration):bisect_left(slots,end)]:
                key=(row['seating_area'],at.isoformat(timespec='minutes'))
                self.busy.add(key)
                if key[0]=='PRIVATE1' and row['party_size']>=5:self.busy.add(('PRIVATE2',key[1]))
                if key[0]=='PRIVATE3':self.tables.add((key,row['private3_table']))

    def counter(self,at,n):
        remain=self.capacity-self.used[at]
        return (True,'') if n<=remain else (False,f'カウンター残り{max(0,remain)}席です')

    def room(self,room,at,table=None):
        key=(room,at)
        if key in self.blocks:return False,"この個室はブロックされています"
        if table is not None and (key,None) not in self.tables and (key,table) not in self.tables:return True,""
        return (False,'この個室は同時間帯に予約があります') if (room,at) in self.busy else (True,'')

def stock(app,c,day,n,clock='18:00',days=14,exempt=False,full=None,snapshot=None):
    check(clock in TIMES)
    rnd=1 if clock=='18:00' else 2
    today=snapshot.start if snapshot else now().date()
    if days is None:
        today=now().date()
        if day<today:return None
    elif not today<day<=today+timedelta(days=days):return None
    if not app.staff_slot_allowed(day,clock):return None
    ds=day.isoformat()
    if not exempt and (day-today).days>5:
        used=2*int(ds in snapshot.limit) if snapshot else get(c,"""SELECT count(*) FROM gc_booking b JOIN reservations r ON b.rid=r.id
          WHERE b.quota_exempt=0 AND substr(r.visit_at,1,10)=? AND r.status IN ('CONFIRMED','PENDING','INVOICED','ERROR')""",ds)[0]
        if used>=2:return None
    course,price=app.bookable_course(day)
    candidates=[None,None]
    split=(day-today).days<=5
    table=None
    for room in ('COUNTER',*app.ROOMS):
        idx=int(room!='COUNTER')
        if candidates[idx]:continue
        if room=='PRIVATE3' and split:
            if not 2<=n<=4:continue
            for part in (1,2):
                ok,reason=app.availability_check(c,room,ds+'T'+clock,n,None,150,private3_table=part,guest_calendar=snapshot)
                if ok:
                    candidates[idx]=room
                    table=part
                    break
                if full is not None and '予約があります' in reason:full.add(idx)
            continue
        if not app.web_party_allowed(day,room,n):continue
        at=ds+'T'+clock
        if snapshot:
            if idx and (room,at) in snapshot.blocks:continue
            result=app.availability_check(c,room,at,n,None if idx else rnd,150,guest_calendar=snapshot)
        else:
            if idx and get(c,"SELECT 1 FROM seat_blocks WHERE visit_date=? AND seating_area=? AND time_text=?",ds,room,clock):continue
            result=app.availability_check(c,room,at,n,None if idx else rnd,150)
        if result[0]:
            candidates[idx]=room
        elif full is not None:
            reason=str(result[1]) if len(result)>1 else ''
            if reason.startswith('カウンター残り') or '予約があります' in reason or '満室' in reason or '満席' in reason:
                full.add(idx)
    return dict(areas=candidates,price=price,course=course,table=table)
def enqueue(c,r,tag,text,end):
    uid=get(c,'SELECT guest_uid FROM gc_member WHERE phone=?',r['owner'])[0]
    if not uid or not line_ready(c):return
    until=end.replace(tzinfo=JST).timestamp()
    buttons=[('予約確認','check'),gl.HOME]
    if tag.endswith('-0') or tag.endswith('book'):buttons+=gl.location_buttons(int(r['seating_area']!='COUNTER'))
    key=gl.queue(c,uid,gl.message(text,buttons),until)
    c.execute('INSERT INTO gc_notices VALUES(?,?,?,?)',(r['id'],tag,key,until))
def tick(c):
    t=now()
    c.execute('DELETE FROM gc_token WHERE expires<=?',(time.time(),))
    if not line_ready(c):return
    for r in c.execute("""SELECT r.*,b.phone AS owner,b.created AS booked FROM gc_booking b
                         JOIN reservations r ON r.id=b.rid WHERE b.result='' AND r.status='CONFIRMED'"""):
        when=datetime.fromisoformat(r['visit_at'][:16])
        if when<=t:continue
        main=r['seating_area']=='COUNTER'
        place='西天満つきや '+gl.seat_name(not main,r['private3_table'])
        addr='大阪市北区西天満'+('3-10-4' if main else '3-8-7')
        greeting='おはようございます。\n'
        foot='\nご来店を心よりお待ちしております。\n＊お料理は一斉スタートです。ご来店時間を厳守いただきますようお願いいたします。\n早めにお着きの際は店内にて待機いただけます。'
        for days,clock,body in [(4,12,'本日は無料キャンセル受付締め日です。キャンセルされる場合は「予約確認」から「予約をキャンセル」へお進みください。明日よりキャンセル料が100％発生します。'),
          (1,18,f'ご予約の前日となりましたので、ご連絡いたします。\n明日{when:%H:%M}より、{place}にて{r["party_size"]}名様のお席をご用意しております。'+foot),
          (0,12,f'本日{when:%H:%M}より、{place}にてお席をご用意しております。\n住所は以下のとおりです。\n{addr}'+foot)]:
            due=when.replace(hour=clock,minute=0)-timedelta(days=days)
            key=r['visit_at'][:16]+'-'+str(days)
            if due<=t<due+timedelta(hours=1) and r['booked']<=due.replace(tzinfo=JST).timestamp() and not get(c,'SELECT 1 FROM gc_notices WHERE rid=? AND tag=?',r['id'],key):
                enqueue(c,r,key,greeting+body,due+timedelta(hours=1))
def candidates(c):
    end=now()
    try:start=end.replace(year=end.year-1)
    except ValueError:start=end.replace(year=end.year-1,day=28)
    return {r['mid']:dict(n=r['n'],total=r['total']) for r in c.execute("""
        SELECT m.rowid mid,count(*) n,sum(b.settled) total
        FROM gc_booking b JOIN reservations r ON r.id=b.rid JOIN gc_member m ON m.phone=b.phone
        WHERE b.result='visited' AND substr(replace(r.visit_at,' ','T'),1,16) BETWEEN ? AND ?
        AND m.approval='approved' AND m.premium=0 AND m.credit>=?
        AND m.late<2 AND m.absent=0 AND coalesce(m.last,0)<?
        GROUP BY m.rowid HAVING count(*)>=20 AND sum(b.settled)>=4000000
    """,(start.isoformat()[:16],end.isoformat()[:16],10*UNIT,start.replace(tzinfo=JST).timestamp()))}

def notify_reviews(app):
    import line_delivery as line
    with closing(app.con()) as c:
        with c:
            c.execute('BEGIN IMMEDIATE')
            ready=candidates(c)
            for old in c.execute("SELECT v.phone,m.rowid mid,m.premium FROM gc_reviews v LEFT JOIN gc_member m ON m.phone=v.phone").fetchall():
                if old['mid'] not in ready and not old['premium']:
                    c.execute('DELETE FROM gc_reviews WHERE phone=?',(old['phone'],))
            if not ready:return
            for mid in ready:
                c.execute('INSERT OR IGNORE INTO gc_reviews(phone,k) SELECT phone,? FROM gc_member WHERE rowid=?',(str(uuid.uuid4()),mid))
            job=get(c,"""SELECT m.rowid mid,v.k FROM gc_reviews v JOIN gc_member m ON m.phone=v.phone
                WHERE m.premium=0 AND v.sent=0 AND v.due<=? ORDER BY v.due LIMIT 1""",time.time())
            if not job:return
            c.execute('UPDATE gc_reviews SET due=? WHERE k=?',(time.time()+300,job['k']))
        mid=job['mid']
        import concierge, owner_notifications
        owner = concierge.setting(c, 'owner')
        if not owner_notifications.OWNER_ID.fullmatch(owner or ''):
            raise RuntimeError('朝倉様の業務通知先が未設定です')
        msg=f"【極太客・店舗承認待ち】会員 #{mid}\n直近12か月の来店・利用額・キャンセル条件を満たしました。\n利用状況データ → 会員管理でご確認ください。\n"+URL.rsplit('/',1)[0]+'/reservations'
        line.api('message/push',{'to':owner,'messages':[dict(type='text',text=msg)]},job['k'])
        with c:c.execute('UPDATE gc_reviews SET sent=1 WHERE k=?',(job['k'],))

def queue_application_alerts(c):
    import concierge
    owner=concierge.setting(c,'owner')
    if not owner or not owner.startswith('U'):
        logging.warning('guest application: owner LINE not configured')
        return
    rows=c.execute("""SELECT a.phone,m.rowid mid,m.approval,m.shop,m.nickname,i.area,o.source
        FROM gc_application_alert a LEFT JOIN gc_member m ON m.phone=a.phone
        LEFT JOIN gc_application i ON i.phone=a.phone LEFT JOIN gc_origin o ON o.phone=a.phone""").fetchall()
    for r in rows:
        if r['approval']=='pending':
            msg=(f"【同伴予約｜新規利用申請】#{r['mid']}\n"
                 f"{r['area']} ／ {r['shop']} ／ {r['nickname']}様\n"
                 f"申請経路　{r['source']}\n"
                 "管理画面の「利用状況データ」で在籍情報をご確認のうえ、承認または保留をお願いします。\n"
                 +URL.rsplit('/',1)[0]+'/reservations')
            concierge.enqueue(c,owner,[dict(type='text',text=msg)],channel='owner',kind='guest-application')
        c.execute('DELETE FROM gc_application_alert WHERE phone=?',(r['phone'],))

def loop(app):
    while True:
        try:
            with closing(app.con()) as c, c:
                c.execute('BEGIN IMMEDIATE')
                tick(c)
            gl.deliver(app)
        except Exception as ex:logging.error('guest reminder: %s',type(ex).__name__)
        try:
            with closing(app.con()) as c, c:
                if get(c,'SELECT 1 FROM gc_application_alert LIMIT 1'):
                    c.execute('BEGIN IMMEDIATE')
                    queue_application_alerts(c)
        except Exception as ex:logging.error('guest application alert: %s',type(ex).__name__)
        try:notify_reviews(app)
        except Exception as ex:logging.error('premium review: %s',type(ex).__name__)
        time.sleep(45)

def settle(c,app,m,r,action,x):
    p=m['phone']
    ts=app.now_iso()
    if action=='settle':
        check(datetime.fromisoformat(r['visit_at'][:16])<=now(),'来店時刻前です。')
        paid=x.get('paid')
        check(type(paid)==int and 1<=paid<=10000000)
        c.execute('UPDATE gc_member SET visits=visits+1,credit=credit+?,sales=sales+? WHERE phone=?',(max(paid,UNIT),paid,p))
        c.execute("UPDATE gc_booking SET result='visited',settled=? WHERE rid=?",(paid,r['id']))
        promotion(c,m)
        return
    absent=action=='absent'
    when=datetime.fromisoformat(r['visit_at'][:16])
    check((when<=now()) if absent else (now()<when),'来店日時をご確認ください。')
    check(r['source']=='DIRECT' and not r['square_invoice_id'] and not r['payment_confirmed_at'],'店舗にお問い合わせください。')
    late=(when.date()-now().date()).days<=3
    score=gl.rank(m)
    credit=0 if absent else RANKS[max(0,score-1)]*UNIT
    c.execute('UPDATE gc_member SET premium=0,credit=?,late=late+?,absent=?,last=?,vip=? WHERE phone=?',
       (credit,int(late and not absent),int(absent),time.time() if late else m['last'],0 if late else m['vip'],p))
    c.execute("UPDATE gc_booking SET result=? WHERE rid=?",(action,r['id']))
    c.execute("""UPDATE reservations SET status='CANCELLED',staff_seen_at=NULL,cancellation_reason='MANUAL',
      guest_note=COALESCE(guest_note,'')||?,cancelled_at=?,updated_at=? WHERE id=?""",
      (' 【'+('無断' if absent else '同伴')+'キャンセル'+('・100％請求要確認' if late else '')+'】',ts,ts,r['id']))

def operate(app,c,p,x,a,admin,via_line=False):
    if admin and a=='list':
        ready=candidates(c)
        rows=c.execute("""SELECT o.source,ref.shop AS origin_shop,ref.nickname AS origin_name,ref.rowid AS origin_id,COALESCE(idn.area,i.area) AS area,idn.phone IS NOT NULL AS has_identity,i.instagram,i.notice,m.rowid AS mid,m.approval,m.referrer,substr(m.phone,-4) AS tail,m.joined,m.shop,m.nickname,m.visits,m.vip,m.premium,m.credit,m.late,m.absent,
        m.sales,m.last,r.id,r.visit_at,r.party_size,r.amount FROM gc_member m LEFT JOIN gc_identity idn ON idn.phone=m.phone LEFT JOIN gc_application i ON i.phone=m.phone LEFT JOIN gc_origin o ON o.phone=m.phone LEFT JOIN gc_member ref ON ref.phone=o.owner LEFT JOIN
        (SELECT r.*,b.phone AS owner FROM gc_booking b JOIN reservations r ON r.id=b.rid
         WHERE b.result='' AND r.status='CONFIRMED') r ON r.owner=m.phone ORDER BY m.approval='pending' DESC,r.visit_at IS NULL,r.visit_at,m.joined DESC""")
        return {'rows':[{**{k:m[k] for k in ('has_identity','source','origin_shop','origin_name','origin_id','area','instagram','notice','mid','approval','referrer','tail','joined','shop','nickname','visits','vip','id','visit_at','party_size','amount')},'review':ready.get(m['mid']),'rank':gl.rank(m),'eligible':eligible(m),'blocked':bool(blocked(m))} for m in rows],'line':line_ready(c)}
    if admin:
        m=get(c,'SELECT * FROM gc_member WHERE rowid=?',x.get('mid'))
        check(m)
        p=m['phone']
        if a=='identity':
            check(m['joined']==x.get('joined'))
            row=get(c,'SELECT legal_name,kana,agreed FROM gc_identity WHERE phone=?',p)
            check(row,'本名未登録です。')
            return dict(row)
        if a in ('approve','hold'):
            check(m['approval'] in ('pending','hold') and m['joined']==x.get('joined'),'申請状況が変わりました。更新してください。')
            c.execute('UPDATE gc_member SET approval=? WHERE phone=?',('approved' if a=='approve' else 'hold',p))
            c.execute("DELETE FROM gc_token WHERE kind='staff-invite' AND value=?",(p,))
            if a=='approve':
                c.execute('INSERT OR IGNORE INTO gc_welcome(phone) VALUES(?)',(p,))
                welcome_line(c,p)
            return {'ok':True}
        check(m['approval']=='approved','店舗承認待ちです。')
        if a in ('promote-premium','remove-premium'):
            promote=a=='promote-premium'
            check(m['joined']==x.get('joined') and gl.rank(m)==(4 if promote else 5),'会員情報を更新してください。')
            if promote:
                check(not blocked(m) and x.get('mid') in candidates(c),'現在は極太客の昇格条件を満たしていません。')
                c.execute("INSERT OR REPLACE INTO gc_reviews(phone,k,sent) VALUES(?,?,1)",(p,str(uuid.uuid4())))
            c.execute('UPDATE gc_member SET premium=? WHERE phone=?',(int(promote),p))
            if promote and m['guest_uid'] and line_ready(c):
                body='まいどおおきに。日頃のご愛顧に感謝を込めて、プレミアランク「極太客」にご招待いたします。\n'+member_guide(get(c,'SELECT * FROM gc_member WHERE phone=?',p))
                gl.queue(c,m['guest_uid'],gl.message(body,[gl.uri('ご予約へ',URL+'#new'),gl.uri('会員情報を見る',URL+'#profile')],'極太客へのランクアップのお知らせ'),time.time()+86400)
            return {'ok':True}
        if a=='vip':
            check(eligible(m) and not m['vip'])
            c.execute('UPDATE gc_member SET vip=1 WHERE phone=?',(p,))
            if m['guest_uid'] and line_ready(c):
                gl.queue(c,m['guest_uid'],gl.message('VIP会員にご招待いたします。会員情報をご確認ください。',[('会員情報','profile')]),time.time()+86400)
        else:
            check(a in ('settle','absent'))
            r=active(c,p,x.get('rid'))
            check(r and r['id']==x.get('rid'),'登録済みか予約が変更されました。')
            settle(c,app,m,r,a,x)
        return {'ok':True}
    if a=='state':
        result=info(c,p)
        st=result.get('state')
        if (x.get('opening') is True and st and not result.get('welcome') and not st['noShow']
                and st['count']<2 and (st['limit'] is None or len(st['books'])<st['limit'])):
            try:
                data=operate(app,c,p,{'withStatus':True},'calendar',False)
                packed={}
                for ds,slots in data['calendar'].items():
                    packed[ds]={}
                    for clock,counts in slots.items():
                        sample=next(iter(counts.values()))
                        packed[ds][clock]=[sample['course'],sample['price'],{n:int(v['areas'][0])+2*int(v['areas'][1])+4*int(bool(v['table'])) for n,v in counts.items()}]
                result['opening']={'packed':packed,'sold':data['sold']}
            except ValueError as exc:
                result['calendarError']=str(exc)
        return result
    m=get(c,'SELECT * FROM gc_member WHERE phone=?',p)
    if a=='register':
        check(not m and x.get('agree') is True)
        area=clean(x.get('area',''),60,False)
        check(area in ('北新地','ミナミ'),'在籍エリアをお選びください。')
        name=clean(x.get('legal_name',''),60,False)
        kana=clean(x.get('kana',''),80,False)
        check(sum(ch.isalpha() for ch in name)>=2,'本名をフルネームでご入力ください。')
        check(re.fullmatch(r'[ァ-ヺー・ 　]+',kana) and len(re.findall('[ァ-ヺ]',kana))>=2,'フリガナは全角カタカナでご入力ください。')
        c.execute('INSERT INTO gc_identity VALUES(?,?,?,?,?)',(p,name,kana,area,time.time()))
        c.execute('INSERT INTO gc_member(phone,shop,nickname,referrer,joined,approval) VALUES(?,?,?,?,?,?)',
          (p,clean(x.get('shop'),40),clean(x.get('nickname'),24),clean(x.get('referrer',''),40,False),time.time(),'pending'))
        return info(c,p)
    check(m,'先に会員登録をお願いします。')
    check(m['approval']=='approved','店舗承認後にご利用いただけます。')
    r=active(c,p,x.get('rid'))
    if a=='guide-seen':
        c.execute('UPDATE gc_welcome SET seen=1 WHERE phone=?',(p,))
        return info(c,p)
    if a=='edit':
        c.execute('UPDATE gc_member SET shop=?,nickname=? WHERE phone=?',(clean(x.get('shop'),40),clean(x.get('nickname'),24),p))
    elif a=='connect':
        check(line_ready(c) and not m['guest_uid'],'LINE連携の設定をご確認ください。')
        c.execute("DELETE FROM gc_token WHERE kind='dedicated' AND value=?",(p,))
        return dict(code=token(c,'dedicated',p,600),bot=line_id())
    elif a=='disconnect':
        c.execute('DELETE FROM gline_state WHERE uid=?',(m['guest_uid'],))
        c.execute('DELETE FROM gline_queue WHERE uid=?',(m['guest_uid'],))
        c.execute('UPDATE gc_member SET guest_uid=NULL WHERE phone=?',(p,))
        c.execute("DELETE FROM gc_token WHERE kind='dedicated' AND value=?",(p,))
    elif a=='accept':
        check(m['vip']==1 and not blocked(m))
        c.execute('UPDATE gc_member SET vip=2 WHERE phone=?',(p,))
    elif a in ('name','cancel'):
        check(r and r['id']==x.get('rid') and r['visit_at']==x.get('visit') and r['amount']==x.get('amount'),'予約が更新されました。再読み込みしてください。')
        if a=='cancel':settle(c,app,m,r,a,x)
        else:
            check(datetime.fromisoformat(r['visit_at'][:16])>now())
            guest=clean(x.get('name',''),48,False)
            c.execute('UPDATE gc_booking SET companion=? WHERE rid=?',(guest,r['id']))
            c.execute('UPDATE reservations SET guest_name=?,updated_at=?,staff_seen_at=NULL WHERE id=?',(guest or m['nickname'],app.now_iso(),r['id']))
    elif a in ('stock','book','calendar'):
        days,limit=BENEFITS[gl.rank(m)]
        exempt=gl.rank(m)>=EXEMPT_RANK
        current=actives(c,p)
        taken=set() if limit is None else {v['visit_at'][:10] for v in current}
        check(not blocked(m) and (limit is None or len(current)<limit),'現在ご予約をお受けできません。予約確認をご覧ください。')
        app.booking_blocks.ensure_allowed(c,p)
        if a=='calendar':
            start=now().date()
            span=days
            if days is None:
                import calendar
                selected=date.fromisoformat(x.get('month',start.replace(day=1).isoformat()))
                check(selected.day==1 and selected>=start.replace(day=1),'対象月を選び直してください。')
                start=selected
                span=calendar.monthrange(start.year,start.month)[1]-1
            out={}
            sold={}
            snapshot=CalendarSeats(app,c,start-timedelta(days=1) if days is None else start,span+1 if days is None else span,exempt) if hasattr(app,'private_reservation_window') and len(app.ROOMS)==3 and start>=date(2026,11,1) else None
            for i in range(span+1):
                day=start+timedelta(days=i)
                slots={}
                full=set()
                for clock in (() if day.isoformat() in taken else TIMES):
                    for n in range(2,9):
                        v=stock(app,c,day,n,clock,days,exempt,full,snapshot)
                        if v is None:break
                        if any(v['areas']):
                            slots.setdefault(clock,{})[n]=dict(v,areas=list(map(bool,v['areas'])))
                out[day.isoformat()]=slots
                unavailable=full-{i for t in slots.values() for v in t.values() for i,available in enumerate(v['areas']) if available}
                if unavailable:sold[day.isoformat()]=sorted(unavailable)
            if x.get('withStatus') is True:return dict(calendar=out,sold=sold)
            return out
        n=party(x.get('party'))
        if a=='stock':
            start=now().date()
            return {d.isoformat():None if d.isoformat() in taken else stock(app,c,d,n,days=days,exempt=exempt) for d in (start+timedelta(days=i) for i in range((days if days is not None else 30)+1))}
        check(x.get('agree') is True)
        ds=clean(x.get('day'),10)
        dt=date.fromisoformat(ds)
        check(ds==dt.isoformat())
        clock=x.get('clock','18:00')
        check(days is None or dt>now().date(),'同伴予約の受付はご来店前日の24時までです。')
        check(ds not in taken,'同じ日のご予約は1件までです。')
        full=set()
        opt=stock(app,c,dt,n,clock,days,exempt,full)
        seat=x.get('seat')
        if opt and type(seat)==int and seat in full and not opt['areas'][seat]:
            raise ValueError('満席の為ご案内できません')
        check(opt and type(seat)==int and seat in (0,1) and opt['areas'][seat] and opt['price']*n==x.get('amount'),'空席または料金が変わりました。再度ご確認ください。')
        area=opt['areas'][seat]
        table=opt['table'] if seat else None
        check((x.get('shared') is True)==bool(table),'お席の種類が変わりました。もう一度お選びください。')
        guest=clean(x.get('name',''),48,False)
        dislike=clean(x.get('dislike',''),120,False)
        allergy=clean(x.get('allergy',''),160,False)
        note=f"【同伴・当日精算】{m['shop']} {m['nickname']}／苦手：{dislike or '未記入'}／アレルギー：{allergy or '未記入'}"
        if table:note+="／別邸 テーブル"+"AB"[table-1]+"（禁煙・相席ではなく同室に別卓あり）"
        ts=app.now_iso()
        rid=c.execute("""INSERT INTO reservations(source,status,public_request_id,guest_name,phone,visit_at,party_size,
        course_name,amount,seating_area,counter_round,duration_minutes,private3_table,guest_note,cancellation_policy_accepted_at,created_at,updated_at)
        VALUES('DIRECT','CONFIRMED',?,?,?,?,?,?,?,?,?,150,?,?,?,?,?)""",
        ('gc:'+str(uuid.uuid4()),guest or m['nickname'],p,ds+'T'+clock,n,opt['course'],opt['price']*n,area,None if seat else (1 if clock=='18:00' else 2),table,note,ts,ts,ts)).lastrowid
        c.execute('INSERT INTO gc_booking(rid,phone,companion,dislike,allergy,created,quota_exempt) VALUES(?,?,?,?,?,?,?)',(rid,p,guest,dislike,allergy,time.time(),exempt))
        place=gl.seat_name(seat,table)
        addr='大阪市北区西天満'+('3-8-7' if seat else '3-10-4')
        if not via_line:enqueue(c,active(c,p,rid),ds+'T'+clock+'-book',f'ご予約を承りました。\n{ds} {clock} {n}名様\n西天満つきや {place}\n{addr}\nお料理は一斉スタートです。お時間厳守でお願いいたします。早めにお着きの際は店内でお待ちいただけます。',datetime.fromisoformat(ds+'T'+clock))
        return info(c,p,rid)
    else:raise ValueError('操作を確認してください。')
    return info(c,p,x.get('rid'))

# Single-use DM invitation. Only digests are stored; the URL stays private.
DM_B_INVITES = {
    '41cb5ac22727ea704e10107bce448593cdae3626f0462b463b692e25a9076bc9': ('f95fdca8d0d0c5ac7b98ff63ea92b38703c98b31fd805a528db5ae6096ff3bf8', datetime(2026,12,30,tzinfo=JST).timestamp()),
    'e61898b8484fc6e63c1d508560ccb72d4793298cb0c42e0e2a514448ffa3e632': ('6a990928d5a1485ebec80b43e266f0f1f4322be7e4d09dc63bc6419d28fbbdca', datetime(2026,12,30,tzinfo=JST).timestamp())
}

def dm_name(value):
    import unicodedata
    text=unicodedata.normalize('NFKC',value).lower()
    return ''.join(chr(ord(ch)-96) if 'ァ'<=ch<='ヶ' else ch for ch in text if not ch.isspace() and ch!='・')

def dm_match(code,shop,nickname):
    entry=DM_B_INVITES.get(digest(code))
    return entry and hmac.compare_digest(entry[0],digest(code+'|'+dm_name(shop)+'|'+dm_name(nickname)))

def bind_dm(c,p,code,entry):
    # Called inside the SMS verification transaction (BEGIN IMMEDIATE).
    ident=digest(code)
    check(time.time()<entry[1],'招待期限が過ぎています。')
    existing=lookup(c,'staff-invite',code)
    if existing:
        check(existing['value']==p,'この招待は使用済みです。')
        return
    m=get(c,'SELECT * FROM gc_member WHERE phone=?',p)
    if m:
        check(not blocked(m) and m['approval']=='pending' and dm_match(code,m['shop'],m['nickname']),'登録状況を店舗へご確認ください。')
    c.execute('CREATE TABLE IF NOT EXISTS gc_dm_claim(id TEXT PRIMARY KEY, claimed REAL)')
    c.execute('INSERT OR IGNORE INTO gc_dm_claim VALUES(?,?)',(ident,time.time()))
    check(c.execute('SELECT changes()').fetchone()[0],'この招待は使用済みです。')
    c.execute("INSERT INTO gc_token VALUES(?,'staff-invite',?,?,3)",(ident,p,entry[1]))

def bind_qr(c,p,x):
    if not x.get('invite'):return
    code=clean(x['invite'],64)
    entry=DM_B_INVITES.get(digest(code))
    if entry:return bind_dm(c,p,code,entry)
    qr=lookup(c,'guest-qr',code)
    if not qr:return
    m=get(c,'SELECT * FROM gc_member WHERE phone=?',p)
    if m and (blocked(m) or m['approval']!='pending'):
        c.execute('DELETE FROM gc_token WHERE id=?',(qr['id'],))
        return
    c.execute("UPDATE gc_token SET kind='staff-invite',value=?,tries=1,expires=? WHERE id=? AND kind='guest-qr'",(p,time.time()+600,qr['id']))

def apply_invite(c,p,x,result):
    # Called only after SMS verification or registration in a verified web session.
    if not x.get('invite'):return result
    invite=lookup(c,'staff-invite',clean(x['invite'],64))
    if not invite or invite['value']!=p:
        if result.get('register'):result['invalidInvite']=True
        return result
    if result.get('register'):
        result['invited']=True
        return result
    c.execute("DELETE FROM gc_token WHERE kind='staff-invite' AND value=?",(p,))
    if result.get('approval')=='pending':
        c.execute("UPDATE gc_member SET approval='approved' WHERE phone=? AND approval='pending' AND absent=0 AND late<2",(p,))
        if c.execute('SELECT changes()').fetchone()[0]:
            # staff-invite variants: 0 ordinary SMS, 1 QR, 2 special SMS, 3 B-rank DM
            if invite['tries']==3:
                c.execute('UPDATE gc_member SET credit=max(credit,?) WHERE phone=?',(UNIT,p))
                c.execute("INSERT OR IGNORE INTO gc_origin(phone,source) VALUES(?,'店舗DM招待（B指名）')",(p,))
            elif invite['tries']==2:
                c.execute('UPDATE gc_member SET credit=max(credit,?) WHERE phone=?',(10*UNIT,p))
            c.execute('INSERT OR IGNORE INTO gc_welcome(phone) VALUES(?)',(p,))
            welcome_line(c,p)
            return info(c,p)
    return result

def submit_application(c,app,p,x):
    old=get(c,'SELECT approval FROM gc_member WHERE phone=?',p)
    if old:return {'status':old['approval']}
    code=clean(x.get('ref',''),64,False)
    source='店舗共有' if x.get('shared') is True else 'Instagram用URL'
    owner=None
    if code:
        member=get(c,'SELECT m.* FROM gc_link l JOIN gc_member m ON l.owner=m.phone WHERE l.code=?',code)
        check(member and member['approval']=='approved' and not blocked(member) and member['phone']!=p,'この紹介リンクは利用できません。紹介者にご確認ください。')
        owner=member['phone']
        source='会員紹介'
    area=clean(x.get('area'),60)
    ig=clean(x.get('instagram',''),31,False).lstrip('@')
    check(re.fullmatch(r'[a-zA-Z0-9._]{0,30}',ig),'Instagramのユーザーネームをご確認ください。')
    operate(app,c,p,x,'register',False)
    c.execute('INSERT INTO gc_application(phone,area,instagram) VALUES(?,?,?)',(p,area,ig))
    c.execute('INSERT INTO gc_origin VALUES(?,?,?)',(p,source,owner))
    c.execute('INSERT OR IGNORE INTO gc_application_alert VALUES(?)',(p,))
    return {'status':'received'}

def staff_action(c,app,x,a):
    if a not in ('approve','resend'):return operate(app,c,None,x,a,True)
    m=get(c,'SELECT m.*,i.attempt,i.notice FROM gc_member m JOIN gc_application i ON i.phone=m.phone WHERE m.rowid=?',x.get('mid'))
    if not m:
        check(a=='approve')
        return operate(app,c,None,x,a,True)
    check(m['joined']==x.get('joined') and not blocked(m))
    if a=='approve':
        check(x.get('reviewed') is True,'在籍情報をご確認ください。')
        operate(app,c,None,x,a,True)
    else:
        check(m['approval']=='approved' and m['notice'] in ('sending','failed','sent'))
        check(time.time()-m['attempt']>=60,'前回の送信から1分後に再度お試しください。')
    p=m['phone']
    throttle(c,[('approval:'+p,86400,5)])
    ts=time.time()
    c.execute("UPDATE gc_application SET notice='sending',attempt=? WHERE phone=?",(ts,p))
    c.commit()
    body='西天満つきや｜同伴予約のご利用を承認いたしました。\n下記より予約専用LINEを友だち追加し、「同伴予約」と送信してください。申請時と同じ携帯番号で本人確認をお願いします。\n'+gl.BOT
    try:
        ok=bool(app.send_sms(p,body=body).get('sid'))
    except Exception:
        ok=False
    c.execute('UPDATE gc_application SET notice=? WHERE phone=? AND attempt=?',('sent' if ok else 'failed',p,ts))
    return {'ok':True,'sms':ok}

def handle(h,app):
    headers={'Cache-Control':'no-store'}
    def reply(obj,status=200):return h.send_json(obj,status,headers=headers)
    if h.headers.get('Origin')!=(app.APP_BASE_URL or URL[:-6]) or h.headers.get('X-Tsukiya-Action')!='guest-club' or not 0<int(h.headers.get('Content-Length','0'))<=8192:
        return reply({'error':'ページを再読み込みしてください。'},403)
    try:
        x=h.read_json()
        check(isinstance(x,dict))
        a=clean(x.get('action'),32)
        admin=a.startswith('staff-')
        if admin and not h.auth():return reply({'error':'管理画面にログインしてください。'},403)
        cookies=SimpleCookie(h.headers.get('Cookie',''))
        key=cookies['__Host-tsguest'].value if '__Host-tsguest' in cookies else ''
        with closing(app.con()) as c,c:
            c.execute('BEGIN IMMEDIATE')
            if a in ('sms','apply-sms','staff-send'):
                p=phone(x.get('mobile'))
                ip=h.headers.get('CF-Connecting-IP') or h.client_address[0]
                scope='staff-send' if admin else 'sms'
                throttle(c,[(scope+p,60,1),(scope+p,86400,6),(scope+ip,3600,35),(scope,86400,300)])
                if admin:
                    m=get(c,'SELECT * FROM gc_member WHERE phone=?',p)
                    check(not m or (not blocked(m) and m['approval']!='hold'),'保留中または利用停止中のため、招待できません。')
                    invite=token(c,'staff-invite',p,7*86400)
                    body='西天満つきや｜同伴予約へのご招待（ホステス様限定）\nこの番号でSMS認証後、必要事項のご登録で審査なくご利用いただけます。招待は7日間有効です。\n'+URL+'#invite='+invite
                else:
                    pin=f'{secrets.randbelow(1000000):06d}'
                    challenge=secrets.token_urlsafe(24)
                    proof=hmac.new(app.TWILIO_AUTH_TOKEN.encode(),(challenge+p+pin).encode(),hashlib.sha256).hexdigest()
                    c.execute('INSERT INTO gc_token VALUES(?,?,?,?,0)',(digest(challenge),a,p+proof,time.time()+300))
                    body='西天満つきや 認証コード '+pin+'（5分間有効）。他の方には教えないでください。'
                c.commit()
                try:
                    result=app.send_sms(p,body=body)
                    if not result.get('sid'):raise RuntimeError()
                except Exception:
                    if admin:
                        c.execute("DELETE FROM gc_token WHERE kind='staff-invite' AND id=?",(digest(invite),))
                        c.commit()
                    return reply({'error':'SMSの送信を確認できません。少し時間をおいてお試しください。'},503)
                return reply({'ok':True} if admin else {'challenge':challenge})
            if a in ('verify','apply-submit'):
                challenge=clean(x.get('challenge'),64)
                row=lookup(c,'apply-sms' if a=='apply-submit' else 'sms',challenge)
                check(row and row['tries']<5,'認証の有効期限または試行回数を超えました。')
                p=row['value'][:11]
                pin=clean(x.get('pin'),6)
                proof=hmac.new(app.TWILIO_AUTH_TOKEN.encode(),(challenge+p+pin).encode(),hashlib.sha256).hexdigest()
                if not hmac.compare_digest(proof,row['value'][11:]):
                    c.execute('UPDATE gc_token SET tries=tries+1 WHERE id=?',(row['id'],))
                    c.commit()
                    return reply({'error':'認証コードをご確認ください。'},400)
                if a=='apply-submit':
                    result=submit_application(c,app,p,x)
                    c.execute("DELETE FROM gc_token WHERE kind='apply-sms' AND substr(value,1,11)=?",(p,))
                    c.commit()
                    return reply(result)
                c.execute("DELETE FROM gc_token WHERE (kind='sms' AND substr(value,1,11)=?) OR (kind='session' AND value=?)",(p,p))
                key=token(c,'session',p,2592000)
                headers['Set-Cookie']='__Host-tsguest='+key+'; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000'
                bind_qr(c,p,x)
                result=apply_invite(c,p,x,info(c,p))
            elif admin:result=staff_action(c,app,x,a[6:])
            else:
                session=lookup(c,'session',key)
                if not session:return reply({'login':True},401)
                if a=='logout':
                    c.execute('DELETE FROM gc_token WHERE id=?',(digest(key),))
                    headers['Set-Cookie']='__Host-tsguest=; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=0'
                    result={'login':True}
                else:
                    if a=='register':
                        invite=lookup(c,'staff-invite',clean(x.get('invite',''),64,False))
                        check(invite and invite['value']==session['value'],'この番号で有効な店舗招待が必要です。')
                        if invite['tries']==3:
                            check(dm_match(x['invite'],clean(x.get('shop'),40),clean(x.get('nickname'),24)),'在籍店舗・源氏名を招待時の表記でご入力ください。')
                    result=operate(app,c,session['value'],x,a,False)
                    if a=='register':
                        result=apply_invite(c,session['value'],x,result)
                        check('member' in result,'招待期限をご確認ください。')
                        c.execute("INSERT INTO gc_origin(phone,source) VALUES(?,?)",(session['value'],'店舗QR招待' if invite['tries']==1 else '店舗SMS招待'))
            c.commit()
        return reply(result)
    except (ValueError,TypeError,KeyError) as ex:return reply({'error':str(ex) if type(ex)==ValueError and str(ex).isascii()==False else '入力内容・予約状況をご確認ください。'},400)
    except Exception as ex:
        logging.error('guest endpoint: %s',type(ex).__name__)
        return reply({'error':'処理結果を確認できません。予約確認をご覧ください。'},503)

