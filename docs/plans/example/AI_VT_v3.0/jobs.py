"""SQLite worker reference. Call on a dedicated connection outside other transactions."""
from pathlib import Path
import sqlite3
from contextlib import contextmanager


def connect(path=":memory:"):
    db=sqlite3.connect(path,isolation_level=None)
    db.row_factory=sqlite3.Row
    db.executescript(Path(__file__).with_name("schema.sql").read_text())
    return db


@contextmanager
def tx(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def claim(db,user,job,owner,now):
    with tx(db):
        db.execute("""UPDATE proactive_jobs SET status='EXPIRED'
          WHERE user_id=? AND job_id=? AND expires_at<=?
          AND status IN ('PENDING','DEFERRED','CLAIMED')""",(user,job,now))
        return db.execute("""UPDATE proactive_jobs SET status='CLAIMED',owner=?,lease_until=?,
          attempts=attempts+1 WHERE user_id=? AND job_id=? AND next_at<=? AND fire_at<=?
          AND expires_at>? AND (status IN ('PENDING','DEFERRED')
          OR (status='CLAIMED' AND lease_until<=?))""",
          (owner,now+15000,user,job,now,now,now,now)).rowcount==1


def prepare(db,user,job,owner,now,delivery_id,gate):
    """gate(row) is synchronous. Check current channel, grants, DND and model decision.
    Network generation must precede prepare. owner and delivery_id must be fresh UUIDs."""
    with tx(db):
        key=(user,job)
        r=db.execute("""SELECT j.*,s.privacy_rev current_privacy,t.status topic_status,
          t.rev latest,t.expires_at topic_end FROM proactive_jobs j
          JOIN subject s USING(user_id) LEFT JOIN topic t USING(user_id,topic_id)
          WHERE j.user_id=? AND job_id=?""",key).fetchone()
        if not r or r["status"]!="CLAIMED" or r["owner"]!=owner or r["lease_until"]<=now:
            return "STALE"
        if now>=r["expires_at"]: status="EXPIRED"
        elif r["privacy_rev"]!=r["current_privacy"] or (r["topic_id"] is not None and
          (r["latest"]!=r["topic_revision"] or r["topic_status"] not in ("OPEN","PAUSED")
           or r["topic_end"]<=now)): status="CANCELLED"
        else: status={"SPEAK":"SENDING","DEFER":"DEFERRED","DROP":"DROPPED"}.get(gate(r),"DROPPED")
        retry=now+60000
        if status=="DEFERRED" and retry>=r["expires_at"]: status="DROPPED"
        if status=="SENDING":
            db.execute("INSERT INTO outbox VALUES (?,?,?,'SENDING',?,NULL)",(*key,delivery_id,now))
        db.execute("UPDATE proactive_jobs SET status=?,next_at=? WHERE user_id=? AND job_id=?",
                   (status,retry,*key))
        return status


def receipt(db,delivery_id,now,ref=None):
    with tx(db):
        row=db.execute("SELECT * FROM outbox WHERE delivery_id=?",(delivery_id,)).fetchone()
        if not row or row["status"] not in ("SENDING","UNKNOWN"): return "STALE"
        s="DELIVERED" if ref else "UNKNOWN"
        db.execute("UPDATE outbox SET status=?,receipt=?,at_ms=? WHERE delivery_id=?",
                   (s,ref,now,delivery_id))
        db.execute("""UPDATE proactive_jobs SET status=? WHERE user_id=? AND job_id=?
            AND status IN ('SENDING','UNKNOWN')""",(s,row["user_id"],row["job_id"]))
        return s
