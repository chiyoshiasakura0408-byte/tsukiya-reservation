"""Offline tests. No messaging, dialing, or real customer data."""
import base64
import hashlib
import hmac
import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

import booking_blocks
import phone_desk as desk


class PhoneTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env=patch.dict(os.environ,{'VOICE_FORWARD_TO':'+818000000000','LINE_CHANNEL_ACCESS_TOKEN':'fake'},clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.voice='+815000000000'
        self.caller='+819000000000'
        self.sid='SM'+'2'*32
        self.app=SimpleNamespace(DB=tmp.name+'/db',TWILIO_ACCOUNT_SID='AC'+'3'*32,
            TWILIO_AUTH_TOKEN='test-token',TWILIO_FROM_NUMBER='mock',APP_BASE_URL='https://example.test',
            send_sms=Mock(return_value={'sid':self.sid,'status':'queued'}),concierge=Mock())
        self.app.concierge.setting.return_value='owner'
        self.app.concierge.owner_notifications.OWNER_ID=re.compile('owner')
        self.app.concierge.enqueue.return_value='notice'
        self.call='CA'+'a'*32
        prior=desk._snapshot
        self.addCleanup(setattr,desk,'_snapshot',prior)
        desk._snapshot={'configured':[self.voice],'japan':True}
        self.c=desk.connect(self.app)
        self.addCleanup(self.c.close)
        self.c.execute('CREATE TABLE customers(id INTEGER,phone TEXT,name TEXT,email TEXT)')
        self.c.execute('CREATE TABLE concierge_outbox(id TEXT,state TEXT)')
        booking_blocks.schema(self.c)
        self.c.commit()

    def post(self,path,**args):
        p=dict(AccountSid=self.app.TWILIO_ACCOUNT_SID,From=self.caller,To=self.voice,
               Direction='inbound',CallSid=self.call)
        p.update(args)
        raw=urlencode(p).encode()
        sig=base64.b64encode(hmac.new(b'test-token',(self.app.APP_BASE_URL+path+
             ''.join(k+p[k] for k in sorted(p))).encode(),hashlib.sha1).digest()).decode()
        h=Mock(path=path,headers=Message(),wfile=BytesIO())
        h.headers['Content-Type']='application/x-www-form-urlencoded'
        h.headers['Content-Length']=str(len(raw))
        h.headers['X-Twilio-Signature']=sig
        h.read_raw.return_value=raw
        desk.webhook(h,self.app)
        self.assertIn(h.send_response.call_args.args[0],(200,204))
        return ET.fromstring(h.wfile.getvalue() or b'<Response/>')

    def start(self):
        xml=self.post(desk.ENTRY)
        dial=xml.find('Dial')
        self.assertEqual(dial.get('timeout'),'15')
        self.assertEqual(dial.find('Number').text,desk.target())
        self.ticket=dial.get('action').split('/')[-1]

    def route(self,verb):
        return desk.ROOT+verb+'/'+self.ticket

    def menu(self,status='no-answer'):
        self.start()
        return self.post(self.route('result'),DialCallStatus=status)

    def test_answer(self):
        self.start()
        self.assertIsNotNone(self.post(self.route('screen'),To=desk.target()).find('Gather'))
        self.assertEqual(len(self.post(self.route('accept'),Digits='1',To=desk.target())),0)
        self.assertIsNone(self.post(self.route('result'),DialCallStatus='completed').find('Gather'))
        self.post(self.route('choose'),Digits='1')
        self.app.send_sms.assert_not_called()

    def test_voicemail_no_accept(self):
        self.assertIsNotNone(self.menu('completed').find('Gather'))
        self.app.send_sms.assert_not_called()

    def test_inbound_only(self):
        self.assertIsNone(self.post(desk.ENTRY,To='+815000000111').find('Dial'))
        self.assertIsNone(self.post(desk.ENTRY,Direction='outbound-dial').find('Dial'))
        self.assertIsNone(self.post(desk.ENTRY,From=desk.target()).find('Dial'))
        desk._snapshot={}
        self.assertIsNone(self.post(desk.ENTRY).find('Dial'))

    def test_menu_only(self):
        self.menu()
        self.post(self.route('choose'),Digits='9')
        self.app.send_sms.assert_not_called()
        self.app.concierge.enqueue.assert_not_called()

    def test_sms_and_receipts(self):
        self.menu()
        self.post(self.route('choose'),Digits='1')
        kw=self.app.send_sms.call_args
        self.assertEqual(kw.args[0],self.caller)
        self.assertIn('https://example.test/book',kw.kwargs['body'])
        self.assertTrue(kw.kwargs['status_callback'].endswith(self.route('status')))
        for s in ['delivered','sent']:
            self.post(self.route('status'),To=self.caller,MessageSid=self.sid,MessageStatus=s)
        self.assertEqual(self.c.execute('SELECT sms_status FROM phone_calls').fetchone()[0],'delivered')
        self.call='CA'+'f'*32
        self.menu()
        self.post(self.route('choose'),Digits='1')
        self.app.send_sms.assert_called_once()

    def test_double(self):
        self.menu('busy')
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _:self.post(self.route('choose'),Digits='1'),range(4)))
        self.app.send_sms.assert_called_once()

    def test_callback(self):
        self.caller='+81600000000'
        g=self.menu('busy').find('Gather/Say').text
        self.assertNotIn('1番',g)
        self.assertIn('2番',g)
        for _ in range(2):
            self.post(self.route('choose'),Digits='2')
        self.app.send_sms.assert_not_called()
        self.app.concierge.enqueue.assert_called_once()
        self.assertEqual(self.app.concierge.enqueue.call_args.kwargs['channel'],'owner')

    def test_anonymous(self):
        self.caller='anonymous'
        self.assertIsNone(self.menu().find('Gather'))
        self.post(self.route('choose'),Digits='1')
        self.app.send_sms.assert_not_called()

    def test_block(self):
        self.c.execute("INSERT INTO customers VALUES(1,'090-0000-0000','test','')")
        self.c.execute("INSERT INTO customer_booking_blocks(customer_id,active,updated_at) VALUES(1,1,'')")
        self.c.commit()
        self.assertIsNone(self.menu().find('Gather'))
        self.post(self.route('choose'),Digits='1')
        self.app.send_sms.assert_not_called()

    def test_tamper(self):
        self.assertIsNone(desk.signed(self.app,desk.ENTRY,b'AccountSid='+self.app.TWILIO_ACCOUNT_SID.encode(),'invalid'))
        self.menu()
        self.post(self.route('choose'),Digits='1',CallSid='CA'+'c'*32)
        self.app.send_sms.assert_not_called()

    def test_timeout(self):
        self.menu()
        self.app.send_sms.side_effect=TimeoutError()
        for _ in range(2):
            self.post(self.route('choose'),Digits='1')
        self.app.send_sms.assert_called_once()
        self.assertEqual(self.c.execute('SELECT sms_status FROM phone_calls').fetchone()[0],'unknown')

    def test_probe(self):
        entry={'phone_number':self.voice,'account_sid':self.app.TWILIO_ACCOUNT_SID,
               'voice_url':self.app.APP_BASE_URL+desk.ENTRY,'voice_method':'POST','capabilities':{'voice':True}}
        with patch.object(desk,'read_twilio',side_effect=[
            {'sid':self.app.TWILIO_ACCOUNT_SID,'status':'active'},
            {'incoming_phone_numbers':[entry]}, {'low_risk_numbers_enabled':True},{'results':[{'status':'twilio-approved'}]}]):
            desk.inspect_account(self.app)
        self.assertEqual(desk._snapshot['configured'],[self.voice])
        self.assertEqual(desk._snapshot['account'],'active')
        self.assertEqual(desk._snapshot['bundle'],'twilio-approved')

    def test_missing_number(self):
        with patch.object(desk,'read_twilio',side_effect=[
            {'sid':self.app.TWILIO_ACCOUNT_SID,'status':'active'}, {'incoming_phone_numbers':[]},
            {'low_risk_numbers_enabled':True},{'results':[]}]):
            desk.inspect_account(self.app)
        self.assertEqual(desk._snapshot['bundle'],'none')
        self.assertIsNone(self.post(desk.ENTRY).find('Dial'))

    def test_unavailable_line(self):
        self.app.concierge.setting.return_value=''
        g=self.menu().find('Gather/Say').text
        self.assertIn('1番を押してください',g)
        self.assertNotIn('2番',g)
        self.post(self.route('choose'),Digits='2')
        self.app.concierge.enqueue.assert_not_called()

    def test_admin(self):
        h=Mock(headers=Message())
        h.auth.return_value=False
        desk.admin(h,self.app,True)
        h.send_json.assert_called_with({},401)
        h.auth.return_value=True
        desk.admin(h,self.app,True)
        h.send_json.assert_called_with({},403)
        h.headers['Origin']=self.app.APP_BASE_URL
        h.headers['X-Tsukiya-Action']='phone-desk'
        with patch.object(desk,'inspect_account'):
            desk.admin(h,self.app,True)
        self.assertEqual(h.send_json.call_args.args[0]['calls'],[])


if __name__=='__main__':
    unittest.main()
