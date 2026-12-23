import tempfile, unittest, time
from pathlib import Path
from unittest.mock import patch
from datetime import datetime
import run as app
import booking_upgrade as u


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = patch.object(app,'DB',Path(temp.name)/'test.db')
        db.start()
        self.addCleanup(db.stop)
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):
                return cls(2026,12,24,4,tzinfo=tz)
        mock = patch.object(app,'datetime',Clock)
        mock.start()
        self.addCleanup(mock.stop)
        self.c = app.con()
        self.addCleanup(self.c.close)
        self.add(1,'PRIVATE1','2026-12-20T18:00')
        self.x = dict(self.c.execute('SELECT * FROM reservations WHERE id=1').fetchone())
        self.x.update(operator='Test',notify=False,destination='COUNTER',clock='20:30',day='2026-12-28')

    def add(self,i,area,at,n=2,email=''):
        self.c.execute("""INSERT INTO reservations(id,guest_name,email,source,visit_at,party_size,amount,
            seating_area,counter_round,status,created_at,updated_at,payment_confirmed_at)
            VALUES(?,'Test',?,'WEB',?,?,132000,?,2,'CONFIRMED','2026-12-01','2026-12-01','paid')""",
            (i,email or f'test{i}@example.invalid',at,n,area))
        self.c.commit()

    def move(self):
        with self.c:
            self.c.execute('BEGIN IMMEDIATE')
            return u.transfer(app,self.c,1,self.x)

    def test_move(self):
        self.assertFalse(app.availability_check(self.c,'COUNTER','2026-12-28T20:30',2,2)[0])
        self.assertNotIn('notice_ids',self.move())
        self.assertEqual(tuple(self.c.execute('SELECT visit_at,seating_area,amount,payment_confirmed_at FROM reservations').fetchone()),('2026-12-28T20:30','COUNTER',132000,'paid'))
        self.assertEqual(self.c.execute('SELECT operator FROM staff_transfers').fetchone()[0],'Test')
        self.assertRaises(ValueError,self.move)

    def test_full(self):
        self.add(2,'COUNTER','2026-12-28T20:30',8)
        self.assertRaises(ValueError,self.move)

    def test_duplicate(self):
        self.add(2,'PRIVATE3','2026-12-28T19:00',4,'test1@example.invalid')
        self.assertRaises(ValueError,self.move)

    def test_block(self):
        self.x.update(destination='PRIVATE2')
        self.add(2,'PRIVATE1','2026-12-28T20:30',6)
        self.assertRaises(ValueError,self.move)

    def test_payment(self):
        self.c.execute("UPDATE reservations SET source='WEB_CARD'")
        self.c.commit()
        self.assertRaises(ValueError,self.move)

    def test_notices(self):
        self.x.update(notify=True,destination='TABLE_A')
        self.assertEqual(len(self.move()['notice_ids']),1)
        self.assertIn('テーブルA',self.c.execute('SELECT body FROM time_change_notices').fetchone()[0])

    def test_step_and_checkout(self):
        w=app.web_checkout
        sid='a'*32
        secret='b'*64
        self.assertEqual(w.HOLD_SECONDS,600)
        self.c.execute("""INSERT INTO web_checkouts
         (id,request_id,secret_hash,payload_hash,reservation_id,environment,location_id,amount,
          language,state,expires,created,updated,idempotency_key)
         VALUES(?,'req',?,'test',1,'sandbox','test',132000,'ja','UNKNOWN',?,1,1,'key')""",
         (sid,w.hash_secret(secret),time.time()+500))
        self.c.commit()
        self.assertRaises(w.CheckoutError,u.signal,app,sid,dict(event='retry',checkout_secret='c'*64))
        self.assertRaises(ValueError,u.signal,app,sid,dict(event='other'))
        for _ in range(2):
            u.signal(app,sid,dict(event='verification',checkout_secret=secret))
        self.assertEqual(self.c.execute('SELECT count(*) FROM checkout_steps').fetchone()[0],1)
        self.assertEqual(w.lookup(app,'req',secret)['state'],'UNKNOWN')
        self.c.execute("UPDATE reservations SET source='WEB_CARD'")
        self.c.commit()
        self.assertRaises(w.CheckoutError,w.abandon,app,sid,secret)

    def test_queue(self):
        self.add(2,'COUNTER','2026-12-28T18:00',8)
        self.c.execute('UPDATE reservations SET counter_round=1 WHERE id=2')
        self.c.commit()
        x=dict(day='2026-12-28',clock='18:00',area='COUNTER',party=2,consent=True)
        with patch.object(u,'mail') as send:
            for i in [5,6]:
                response=u.wait(app,dict(x,email=f'guest{i}@example.invalid'))
                code=send.call_args.args[-1].splitlines()[0][-6:]
                self.assertRaises(ValueError,u.wait,app,dict(response,code='x'))
                self.assertTrue(u.wait(app,dict(response,code=code))['ok'])
            self.assertFalse(u.offer(app))
            self.c.execute("DELETE FROM reservations WHERE id=2")
            self.c.commit()
            self.assertTrue(u.offer(app))
            self.assertIn('area=COUNTER',send.call_args.args[-1])
            self.assertEqual(send.call_args.args[1],'guest5@example.invalid')
            self.assertFalse(u.offer(app))
            with patch.object(u.time,'time',return_value=time.time()+901):
                self.assertTrue(u.offer(app))
                self.assertEqual(send.call_args.args[1],'guest6@example.invalid')
            self.assertRaises(ValueError,u.wait,app,dict(x,clock='20:30',email='guest7@example.invalid'))
            self.assertRaises(ValueError,u.wait,app,dict(x,email='guest7@example.invalid'))
