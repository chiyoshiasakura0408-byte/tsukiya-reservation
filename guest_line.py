"""Dedicated LINE channel for the guest club. No VIP channel credentials or messages."""
import base64, hashlib, hmac, json, logging, os, re, secrets, time, uuid
import urllib.parse, urllib.request, urllib.error
from contextlib import closing
from datetime import date, timedelta
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
import guest_club as gc

POOL=ThreadPoolExecutor(max_workers=4,thread_name_prefix='guest_line')
BOT='https://tsukiya-reservation.onrender.com/guest-line'
API='https://api.line.me/v2/bot/'
SITE='https://nishitenma-tsukiya-home.chiyoshi-a-0408.chatgpt.site/'
POLICY='ご来店日の3日前からキャンセル料100％。無断キャンセル1回または直前キャンセル2回で利用停止となります。キャンセルは1段階、無断の場合は最下位までランクが下がります。'
NOTICE='＊お料理は一斉スタートです。ご来店時間を厳守いただきますようお願いいたします。\n早めにお着きの際は店内にて待機いただけます。'
MENU=[('ご予約','new'),('予約確認','check'),('会員情報','profile'),('登録URLを紹介','invite')]
HOME=('メニュー','home')
SKIP=('入力せずに進む','skip')
RANK=['細客','B指名会員','A指名会員','本指名会員','太客会員']
def schema(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS gline_state(uid TEXT PRIMARY KEY, body TEXT, expires REAL);
    CREATE TABLE IF NOT EXISTS gline_seen(id TEXT PRIMARY KEY,ts REAL);
    CREATE TABLE IF NOT EXISTS gline_settings(k TEXT PRIMARY KEY,v TEXT);
    CREATE TABLE IF NOT EXISTS gline_queue(id TEXT PRIMARY KEY,uid TEXT,body TEXT,expiry REAL,next REAL,tries INTEGER DEFAULT 0);
    """)
    if 'guest_uid' not in {x[1] for x in c.execute('PRAGMA table_info(gc_member)')}:
        c.execute('ALTER TABLE gc_member ADD COLUMN guest_uid TEXT')
    c.execute('CREATE UNIQUE INDEX IF NOT EXISTS gc_line_unique ON gc_member(guest_uid)')
    c.commit()
def secret(suffix):
    val=os.getenv('GUEST_LINE_CHANNEL_'+suffix,'').strip()
    return val if val and val not in [os.getenv(p+'LINE_CHANNEL_'+suffix) for p in ('','CONCIERGE_')] else ''
def api(path,body=None,key=None):
    auth=secret('ACCESS_TOKEN')
    if not auth:raise ValueError('専用LINEの設定を確認してください。')
    headers={'Authorization':'Bearer '+auth,'Content-Type':'application/json'}
    if key:headers['X-Line-Retry-Key']=key
    req=urllib.request.Request(API+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
    with urllib.request.urlopen(req,timeout=6) as r:return json.loads(r.read(65536) or b'{}')
@lru_cache(maxsize=1)
def identity():return api('info')
def ready(c):
    return bool(secret('SECRET') and secret('ACCESS_TOKEN') and gc.get(c,"SELECT 1 FROM gline_settings WHERE k='verified' AND v=?",gc.digest(secret('SECRET')+secret('ACCESS_TOKEN'))))
def open_line(h,app):
    try:
        with closing(app.con()) as c:
            if ready(c):
                return h.redirect('https://line.me/R/oaMessage/'+urllib.parse.quote(identity()['basicId'],safe='')+'/?'+urllib.parse.quote('同伴予約'))
    except Exception:pass
    return h.redirect('/guest')
def post(label,cmd):
    return dict(type='postback',label=label,data='gc:'+cmd,displayText=label)
def uri(label,url):return dict(type='uri',label=label,uri=url)
def share(label,body):return uri(label,'https://line.me/R/share?text='+urllib.parse.quote(body,safe=''))
def message(text,choices=(),title='ご案内'):
    buttons=[]
    if choices!=MENU:
        for item in choices:
            if item==HOME:continue
            action=post(*item) if isinstance(item,tuple) else item
            buttons.append(dict(type='button',height='sm',style='primary',action=action,
                                color='#663E36' if action.get('data','').startswith('gc:drop:') else '#302E29' if buttons else '#665435'))
    return panel(title,text[:4900],*buttons)

def place(seat):
    return ('西天満つきや 別邸（喫煙可）','大阪市北区西天満3-8-7') if seat else ('西天満つきや 本店（禁煙）','大阪市北区西天満3-10-4')
def location_buttons(seat):
    name,addr=place(seat)
    return [dict(type='clipboard',label='行き先をコピー',clipboardText=addr+' '+name.split('（')[0]),uri('地図を開く','https://www.google.com/maps/search/?api=1&query='+urllib.parse.quote(addr))]
def queue(c,uid,msg,until):
    key=str(uuid.uuid4())
    c.execute('INSERT INTO gline_queue VALUES(?,?,?,?,?,0)',(key,uid,json.dumps(msg,ensure_ascii=False),until,time.time()))
    return key
def deliver(app):
    with closing(app.con()) as c:
        t=time.time()
        with c:
            c.execute('DELETE FROM gline_seen WHERE ts<?',(t-7*86400,))
            c.execute('DELETE FROM gline_state WHERE expires<?',(t,))
            c.execute('DELETE FROM gline_queue WHERE expiry<?',(t,))
        if not ready(c):return
        ensure_guest_menu(c)
        for row in c.execute('SELECT * FROM gline_queue WHERE next<=? LIMIT 20',(t,)).fetchall():
            key=row['id']
            valid=gc.get(c,'SELECT 1 FROM gc_member WHERE guest_uid=?',row['uid'])
            meta=gc.get(c,'SELECT * FROM gc_notices WHERE delivery=?',key)
            if meta:
                r=gc.get(c,"""SELECT r.visit_at FROM gc_booking b JOIN reservations r ON b.rid=r.id JOIN gc_member m ON b.phone=m.phone
                  WHERE b.rid=? AND r.status='CONFIRMED' AND b.result='' AND m.guest_uid=?""",meta['rid'],row['uid'])
                valid=valid and r and meta['tag'].startswith(r['visit_at'][:16])
            if valid:
                try:api('message/push',dict(to=row['uid'],messages=[json.loads(row['body'])]),key)
                except Exception as ex:
                    if not isinstance(ex,urllib.error.HTTPError) or ex.code!=409:
                        logging.warning('guest line push: %s',type(ex).__name__)
                        with c:c.execute('UPDATE gline_queue SET next=?,tries=tries+1 WHERE id=?',(t+min(600,30*2**min(5,row['tries'])),key))
                        continue
            with c:c.execute('DELETE FROM gline_queue WHERE id=?',(key,))
def attach(c,uid,p):
    gc.check(not gc.get(c,'SELECT 1 FROM gc_member WHERE guest_uid=? AND phone<>?',uid,p),'すでに別の番号で登録されています。')
    gc.check(c.execute('UPDATE gc_member SET guest_uid=? WHERE phone=? AND (guest_uid IS NULL OR guest_uid=?)',(uid,p,uid)).rowcount,'別のLINEと連携済みです。Web会員情報から解除してください。')
def rank(m):return max(i for i,n in enumerate(gc.RANKS) if m['credit']>=n*gc.UNIT)
def details(b,shared=False):
    name,addr=place(b['seat'])
    guest=b['reservedFor'].removesuffix('様')
    text=f"{name}\n{b['day']} {b['clock']}　{b['party']}名様"
    if not shared or b['companionNamed']:text+='\n'+guest+'様のお名前でご予約を承っております。'
    if not shared:
        text+=f"\n{b['course']}　合計{b['amount']:,}円（税込）・当日精算"
        for k,v in [('dislike','苦手な食材'),('allergy','アレルギー')]:
            if b[k]:text+='\n'+v+'：'+b[k]
    text+='\n\n'+addr
    if shared:text+='\nhttps://www.google.com/maps/search/?api=1&query='+urllib.parse.quote(addr)+'\n公式ホームページ\n'+SITE
    return text+'\n\n'+NOTICE
def calendar_link(b):
    suffix=b['day']+'/'+b['clock'].replace(':','')+'/'+str(b['seat'])
    return uri('予定に追加',BOT+'/calendar/'+suffix+'.ics')
def calendar(h,path):
    match=re.fullmatch(r'/guest-line/calendar/(\d{4}-\d{2}-\d{2})/(\d{4})/([01])\.ics',path)
    try:
        day,clock,seat=match.groups()
        start=gc.datetime.strptime(day+clock,'%Y-%m-%d%H%M')
    except (ValueError,AttributeError):return h.send_json({},404)
    name,addr=place(int(seat))
    data='\r\n'.join(['BEGIN:VCALENDAR','VERSION:2.0','PRODID:-//Tsukiya//Guest//JA','BEGIN:VEVENT','UID:'+day+clock+seat+'@tsukiya','DTSTAMP:'+gc.datetime.now(gc.timezone.utc).strftime('%Y%m%dT%H%M%SZ'),'DTSTART:'+(start-timedelta(hours=9)).strftime('%Y%m%dT%H%M%SZ'),'DTEND:'+(start-timedelta(hours=6,minutes=30)).strftime('%Y%m%dT%H%M%SZ'),'SUMMARY:'+name,'LOCATION:'+addr,'END:VEVENT','END:VCALENDAR','']).encode()
    h.send_response(200)
    h.send_header('Content-Type','text/calendar; charset=utf-8')
    h.send_header('Content-Disposition','attachment; filename="tsukiya.ics"')
    h.send_header('Content-Length',str(len(data)))
    h.end_headers()
    h.wfile.write(data)
def confirmation(b,prefix=''):
    if not b:return message('現在のご予約はありません。',[('空席を見る','new')],'予約確認')
    buttons=[share('同伴者へ共有',details(b,True)),*location_buttons(b['seat']),calendar_link(b),uri('公式HP',SITE),('同伴者名を変更','rename'),('キャンセル手続き','cancel')]
    return message(prefix+details(b),buttons,'予約確認')
def save(c,user,state):
    c.execute('INSERT OR REPLACE INTO gline_state VALUES(?,?,?)',(user,json.dumps(state,ensure_ascii=False),time.time()+900))
def read(c,user):
    row=gc.get(c,'SELECT body FROM gline_state WHERE uid=? AND expires>?',user,time.time())
    return json.loads(row[0]) if row else {}
def otp_digest(app,uid,p,pin,salt):
    return hmac.new(app.TWILIO_AUTH_TOKEN.encode(),('line'+uid+p+salt+pin).encode(),hashlib.sha256).hexdigest()
def caption(value,size='sm',color='#D8D2C6',**kw):
    return dict(type='text',text=value,wrap=True,size=size,color=color,**kw)

def panel(title,body,*items):
    parts=[caption('西天満つきや   /   同伴予約','xs','#C9B58E'),
           caption(title,'xl','#F5F0E4',weight='bold'),
           dict(type='separator',color='#524B40'),caption(body),*items]
    return dict(type='flex',altText='西天満つきや｜同伴予約　'+title,
                contents=dict(type='bubble',size='mega',body=dict(type='box',layout='vertical',
                backgroundColor='#0B0B09',paddingAll='16px',spacing='md',contents=parts)))

def option(label,cmd,primary=False):
    return dict(type='button',style='primary',height='sm',color='#665435' if primary else '#302E29',action=post(label,cmd))

def grid(cells,width):
    rows=[]
    for i in range(0,len(cells),width):
        row=[]
        for label,key in cells[i:i+width]:
            cell=dict(type='box',layout='vertical',flex=1,justifyContent='center',height='54px',
                      cornerRadius='6px',backgroundColor='#39342B' if key else '#191916',
                      contents=[caption(label,'sm','#FFF9EB' if key else '#918D85',align='center')])
            if key:cell['action']=post(label.replace('\n',' '),key)
            row.append(cell)
        rows.append(dict(type='box',layout='horizontal',spacing='xs',contents=row))
    return rows

def available(app,c,day):
    return {n:v for n in range(2,9) if (v:=gc.stock(app,c,day,n)) and any(v['areas'])}

def day_label(day):
    return f"{day.month}/{day.day}（{'月火水木金土日'[day.weekday()]}）"

def handle(app,c,u,e,jobs):
    s=read(c,u)
    step=s.get('step','')
    m=gc.get(c,'SELECT * FROM gc_member WHERE guest_uid=?',u)
    p=m['phone'] if m else ''
    text=e.get('message',{}).get('text','').strip()
    data=e.get('postback',{}).get('data','')
    cmd=data[3:] if data.startswith('gc:') else {'同伴予約':'home','予約':'new','ご予約':'new','予約確認':'check','会員情報':'profile','メニュー':'home','やり直し':'home','中止':'home','配信停止':'stop'}.get(text,'')
    if e.get('type')=='follow':cmd='home'
    def send(body,buttons=(HOME,),stage='',**kw):
        save(c,u,dict(step=stage,**kw))
        title={'phone':'携帯電話番号','code':'SMS認証','shop':'在籍店舗','nickname':'源氏名',
               'referrer':'ご紹介者','agree':'ご登録内容の確認','name':'ご予約名の変更',
               'edit':'会員情報の変更','drop':'キャンセルの確認'}.get(stage)
        if not title:
            title={'profile':'会員情報・ご紹介','invite':'お知り合いにご紹介','accept':'VIPのご案内',
                   'home':'ご案内メニュー'}.get(cmd,'ご案内')
        return message(body,buttons,title)
    def ask(body,stage,**kw):
        if stage=='referrer':return send(body,[SKIP,HOME],stage,**kw)
        nonce=secrets.token_hex(5)
        save(c,u,dict(step=stage,nonce=nonce,**kw))
        return panel(dict(guest='ご予約名',dislike='苦手な食材',allergy='食物アレルギー')[stage],body,
                     option('源氏名で進む' if stage=='guest' else 'なし','omit:'+nonce,True),option('日付から選び直す','new'))
    def state():return gc.info(c,p)['state']
    def show(prefix=''):
        save(c,u,{})
        return confirmation(state()['book'],prefix)
    if e.get('type')=='unfollow' or cmd=='stop':
        c.execute('UPDATE gc_member SET guest_uid=NULL WHERE guest_uid=?',(u,))
        c.execute('DELETE FROM gline_queue WHERE uid=?',(u,))
        c.execute('DELETE FROM gline_state WHERE uid=?',(u,))
        return None if e.get('type')=='unfollow' else message('LINE連携と予約通知を停止しました。ご予約は維持されます。')
    if text.startswith('同伴予約連携 '):
        row=gc.lookup(c,'dedicated',text.split()[-1])
        gc.check(row,'連携コードが無効です。再度お試しください。')
        attach(c,u,row['value'])
        c.execute('DELETE FROM gc_token WHERE id=?',(row['id'],))
        return send('LINE連携が完了しました。',MENU)
    if not m and text in ('登録','登録・本人確認','紹介する'):
        cmd='invite' if text=='紹介する' else 'begin'
    if cmd=='invite':return send('ご紹介用の共通URLです。ご本人のLINEで「同伴予約」と送信してください。\n'+BOT,[share('LINEで紹介する','西天満つきや｜同伴予約\n'+BOT),HOME])
    if not m:
        if cmd=='begin':
            return send('ご本人の携帯電話番号を入力してください。SMSで認証コードをお送りします。',[HOME],'phone')
        if step=='phone' and text and not cmd:
            mobile=gc.phone(text)
            gc.throttle(c,[('sms'+mobile,60,1),('sms'+mobile,86400,6),('line:'+u,3600,5),('sms',86400,300)])
            pin=f'{secrets.randbelow(1000000):06d}'
            salt=secrets.token_hex(16)
            proof=otp_digest(app,u,mobile,pin,salt)
            jobs.append((mobile,pin))
            return send('末尾'+mobile[-4:]+'に届く同伴予約用の6桁の認証コードを、このトークに入力してください。5分間有効です。',[('番号を再入力','begin'),HOME],'code',phone=mobile,until=time.time()+300,proof=proof,salt=salt,tries=0)
        if step=='code' and not cmd:
            gc.check(time.time()<s['until'],'期限が切れました。最初からお試しください。')
            if not hmac.compare_digest(s['proof'],otp_digest(app,u,s['phone'],text,s['salt'])):
                s['tries']+=1
                if s['tries']>=5:return send('認証をやり直してください。',[('再認証','begin')])
                save(c,u,s)
                return message('コードが違います。もう一度入力してください。',[HOME])
            mobile=s['phone']
            if gc.get(c,'SELECT 1 FROM gc_member WHERE phone=?',mobile):
                attach(c,u,mobile)
                return send('ご登録済みの会員情報を引き継ぎました。',[('空席を見る','new'),('会員情報','profile')])
            return send('初回会員登録です。在籍店舗を入力してください。',[HOME],'shop',phone=mobile)
        if step in ('shop','nickname','referrer') and (text and not cmd or cmd=='skip' and step=='referrer'):
            s[step]='' if cmd=='skip' else gc.clean(text,24 if step=='nickname' else 40)
            s.pop('step')
            if step=='shop':return send('源氏名を入力してください。',[HOME],'nickname',**s)
            if step=='nickname':return ask('ご紹介者のお名前を入力してください（任意）。','referrer',**s)
            nonce=secrets.token_hex(8)
            return send(f"在籍店舗　{s['shop']}\n源氏名　{s['nickname']}\nご紹介者　{s['referrer'] or 'なし'}\n\n"+POLICY+'\n登録情報は本人確認・予約管理・来店実績と予約通知に使用します。',[('同意して登録','join:'+nonce),HOME],'agree',nonce=nonce,**s)
        if step=='agree' and cmd=='join:'+s['nonce']:
            gc.operate(app,c,s['phone'],dict(s,agree=True),'register',False)
            attach(c,u,s['phone'])
            return send('ご登録ありがとうございます。\n細客様、まいどおおきに。',MENU)
        save(c,u,{})
        return welcome_card()
    if cmd=='home':
        return send(RANK[rank(m)]+'様、まいどおおきに。\n下の「ご案内メニュー」からお選びください。',MENU)
    if cmd=='check':return show()
    if cmd=='profile':
        i=rank(m)
        remaining=f"\nあと{gc.RANKS[i+1]-m['credit']//gc.UNIT}回のご来店でランクアップします。" if i<4 else ''
        return send(f"{RANK[i]}　{m['nickname']}様\n在籍店舗　{m['shop']}\n携帯番号　下4桁 {p[-4:]}\nご紹介者　{m['referrer'] or 'なし'}\n来店 {m['visits']}回　直前取消 {m['late']}回　無断 {m['absent']}回"+remaining+('\n利用停止中' if gc.blocked(m) else '')+('\nVIP会員' if m['vip']==2 else ''),[('登録URLを紹介','invite'),('在籍店舗を変更','shop'),('源氏名を変更','nickname')]+([('VIP招待を受ける','accept')] if m['vip']==1 else [])+[HOME])
    if cmd=='accept':
        gc.operate(app,c,p,{},'accept',False)
        return send('VIP会員に登録しました。',MENU)
    if cmd in ('shop','nickname'):return send('変更後の'+('在籍店舗' if cmd=='shop' else '源氏名')+'を入力してください。',[HOME],'edit',field=cmd)
    if step=='edit' and text and not cmd:
        gc.operate(app,c,p,{**dict(m),s['field']:text},'edit',False)
        return send('会員情報を変更しました。',MENU)
    if cmd in ('cancel','rename'):
        b=state()['book']
        if not b:return show()
        ref=dict(rid=b['id'],amount=b['amount'],visit=b['day']+'T'+b['clock'])
        if cmd=='rename':return send('同伴の方のお名前を入力してください。源氏名でご予約の場合、共有案内には予約名を記載しません。',[('源氏名に戻す','skip'),HOME],'name',ref=ref)
        nonce=secrets.token_hex(8)
        late=(date.fromisoformat(b['day'])-gc.now().date()).days<=3
        fee=b['amount'] if late else 0
        return send(f"{b['day']} {b['clock']} {b['party']}名様\nキャンセル料 {fee:,}円\n"+POLICY+'\n本当に取り消しますか？',[('取消を確定','drop:'+nonce),('予約を残す','check')],'drop',ref=ref,nonce=nonce,late=late)
    if step=='drop' and cmd=='drop:'+s['nonce']:
        gc.check(s['late']==((date.fromisoformat(s['ref']['visit'][:10])-gc.now().date()).days<=3),'日付が変わりました。再度ご確認ください。')
        result=gc.operate(app,c,p,s['ref'],'cancel',False)['state']
        return send('予約を取り消しました。'+('ご利用停止となりました。' if result['count']>=2 else ''),MENU)
    if step=='name' and (cmd=='skip' or text and not cmd):
        gc.operate(app,c,p,dict(s['ref'],name='' if cmd else text),'name',False)
        return show('予約名を変更しました。\n')
    if cmd=='new':
        if gc.blocked(m):return send('現在、同伴予約のご利用を停止しております。',MENU)
        if state()['book']:return show('すでにご予約があります。\n')
        app.booking_blocks.ensure_allowed(c,p)
        cells=[]
        today=gc.now().date()
        for i in range(15):
            day=today+timedelta(days=i)
            free=any(v and any(v['areas']) for v in (gc.stock(app,c,day,n) for n in range(2,9)))
            cells.append((f"{day.month}/{day.day}\n"+'月火水木金土日'[day.weekday()], 'date:'+day.isoformat() if free else None))
        save(c,u,dict(step='date'))
        return panel('空席カレンダー',RANK[rank(m)]+'様、まいどおおきに。\n18:00 開始　｜　14日先まで\n'+
                     ('明るい日付からご希望の日をお選びください。' if any(k for _,k in cells) else '現在ご案内できる日程はありません。'),*grid(cells,5))
    if re.fullmatch(r'date:\d{4}-\d{2}-\d{2}',cmd):
        day=date.fromisoformat(cmd[5:])
        app.booking_blocks.ensure_allowed(c,p)
        choices=available(app,c,day)
        if not choices:return send('空席が変わりました。',[('日付を選び直す','new')])
        save(c,u,dict(step='party',day=day.isoformat()))
        cells=[(str(n)+'名',f'party:{day}:{n}' if n in choices else None) for n in range(2,9)]
        return panel('ご利用人数',day_label(day)+'　18:00\nご本人を含む人数をお選びください。',*grid(cells,4),option('日付を選び直す','new'))
    if step=='party' and s.get('day') and cmd.startswith('party:'+s['day']+':') and re.fullmatch('[2-8]',cmd.split(':')[-1]):
        day=date.fromisoformat(s['day'])
        n=int(cmd[-1])
        stock=gc.stock(app,c,day,n)
        if not stock or not any(stock['areas']):return send('空席が変わりました。',[('日付を選び直す','new')])
        nonce=secrets.token_hex(5)
        save(c,u,dict(step='venue',nonce=nonce,draft=dict(day=str(day),party=n,amount=n*stock['price'])))
        buttons=[option(place(i)[0].replace('西天満つきや ',''),f'venue:{nonce}:{i}',True) for i,r in enumerate(stock['areas']) if r]
        return panel('店舗のご選択',day_label(day)+f'　18:00　{n}名様\n'+stock['course']+f"\n合計 {n*stock['price']:,}円（税込）・当日精算",*buttons,option('人数を変更','date:'+str(day)))
    if step=='venue' and s.get('nonce') and cmd in ['venue:'+s.get('nonce','')+':'+str(i) for i in (0,1)]:
        x=dict(s['draft'],seat=int(cmd[-1]))
        return ask(place(x['seat'])[0]+'\n'+NOTICE+'\n\n同伴の方のお名前をトークにご入力ください。そのお名前でご予約を承ります。','guest',draft=x)
    if step in ('guest','dislike','allergy') and ((s.get('nonce') and cmd=='omit:'+s['nonce']) or text and not cmd):
        x=s['draft']
        x['name' if step=='guest' else step]='' if cmd else gc.clean(text,dict(guest=48,dislike=120,allergy=160)[step])
        if step=='guest':return ask('苦手な食材があれば、対象の方と食材をご入力ください。','dislike',draft=x)
        if step=='dislike':return ask('食物アレルギーはございますか？ 対象の方と食材をご入力ください。対応の可否は店舗へご確認ください。','allergy',draft=x)
        nonce=secrets.token_hex(8)
        b=dict(x,clock='18:00',course=app.bookable_course(date.fromisoformat(x['day']))[0],reservedFor=x['name'] or m['nickname'])
        save(c,u,dict(step='confirm',draft=x,nonce=nonce))
        return panel('ご予約内容の確認（未確定）',details(b)+'\n\n'+POLICY,option('同意して予約確定','book:'+nonce,True),option('選び直す','new'))
    if step=='confirm' and cmd=='book:'+s['nonce']:
        result=gc.operate(app,c,p,dict(s['draft'],agree=True),'book',False,via_line=True)
        return show('ご予約を承りました。\n')
    return send('下の「ご案内メニュー」からお選びください。',MENU)

def respond(app,u,reply,msg,jobs):
    if jobs:
        try:
            p,pin=jobs[0]
            if not app.send_sms(p,body='西天満つきや 同伴予約専用 '+pin+'（5分間有効）。専用ボット以外に教えないでください。').get('sid'):raise ValueError()
        except Exception:
            msg=message('SMSを送信できませんでした。時間をおいてお試しください。',[('再認証','begin')])
    try:
        try:api('message/reply',dict(replyToken=reply,messages=[msg]))
        except urllib.error.HTTPError as exc:
            if exc.code!=400 or msg.get('type')!='flex':raise
            logging.warning('guest LINE card rejected')
            msg=dict(type='text',text='下の「ご案内メニュー」からもう一度お選びください。初回の本人確認は「登録」と入力してください。')
            api('message/reply',dict(replyToken=reply,messages=[msg]))
    except Exception as exc:logging.warning('guest LINE reply: %s',type(exc).__name__)

def webhook(h,app):
    key=secret('SECRET')
    if not key or not secret('ACCESS_TOKEN'):return h.send_json({'error':'channel not configured'},503)
    size=int(h.headers.get('Content-Length','0'))
    if not 0<size<=1048576:return h.send_json({},400)
    raw=h.rfile.read(size)
    sig=base64.b64encode(hmac.new(key.encode(),raw,hashlib.sha256).digest())
    if not hmac.compare_digest(sig,h.headers.get('X-Line-Signature','').encode()):return h.send_json({},403)
    try:
        data=json.loads(raw)
        if not isinstance(data.get('events'),list) or not data.get('destination') or identity()['userId']!=data['destination']:return h.send_json({},403)
        with closing(app.con()) as c:
            with c:c.execute("INSERT OR REPLACE INTO gline_settings VALUES('verified',?)",(gc.digest(key+secret('ACCESS_TOKEN')),))
            for e in data['events']:
                src=e.get('source',{})
                uid=src.get('userId','')
                if src.get('type')!='user' or not re.fullmatch('U[0-9a-f]{32}',uid) or not e.get('webhookEventId'):continue
                if e.get('type') not in ('message','postback','follow','unfollow'):continue
                jobs=[]
                with c:
                    c.execute('BEGIN IMMEDIATE')
                    if not c.execute('INSERT OR IGNORE INTO gline_seen VALUES(?,?)',(e['webhookEventId'],time.time())).rowcount:continue
                    c.execute('SAVEPOINT step')
                    try:msg=handle(app,c,uid,e,jobs)
                    except Exception as exc:
                        c.execute('ROLLBACK TO step')
                        jobs.clear()
                        if not isinstance(exc,ValueError):logging.error('guest LINE action: %s',type(exc).__name__)
                        body=str(exc) if type(exc)==ValueError and not str(exc).isascii() else '操作を完了できませんでした。入力内容や予約状況をご確認ください。'
                        msg=message(body,[HOME])
                    c.execute('RELEASE step')
                if msg and e.get('replyToken'):POOL.submit(respond,app,uid,e['replyToken'],msg,jobs)
        return h.send_json({'ok':True})
    except Exception as exc:
        logging.error('guest webhook: %s',type(exc).__name__)
        return h.send_json({},503)

def welcome_card():
    body=[dict(type='text',text='西天満つきや',size='sm',color='#D8D2C6',align='center'),
          dict(type='text',text='同伴予約',size='xxl',weight='bold',align='center',color='#F5F0E4'),
          dict(type='separator',color='#756F63',margin='lg'),
          dict(type='text',text='まいどおおきに。\n初回のみ、SMSでご本人確認をお願いします。Webでご登録済みの方は、会員情報を引き継げます。',wrap=True,size='md',color='#F5F0E4',margin='lg')]
    body.append(dict(type='button',style='primary',color='#554D3F',margin='xl',action=post('登録・本人確認','begin')))
    body.append(dict(type='button',style='link',color='#F5F0E4',height='sm',action=post('紹介する','invite')))
    return dict(type='flex',altText='西天満つきや｜同伴予約　初回のご登録・本人確認',contents=dict(type='bubble',size='mega',body=dict(type='box',layout='vertical',spacing='sm',paddingAll='22px',backgroundColor='#0B0B09',contents=body)))

_menu_next=0
def ensure_guest_menu(c):
    global _menu_next
    if time.time()<_menu_next:return
    _menu_next=time.time()+300
    try:
        from pathlib import Path
        key='guest-menu-v1'
        if gc.get(c,'SELECT 1 FROM gline_settings WHERE k=?',key):
            _menu_next=float('inf')
            return
        if identity().get('basicId')!='@842vtfkc':return
        image=(Path(__file__).parent/'public/images/guest-menu.jpg').read_bytes()
        name='tsukiya-guest-'+hashlib.sha256(image).hexdigest()[:12]
        areas=[dict(bounds=dict(x=x,y=y,width=w,height=h),action=post(label,cmd))
               for x,y,w,h,label,cmd in [(0,124,768,544,'ご予約','new'),(768,124,768,544,'予約確認','check'),(0,668,1536,356,'会員情報・ご紹介','profile')]]
        spec=dict(size=dict(width=1536,height=1024),selected=True,name=name,chatBarText='ご案内メニュー',areas=areas)
        api('richmenu/validate',spec)
        existing=next((v for v in api('richmenu/list')['richmenus'] if v['name']==name),None)
        rid=(existing or api('richmenu',spec))['richMenuId']
        def content(data=None):
            req=urllib.request.Request('https://api-data.line.me/v2/bot/richmenu/'+rid+'/content',data=data,headers={'Authorization':'Bearer '+secret('ACCESS_TOKEN'),'Content-Type':'image/jpeg'})
            with urllib.request.urlopen(req,timeout=15) as resp:return resp.read()
        uploaded=None
        if existing:
            try:uploaded=content()
            except urllib.error.HTTPError as exc:
                if exc.code!=404:raise
        if uploaded is None:
            content(image)
            uploaded=content()
        if uploaded!=image or api('richmenu/'+rid)['areas']!=areas:raise ValueError('menu mismatch')
        api('user/all/richmenu/'+rid,{})
        if api('user/all/richmenu')['richMenuId']!=rid:raise ValueError('default mismatch')
        with c:c.execute('INSERT OR REPLACE INTO gline_settings VALUES(?,?)',(key,rid))
        _menu_next=float('inf')
        print('guest menu installed and verified',flush=True)
    except Exception as exc:
        logging.error('guest menu setup: %s %s',type(exc).__name__,getattr(exc,'code',''))
