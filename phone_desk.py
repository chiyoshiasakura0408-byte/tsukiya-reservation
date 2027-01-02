"""Reservation phone desk. No outbound calls or number provisioning via REST."""
import base64
from contextlib import closing
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

import booking_blocks

ROOT = '/webhooks/voice/'
ENTRY = ROOT + 'incoming'
ADMIN = '/phone-desk'
MOBILE = re.compile(r'\+81[6789]0[0-9]{8}')
JP = re.compile(r'\+81[1-9][0-9]{8,9}')
CALL = re.compile(r'CA[0-9a-fA-F]{32}')
SMS = re.compile(r'(?:SM|MM)[0-9a-fA-F]{32}')
JST = timezone(timedelta(hours=9))
LOCK = threading.Lock()
_snapshot = {}
UNAVAILABLE = '恐れ入りますが、ただいま電話に出られません。お時間をおいておかけ直しください。'
END = 'お電話ありがとうございました。'
STATUS = {'accepted':0, 'queued':1, 'sending':2, 'sent':3, 'failed':4, 'undelivered':4, 'delivered':4}


def origin(app):
    base = app.APP_BASE_URL.rstrip('/')
    u = urlsplit(base)
    return base if u.scheme == 'https' and u.hostname and u.netloc == u.hostname and not (u.query or u.fragment or u.path) else ''


def target():
    phone = os.getenv('VOICE_FORWARD_TO','').strip()
    return phone if MOBILE.fullmatch(phone) else ''


def read_twilio(app, url):
    auth = base64.b64encode(f'{app.TWILIO_ACCOUNT_SID}:{app.TWILIO_AUTH_TOKEN}'.encode()).decode()
    with urlopen(Request(url, headers={'Authorization':'Basic '+auth}),timeout=4) as f:
        return json.load(f)


def inspect_account(app):
    """Read-only checks. Never log numbers, account identifiers or response bodies."""
    global _snapshot
    with LOCK:
        if time.time()-_snapshot.get('checked',0) < 30:
            return
        sid = app.TWILIO_ACCOUNT_SID
        root = 'https://api.twilio.com/2010-04-01/Accounts/'+sid
        info = dict(account='unknown', numbers=None, japan=None, configured=[], bundle=None)
        if re.fullmatch('AC[0-9a-fA-F]{32}',sid) and app.TWILIO_AUTH_TOKEN:
            try:
                meta = read_twilio(app,root+'.json')
                if meta.get('sid') == sid and meta.get('status') in ('active','closed','suspended'):
                    info['account'] = meta['status']
            except Exception:
                pass
            try:
                data = read_twilio(app,root+'/IncomingPhoneNumbers.json?PageSize=1000')
                numbers = []
                for n in data['incoming_phone_numbers']:
                    phone = n['phone_number']
                    if (n.get('account_sid')==sid and JP.fullmatch(phone) and
                            n.get('capabilities',{}).get('voice') and n.get('status','in-use')=='in-use'):
                        numbers.append(phone)
                        if (n.get('voice_url')==origin(app)+ENTRY and n.get('voice_method')=='POST'
                                and not n.get('voice_application_sid') and not n.get('trunk_sid')):
                            info['configured'].append(phone)
                info['numbers'] = numbers
                info['partial'] = bool(data.get('next_page_uri'))
            except Exception:
                pass
            try:
                jp = read_twilio(app,'https://voice.twilio.com/v1/DialingPermissions/Countries/JP')
                if isinstance(jp.get('low_risk_numbers_enabled'),bool):
                    info['japan'] = jp['low_risk_numbers_enabled']
            except Exception:
                pass
            try:
                bundles = read_twilio(app,'https://numbers.twilio.com/v2/RegulatoryCompliance/Bundles?IsoCountry=JP&NumberType=national&PageSize=100')
                states = {b['status'] for b in bundles['results']}
                info['bundle'] = next((x for x in ('twilio-approved','provisionally-approved','in-review',
                    'pending-review','draft','twilio-rejected') if x in states), 'unknown' if states else 'none')
            except Exception:
                pass
        info['checked'] = int(time.time())
        _snapshot = info
        count = len(info['numbers']) if info['numbers'] is not None else 'unknown'
        print('Phone desk check: account=%s domestic=%s japan=%s linked=%d target=%s sms_config=%s jp_national=%s' %
              (info['account'],count,info['japan'],len(info['configured']),bool(target()),bool(app.TWILIO_FROM_NUMBER),info['bundle']),flush=True)


def connect(app):
    c = sqlite3.connect(app.DB, timeout=3)
    c.row_factory = sqlite3.Row
    c.execute('''CREATE TABLE IF NOT EXISTS phone_calls(
        call TEXT PRIMARY KEY, ticket TEXT UNIQUE NOT NULL, created INTEGER NOT NULL,
        caller TEXT NOT NULL, voice TEXT NOT NULL, stage TEXT NOT NULL,
        choice TEXT, sms_id TEXT, sms_status TEXT, notice TEXT)''')
    c.execute('CREATE INDEX IF NOT EXISTS phone_age ON phone_calls(created)')
    return c


def number(value):
    raw = str(value or '')
    if re.fullmatch('0[1-9][0-9]{8,9}',raw):
        raw = '+81'+raw[1:]
    return raw if JP.fullmatch(raw) else ''


def owner(app,c):
    user = app.concierge.setting(c,'owner')
    if os.getenv('LINE_CHANNEL_ACCESS_TOKEN') and app.concierge.owner_notifications.OWNER_ID.fullmatch(user or ''):
        return user
    return ''


def allowed(c, phone):
    if not phone or phone==target():
        return False
    try:
        booking_blocks.ensure_allowed(c,phone=phone)
        return True
    except booking_blocks.BookingBlocked:
        return False


def signed(app,path,raw,sig):
    if not app.TWILIO_AUTH_TOKEN or not app.TWILIO_ACCOUNT_SID or not origin(app):
        return None
    try:
        pairs = parse_qsl(raw.decode(),keep_blank_values=True,errors='strict',strict_parsing=True,max_num_fields=150)
        p = dict(pairs)
        if len(p)!=len(pairs) or p.get('AccountSid')!=app.TWILIO_ACCOUNT_SID:
            return None
        payload = origin(app)+path+''.join(k+v for k,v in sorted(pairs))
        key = os.getenv('VOICE_SIGNING_KEY','') if not path.startswith(ROOT+'status/') else ''
        digest = hmac.new((key or app.TWILIO_AUTH_TOKEN).encode(),payload.encode(),'sha256' if key else 'sha1')
        return p if hmac.compare_digest(base64.b64encode(digest.digest()),sig.encode()) else None
    except (ValueError,UnicodeError):
        return None


def say(root, message):
    ET.SubElement(root,'Say',language='ja-JP').text = message


def finish(message=None):
    r = ET.Element('Response')
    if message:
        say(r,message)
    ET.SubElement(r,'Hangup')
    return r


def prompt(url,message):
    r = ET.Element('Response')
    g = ET.SubElement(r,'Gather',input='dtmf',numDigits='1',timeout='5',action=url,method='POST')
    say(g,message)
    ET.SubElement(r,'Hangup')
    return r


def start(app,c,p,now):
    call = p.get('CallSid','')
    source,voice = number(p.get('From')),number(p.get('To'))
    if (_snapshot.get('account') in ('suspended','closed') or not CALL.fullmatch(call) or p.get('Direction')!='inbound' or not target()
            or not voice or voice not in _snapshot.get('configured',[]) or voice==target()
            or source in (voice,target()) or _snapshot.get('japan') is False):
        return finish(UNAVAILABLE)
    c.execute('DELETE FROM phone_calls WHERE created<?',(now-90*86400,))
    ticket = secrets.token_hex(16)
    inserted = c.execute("""INSERT OR IGNORE INTO phone_calls(call,ticket,created,caller,voice,stage)
                            VALUES(?,?,?,?,?,'ringing')""",(call,ticket,now,source,voice))
    if not inserted.rowcount:
        return finish()
    r = ET.Element('Response')
    base = origin(app)+ROOT
    dial = ET.SubElement(r,'Dial',callerId=voice,answerOnBridge='true',timeout='15',
                         action=base+'result/'+ticket,method='POST')
    ET.SubElement(dial,'Number',url=base+'screen/'+ticket,method='POST').text=target()
    return r


def result(app,c,row,p):
    if row['stage']=='answered':
        return finish()
    if row['stage']!='ringing' or p.get('DialCallStatus') not in ('completed','no-answer','busy','failed','canceled'):
        return finish()
    phone = row['caller']
    choices = ''
    message = 'お電話ありがとうございます。西天満つきやでございます。ただいま電話に出られません。'
    if allowed(c,phone):
        if MOBILE.fullmatch(phone) and app.TWILIO_FROM_NUMBER:
            choices += '1'
            message += 'この携帯電話に予約ページをショートメッセージでお送りしてよろしければ、1番を。'
        if owner(app,c):
            choices += '2'
            message += '折り返しのお電話をご希望の場合は、2番を押してください。'
    if choices=='1':
        message = message.removesuffix('を。')+'を押してください。'
    c.execute('UPDATE phone_calls SET stage=?, choice=? WHERE call=?',
              ('menu' if choices else 'missed',choices,row['call']))
    return prompt(origin(app)+ROOT+'choose/'+row['ticket'],message) if choices else finish(UNAVAILABLE)


def delivery(c,row,sid,status):
    if (row['stage']!='sms' or not SMS.fullmatch(sid) or status not in STATUS or
            row['sms_id'] not in (None,sid) or STATUS.get(row['sms_status'],-1)>=STATUS[status]):
        return
    c.execute('UPDATE phone_calls SET sms_id=?,sms_status=? WHERE call=?',(sid,status,row['call']))


def choose(app,c,row,digit,now):
    phone = row['caller']
    if row['stage']!='menu':
        return finish()
    if digit not in ('1','2') or digit not in row['choice'] or not allowed(c,phone):
        c.execute("UPDATE phone_calls SET stage='missed' WHERE call=?",(row['call'],))
        return finish(END)
    stage = 'sms' if digit=='1' else 'callback'
    if c.execute("SELECT 1 FROM phone_calls WHERE caller=? AND stage=? AND created>? LIMIT 1",
                 (phone,stage,now-300)).fetchone():
        c.execute("UPDATE phone_calls SET stage='repeat' WHERE call=?",(row['call'],))
        return finish('短時間に複数のお申し込みがありました。しばらくお待ちください。')
    if digit=='2':
        user = owner(app,c)
        if not user:
            return finish(UNAVAILABLE)
        local = '0'+phone[3:]
        stamp = datetime.fromtimestamp(row['created'],JST).strftime('%m月%d日 %H時%M分')
        msg = f'【予約電話・折り返し希望】\n{stamp}\n{local}\n{origin(app)}{ADMIN}'
        key = app.concierge.enqueue(c,user,[app.concierge.text_message(msg,False)],channel='owner',kind='phone-callback')
        c.execute("UPDATE phone_calls SET stage='callback', notice=? WHERE call=?",(key,row['call']))
        return finish('折り返しのご希望を承りました。'+END)
    if not MOBILE.fullmatch(phone) or not app.TWILIO_FROM_NUMBER:
        return finish(UNAVAILABLE)
    if c.execute("SELECT count(*) FROM phone_calls WHERE stage='sms' AND created>?",(now-3600,)).fetchone()[0]>=50:
        c.execute("UPDATE phone_calls SET stage='limit' WHERE call=?",(row['call'],))
        return finish(UNAVAILABLE)
    # Reserve this consent atomically before network I/O. Never retry an ambiguous POST.
    c.execute("UPDATE phone_calls SET stage='sms',sms_status='unknown' WHERE call=?",(row['call'],))
    c.commit()
    try:
        out = app.send_sms(phone,body='【西天満つきや】空席確認・ご予約はこちらです。\n'+origin(app)+'/book',
                           status_callback=origin(app)+ROOT+'status/'+row['ticket'])
        sid = out.get('sid','')
        if not SMS.fullmatch(sid):
            raise ValueError()
        c.execute('BEGIN IMMEDIATE')
        current = c.execute('SELECT * FROM phone_calls WHERE call=?',(row['call'],)).fetchone()
        delivery(c,current,sid,out.get('status') or 'accepted')
        if out.get('status') in ('failed','undelivered') or current['sms_status'] in ('failed','undelivered'):
            raise ValueError()
    except Exception:
        print('Phone desk SMS needs review',flush=True)
        return finish('送信を確認できませんでした。恐れ入りますが、西天満つきやの公式サイトをご覧ください。')
    return finish('ご予約ページの送信を受け付けました。'+END)


def dispatch(app,c,path,p,now):
    c.execute('BEGIN IMMEDIATE')
    if path==ENTRY:
        return start(app,c,p,now)
    action,ticket = path[len(ROOT):].split('/')
    row = c.execute('SELECT * FROM phone_calls WHERE ticket=?',(ticket,)).fetchone()
    if not row:
        return finish()
    if action=='status':
        if number(p.get('To'))==row['caller']:
            status = p.get('MessageStatus','')
            delivery(c,row,p.get('MessageSid',''),status)
            if status in ('failed','undelivered') and row['sms_status']!=status:
                print('Phone desk SMS delivery needs review',flush=True)
        return None
    if action in ('screen','accept'):
        if row['stage']!='ringing' or number(p.get('To'))!=target() or not target() or now-row['created']>120:
            return finish()
        if action=='screen':
            return prompt(origin(app)+ROOT+'accept/'+ticket,'つきやの予約電話です。通話するには、1番を押してください。')
        if p.get('Digits')=='1':
            c.execute("UPDATE phone_calls SET stage='answered' WHERE call=?",(row['call'],))
            return ET.Element('Response')
        return finish()
    if p.get('CallSid')!=row['call'] or number(p.get('To'))!=row['voice'] or now-row['created']>240:
        return finish()
    if action=='result':
        return result(app,c,row,p)
    return choose(app,c,row,p.get('Digits',''),now)


def webhook(h,app):
    path = h.path
    if (not re.fullmatch(ROOT+r'(incoming|(?:screen|accept|result|choose|status)/[0-9a-f]{32})',path)
            or not 0<int(h.headers.get('Content-Length','0'))<=32768
            or h.headers.get_content_type()!='application/x-www-form-urlencoded'
            or len(h.headers.get_all('X-Twilio-Signature',[]))!=1):
        h.close_connection=True
        return h.send_json({},403)
    data = signed(app,path,h.read_raw(),h.headers['X-Twilio-Signature'])
    if data is None:
        return h.send_json({},403)
    try:
        with closing(connect(app)) as c, c:
            xml = dispatch(app,c,path,data,int(time.time()))
    except Exception:
        print('Phone desk webhook error',flush=True)
        return h.send_json({},503)
    body = ET.tostring(xml,encoding='utf-8',xml_declaration=True) if xml is not None else b''
    h.send_response(200 if body else 204)
    h.send_header('Content-Type','text/xml; charset=utf-8')
    h.send_header('Cache-Control','no-store')
    h.send_header('Content-Length',str(len(body)))
    h.end_headers()
    h.wfile.write(body)


def admin(h,app,refresh=False):
    if not h.auth():
        return h.send_json({},401) if refresh else h.redirect('/login')
    if not refresh:
        return h.send_html((app.BASE/'phone_desk.html').read_text(encoding='utf-8'),loader=False)
    if (not origin(app) or h.headers.get_all('Origin')!=[origin(app)] or
            h.headers.get('X-Tsukiya-Action')!='phone-desk' or int(h.headers.get('Content-Length','0'))!=0):
        h.close_connection=True
        return h.send_json({},403)
    inspect_account(app)
    info = _snapshot.copy()
    info.update(webhook=origin(app)+ENTRY, mobile=('•••• '+target()[-4:] if target() else ''),
                sms=bool(app.TWILIO_FROM_NUMBER))
    with closing(connect(app)) as c:
        info['line']=bool(owner(app,c))
        rows=c.execute("""SELECT p.created,p.caller,p.stage,p.sms_status,o.state AS notification
            FROM phone_calls p LEFT JOIN concierge_outbox o ON p.notice=o.id
            WHERE p.created>? ORDER BY p.created DESC, p.rowid DESC LIMIT 100""",
            (time.time()-90*86400,)).fetchall()
        names={}
        if rows:
            for customer in c.execute("SELECT phone,name FROM customers WHERE phone<>''"):
                key=booking_blocks.phone_key(customer['phone'])
                if key:
                    names[key]=customer['name'] if key not in names else ''
        history=[]
        for row in rows:
            item=dict(row)
            item['caller']=booking_blocks.phone_key(row['caller'])
            item['name']=names.get(item['caller'],'')
            item['time']=datetime.fromtimestamp(row['created'],JST).strftime('%m/%d %H:%M')
            if row['stage'] in ('ringing','menu') and time.time()-row['created']>240:
                item['stage']='missed'
            history.append(item)
        info['calls']=history
    return h.send_json(info,headers={'Cache-Control':'no-store'})
