# -*- coding: utf-8 -*-
"""WebSocket 端到端行为测试：握手鉴权、请求校验、正常合成流、错误回传。

覆盖：
- 未配置密钥 = 握手放行；
- 配置密钥后：同源握手放行、外部无密钥拒绝、外部带 ?key= 放行；
- 无效 JSON、请求校验失败(缺 text/未知引擎/未知音色)回传 error 且连接保活;
- kokoro 正常流程 start -> seg -> 二进制帧 -> end;
- kokoro 合成异常回传 error(而非 end)，连接保活可继续；
- 长度超限回传 error。

用 TestClient.websocket_connect。run_kokoro 用可控 fake 顶掉真实推理。
"""
import os
import time
import unittest

from starlette.websockets import WebSocketDisconnect
from starlette.testclient import TestClient

from _support import import_app_with_fakes


def _load(key: str = ""):
    old = os.environ.get("TTS_API_KEY")
    os.environ["TTS_API_KEY"] = key
    try:
        app = import_app_with_fakes()
    finally:
        if old is None:
            os.environ.pop("TTS_API_KEY", None)
        else:
            os.environ["TTS_API_KEY"] = old
    app.pipeline_zh = object()
    app.pipeline_en = object()
    return app


def _install_kokoro_pcm(app, pcm: bytes):
    async def fake_run_kokoro(
        text, voice, speed, cancel_event=None, permit=None
    ):
        return pcm

    app.run_kokoro = fake_run_kokoro


def _install_kokoro_boom(app, error):
    async def fake_run_kokoro(
        text, voice, speed, cancel_event=None, permit=None
    ):
        raise error

    app.run_kokoro = fake_run_kokoro
    app.logger.disabled = True


def _collect_until_terminal(ws):
    """收集消息直到收到 end 或 error(终态)；返回 (类型序列, 终态 type)。"""
    import json

    seq = []
    terminal = None
    while True:
        msg = ws.receive()
        if "text" in msg:
            obj = json.loads(msg["text"])
            seq.append(("json", obj.get("type")))
            if obj.get("type") in ("end", "error"):
                terminal = obj.get("type")
                break
        elif "bytes" in msg:
            seq.append(("bin", len(msg["bytes"])))
        elif msg.get("type") == "websocket.close":
            break
    return seq, terminal


class WsHandshakeAuthTests(unittest.TestCase):
    def test_no_key_allows_connection(self):
        app = _load(key="")
        _install_kokoro_pcm(app, b"\x01\x02")
        client = TestClient(app.app)
        with client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
            _, terminal = _collect_until_terminal(ws)
        self.assertEqual(terminal, "end")

    def test_same_origin_allowed_without_key(self):
        app = _load(key="secret")
        _install_kokoro_pcm(app, b"\x01\x02")
        client = TestClient(app.app)
        with client.websocket_connect(
            "/ws/tts", headers={"Origin": "http://testserver"}
        ) as ws:
            ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
            _, terminal = _collect_until_terminal(ws)
        self.assertEqual(terminal, "end")

    def test_external_without_key_rejected(self):
        app = _load(key="secret")
        client = TestClient(app.app)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect(
                "/ws/tts", headers={"Origin": "http://evil.com"}
            ) as ws:
                ws.receive()

        self.assertEqual(ctx.exception.code, 1008)

    def test_external_with_query_key_allowed(self):
        app = _load(key="secret")
        _install_kokoro_pcm(app, b"\x01\x02")
        client = TestClient(app.app)
        with client.websocket_connect(
            "/ws/tts?key=secret", headers={"Origin": "http://evil.com"}
        ) as ws:
            ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
            _, terminal = _collect_until_terminal(ws)
        self.assertEqual(terminal, "end")

    def test_external_with_wrong_query_key_rejected(self):
        app = _load(key="secret")
        client = TestClient(app.app)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect(
                "/ws/tts?key=wrong", headers={"Origin": "http://evil.com"}
            ) as ws:
                ws.receive()

        self.assertEqual(ctx.exception.code, 1008)

    def test_non_ascii_query_key_is_rejected_as_policy_violation(self):
        app = _load(key="secret")
        client = TestClient(app.app)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect("/ws/tts?key=%E5%AF%86%E9%92%A5") as ws:
                ws.receive()
        self.assertEqual(ctx.exception.code, 1008)

    def test_valid_key_takes_priority_over_malformed_origin(self):
        app = _load(key="secret")
        _install_kokoro_pcm(app, b"\x01\x02")
        client = TestClient(app.app)
        with client.websocket_connect(
            "/ws/tts?key=secret", headers={"Origin": "http://["}
        ) as ws:
            ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
            _, terminal = _collect_until_terminal(ws)
        self.assertEqual(terminal, "end")


class WsRequestValidationTests(unittest.TestCase):
    def setUp(self):
        self.app = _load(key="")
        _install_kokoro_pcm(self.app, b"\x01\x02")
        self.client = TestClient(self.app.app)

    def test_invalid_json_returns_error_and_keeps_alive(self):
        with self.client.websocket_connect("/ws/tts") as ws:
            ws.send_text("not-json{")
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")
            # 连接保活：随后一个合法请求应可完成。
            ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
            _, terminal = _collect_until_terminal(ws)
            self.assertEqual(terminal, "end")

    def test_oversized_frame_rejected_before_json_parse_and_keeps_alive(self):
        # 帧级长度门必须早于 json.loads：用"语法不完整且超限"的帧验证判定顺序——
        # 若先解析会报"无效的 JSON 请求"，先到长度门则报"过大"。
        # 长度门为 MAX_TEXT_LENGTH*12+4096(非 BMP 代理对转义最坏 12 倍，加 4096 信封余量)，帧须大于它。
        oversized = '{"text":"' + "a" * 1300000 + '"'  # 截断，语法不完整
        with self.client.websocket_connect("/ws/tts") as ws:
            ws.send_text(oversized)
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")
            self.assertIn("过大", msg["message"])
            # 连接保活：随后一个合法请求应可完成。
            ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
            _, terminal = _collect_until_terminal(ws)
            self.assertEqual(terminal, "end")

    def test_maximum_legal_frame_passes_length_gate(self):
        # 长度门的对偶边界：两类最坏合法帧都不得被误杀。
        # - 引号/反斜杠转义约 2 倍于 text 长度；
        # - 非 BMP 字符(emoji)被 ensure_ascii 序列化成代理对 \uXXXX\uXXXX，
        #   恰为 12 倍——锁住"倍数被调小导致合法帧被误杀"的回归。
        import json

        heavy_cases = (
            ("2x_escape_quote_backslash", "\\" * 100000),
            ("12x_escape_astral_surrogate_pair", "\U0001F600" * 100000),
        )
        for label, heavy in heavy_cases:
            with self.subTest(case=label):
                with self.client.websocket_connect("/ws/tts") as ws:
                    ws.send_text(
                        json.dumps(
                            {"text": heavy, "engine": "kokoro", "voice": "af_heart"}
                        )
                    )
                    _, terminal = _collect_until_terminal(ws)
                    self.assertEqual(terminal, "end")

    def test_missing_text_returns_error(self):
        with self.client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"engine": "kokoro"})
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")
            self.assertIn("text", msg["message"])

    def test_unknown_engine_returns_error(self):
        with self.client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"text": "hi", "engine": "espeak"})
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")

    def test_unknown_kokoro_voice_returns_error(self):
        with self.client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"text": "hi", "engine": "kokoro", "voice": "nope"})
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")

    def test_text_over_limit_returns_error(self):
        # 收窄上限，构造超限文本。
        self.app.MAX_TEXT_LENGTH = 5
        with self.client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"text": "abcdefghij", "engine": "kokoro", "voice": "af_heart"})
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")

    def test_non_object_json_returns_error_and_keeps_alive(self):
        for value in ([], None, 1, "text"):
            with self.subTest(value=value):
                with self.client.websocket_connect("/ws/tts") as ws:
                    ws.send_json(value)
                    self.assertEqual(ws.receive_json()["type"], "error")
                    ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
                    _, terminal = _collect_until_terminal(ws)
                    self.assertEqual(terminal, "end")

    def test_object_voice_types_return_error_and_keep_alive(self):
        for engine, voice in (("kokoro", {"id": "af_heart"}), ("edge", ["voice"])):
            with self.subTest(engine=engine):
                with self.client.websocket_connect("/ws/tts") as ws:
                    ws.send_json({"text": "hi", "engine": engine, "voice": voice})
                    self.assertEqual(ws.receive_json()["type"], "error")
                    ws.send_json({"text": "hi", "engine": "kokoro", "voice": "af_heart"})
                    _, terminal = _collect_until_terminal(ws)
                    self.assertEqual(terminal, "end")

    def test_binary_frame_is_explicitly_rejected(self):
        with self.client.websocket_connect("/ws/tts") as ws:
            ws.send_bytes(b'{"text":"hi"}')
            event = ws.receive()
            self.assertEqual(event.get("type"), "websocket.close")
            self.assertEqual(event.get("code"), 1003)


class WsSynthesisFlowTests(unittest.TestCase):
    def test_prefetch_query_marks_edge_synthesis_low_priority(self):
        app = _load(key="")
        prefetch_flags = []

        async def fake_synth_edge(text, voice, speed, queue, ws, cancel_event, prefetch=False):
            prefetch_flags.append(prefetch)
            await queue.put({"type": "seg", "text": text})

        app.synth_edge = fake_synth_edge
        client = TestClient(app.app)
        with client.websocket_connect("/ws/tts?prefetch=1") as ws:
            ws.send_json({"text": "first", "engine": "edge", "voice": "edge-voice"})
            _, first_terminal = _collect_until_terminal(ws)
        with client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"text": "second", "engine": "edge", "voice": "edge-voice"})
            _, second_terminal = _collect_until_terminal(ws)

        self.assertEqual(first_terminal, "end")
        self.assertEqual(second_terminal, "end")
        self.assertEqual(prefetch_flags, [True, False])

    def test_prefetch_query_marks_kokoro_synthesis_low_priority(self):
        app = _load(key="")
        prefetch_flags = []

        async def fake_synth_kokoro(
            units,
            voice,
            speed,
            queue,
            ws,
            cancel_event,
            prefetch=False,
        ):
            prefetch_flags.append(prefetch)
            await queue.put({"type": "seg", "text": units[0]})
            await queue.put(b"\x00\x00")
            return True

        app.synth_kokoro = fake_synth_kokoro
        client = TestClient(app.app)
        with client.websocket_connect("/ws/tts?prefetch=1") as ws:
            ws.send_json(
                {"text": "first", "engine": "kokoro", "voice": "af_heart"}
            )
            _, first_terminal = _collect_until_terminal(ws)
        with client.websocket_connect("/ws/tts") as ws:
            ws.send_json(
                {"text": "second", "engine": "kokoro", "voice": "af_heart"}
            )
            _, second_terminal = _collect_until_terminal(ws)

        self.assertEqual(first_terminal, "end")
        self.assertEqual(second_terminal, "end")
        self.assertEqual(prefetch_flags, [True, False])

    def test_happy_path_emits_start_seg_audio_end(self):
        app = _load(key="")
        _install_kokoro_pcm(app, b"\x01\x02\x03\x04")
        client = TestClient(app.app)
        with client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"text": "hello.", "engine": "kokoro", "voice": "af_heart"})
            seq, terminal = _collect_until_terminal(ws)
        self.assertEqual(seq[0], ("json", "start"))
        self.assertIn(("json", "seg"), seq)
        self.assertTrue(any(kind == "bin" for kind, _ in seq))
        self.assertEqual(terminal, "end")

    def test_empty_pcm_returns_error_not_end(self):
        # 非空 run 合成零音频不是成功；必须暴露 error，不能用 end 伪装完成。
        app = _load(key="")
        _install_kokoro_pcm(app, b"")
        client = TestClient(app.app)
        with client.websocket_connect("/ws/tts") as ws:
            ws.send_json({"text": "hello.", "engine": "kokoro", "voice": "af_heart"})
            seq, terminal = _collect_until_terminal(ws)
        self.assertEqual(seq[0], ("json", "start"))
        self.assertIn(("json", "seg"), seq)
        self.assertFalse(any(kind == "bin" for kind, _ in seq))
        self.assertEqual(terminal, "error")
        self.assertNotIn(("json", "end"), seq)

    def test_synth_exception_returns_error_not_end(self):
        app = _load(key="")
        _install_kokoro_boom(app, RuntimeError("kokoro exploded"))
        client = TestClient(app.app)
        try:
            with client.websocket_connect("/ws/tts") as ws:
                ws.send_json({"text": "hello.", "engine": "kokoro", "voice": "af_heart"})
                seq, terminal = _collect_until_terminal(ws)
        finally:
            app.logger.disabled = False
        # 合成失败必须回传 error 而非伪装成功的 end。
        self.assertEqual(terminal, "error")
        self.assertNotIn(("json", "end"), seq)

    def test_synthesis_timeout_returns_error_not_end(self):
        app = _load(key="")
        app.TTS_SYNTHESIS_TIMEOUT_SECONDS = 0.01

        async def slow_run_kokoro(
            text, voice, speed, cancel_event=None, permit=None
        ):
            while not cancel_event.is_set():
                await app.asyncio.sleep(0.01)
            return b""

        app.run_kokoro = slow_run_kokoro
        app.logger.disabled = True
        client = TestClient(app.app)
        try:
            with client.websocket_connect("/ws/tts") as ws:
                ws.send_json({"text": "hello.", "engine": "kokoro", "voice": "af_heart"})
                start = time.monotonic()
                seq, terminal = _collect_until_terminal(ws)
        finally:
            app.logger.disabled = False

        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(terminal, "error")
        self.assertNotIn(("json", "end"), seq)

    def test_connection_can_process_second_request_after_first_error(self):
        app = _load(key="")
        calls = 0

        async def flaky_run_kokoro(
            text, voice, speed, cancel_event=None, permit=None
        ):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("first request failed")
            return b"\x01\x02"

        app.run_kokoro = flaky_run_kokoro
        app.logger.disabled = True
        client = TestClient(app.app)
        try:
            with client.websocket_connect("/ws/tts") as ws:
                ws.send_json({"text": "first.", "engine": "kokoro", "voice": "af_heart"})
                first_seq, first_terminal = _collect_until_terminal(ws)
                ws.send_json({"text": "second.", "engine": "kokoro", "voice": "af_heart"})
                second_seq, second_terminal = _collect_until_terminal(ws)
        finally:
            app.logger.disabled = False

        self.assertEqual(first_terminal, "error")
        self.assertNotIn(("json", "end"), first_seq)
        self.assertEqual(second_terminal, "end")
        self.assertTrue(any(kind == "bin" for kind, _ in second_seq))


if __name__ == "__main__":
    unittest.main()
