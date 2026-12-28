PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS subject(
 user_id TEXT PRIMARY KEY, tz TEXT NOT NULL, privacy_rev INTEGER NOT NULL DEFAULT 0,
 pref_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS grant_scope(
 user_id TEXT NOT NULL REFERENCES subject, grant_id TEXT NOT NULL,
 scope TEXT NOT NULL CHECK(scope IN ('STORE','ASK','PUSH','SENSE','REMIND')),
 object_id TEXT NOT NULL, channel TEXT NOT NULL, expires_at INTEGER NOT NULL,
 revoked_at INTEGER, PRIMARY KEY(user_id,grant_id));
CREATE TABLE IF NOT EXISTS topic(
 user_id TEXT NOT NULL REFERENCES subject, topic_id TEXT NOT NULL, rev INTEGER NOT NULL,
 origin TEXT NOT NULL, source_turn TEXT NOT NULL, certainty TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('OPEN','PAUSED','RESOLVED','BLOCKED')),
 title TEXT NOT NULL, progress TEXT NOT NULL, conclusion TEXT, unknown_json TEXT NOT NULL,
 source_weight REAL NOT NULL, half_hours REAL NOT NULL DEFAULT 72, last_mentioned_at INTEGER NOT NULL,
 expires_at INTEGER NOT NULL, PRIMARY KEY(user_id,topic_id),
 CHECK(status!='RESOLVED' OR conclusion IS NOT NULL));
CREATE TABLE IF NOT EXISTS topic_move(
 user_id TEXT NOT NULL, topic_id TEXT NOT NULL, slot TEXT NOT NULL,
 evidence_rev INTEGER NOT NULL, kind TEXT NOT NULL, outcome TEXT NOT NULL, at_ms INTEGER NOT NULL,
 PRIMARY KEY(user_id,topic_id,slot,evidence_rev,kind),
 FOREIGN KEY(user_id,topic_id) REFERENCES topic ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS proactive_jobs(
 user_id TEXT NOT NULL REFERENCES subject, job_id TEXT NOT NULL, trigger_type TEXT NOT NULL,
 topic_id TEXT, topic_revision INTEGER, privacy_rev INTEGER NOT NULL, channel TEXT NOT NULL,
 fire_at INTEGER NOT NULL, next_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
 priority INTEGER NOT NULL DEFAULT 5 CHECK(priority BETWEEN 1 AND 10),
 cooldown_group TEXT NOT NULL, intent_hint TEXT NOT NULL, dedup_key TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN
 ('PENDING','CLAIMED','DEFERRED','SENDING','DELIVERED','UNKNOWN','DROPPED','EXPIRED','CANCELLED')),
 owner TEXT, lease_until INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(user_id,job_id), UNIQUE(user_id,dedup_key),
 FOREIGN KEY(user_id,topic_id) REFERENCES topic ON DELETE CASCADE,
 CHECK(fire_at<expires_at), CHECK((topic_id IS NULL)=(topic_revision IS NULL)));
CREATE INDEX IF NOT EXISTS due_jobs ON proactive_jobs(status,next_at,priority DESC);
CREATE TABLE IF NOT EXISTS outbox(
 user_id TEXT NOT NULL, job_id TEXT NOT NULL, delivery_id TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL, at_ms INTEGER NOT NULL, receipt TEXT,
 PRIMARY KEY(user_id,job_id), FOREIGN KEY(user_id,job_id) REFERENCES proactive_jobs ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS tombstone(
 user_id TEXT NOT NULL REFERENCES subject, object_id TEXT NOT NULL, min_rev INTEGER NOT NULL,
 PRIMARY KEY(user_id,object_id));
CREATE TABLE IF NOT EXISTS device_timer(
 user_id TEXT NOT NULL REFERENCES subject, timer_id TEXT NOT NULL, due_at INTEGER NOT NULL,
 device_id TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(user_id,timer_id));
