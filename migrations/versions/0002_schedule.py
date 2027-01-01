"""預定開口的安排與運行紀錄"""
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""
    CREATE TABLE actions (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        turn bigint REFERENCES turns ON DELETE SET NULL,
        kind text NOT NULL,
        at double precision NOT NULL,
        due double precision NOT NULL,
        detail jsonb NOT NULL DEFAULT '{}',
        status text NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'sending', 'sent', 'dropped')),
        reason text CHECK (reason <> ''),
        ended_at double precision,
        sent bigint UNIQUE REFERENCES turns ON DELETE SET NULL,
        CHECK ((status IN ('sent', 'dropped')) = (ended_at IS NOT NULL)),
        CHECK ((status = 'dropped') = (reason IS NOT NULL))
    );
    CREATE INDEX actions_due ON actions (due) WHERE status = 'pending';
    CREATE TABLE events (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        at double precision NOT NULL,
        event text NOT NULL,
        turn bigint,
        data jsonb NOT NULL DEFAULT '{}'
    );
    CREATE INDEX events_at ON events (at);
    """)
    # 把快照裡還沒說的安排搬過來，快照本身不動。舊的拍記的是離上一句幾秒；有承諾時本來就不說拍。
    op.execute("""
    INSERT INTO actions (turn, kind, at, due, detail)
    SELECT (SELECT max(id) FROM turns), 'life.silence_due', (line->>'since')::double precision,
           (line->>'since')::double precision
               + sum((beat->>'after')::double precision) OVER (ORDER BY n),
           jsonb_build_object('do', beat->'do', 'note', beat->'note', 'slot', '')
      FROM (SELECT snapshot->'line' AS line FROM profile) AS saved,
           jsonb_array_elements(line->'beats') WITH ORDINALITY AS beats (beat, n)
     WHERE line->>'since' IS NOT NULL AND jsonb_array_length(line->'promises') = 0
     ORDER BY n
    """)
    op.execute("""
    INSERT INTO actions (turn, kind, at, due, detail)
    SELECT (SELECT max(id) FROM turns), 'life.promise_due', (promise->>'said_at')::double precision,
           (promise->>'due')::double precision,
           jsonb_build_object('do', promise->'what', 'note', promise->'note',
                              'quote', promise->'quote', 'said_at', promise->'said_at')
      FROM profile, jsonb_array_elements(snapshot->'line'->'promises') AS promises (promise)
    """)
    op.execute("""
    INSERT INTO actions (turn, kind, at, due)
    SELECT (SELECT max(id) FROM turns), 'life.contact_due',
           coalesce((snapshot->'life'->>'last_interaction')::double precision,
                    (snapshot->'life'->>'contact')::double precision),
           (snapshot->'life'->>'contact')::double precision
      FROM profile WHERE snapshot->'life'->>'contact' IS NOT NULL
    """)
