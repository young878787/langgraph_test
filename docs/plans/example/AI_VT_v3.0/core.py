"""Deterministic policy kernel. All times are integer session monotonic ms."""
from dataclasses import dataclass, field
from pathlib import Path
import json

CFG = json.loads(Path(__file__).with_name("policy.json").read_text())
F, L = CFG["floor"], CFG["life"]
ROUTES = {
    "walk": ["walking", "resting", "walking"],
    "park": ["walking", "observing", "seated", "walking"],
    "meal": ["seated", "eating", "clearing"],
    "cook": ["prep", "cooking", "waiting", "plating"],
}
SOCIAL = {"OBSERVE","SHARE","ASK","RETURN","LORE"}
PROACTIVE = SOCIAL | {"CLAIM","RETAIN","CUT","BC"}


def unit(x):
    return min(1.0,max(0.0,x))


def topic_score(weight, rel, age_h, half_h=72):
    return weight*(0.6*unit(rel)+0.4*2**(-max(0,age_h)/half_h))


def choose_move(answer_due, new_fact, linked, can_ask, unknown, pivot, pending):
    if answer_due: return "ANSWER"
    if pivot or pending: return "WAIT"
    if new_fact: return "OBSERVE"
    if linked: return "RETURN"
    if can_ask and unknown: return "ASK"
    return "WAIT"


@dataclass
class Session:
    now: int = 0
    mode: str = "chat"
    muted: bool = False
    connected: bool = True
    voice: bool = False
    user_floor: bool = False
    speaking: str = ""
    activity: str = ""
    stage: int = 0
    paused: bool = False
    resume_by: int = 0
    contact: str = ""
    release_at: int = 0
    epochs: dict = field(default_factory=lambda:dict(speech=0,scene=0,contact=0,privacy=0,policy=0))
    played: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    used: set = field(default_factory=set)
    claims: list = field(default_factory=list)
    socials: list = field(default_factory=list)
    last_cut: int = -10**9
    pending: bool = False
    blocked: bool = False
    assertive: bool = CFG["allow_floor_seizure"] and CFG["persona"]=="assertive"
    deadline: int = 0
    overlap: int|None = None
    last_input: int = 0
    last_question: int|None = None
    active_id: str = ""

    @property
    def phase(self):
        return ROUTES[self.activity][self.stage] if self.activity else "idle"

    def bump(self,*names):
        for n in names: self.epochs[n]+=1

    def token(self,*names):
        return {n:self.epochs[n] for n in names}

    def valid(self,token):
        return all(self.epochs[n]==v for n,v in token.items())

    def release(self):
        self.contact=""
        self.bump("contact")

    def stop_audio(self):
        self.speaking=self.active_id=""
        self.overlap=None
        self.deadline=0
        self.bump("speech")

    def pause(self):
        self.release()
        self.paused=bool(self.activity)
        self.resume_by=self.now+L["checkpoint_ms"]
        self.bump("scene")

    def switch(self,a):
        if a and a not in ROUTES: return "REJECT"
        if self.speaking in PROACTIVE: self.stop_audio()
        self.release()
        self.activity,self.stage,self.paused=a,0,False
        self.bump("scene")
        return "START" if a else "END"

    def age(self):
        if self.contact and self.now>=self.release_at: self.release()
        if self.paused and self.now>=self.resume_by: self.switch("")
        if self.last_question is not None and self.now-self.last_question>=L["no_reply_ms"]:
            self.blocked=True
            self.last_question=None
        if self.speaking in {"CLAIM","RETAIN","CUT"}:
            limit=F["l2_collision_ms"] if self.speaking=="CUT" else F["l3_overlap_ms"]
            if self.now>=self.deadline or (self.overlap is not None and self.now-self.overlap>=limit):
                self.stop_audio()
                return "YIELD"
        return "WAIT"

    def bid(self,kind,x):
        if not self.connected or self.muted or self.mode!="chat" or self.pending or self.blocked:
            return "WAIT"
        if self.activity in {"cook","meal"}: return "WAIT"
        if self.paused or not self.voice or not x.get("stable") or x.get("correction"): return "WAIT"
        if kind=="RETAIN":
            if self.speaking!="ANSWER" or not x.get("unfinished"): return "WAIT"
        elif self.speaking: return "WAIT"
        if x["key"] in self.used: return "WAIT"
        score=sum(unit(x[k])*w for k,w in zip(("drive","relevance","timing"),(.50,.30,.20)))
        if kind=="CUT":
            if score<F["l2_min"] or self.now-self.last_cut<F["l2_cool_ms"]: return "WAIT"
            self.last_cut=self.now
            duration=1200
        else:
            recent=[t for t in self.claims if t>self.now-600000]
            if not self.assertive or score<F["l3_min"] or len(recent)>=F["l3_per_10m"]: return "WAIT"
            if recent and self.now-recent[-1]<F["l3_cool_ms"]: return "WAIT"
            if x["drive"]<.8 or x["relevance"]<.75: return "WAIT"
            self.claims.append(self.now)
            duration=F["l3_max_ms"]
        if kind!="RETAIN": self.active_id=x["key"]
        self.used.add(x["key"])
        self.speaking=kind
        self.overlap=self.now
        self.deadline=self.now+duration
        return kind

    def social(self,x):
        if (self.muted or not self.connected or self.mode!="chat" or self.voice or self.user_floor
            or self.speaking or self.paused or self.pending or self.blocked
            or self.now-self.last_input>=L["quiet_ms"] or self.activity=="cook" and self.phase!="waiting"):
            return "WAIT"
        if not x["allowed"] or x["move"] not in SOCIAL or x["key"] in self.used: return "DROP"
        if self.now>=x["expires"] or not self.valid(x["token"]): return "DROP"
        recent=[t for t in self.socials if t>self.now-600000]
        if len(recent)>=L["social_per_10m"] or recent and self.now-recent[-1]<L["social_gap_ms"]:
            return "WAIT"
        score=.4*unit(x["relevance"])+.35*unit(x["novelty"])+.25*unit(x["fit"])-.2*unit(x["cost"])
        if score<L["min_score"]: return "WAIT"
        self.used.add(x["key"])
        self.socials.append(self.now)
        self.speaking=x["move"]
        self.active_id=x["key"]
        if self.speaking=="ASK":
            self.pending=True
            self.last_question=self.now
        return self.speaking

    def step(self,eid,t,op,**x):
        if eid in self.seen: return "DUP"
        if t<self.now: raise ValueError("ingress must assign monotonic time")
        self.seen.add(eid)
        self.now=t
        result=self.age()
        if op=="TICK": return result
        if op=="DISCONNECT":
            self.connected=False
            self.stop_audio()
            self.switch("")
            return "CLOSE"
        if not self.connected: return "DROP"
        if op=="RELEASE":
            self.release()
            return "RELEASE"
        if op in {"STOP","STOP_ALL","QUIET","NO_CUT"}:
            self.stop_audio()
            self.bump("policy")
            if op=="NO_CUT":
                self.assertive=False
                self.mode="listen"
            if op=="QUIET": self.muted=True
            if op in {"STOP","STOP_ALL"}: self.pause()
            if op=="STOP_ALL": self.muted=True
            return "STOP_AUDIO"
        if "token" in x and not self.valid(x["token"]): return "DROP"
        if op=="MODE":
            if x["mode"] not in {"chat","listen","focus","live"}: return "REJECT"
            self.stop_audio()
            self.bump("policy")
            self.mode=x["mode"]
            if self.mode=="live": self.switch("")
            return "OK"
        if op=="UNMUTE":
            self.muted=False
            self.bump("policy")
            return "OK"
        if op=="SWITCH": return self.switch(x["activity"])
        if op=="PAUSE":
            self.pause()
            if self.speaking in PROACTIVE: self.stop_audio()
            return "PAUSE"
        if op=="RESUME":
            if not self.paused: return "WAIT"
            self.paused=False
            self.bump("scene")
            return "RESUME"
        if op=="ADVANCE":
            if self.paused or not self.activity or x["source"] not in {"user","virtual_scene"}: return "WAIT"
            if self.activity in {"cook","meal"} and x["source"]!="user": return "WAIT"
            if self.speaking in PROACTIVE: self.stop_audio()
            self.release()
            self.bump("scene")
            self.stage+=1
            if self.stage>=len(ROUTES[self.activity]): return self.switch("")
            return self.phase
        if op=="CONTACT":
            if not x.get("explicit") or self.paused or self.contact or self.mode=="live": return "WAIT"
            if x["kind"] not in {"hand","hug","lean"} or self.activity in {"meal","cook"}: return "WAIT"
            if x["kind"]!="hand" and self.phase=="walking": return "WAIT"
            self.contact=x["kind"]
            self.bump("contact")
            self.release_at=t+(L["contact_segment_ms"] if x.get("segment") and self.activity else L["contact_single_ms"])
            return "CONTACT"
        if op=="VAD":
            if self.voice: return "WAIT"
            self.voice=self.user_floor=True
            self.bump("speech")
            if self.speaking in SOCIAL: self.stop_audio()
            if self.speaking in {"CLAIM","RETAIN","CUT"}: self.overlap=t
            return "DUCK" if self.speaking else "LISTEN"
        if op=="GAP":
            self.voice=False
            self.overlap=None
            return "HOLD"
        if op=="BACKCHANNEL":
            self.voice=self.user_floor=False
            self.overlap=None
            return "CONTINUE"
        if op=="BARGE":
            self.stop_audio()
            self.user_floor=True
            return "YIELD"
        if op=="SETTLED":
            self.voice=self.user_floor=False
            self.last_input=t
            self.pending=self.blocked=False
            self.last_question=None
            self.bump("speech")
            if self.speaking: self.stop_audio()
            return "ROUTE"
        if op=="ANSWER":
            if self.muted or self.user_floor or self.speaking: return "WAIT"
            self.speaking=op
            self.active_id=eid
            return op
        if op=="BID" and x["kind"] in {"CUT","CLAIM","RETAIN"}: return self.bid(x["kind"],x)
        if op=="SOCIAL": return self.social(x)
        if op in {"PLAYED","DONE"}:
            if not self.speaking or x["oid"]!=self.active_id: return "DROP"
            if op=="PLAYED": self.played.append((self.active_id,x["delta"]))
            else: self.stop_audio()
            return "OK"
        return "DROP"
