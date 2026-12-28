"""Small transactional subset for private topic followups. No raw conversation logging."""
from jobs import tx


def grant_ok(db,r,now):
    if r["channel"] not in {"private","push"}: return False
    obj=r["topic_id"] or r["job_id"]
    grants=db.execute("""SELECT scope FROM grant_scope WHERE user_id=? AND object_id=?
        AND channel=? AND revoked_at IS NULL AND expires_at>?""",
        (r["user_id"],obj,r["channel"],now))
    need={"REMIND"} if r["trigger_type"]=="PROMISE" else {"STORE","ASK"}
    if r["topic_id"] is not None: need.add("STORE")
    if r["channel"]=="push": need.add("PUSH")
    return need.issubset({g[0] for g in grants})


def update_topic(db,user,topic,rev,op,value=None):
    with tx(db):
        args=(user,topic)
        row=db.execute("SELECT rev,status FROM topic WHERE user_id=? AND topic_id=?",args).fetchone()
        if not row or row["rev"]!=rev: return "STALE"
        if op=="FORGET":
            db.execute("UPDATE subject SET privacy_rev=privacy_rev+1 WHERE user_id=?",(user,))
            db.execute("INSERT OR REPLACE INTO tombstone VALUES (?,?,?)",(*args,rev+1))
            db.execute("DELETE FROM grant_scope WHERE user_id=? AND object_id=?",args)
            db.execute("DELETE FROM topic WHERE user_id=? AND topic_id=?",args)
            return "FORGOTTEN"
        if row["status"]=="BLOCKED": return "BLOCKED"
        if op=="BLOCK": state="BLOCKED"
        elif row["status"]=="RESOLVED": return "RESOLVED"
        elif op=="RESOLVE" and value: state="RESOLVED"
        elif op=="CHANGE" and value: state="PAUSED"
        else: raise ValueError("missing value or unknown transition")
        db.execute("""UPDATE topic SET status=?,rev=rev+1,
           progress=CASE WHEN ?='CHANGE' THEN ? ELSE progress END,
           conclusion=CASE WHEN ?='RESOLVE' THEN ? ELSE conclusion END,
           unknown_json=CASE WHEN ?='RESOLVE' THEN '[]' ELSE unknown_json END
           WHERE user_id=? AND topic_id=?""",(state,op,value,op,value,op,*args))
        db.execute("""UPDATE proactive_jobs SET status='CANCELLED'
            WHERE user_id=? AND topic_id=? AND status IN ('PENDING','DEFERRED','CLAIMED')""",args)
        return state
