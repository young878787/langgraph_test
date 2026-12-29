"""vLLM 單程序共用一條 HTTP/1.1 連線。持有名額直到串流結束或關閉。"""

import asyncio
import atexit
import http.client
import logging
import select
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from urllib.parse import urlsplit

_slot = threading.Lock()
_idle = None
_log = logging.getLogger(__name__)


class _Background:
    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.sock = None

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.sock is not None:
                with suppress(OSError):
                    self.sock.shutdown(socket.SHUT_RDWR)

    def attach(self, sock):
        with self.lock:
            if self.cancelled:
                raise InterruptedError("背景請求已取消")
            self.sock = sock

    def detach(self):
        with self.lock:
            self.sock = None
            return not self.cancelled


_background = ContextVar("vllm_background", default=None)


async def run_background(fn, *args):
    """to_thread 會複製 context。取消只中止這次工作持有的 socket。"""
    job = _Background()
    token = _background.set(job)
    try:
        return await asyncio.to_thread(fn, *args)
    except asyncio.CancelledError:
        job.cancel()
        raise
    finally:
        _background.reset(token)


def _close_idle():
    global _idle
    if _idle:
        _idle[1].close()
        _idle = None


atexit.register(_close_idle)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("已超過時限")
    return seconds


@contextmanager
def open_sse(request, timeout):
    global _idle
    job = _background.get()
    deadline = time.monotonic() + timeout
    url = urlsplit(request.full_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("vLLM 端點須使用 HTTP 或 HTTPS")
    if urllib.request.getproxies().get(url.scheme) and not urllib.request.proxy_bypass(
        url.hostname
    ):
        with urllib.request.urlopen(request, timeout=remaining(deadline)) as response:
            yield response
        return

    origin = (url.scheme, url.hostname, url.port)
    if _idle and (_idle[0] != origin or select.select([_idle[1].sock], [], [], 0)[0]):
        _close_idle()
    reused = bool(_idle)
    if _idle:
        _, conn = _idle
        _idle = None
    else:
        cls = (
            http.client.HTTPSConnection
            if url.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = cls(url.hostname, url.port, timeout=timeout)

    try:
        if conn.sock is None:
            conn.timeout = remaining(deadline)
            conn.connect()
        if job:
            job.attach(conn.sock)
        conn.sock.settimeout(remaining(deadline))
        conn.request(
            "POST", request.selector, request.data, dict(request.header_items())
        )
        conn.sock.settimeout(remaining(deadline))
        with conn.getresponse() as response:
            _log.info("reuse=%d status=%d", reused, response.status)
            yield response
            # [DONE] 可能比 HTTP 的結尾區塊早到。逾時或尾端異常只捨棄連線。
            if conn.sock and not response.will_close:
                try:
                    conn.sock.settimeout(0.15)
                    if (
                        not response.read1(1)
                        and response.isclosed()
                        and (not job or job.detach())
                    ):
                        _idle = (origin, conn)
                except (OSError, http.client.HTTPException):
                    pass
    finally:
        if not _idle:
            if job:
                job.detach()
            conn.close()


@contextmanager
def single_request(deadline):
    started = time.monotonic()
    if not _slot.acquire(timeout=max(0, deadline - started)):
        raise TimeoutError("排隊逾時")
    try:
        job = _background.get()
        if job and job.cancelled:
            raise InterruptedError("背景請求已取消")
        yield (time.monotonic() - started) * 1000
    finally:
        _slot.release()
