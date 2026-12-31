"""只收運行指標。磁碟故障或佇列滿時丟棄日誌並發出固定警示。"""
import json
import queue
import sys
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone

FIELDS = {
    "turn", "reason", "queue_ms", "appraisal_ms", "degraded", "deltas", "affect",
    "temperature", "attempts", "purpose", "first_ms", "generate_ms", "delivery_ms",
    "generation", "delivery", "outcome", "error", "storage_ms", "total_ms", "due_ms",
    "platform_ms", "plain_note", "limit",
}
MAX_BYTES = 4 * 1024 * 1024


class Audit:
    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        self.queue = queue.Queue(maxsize=256)
        self.thread = threading.Thread(target=self._run, name="discord-log")
        self.failed = False
        self.thread.start()

    def warn(self):
        if not self.failed:
            self.failed = True
            print("Discord 運行日誌異常", file=sys.stderr)

    def __call__(self, event, **fields):
        row = {k: v for k, v in fields.items() if k in FIELDS}
        row.update(at=self.clock(), event=event)
        try:
            self.queue.put_nowait(row)
        except queue.Full:
            self.warn()

    def close(self):
        self.queue.put(None)
        self.thread.join()

    def _run(self):
        while (row := self.queue.get()) is not None:
            try:
                self.write(row)
            except (OSError, ValueError, TypeError):
                self.warn()

    def write(self, row):
        path, now = self.path, row["at"]
        path.parent.mkdir(parents=True, exist_ok=True)
        day = int(now // 86400)
        if path.exists() and path.stat().st_size:
            with path.open(encoding="utf8") as stream:
                start = int(json.loads(stream.readline())["at"] // 86400)
            if start != day or path.stat().st_size >= MAX_BYTES:
                # Windows 上有別的程式開著時換不了檔，先寫進原檔，下一筆再試。
                with suppress(OSError):
                    path.replace(path.with_name(f"{path.name}.{start}"))
        for file in path.parent.glob(path.name + ".[0-9]*"):
            if file.name.removeprefix(path.name + ".").isdigit() and int(file.suffix[1:]) <= day - 7:
                with suppress(OSError):
                    file.unlink()
        row["utc"] = datetime.fromtimestamp(now, timezone.utc).isoformat()
        with path.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
