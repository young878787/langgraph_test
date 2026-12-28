import unittest
from core import Session, choose_move, topic_score
from jobs import connect, claim, prepare, receipt

class Policy(unittest.TestCase):
    def setUp(self):
        self.s=Session()
        self.i=0
    def go(self,t,op,**kw):
        self.i+=1
        return self.s.step(str(self.i),t,op,**kw)
    def bid(self,t,kind="CLAIM",key="k",**extra):
        d=dict(kind=kind,key=key,drive=1,relevance=1,timing=1,stable=True)
        d.update(extra)
        return self.go(t,"BID",**d)
    def social(self,t,move="SHARE",**extra):
        d=dict(move=move,key="a",allowed=True,token=self.s.token("speech","scene","policy","privacy"),
               expires=t+8000,relevance=1,novelty=1,fit=1,cost=.2)
        d.update(extra)
        return self.go(t,"SOCIAL",**d)
    def test_claim_collision(self):
        self.go(1,"VAD")
        self.assertEqual(self.bid(100),"CLAIM")
        self.assertEqual(self.go(999,"TICK"),"WAIT")
        self.assertEqual(self.go(1000,"TICK"),"YIELD")
        self.assertEqual(self.bid(1001,key="k2"),"WAIT")
    def test_retain(self):
        self.go(1,"ANSWER")
        self.go(100,"VAD")
        self.assertEqual(self.bid(150,"RETAIN",unfinished=True),"RETAIN")
        self.go(200,"GAP")
        self.assertEqual(self.go(2750,"TICK"),"YIELD")
    def test_stop_even_in_claim(self):
        self.go(1,"VAD")
        self.bid(10)
        self.go(50,"NO_CUT")
        self.assertFalse(self.s.speaking)
        self.assertEqual(self.bid(160000,key="new"),"WAIT")
    def test_correct(self):
        self.go(1,"VAD")
        self.assertEqual(self.bid(10,correction=True),"WAIT")
    def test_cut(self):
        self.go(1,"VAD")
        self.assertEqual(self.bid(10,"CUT"),"CUT")
        self.assertEqual(self.go(510,"TICK"),"YIELD")
    def test_progress(self):
        self.go(1,"ANSWER")
        self.go(10,"PLAYED",oid="1",delta="嗯")
        self.go(11,"BARGE")
        self.assertEqual(self.go(12,"PLAYED",oid="1",delta="錯"),"DROP")
        self.assertEqual(self.s.played,[("1","嗯")])
    def test_no_silence_interview(self):
        self.go(1,"VAD")
        self.go(100,"GAP")
        self.assertEqual(self.social(13000),"WAIT")
        self.assertEqual(self.go(46000,"TICK"),"WAIT")
    def test_stale(self):
        token=self.s.token("speech")
        self.go(1,"VAD")
        self.assertEqual(self.social(2,token=token),"DROP")
    def test_no_retry(self):
        self.assertEqual(self.social(1,"ASK"),"ASK")
        self.go(100,"DONE",oid="a")
        self.go(20001,"TICK")
        self.assertTrue(self.s.blocked)
        self.assertEqual(self.social(50000,key="b"),"WAIT")
    def test_quiet_walk(self):
        self.go(0,"SWITCH",activity="park")
        self.go(1,"CONTACT",kind="hand",explicit=True,segment=True)
        self.go(2,"QUIET")
        self.go(40002,"TICK")
        self.assertEqual((self.s.phase,self.s.contact),("walking","hand"))
        self.go(40003,"RELEASE")
        self.go(40004,"SETTLED")
        self.assertFalse(self.s.contact)
    def test_contact_revoked(self):
        old=self.s.token("contact","scene")
        self.go(1,"RELEASE")
        self.assertEqual(self.go(2,"CONTACT",kind="hug",explicit=True,token=old),"DROP")
    def test_expiry(self):
        self.go(0,"CONTACT",kind="hug",explicit=True)
        self.go(3500,"TICK")
        self.assertFalse(self.s.contact)
    def test_change(self):
        self.go(1,"SWITCH",activity="walk")
        self.go(2,"CONTACT",kind="hand",explicit=True)
        self.go(3,"SWITCH",activity="cook")
        self.assertFalse(self.s.contact)
        self.assertEqual(self.go(4,"ADVANCE",source="virtual_scene"),"WAIT")
        self.assertEqual(self.go(5,"ADVANCE",source="user"),"cooking")
    def test_resume(self):
        self.go(1,"SWITCH",activity="park")
        self.go(2,"ADVANCE",source="user")
        self.go(3,"PAUSE")
        self.go(4,"RESUME")
        self.assertEqual(self.s.phase,"observing")
        self.go(5,"PAUSE")
        self.assertEqual(self.go(120005,"RESUME"),"WAIT")
    def test_disconnect(self):
        self.go(0,"CONTACT",kind="lean",explicit=True)
        self.go(1,"DISCONNECT")
        self.assertFalse(self.s.contact)
        self.assertEqual(self.go(2,"RESUME"),"DROP")
    def test_topic(self):
        self.assertAlmostEqual(topic_score(1,1,72),.8)
        self.assertEqual(choose_move(False,False,False,True,True,False,True),"WAIT")
    def test_duplicate(self):
        self.go(0,"VAD")
        self.assertEqual(self.s.step("1",0,"VAD"),"DUP")

class Jobs(unittest.TestCase):
    def setUp(self):
        self.db=connect()
        self.db.execute("INSERT INTO subject(user_id,tz) VALUES('u','Asia/Taipei')")
        self.db.execute("""INSERT INTO proactive_jobs(user_id,job_id,trigger_type,privacy_rev,
        channel,fire_at,next_at,expires_at,cooldown_group,intent_hint,dedup_key)
        VALUES('u','j','PROMISE',0,'private',10,10,100000,'g','test','d')""")
    def tearDown(self): self.db.close()
    def acquire(self,t=10,owner="a"): return claim(self.db,"u","j",owner,t)
    def send(self,now=15,v="SPEAK"): return prepare(self.db,"u","j","a",now,"out",lambda _:v)
    def test_claim(self):
        self.assertTrue(self.acquire())
        self.assertFalse(self.acquire(11,"b"))
        self.assertEqual(self.send(),"SENDING")
        self.assertEqual(receipt(self.db,"out",22),"UNKNOWN")
        self.assertFalse(self.acquire(50000,"c"))
        self.assertEqual(receipt(self.db,"out",50001,"ack"),"DELIVERED")
    def test_expired(self): self.assertFalse(self.acquire(100000))
    def test_lease(self):
        self.acquire()
        self.assertTrue(self.acquire(15010,"b"))
        self.assertEqual(self.send(15011),"STALE")
    def test_revoke(self):
        self.acquire()
        self.db.execute("UPDATE subject SET privacy_rev=1")
        self.assertEqual(self.send(),"CANCELLED")
    def test_defer(self):
        self.acquire()
        self.assertEqual(self.send(15,"DEFER"),"DEFERRED")
        self.assertFalse(self.acquire(100))
        self.assertTrue(self.acquire(60015))

from tracking import grant_ok, update_topic

class Tracking(unittest.TestCase):
    def setUp(self):
        self.db=connect()
        self.db.executescript("""
        INSERT INTO subject(user_id,tz) VALUES('u','Asia/Taipei');
        INSERT INTO topic VALUES('u','t',1,'UNFINISHED','e','USER_STATED','PAUSED',
        'game','stage2',NULL,'[]',1,72,0,999999);
        INSERT INTO proactive_jobs(user_id,job_id,trigger_type,topic_id,topic_revision,privacy_rev,
        channel,fire_at,next_at,expires_at,cooldown_group,intent_hint,dedup_key)
        VALUES('u','j','OPEN_LOOP','t',1,0,'private',1,1,100000,'g','followup','d');
        INSERT INTO grant_scope VALUES('u','s','STORE','t','private',100000,NULL);
        """)
        claim(self.db,"u","j","a",10)
    def tearDown(self): self.db.close()
    def send(self):
        return prepare(self.db,"u","j","a",20,"out",
            lambda r:"SPEAK" if grant_ok(self.db,r,20) else "DROP")
    def test_store_not_ask(self): self.assertEqual(self.send(),"DROPPED")
    def test_allow(self):
        self.db.execute("INSERT INTO grant_scope VALUES('u','a','ASK','t','private',100000,NULL)")
        self.assertEqual(self.send(),"SENDING")
    def test_resolve_race(self):
        self.assertEqual(update_topic(self.db,"u","t",1,"RESOLVE","won"),"RESOLVED")
        self.assertEqual(self.send(),"STALE")
        self.assertEqual(update_topic(self.db,"u","t",1,"CHANGE","old"),"STALE")
    def test_change(self):
        self.assertEqual(update_topic(self.db,"u","t",1,"CHANGE","new date"),"PAUSED")
        self.assertEqual(self.send(),"STALE")
    def test_block(self):
        self.assertEqual(update_topic(self.db,"u","t",1,"BLOCK"),"BLOCKED")
        self.assertEqual(update_topic(self.db,"u","t",2,"CHANGE","later"),"BLOCKED")
        self.assertEqual(self.send(),"STALE")
    def test_forget(self):
        update_topic(self.db,"u","t",1,"FORGET")
        for table in ("topic","grant_scope","proactive_jobs"):
            self.assertEqual(self.db.execute("SELECT count(*) FROM "+table).fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT min_rev FROM tombstone").fetchone()[0],2)
if __name__=="__main__": unittest.main()
