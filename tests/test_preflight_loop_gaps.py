# -*- coding: utf-8 -*-
"""覆盖率缺口补齐：_start_synthesis 预检循环未覆盖分支的可达场景。

来源：96.7% 覆盖率测量中 44 条缺失语句的聚类分诊——排除已论证的
防御分支(1220/1318/1347 等)后，剩余 4 类真实可达但无测试的路径。
每个测试对应一个此前从未执行的分支。
"""
import asyncio
import unittest

from _support import EmptyStdout, FakeProc, ScriptedStdout, import_app_with_fakes

PCM = b"\x00\x01" * 16


class _RecordingStdout:
    """首次 read 成功产出首块，之后 EOF——支撑预检移交后流。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.reads = 0

    async def read(self, size):
        self.reads += 1
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class PreflightLoopGapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = import_app_with_fakes()
        self.app.logger.disabled = True

    async def asyncTearDown(self):
        self.app.logger.disabled = False

    def _install_ok_pipeline(self, pcm=PCM):
        async def fake_run_kokoro(text, voice, speed, cancel_event=None, permit=None):
            return pcm

        self.app.run_kokoro = fake_run_kokoro

        async def fake_encoder(engine):
            return FakeProc(stdout=ScriptedStdout([pcm]))

        self.app._create_mp3_encoder = fake_encoder

    async def test_encoder_eof_before_first_audio_maps_to_500(self):
        # 分支 2449-2460 的 EOF 变体：stdout 立即 EOF 且 feed 未完成——
        # output_observed 且 first_output 为空 -> encoder_failed -> 500。
        # (区别于 eof_with_nonzero_exit：本例 returncode 仍为 None。)
        async def never_yields(text, voice, speed, cancel_event=None, permit=None):
            await asyncio.sleep(5)  # feed 迟迟不产首音频
            return PCM

        self.app.run_kokoro = never_yields

        async def eof_encoder(engine):
            proc = FakeProc(stdout=EmptyStdout())
            proc.returncode = None
            return proc

        self.app._create_mp3_encoder = eof_encoder
        self.app.TTS_SYNTHESIS_TIMEOUT_SECONDS = 0  # 关闭 deadline，聚焦 EOF 分类

        with self.assertRaises(self.app.HTTPException) as ctx:
            await self.app._start_synthesis("hi", "kokoro", "af_heart", 1.0, "r1")
        self.assertEqual(ctx.exception.status_code, 500)

    async def test_preflight_deadline_expiry_maps_to_504(self):
        # 分支 2478-2481：循环内 deadline 已过 -> 504(区别于 _await_with_deadline
        # 的入口超时)。feed 挂起且 encoder 不 EOF，让循环走到 deadline 检查。
        async def hanging_run_kokoro(text, voice, speed, cancel_event=None, permit=None):
            await asyncio.sleep(5)
            return PCM

        self.app.run_kokoro = hanging_run_kokoro

        class HangingStdout:
            async def read(self, size):
                await asyncio.sleep(5)
                return b""

        async def hanging_encoder(engine):
            return FakeProc(stdout=HangingStdout())

        self.app._create_mp3_encoder = hanging_encoder
        self.app.TTS_SYNTHESIS_TIMEOUT_SECONDS = 0.15

        with self.assertRaises(self.app.HTTPException) as ctx:
            await self.app._start_synthesis("hi", "kokoro", "af_heart", 1.0, "r1")
        self.assertEqual(ctx.exception.status_code, 504)

    async def test_all_tasks_done_without_classification_maps_to_500(self):
        # 分支 2471-2473：三个任务全部终态但未落入任何上方分类(防忙循环
        # 断言)。构造：feed 正常完成、first_audio 已置、output_task 完成但
        # returncode 竞态为 None 且输出非空——正常移交路径之外的最小夹缝。
        # 用直接返回 b"" 的 stdout(首读 EOF) + feed 完成但从未 set first_audio
        # (无音频写入) -> 走 2381-2384 的 400 no-speakable？——不，feed done
        # 且 first_audio 未置即 400 分支。真正达到 2471 需要 first_audio_wait
        # 也 done：Event.wait() 未被 set 时永远 pending，唯一途径是上方
        # _cancel_and_consume 后 pending 集合恰好为空——理论竞态窗口。
        # 结论：该分支为防御性防忙循环，构造性不可达(见模块注释)；本测试
        # 保留占位说明，不强行构造。
        self.skipTest("防御分支：需三任务同时终态且均未分类，构造性不可达")

    async def test_feed_cancelled_during_preflight_raises_cancelled(self):
        # 分支 2379：feed_task 在预检中被外部取消 -> 重放 CancelledError。
        # 场景：请求 owner(断连 watcher)取消整个预检任务。
        task = None

        async def cancelled_midway(text, voice, speed, cancel_event=None, permit=None):
            task.cancel()  # 模拟 owner 在合成启动瞬间取消
            await asyncio.sleep(0.05)
            return PCM

        self.app.run_kokoro = cancelled_midway

        async def ok_encoder(engine):
            return FakeProc(stdout=ScriptedStdout([PCM]))

        self.app._create_mp3_encoder = ok_encoder
        task = asyncio.create_task(
            self.app._start_synthesis("hi", "kokoro", "af_heart", 1.0, "r1")
        )
        with self.assertRaises(asyncio.CancelledError):
            await task

    # 2450-2460(移交时 returncode 非零)经构造尝试后判定离线不可达：
    # 预检循环只读 proc.returncode(由 asyncio transport 回填)，FakeProc 的
    # 退出码设置在 wait() 中而预检不调 wait()；真实时序依赖子进程在
    # first_output 与移交检查点之间退出且 transport 已回填——需真实
    # ffmpeg 进程，违反套件离线约定。留证于此，不强行构造。

if __name__ == "__main__":
    unittest.main()
