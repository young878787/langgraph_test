"""vLLM 串流：真的 HTTP 連線到本機假 SSE 伺服器，驗證切塊、空回應、首字逾時、中途斷線與錯誤狀態碼。"""
from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from support import REPLY, VLLM_ENV, FakeAppraiser, sse

from agent.config import AgentConfig
from agent.graph import build_graph, new_state
from agent.llm.providers import ProviderError, get_provider
from agent.llm.transport import run_background

SAFETY = 8  # 只防測試卡死；正常不會等到


class VllmStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.released, self.requests = threading.Event(), 0
        self.ports = []
        self.arrived = threading.Event()
        test = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                try:
                    self.answer()
                except ConnectionError:
                    pass  # 用戶端逾時後會先關閉連線

            def answer(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                test.ports.append(self.client_address[1])
                test.requests += 1
                test.arrived.set()
                step = test.steps[min(test.requests, len(test.steps)) - 1]
                self.send_response(step.get("status", 200))
                self.send_header("Transfer-Encoding", "chunked")
                if not step.get("reuse"):
                    self.send_header("Connection", "close")
                self.end_headers()
                for piece in step["pieces"]:
                    if piece is None:
                        test.released.wait(SAFETY)
                        continue
                    if isinstance(piece, float):
                        time.sleep(piece)
                        continue
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                    self.wfile.flush()
                if step.get("cut"):
                    self.close_connection = True
                else:
                    self.wfile.write(b"0\r\n\r\n")
                    # 等用戶端讀完並關閉；伺服器先關的話，Windows 偶爾會重設連線、丟掉還沒讀的資料。
                    self.connection.settimeout(SAFETY)
                    if not step.get("reuse"):
                        self.close_connection = True
                        self.rfile.read(1)

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.released.set)
        env = patch.dict("os.environ", {**VLLM_ENV, "AI_API_URL": f"http://127.0.0.1:{server.server_port}"})
        env.start()
        self.addCleanup(env.stop)
        log = patch("agent.nodes.response.log_error")
        log.start()
        self.addCleanup(log.stop)

    def turn(self, *steps: dict, first_text: float = SAFETY) -> dict:
        self.steps, self.shown = steps, []
        config = AgentConfig(first_text_timeout_seconds=first_text)

        def show(text: str) -> None:
            self.shown.append(text)
            self.released.set()

        return build_graph(config, show, FakeAppraiser()).invoke({**new_state(config), "user_input": "你好"})

    def test_text_arrives_in_pieces_even_when_bytes_are_split_anywhere(self) -> None:
        body = sse(*REPLY)
        for size in (1, 7, len(body)):
            with self.subTest(size=size):
                state = self.turn({"pieces": [body[i:i + size] for i in range(0, len(body), size)]})
                self.assertEqual((state["response"], state["response_outcome"]), (REPLY, "ok"))
                # 每收完一個子句送一次，不等整段，也不逐字。
                self.assertEqual(self.shown, ["哼，", "我有在聽啦，", "你繼續說，", "我才不是特別想知道後來怎樣。"])

    def test_first_text_is_shown_before_the_reply_ends(self) -> None:
        early = []

        def emit(text: str) -> None:
            early.append(self.released.is_set())
            self.released.set()

        self.steps = ({"pieces": [sse("哼，前半句", done=False), None, sse("，後半句。")]},)
        state = build_graph(AgentConfig(), emit, FakeAppraiser()).invoke({**new_state(AgentConfig()), "user_input": "你好"})
        self.assertEqual((early[0], state["response"]), (False, "哼，前半句，後半句。"))

    @staticmethod
    def request_text(seconds):
        deadline = time.monotonic() + seconds
        return "".join(get_provider(AgentConfig()).stream([], 0, 30, deadline, deadline))

    def test_keep_alive_across_providers(self):
        self.steps = ({"pieces": [sse(REPLY)], "reuse": True},)
        for _ in range(2):
            self.assertEqual(self.request_text(SAFETY), REPLY)
        self.assertEqual(len(self.ports), 2)
        self.assertEqual(len(set(self.ports)), 1)

    def test_queued_request_cannot_open_a_second_connection(self):
        self.steps = ({"pieces": [None, sse(REPLY)]},)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.request_text, SAFETY)
            try:
                self.assertTrue(self.arrived.wait(SAFETY))
                with self.assertRaisesRegex(ProviderError, "排隊"):
                    self.request_text(0.15)
                self.assertEqual(self.requests, 1)
            finally:
                self.released.set()
            self.assertEqual(first.result(timeout=SAFETY), REPLY)

    def test_cancelled_stream_releases_the_slot(self):
        self.steps = ({"pieces": [None, sse("遲到")]}, {"pieces": [sse(REPLY)]})

        async def run():
            pending = asyncio.create_task(run_background(self.request_text, SAFETY))
            self.assertTrue(await asyncio.to_thread(self.arrived.wait, SAFETY))
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.assertEqual(await asyncio.to_thread(self.request_text, 2), REPLY)
            self.assertEqual(self.requests, 2)

        asyncio.run(run())

    def test_cancelled_background_keeps_the_chat_connection(self):
        """背景工作用自己的連線，取消後聊天仍沿用原本那條；背景之間也會沿用。"""
        done = {"pieces": [sse(REPLY)], "reuse": True}
        self.steps = (done, done, done, {"pieces": [None, sse("遲到")]}, done, done)

        async def run():
            self.assertEqual(await asyncio.to_thread(self.request_text, SAFETY), REPLY)
            for _ in range(2):
                self.assertEqual(await run_background(self.request_text, SAFETY), REPLY)
            self.arrived.clear()
            pending = asyncio.create_task(run_background(self.request_text, SAFETY))
            self.assertTrue(await asyncio.to_thread(self.arrived.wait, SAFETY))
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.assertEqual(await asyncio.to_thread(self.request_text, SAFETY), REPLY)
            self.assertEqual(await run_background(self.request_text, SAFETY), REPLY)

        asyncio.run(run())
        chat, first, second, cancelled, after, renewed = self.ports
        self.assertEqual(chat, after)
        self.assertEqual({first}, {second, cancelled})
        self.assertEqual(len({chat, first, renewed}), 3)

    def test_cancelled_waiter_never_sends_a_stale_request(self):
        self.steps = ({"pieces": [None, sse(REPLY)]}, {"pieces": [sse(REPLY)]})
        queued = threading.Event()
        exited = threading.Event()

        def stale():
            queued.set()
            try:
                self.request_text(SAFETY)
            finally:
                exited.set()

        async def run():
            first = asyncio.create_task(asyncio.to_thread(self.request_text, SAFETY))
            self.assertTrue(await asyncio.to_thread(self.arrived.wait, SAFETY))
            pending = asyncio.create_task(run_background(stale))
            try:
                self.assertTrue(await asyncio.to_thread(queued.wait, SAFETY))
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
            finally:
                self.released.set()
            self.assertEqual(await first, REPLY)
            self.assertTrue(await asyncio.to_thread(exited.wait, SAFETY))
            self.assertEqual(self.requests, 1)

        asyncio.run(run())

    def test_empty_reply_is_retried_once(self) -> None:
        state = self.turn({"pieces": [sse()]}, {"pieces": [sse(REPLY)]})
        self.assertEqual((state["response"], state["llm_attempts"], self.requests), (REPLY, 2, 2))
        state = self.turn({"pieces": [sse()]})
        self.assertEqual((state["response"], state["response_outcome"], self.requests), ("", "failed", 4))

    def test_no_first_text_in_time(self) -> None:
        # 先送出只有角色的事件再停住：第二次讀取只能等剩下的時間，不能重新計時。
        for pieces in ([None], [None, sse(REPLY)], [sse(done=False), None]):
            with self.subTest(pieces=pieces):
                started = time.monotonic()
                state = self.turn({"pieces": pieces}, first_text=0.4)
                waited = time.monotonic() - started
                self.assertEqual((state["response"], self.shown), ("", []))
                self.assertIn("第一段文字逾時", state["response_error"])
                self.assertTrue(0.35 <= waited < 1.5, waited)

    def test_the_limit_is_not_restarted_by_each_read(self) -> None:
        started = time.monotonic()
        state = self.turn({"pieces": [0.6, sse(done=False), None]}, first_text=0.8)
        waited = time.monotonic() - started
        self.assertIn("第一段文字逾時", state["response_error"])
        self.assertTrue(0.75 <= waited < 1.2, waited)

    def test_pause_after_the_first_text_is_allowed(self) -> None:
        state = self.turn({"pieces": [sse("哼，前半句", done=False), 0.9, sse("，後半句。")]}, first_text=0.5)
        self.assertEqual((state["response"], state["response_outcome"]), ("哼，前半句，後半句。", "ok"))

    def test_cut_in_the_middle_keeps_what_was_shown(self) -> None:
        state = self.turn({"pieces": [sse("哼，前半句", done=False), None], "cut": True})
        self.assertEqual((state["response"], state["response_outcome"], self.requests), ("哼，", "partial", 1))
        self.assertEqual(state["conversation_history"][-1]["content"], "".join(self.shown))

    def test_error_status(self) -> None:
        state = self.turn({"status": 503, "pieces": [b"busy"]}, {"pieces": [sse(REPLY)]})
        self.assertEqual((state["response"], state["llm_attempts"]), (REPLY, 2))
        state = self.turn({"status": 404, "pieces": [b"no such model"]})
        self.assertIn("HTTP 404: no such model", state["response_error"])


if __name__ == "__main__":
    unittest.main()
