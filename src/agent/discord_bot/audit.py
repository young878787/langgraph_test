"""只收運行指標，用自己的執行緒與連線寫進 events。資料庫故障或佇列滿時丟棄，並發出固定警示。"""
import json
import queue
import sys
import threading
import time

import psycopg

from agent import postgres

FIELDS = {
    "reason", "queue_ms", "appraisal_ms", "degraded", "deltas", "affect",
    "temperature", "attempts", "purpose", "first_ms", "generate_ms", "delivery_ms",
    "generation", "delivery", "outcome", "error", "storage_ms", "total_ms", "due_ms",
    "platform_ms", "plain_note",
}


class Audit:
    def __init__(self, url, clock=time.time):
        self.url, self.clock = url, clock
        self.db = None
        self.queue = queue.Queue(maxsize=256)
        self.thread = threading.Thread(target=self._run, name="discord-log")
        self.failed = self.closing = False
        self.thread.start()

    def warn(self):
        if not self.failed:
            self.failed = True
            print("Discord 運行紀錄異常", file=sys.stderr)

    def __call__(self, event, *, turn=None, **fields):
        data = {k: v for k, v in fields.items() if k in FIELDS}
        try:
            self.queue.put_nowait((self.clock(), event, turn, data))
        except queue.Full:
            self.warn()

    def close(self):
        self.closing = True
        self.queue.put(None)
        self.thread.join()

    def _run(self):
        broken = False
        while (row := self.queue.get()) is not None:
            # 關閉時資料庫還連不上，就不再逐筆等連線逾時。
            if broken and self.closing:
                continue
            try:
                self.write(*row)
                broken = False
            except (psycopg.Error, OSError, ValueError, TypeError):
                broken = self.db is None
                self.warn()
                self._disconnect()
        self._disconnect()

    def _disconnect(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def write(self, at, event, turn, data):
        if self.db is None:
            self.db = postgres.connect(self.url, autocommit=True)
        self.db.execute("INSERT INTO events(at,event,turn,data) VALUES(%s,%s,%s,%s)",
                        (at, event, turn, json.dumps(data, ensure_ascii=False)))
