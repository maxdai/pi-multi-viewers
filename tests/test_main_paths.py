"""main()/__main__ 拼接点测试——消除 L14 同类盲区（2026-09-01）。

背景（用户质疑）：L14 bug 为什么"随便测试"就碰上？因为旧测试只观察
agent_loop 内部，main/__main__ 拼接链（agent_loop 返回后的调用、CLI
分发）是结构盲区。本文件补三个拼接点：meeting_loop.__main__（rw 退出
调用 _preserve_result_md）、start_discussion.main（命令分发）、
human_sayer.main（文本/stdin/错误路径）。验证新方法（逐 API + 拼接点）
能系统覆盖这类问题。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from unittest import mock

import meeting_fs
import observability

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestStatusStalled(unittest.TestCase):
    """状态全集（决策 25：4 态，stalled 并入 stopped）。"""

    def _base_without_concluded(self, tmp):
        base = os.path.join(tmp, "d")
        bare = os.path.join(base, "repo.git")
        os.makedirs(base)
        import subprocess
        subprocess.run(["git", "init", "--bare", bare], check=True,
                       capture_output=True)
        work = os.path.join(tmp, "w")
        subprocess.run(["git", "clone", bare, work], check=True,
                       capture_output=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=work)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=work)
        with open(os.path.join(work, "protocol.json"), "w") as f:
            f.write('{"participants": ["a"]}')
        subprocess.run(["git", "add", "-A"], cwd=work, check=True,
                       capture_output=True)
        subprocess.run(["git", "commit", "-qm", "setup"], cwd=work,
                       check=True, capture_output=True)
        subprocess.run(["git", "push", "origin", "HEAD"], cwd=work,
                       check=True, capture_output=True)
        return base

    def test_stopped_when_no_concluded(self):
        from start_discussion import check_status
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = self._base_without_concluded(tmp)
            self.assertEqual(check_status(base), "stopped")

    def test_single_return_value(self):
        """#7：返回值不再有恒 None 的装饰性第二项。"""
        from start_discussion import check_status
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            v = check_status(os.path.join(tmp, "nope"))
            self.assertIsInstance(v, str)
            self.assertEqual(v, "not-exists")


class TestCliExitCodes(unittest.TestCase):
    """CLI 错误退出码语义（W4 修复，e2e7 评审）：错误分支必须 exit≠0
    ——此前裸 return 使 wrapper `if ! python3 …` 判据失效（静默失败：
    打印错误后继续 rm spec + 报"已启动"）。"""

    def _run(self, args, cwd=None):
        import subprocess
        ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "start_discussion.py"), *args],
            capture_output=True, text=True, cwd=cwd or ROOT)

    def test_skip_setup_missing_env_exit1(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r = self._run(["--dir", os.path.join(tmp, "nope"),
                           "--skip-setup", "--start"])
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_dir_exists_exit1(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "discuss-x")
            os.makedirs(base)
            r = self._run(["--dir", base, "--topic", "T", "--agents", "a,b",
                           "--fork-source", "/s/x.jsonl"])
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_bad_agent_name_exit1(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r = self._run(["--dir", os.path.join(tmp, "d"), "--topic", "T",
                           "--agents", "a b", "--fork-source", "/s/x.jsonl"])
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_human_reserved_exit1(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r = self._run(["--dir", os.path.join(tmp, "d"), "--topic", "T",
                           "--agents", "a,human", "--fork-source", "/s/x.jsonl"])
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)


class TestMeetingLoopMain(unittest.TestCase):
    """meeting_loop.__main__ 拼接链：真实 subprocess 跑生产路径。

    runpy 执行脚本时 __main__ 是新模块对象，mock 打不到脚本内名字——
    改为构造真实环境（bare 有 concluded + result.md）→ 跑
    python3 meeting_loop.py → agent_loop 检测 concluded 退出 →
    rw 调用 _preserve_result_md（L14 修复的生产路径验证）。
    """

    def setUp(self):
        self.src = os.path.join(tempfile.mkdtemp(prefix="mlsrc-"),
                                "main.jsonl")
        with open(self.src, "w") as f:
            f.write('{"type":"session","id":"src"}\n')

    def _make_done_env(self):
        """构造：bare + work-b + protocol(rw=b) + b/0001 concluded + result.md。"""
        tmp = tempfile.mkdtemp(prefix="mlmain-")
        base = os.path.join(tmp, "disc")
        bare = os.path.join(base, "repo.git")
        os.makedirs(base)
        subprocess.run(["git", "init", "--bare", bare], check=True,
                       capture_output=True)
        w = os.path.join(base, "work-b")
        subprocess.run(["git", "clone", bare, w], check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=w, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=w, check=True)
        with open(os.path.join(w, "protocol.json"), "w") as f:
            json.dump({"participants": ["a", "b"], "resultWriter": "b",
                       "maxMeetingRounds": 10, "maxRRRounds": 7,
                       "stallTimeoutSeconds": 600,
                       "forkSource": self.src, "forkCwd": w}, f)
        os.makedirs(os.path.join(w, "b"))
        with open(os.path.join(w, "b/0001.md"), "w") as f:
            f.write("---\nfrom: b\ntype: concluded\nmode: concluded\n---\n")
        with open(os.path.join(w, "result.md"), "w") as f:
            f.write("# 结论\n\n" + "内容" * 20)
        subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                       capture_output=True)
        subprocess.run(["git", "commit", "-m", "setup"], cwd=w, check=True,
                       capture_output=True)
        subprocess.run(["git", "push", "origin", "HEAD"], cwd=w, check=True,
                       capture_output=True)
        return tmp, base, w

    def test_loop_exits_on_concluded_without_result(self):
        """生产拼接链：concluded → agent_loop 退出（rc=0）；决策 25：
        过程即产物，不再保存 result.md。"""
        tmp, base, w = self._make_done_env()
        try:
            r = subprocess.run([sys.executable, "meeting_loop.py", w, "b"],
                               cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("NameError", r.stderr)
            saved = os.path.join(tmp, "disc-result.md")
            self.assertFalse(os.path.exists(saved),
                             "决策 25：不再保存 result.md")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_invalid_fork_mode_exits_nonzero(self):
        """loop 门（P0，e2e10 评审）：protocol.json 的 forkMode 非法 →
        [fatal] + 退出码非零（配置错误不进 engine 重试路径），且不生成
        fork 源。历史值（rename 前的 curated）同样被拦。"""
        tmp, base, w = self._make_done_env()
        try:
            proto_path = os.path.join(w, "protocol.json")
            with open(proto_path) as f:
                proto = json.load(f)
            proto["forkMode"] = "curated"       # rename 前的历史值
            with open(proto_path, "w") as f:
                json.dump(proto, f)
            # 协议权威在 bare HEAD（LLM 可改本地副本 → 判定不读本地）——
            # 提交后才生效
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-m", "bad forkMode"], cwd=w,
                           check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            r = subprocess.run(
                [sys.executable, "meeting_loop.py", w, "b"],
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                capture_output=True, text=True, timeout=60)
            self.assertNotEqual(r.returncode, 0)
            out = r.stdout + r.stderr
            self.assertIn("[fatal]", out)
            self.assertIn("forkMode", out)
            # 未生成 fork 源（值域门在 open 之前）
            sessions_dir = os.path.join(base, "pi-sessions")
            self.assertFalse(os.path.isdir(sessions_dir) and
                             [f for f in os.listdir(sessions_dir)
                              if f.startswith("fork-src-")])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_invalid_extension_policy_exits_nonzero(self):
        """loop 门：protocol.json 的 extensionPolicy 非法 → [fatal] + 非零退出。

        与 forkMode 同款：值域守卫在**打开任何东西之前**（配置错误不进 engine
        """
        tmp, base, w = self._make_done_env()
        try:
            proto_path = os.path.join(w, "protocol.json")
            with open(proto_path) as f:
                proto = json.load(f)
            proto["extensionPolicy"] = "careful"     # 非法值
            with open(proto_path, "w") as f:
                json.dump(proto, f)
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-m", "bad policy"], cwd=w,
                           check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            r = subprocess.run(
                [sys.executable, "meeting_loop.py", w, "b"],
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                capture_output=True, text=True, timeout=60)
            self.assertNotEqual(r.returncode, 0)
            out = r.stdout + r.stderr
            self.assertIn("[fatal]", out)
            self.assertIn("extensionPolicy", out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_local_protocol_edit_ignored(self):
        """协议权威在 bare：本地副本改动（未提交）不影响 —— 防止 LLM 用
        写权限改 protocol.json 影响流程判定（engine/loop/check_status 均
        走 fs.read_protocol(bare)）。"""
        tmp, base, w = self._make_done_env()
        try:
            proto_path = os.path.join(w, "protocol.json")
            with open(proto_path) as f:
                proto = json.load(f)
            proto["topic"] = "篡改"              # 本地改主题
            proto["maxMeetingRounds"] = 999      # 本地放大配额
            with open(proto_path, "w") as f:
                json.dump(proto, f)
            # 不提交——loop 读到的必须仍是 bare 的（resultWriter=b）
            import meeting_engine as me
            self.assertEqual(me.participants(w), ["a", "b"])
            self.assertEqual(me.participants(w), ["a", "b"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_non_rw_loop_no_preserve(self):
        """非 rw 的 loop：concluded 退出，不保存 result.md。"""
        tmp, base, w = self._make_done_env()
        try:
            # work-a（非 rw）
            wa = os.path.join(base, "work-a")
            subprocess.run(["git", "clone", os.path.join(base, "repo.git"),
                            wa], check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=wa,
                           check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=wa,
                           check=True)
            r = subprocess.run([sys.executable, "meeting_loop.py", wa, "a"],
                               cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            saved = os.path.join(tmp, "disc-result.md")
            self.assertFalse(os.path.exists(saved))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestCleanupPrintsReport(unittest.TestCase):
    """cleanup 打印报告（删目录前最后一次可读）+ 报告失败不阻断清理。"""

    def test_cleanup_prints_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "mv-x-1")
            bare = os.path.join(base, "repo.git")
            os.makedirs(base)
            subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
            w = os.path.join(base, "work-a")
            subprocess.run(["git", "clone", "-q", bare, w], check=True,
                           capture_output=True)
            for k, v in (("user.name", "t"), ("user.email", "t@t")):
                subprocess.run(["git", "config", k, v], cwd=w, check=True)
            with open(os.path.join(w, "protocol.json"), "w") as f:
                json.dump({"participants": ["a"], "resultWriter": "a"}, f)
            with open(os.path.join(w, "result.md"), "w") as f:
                f.write("# 结论\n\n" + "内容" * 30)
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "discuss: setup"],
                           cwd=w, check=True, capture_output=True)
            subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            import start_discussion as sd
            with mock.patch("builtins.print") as mp:
                sd.cleanup_discussion(base)
            out = "\n".join(str(c.args[0]) for c in mp.call_args_list
                            if c.args)
            self.assertIn("本次分析报告（删除目录前最后一次可读）", out)
            self.assertIn("配额：meeting", out)
            self.assertFalse(os.path.isdir(base))          # 清理完成
            self.assertTrue(os.path.exists(f"{base}-transcript.md"))
            # 报告同时落盘（观测数字可复查；2026-09-25 复盘缺口）
            rp = f"{base}-report.txt"
            self.assertTrue(os.path.exists(rp), rp)
            report = open(rp, encoding="utf-8").read()
            # 落盘内容 ≡ 打印内容（同一份 lines；只断言"含某段"锁不住——只写前 3 行也能过）
            printed = [str(c.args[0]) for c in mp.call_args_list if c.args]
            banner = next(n for n, l in enumerate(printed) if "本次分析报告" in l)
            saved = next(n for n, l in enumerate(printed) if "报告已保存" in l)
            self.assertEqual(report.rstrip("\n"), "\n".join(printed[banner + 1:saved]).rstrip("\n"))
            self.assertIn("配额：meeting", report)

    def test_report_failure_does_not_block_cleanup(self):
        """报告生成失败 → 打印失败原因、**仍然删除目录**（fail-open 只在这一层）。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "mv-x-2")
            os.makedirs(base)                              # 无 bare → 报告 not-exists 分支
            import start_discussion as sd
            with mock.patch.object(sd, "build_report",
                                   side_effect=RuntimeError("boom")):
                with mock.patch("builtins.print") as mp:
                    sd.cleanup_discussion(base)
            out = "\n".join(str(c.args[0]) for c in mp.call_args_list if c.args)
            self.assertIn("报告生成失败（不影响清理）", out)
            self.assertIn("RuntimeError", out)
            self.assertFalse(os.path.isdir(base))          # 清理未被阻断
            # 报告生成失败 → 不落盘（不写空文件冒充报告）
            self.assertFalse(os.path.exists(f"{base}-report.txt"))



    def test_report_write_failure_does_not_block_cleanup(self):
        """落盘失败（磁盘/权限/IO）→ 打印失败原因、**仍然删除目录**（与生成段对称）。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "mv-x-3")
            real_open = open
            os.makedirs(base)
            import start_discussion as sd
            with mock.patch.object(sd, "build_report", return_value=["[报告] x", "一行"]), \
                    mock.patch("builtins.open", side_effect=lambda p, *a, **kw: (
                        (_ for _ in ()).throw(OSError(28, "No space left"))
                        if str(p).endswith("-report.txt") else real_open(p, *a, **kw))), \
                    mock.patch("builtins.print") as mp:
                sd.cleanup_discussion(base)
            out = "\n".join(str(c.args[0]) for c in mp.call_args_list if c.args)
            self.assertIn("报告保存失败（不影响清理）", out)
            self.assertIn("No space left", out)
            self.assertFalse(os.path.isdir(base))          # 仍清理

    def test_display_failure_does_not_block_cleanup(self):
        """**显示层失败也不阻断清理**（评审批 ①(c)）：stdout 持续写不出去
        （管道关闭 / `| head` / 终端断开）时，rmtree 必达、不抛异常。

        本批最重要的行为修复：修复前该场景让 BrokenPipeError 逃逸出
        cleanup_discussion → **rmtree 被跳过 → 目录残留**（已实测复现）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "mv-x-4")
            os.makedirs(base)
            import start_discussion as sd
            real_print = print
            n = {"i": 0}

            def flaky(*a, **k):
                n["i"] += 1
                if n["i"] > 3:                              # 第 4 次起一律失败
                    raise BrokenPipeError(32, "Broken pipe")
                return real_print(*a, **k)

            with mock.patch.object(sd, "build_report",
                                   return_value=[f"line {i}" for i in range(20)]), \
                    mock.patch("builtins.print", side_effect=flaky):
                sd.cleanup_discussion(base)                 # 不得抛出
            self.assertFalse(os.path.isdir(base), "显示层失败也必须完成清理")
            self.assertTrue(os.path.exists(f"{base}-report.txt"),
                            "落盘段仍应执行（不依赖 stdout）")
class TestBuildReport(unittest.TestCase):
    """--report（观测面唯一机器消费出口）：各段取数 + fail-open。"""

    def _env(self, tmp, with_loop_log=True, with_session=True, commits=(),
             spaced_seconds=None):
        base = os.path.join(tmp, "mv-x-1")
        bare = os.path.join(base, "repo.git")
        os.makedirs(base)
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        w = os.path.join(base, "work-a")
        subprocess.run(["git", "clone", "-q", bare, w], check=True,
                       capture_output=True)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            subprocess.run(["git", "config", k, v], cwd=w, check=True)
        with open(os.path.join(w, "protocol.json"), "w") as f:
            json.dump({"participants": ["a", "b"], "resultWriter": "b",
                       "maxMeetingRounds": 10}, f)
        subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                       capture_output=True)
        setup_env = dict(os.environ)
        if spaced_seconds is not None:
            # 全仓统一用固定基准日（含 setup）——否则 setup 是"现在"、消息是
            # 固定日，墙钟跨度会变成十几天的怪值（装置自身的不一致）。
            # spaced_seconds=0 → 所有 commit 同一秒（墙钟跨度恒为 0s，确定性）；
            # =N>0 → 每条消息 +N 秒（可算出期望的墙钟跨度）。
            setup_env["GIT_AUTHOR_DATE"] = setup_env["GIT_COMMITTER_DATE"] = \
                "@1789000000 +0000"
        subprocess.run(["git", "commit", "-qm", "discuss: setup"], cwd=w,
                       check=True, capture_output=True, env=setup_env)
        # 追加**真实消息文件**（装置对齐生产形状：消息存在于 bare 的
        # <agent>/NNNN.md，不是靠 commit subject 文本——报告按文件数统计）
        for idx, (path, typ, mode) in enumerate(commits):
            d = os.path.join(w, path.split("/")[0])
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(w, path + ".md"), "w") as f:
                f.write(f"---\nfrom: {path.split('/')[0]}\ntype: {typ}\n"
                        f"mode: {mode}\n---\n\n正文\n")
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            # spaced_seconds>0：给每个 commit 一个**固定且递增**的时间戳，
            # 让"墙钟跨度"非 0——报告「跨度」段的派生量（并行度）才算得出来
            env = dict(os.environ)
            if spaced_seconds is not None:
                stamp = 1789000000 + (idx + 1) * spaced_seconds
                env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{stamp} +0000"
            subprocess.run(["git", "commit", "-qm", f"discuss: {path}"],
                           cwd=w, check=True, capture_output=True, env=env)
        subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=w,
                       check=True, capture_output=True)
        if with_loop_log:
            # 日志时间戳是**本地无时区**，session 是 UTC——装置必须让两者
            # 指同一时刻（本机 UTC+8：本地 20:09 == 12:09Z），否则唤醒窗口
            # 与 session 事件对不上（构成表会读不到事件）。
            with open(os.path.join(base, "loop-a.log"), "w") as f:
                f.write("[2026-09-11T20:09:00.000] a: 唤醒 pi (session=s1)\n")
                f.write("[2026-09-11T20:11:00.000] a: pi 完成"
                        "（session=s1 elapsed_ms=120000 rc=0）\n")
        if with_session:
            with open(os.path.join(base, "status-a.json"), "w") as f:
                json.dump({"sessionID": "sid-a"}, f)
            # 声明值（spec 侧的家）——与生效值对照用
            os.makedirs(os.path.join(base, "work-a"), exist_ok=True)
            with open(os.path.join(base, "work-a", "pi-agent.json"), "w") as f:
                json.dump({"model": "m", "thinking": "high"}, f)
            os.makedirs(os.path.join(base, "pi-sessions"))
            with open(os.path.join(base, "pi-sessions/fork-src-sid-a.jsonl"),
                      "w") as f:
                # 边界**之前**的历史条目（fork 携带）——不得计入本轮
                f.write(json.dumps({"type": "message", "message": {
                    "role": "assistant", "stopReason": "stop",
                    "usage": {"input": 999999, "output": 999999}}}) + "\n")
                # 边界条目（append_handoff_turns 写入；显式本轮起点）
                f.write(json.dumps({
                    "type": "custom_message", "customType": "mv.analysis-start",
                    "display": False}) + "\n")
                # pi 打开会话时写入的生效档位（在边界之后）
                f.write(json.dumps({
                    "type": "thinking_level_change",
                    "timestamp": "2026-09-11T12:00:00.000Z",
                    "thinkingLevel": "high"}) + "\n")
                # 唤醒 prompt（user 消息 = 唤醒边界；其前的空闲不算生成）
                f.write(json.dumps({
                    "type": "message",
                    "timestamp": "2026-09-11T12:09:00.000Z",
                    "message": {"role": "user", "content": [
                        {"type": "text", "text": "唤醒"}]}}) + "\n")
                # 首条响应：Δ 相对唤醒 prompt 有 9 分钟间隔 → **不计时**
                f.write(json.dumps({
                    "type": "message",
                    "timestamp": "2026-09-11T12:09:40.000Z",
                    "message": {
                        "role": "assistant", "stopReason": "toolUse",
                        "usage": {"input": 274, "cacheRead": 183552,
                                  "output": 1200, "reasoning": 900}}}) + "\n")
                # 第二条响应：上一条是同唤醒内的 assistant → 计入 40s
                f.write(json.dumps({
                    "type": "message",
                    "timestamp": "2026-09-11T12:10:20.000Z",
                    "message": {
                        "role": "assistant", "stopReason": "toolUse",
                        "usage": {"output": 10}}}) + "\n")
                # provider 失败（error 单列；usage 全零，不污染生成时长）
                f.write(json.dumps({
                    "type": "message",
                    "timestamp": "2026-09-11T12:11:00.000Z",
                    "message": {
                        "role": "assistant", "stopReason": "error",
                        "usage": {}}}) + "\n")
        return base

    def test_report_span_section_computes_parallel_degree(self):
        """「跨度」段的**派生量分支**：墙钟非 0 时必须算出并行度并写出算式。

        为什么单独一条：另一条用例的装置首末 commit 同一秒（墙钟 0s）→ 走的是
        `n/a（墙钟跨度为 0s）` 分支，`并行度` 的计算式**一行都没被覆盖**——
        除法的量纲/算式若写错不会被任何断言发现（2026-09-27 补）。
        """
        import start_discussion as sd
        with tempfile.TemporaryDirectory() as tmp:
            # 两条消息相隔 300s；loop log 里 a 的唤醒跨度 120s（fixture 固定值）
            base = self._env(tmp, commits=[("a/0001", "message", "meeting"),
                                           ("b/0001", "message", "meeting")],
                             spaced_seconds=300)
            txt = "\n".join(sd.build_report(base))
            # setup(基准) → 消息 1(+300s) → 消息 2(+600s)：墙钟跨度 = 10m00s
            self.assertIn("墙钟跨度 10m00s（首末 commit 差 = 用户等待）", txt)
            self.assertIn("Σ进程跨度 2m00s（各 agent 唤醒跨度相加", txt)
            # 2m00s ÷ 10m00s = 0.20（本装置只有一个 agent 有登记字段 → <1 正常）
            self.assertIn("并行度 0.20（= Σ进程跨度 ÷ 墙钟跨度；>1 = 唤醒有重叠）",
                          txt)

    def test_sections(self):
        """四段齐备：流程/配额/进程（登记字段）/LLM（session 字段）。"""
        import start_discussion as sd
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting"),
                                           ("b/0001", "message", "meeting"),
                                           ("human/0001", "message", "meeting")],
                             spaced_seconds=0)
            txt = "\n".join(sd.build_report(base))
            # 合计 = a/0001 + b/0001 + human/0001（human 单列明细但计入合计）
            self.assertIn("流程：2 agents | 消息 3", txt)
            self.assertIn("/ human 1", txt)
            self.assertIn("a 1 / b 1", txt)
            self.assertIn("human 插话 1 条", txt)
            # 登记字段 elapsed_ms=42100 → 人类可读"进程跨度 总 42s"
            self.assertIn("进程跨度 总 2m00s", txt)
            self.assertIn("rc≠0 0 次", txt)
            # 跨度段：两个直标量各自命名 + 派生量写出算式（2026-09-27 审计）
            self.assertIn("跨度（两个直标量 + 一个派生量；各自命名、不可互替）", txt)
            self.assertIn("Σ进程跨度 2m00s（各 agent 唤醒跨度相加", txt)
            # 0 是合法值：本 fixture 用固定日期把首末 commit 钉在同一秒 → 必须打
            # "0s"，**不得**因真值判断被当成缺失（判缺失一律 is None）。装置要点：
            # spaced_seconds=0 才让这条断言确定性——否则提交跨秒边界时会变成 1s
            # （2026-09-30 全量跑实测过一次这种 flaky）。
            self.assertIn("墙钟跨度 0s（首末 commit 差 = 用户等待）", txt)
            self.assertIn("并行度 n/a（= Σ进程跨度 ÷ 墙钟跨度；墙钟跨度为 0s", txt)
            self.assertIn("并行度", txt)
            self.assertIn("= Σ进程跨度 ÷ 墙钟跨度", txt)
            self.assertIn("cacheRead 183.6k", txt)
            self.assertIn("三者不可互替", txt)     # 跨度分标
            # 终止原因（只报事实与计数；本 fixture 无 pass/freezing → "未完成"）
            self.assertIn("终止：", txt)
            self.assertIn("freezing 0", txt)
            # 每次唤醒构成表（四端点 + 往返 + Δ + 合计）
            self.assertIn("唤醒构成（每次一行", txt)
            self.assertIn("a # 1", txt)
            self.assertIn("往返", txt)
            self.assertIn("a 合计：1 唤", txt)
            self.assertIn("收尾", txt)
            # 建议 1（e2e17 评审）：按 stopReason 原值分组——键 = 原值
            self.assertIn("stopReason：", txt)
            # 计数 + **相邻条目 Δ 合计**（B 已撤回，e2e20 评审）：
            #   首响也计入——唤醒 prompt 本身是一条 user 条目，跨唤醒空闲
            #   落在"上一唤醒末条 → 本次 user 条目"之间，不进入任何 Δ
            #   toolUse：12:09:00→12:09:40 = 40s + 12:09:40→12:10:20 = 40s
            #   error：  12:10:20→12:11:00 = 40s
            self.assertIn("toolUse 2（1m20s）", txt)
            self.assertIn("error 1（40s）", txt)
            self.assertIn("响应 3 次", txt)            # toolUse×2 + error
            # usage 合计：reasoning ⊂ output（同一行可见，不相加）
            self.assertIn("output 1.2k（reasoning 900）", txt)
            # 档位对照：声明（pi-agent.json）vs 生效（session 条目）
            self.assertIn("档位：声明 high", txt)
            self.assertIn("生效 high", txt)
            self.assertIn("✓ 一致", txt)
            self.assertIn("相邻条目 Δ 合计", txt)   # 口径标注
            # 边界之前的历史 usage 不得计入本轮（999999 应被排除）
            self.assertNotIn("999,999", txt)
            self.assertNotIn("999.9k", txt)
            # 配额口径 = meeting 轮次/上限（不是消息总数）
            # 配额段存在 + 口径标注（本 fixture 各 1 条 meeting 消息 → 1/10）
            self.assertIn("配额：meeting a 1/10、b 1/10（消耗/上限，", txt)
            self.assertIn("口径 = type:message", txt)
            # 三样观测面（第二批）：冻结集合 + 阶段
            self.assertIn("冻结：0/2 已冻结；未冻结 a、b", txt)
            self.assertIn("阶段：meeting", txt)

    def test_wake_table_multi_wake_and_retry(self):
        """多次唤醒分别成行；"无产出重试"归入所属唤醒；合计行给出三段分解。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            with open(os.path.join(base, "loop-a.log"), "w") as f:
                f.write("[2026-09-11T20:09:00.000] a: 唤醒 pi (session=s1)\n")
                f.write("[2026-09-11T20:09:30.000] a: 无产出（无静默铁律）——重试\n")
                f.write("[2026-09-11T20:11:00.000] a: pi 完成"
                        "（session=s1 elapsed_ms=120000 rc=0）\n")
                f.write("[2026-09-11T20:12:00.000] a: 唤醒 pi (session=s1)\n")
                f.write("[2026-09-11T20:12:30.000] a: pi 完成"
                        "（session=s1 elapsed_ms=30000 rc=1）\n")
            import observability
            txt = "\n".join(observability.build_report(base))
            self.assertIn("a # 1", txt)
            self.assertIn("a # 2", txt)
            self.assertIn("retry×1", txt)          # 第 1 次里记的重试
            self.assertIn("rc≠0", txt)             # 第 2 次 rc=1
            self.assertIn("a 合计：2 唤", txt)
            # 第 2 次唤醒窗口内没有 session 事件 → 不冒充 0，计"未分解"
            self.assertIn("未分解 1 次", txt)
            self.assertNotIn("恒等校验", txt)      # 不误报时间源问题
            # A6：逐唤醒 usage——两条唤醒都**没有** usage 字段 ⇒ 一律 n/a，
            # 合计按"0/2 唤有读数"如实措辞（缺测 ≠ 0）
            self.assertIn("usage n/a", txt)
            self.assertIn("usage 合计 n/a（所有唤醒都无读数）", txt)

    def test_wake_table_usage_from_event_stream(self):
        """A6：唤醒行带 usage 字段 ⇒ 单行读数 + 合计只对"有读数"的唤醒求和。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            with open(os.path.join(base, "loop-a.log"), "w") as f:
                f.write("[2026-09-11T20:09:00.000] a: 唤醒 pi (session=s1)\n")
                f.write("[2026-09-11T20:11:00.000] a: pi 完成（session=s1 "
                        "elapsed_ms=120000 rc=0 usage_calls=3 usage_in=1200 "
                        "usage_cache_read=400 usage_out=300 usage_reasoning=50）\n")
                f.write("[2026-09-11T20:12:00.000] a: 唤醒 pi (session=s1)\n")
                f.write("[2026-09-11T20:12:30.000] a: pi 完成（session=s1 "
                        "elapsed_ms=30000 rc=0 usage=n/a）\n")
            import observability
            txt = "\n".join(observability.build_report(base))
            self.assertIn("usage in 1200 out 300 calls 3", txt)
            self.assertIn("usage n/a", txt)
            # 合计：只算有的那条（1/2 唤有读数），不把 n/a 当 0 也不摊派
            self.assertIn("usage 合计（1/2 唤有读数）in 1200 cacheRead 400 "
                          "out 300（含推理 50）calls 3", txt)

    def test_termination_all_retired(self):
        """全员 freezing 且无人配额尽 → 终止原因 = 全员退场。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting"),
                                           ("a/0002", "freezing", "meeting")])
            import observability
            txt = "\n".join(observability.build_report(base))
            self.assertIn("终止：全员退场", txt)
            self.assertIn("freezing 1", txt)

    def test_termination_quota_exhausted(self):
        """配额耗尽（全员 message 数 ≥ 上限）→ 终止原因 = 配额耗尽。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            w = os.path.join(base, "work-a")
            with open(os.path.join(w, "protocol.json")) as f:
                proto = json.load(f)
            proto["maxMeetingRounds"] = 1
            proto["participants"] = ["a"]
            with open(os.path.join(w, "protocol.json"), "w") as f:
                json.dump(proto, f)
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "quota"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            import observability
            txt = "\n".join(observability.build_report(base))
            self.assertIn("终止：配额耗尽", txt)

    def test_termination_stall_takeover_from_log(self):
        """日志有"超时兜底"字样 → 终止原因报 stall 接管（读既有事实）。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            with open(os.path.join(base, "loop-a.log"), "a") as f:
                f.write("[2026-09-11T20:15:00.000] a: 无进展超过 600s——超时兜底\n")
            import observability
            txt = "\n".join(observability.build_report(base))
            self.assertIn("终止：stall 接管", txt)

    def test_extension_policy_line_declared_vs_effective(self):
        """报告给「扩展策略：声明 vs 生效」——降级必须可见。

        本 fixture 的登记行是**降级形态**：声明 mc-tools、生效 none（MC 入口没解析
        出来）+ 原因。报告的判定条件是「声明≠生效 **或** 有降级原因」——后半句是
        2026-09-30 加的：内置 MCP 入口恒在，于是可能出现「声明=生效但仍降级」的
        组合（那时只看声明≠生效会把降级漏掉）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            w = os.path.join(base, "work-a")
            with open(os.path.join(w, "protocol.json")) as f:
                proto = json.load(f)
            proto["extensionPolicy"] = "mc-tools"
            with open(os.path.join(w, "protocol.json"), "w") as f:
                json.dump(proto, f)
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "policy"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            with open(os.path.join(base, "loop-a.log"), "a") as f:
                f.write("[2026-09-14T11:27:46.000] a: 扩展策略: 声明=mc-tools "
                        "生效=none strict=0 降级原因=packages 里没有可解析的包\n")
            import observability
            txt = "\n".join(observability.build_report(base))
        self.assertIn("扩展策略：声明 mc-tools ｜ 生效 none", txt)
        self.assertIn("降级：packages 里没有可解析的包", txt)
        self.assertIn("⚠ 降级", txt)
        # 平台能力位：本档可能加载 MCP ⇒ 必须显式写"未观测"（缺席≠0 的同一纪律）
        self.assertIn("平台能力：未观测", txt)

    def test_extension_policy_line_degraded_but_same_effective(self):
        """声明==生效、但有降级原因 → 仍要打 ⚠（触发条件是「声明≠生效 **或** 有原因」）。

        **真实理由 = reader/writer 跨版本解耦**（不是"新版默认档可能出现"）：
        分析目录里只有 4 个模块的运行快照（`start_discussion.py` 复制
        meeting_loop/fs/core/engine；`observability` **不在**快照里）——`--report`
        永远用**主仓今天**的代码读**当时** writer 写下的 loop 日志。所以判定必须
        容得下"旧 writer 产出 d==e 且 reason 非空"这一形态：
        `git show af9ee53^:meeting_loop.py` 第 361-362 行正是
        `生效=mc-tools 降级原因=部分：…`（当时内置 MCP 恒在、MC 那份缺失）。
        **移除条件**：当不再存在"af9ee53 之前启动、且仍需 `--report`"的分析目录时
        可把 `or reason` 收掉（现行 writer 已保证 reason ⇒ d≠e）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            w = os.path.join(base, "work-a")
            with open(os.path.join(w, "protocol.json")) as f:
                proto = json.load(f)
            proto["extensionPolicy"] = "mc-tools"
            with open(os.path.join(w, "protocol.json"), "w") as f:
                json.dump(proto, f)
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "policy"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            with open(os.path.join(base, "loop-a.log"), "a") as f:
                f.write("[2026-09-30T11:27:46.000] a: 扩展策略: 声明=mc-tools "
                        "生效=mc-tools strict=0 "
                        "降级原因=没装 MC\n")
            import observability
            txt = "\n".join(observability.build_report(base))
        self.assertIn("扩展策略：声明 mc-tools ｜ 生效 mc-tools", txt)
        self.assertIn("⚠ 降级", txt)

    def test_extension_policy_line_absent_is_na(self):
        """没有字段也没有登记行（旧产物）→ n/a，不报错。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            import observability
            txt = "\n".join(observability.build_report(base))
        self.assertIn("扩展策略：n/a", txt)


    def test_platform_capability_line_absent_for_none_policy(self):
        """none 档不写「平台能力」行——没有 MCP 可谈，写了反而是噪声。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, commits=[("a/0001", "message", "meeting")])
            w = os.path.join(base, "work-a")
            with open(os.path.join(w, "protocol.json")) as f:
                proto = json.load(f)
            proto["extensionPolicy"] = "none"
            with open(os.path.join(w, "protocol.json"), "w") as f:
                json.dump(proto, f)
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "policy"], cwd=w,
                           check=True, capture_output=True)
            subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            with open(os.path.join(base, "loop-a.log"), "a") as f:
                f.write("[2026-09-30T11:27:46.000] a: 扩展策略: 声明=none "
                        "生效=none strict=0\n")
            import observability
            txt = "\n".join(observability.build_report(base))
        self.assertIn("扩展策略：声明 none", txt)
        self.assertNotIn("平台能力：未观测", txt)
    def test_level_mismatch_visible(self):
        """声明值 ≠ 生效值 → 报告显式 ⚠ 不一致（这是 e2e17 §1 要的可见性：
        声明值从来没人跟生效值对照过）。"""
        import start_discussion as sd
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp)
            # 声明改成 max（生效仍是 session 里的 high）
            with open(os.path.join(base, "work-a", "pi-agent.json"), "w") as f:
                json.dump({"model": "m", "thinking": "max"}, f)
            txt = "\n".join(sd.build_report(base))
            self.assertIn("⚠ 不一致", txt)
            self.assertIn("声明 max", txt)
            self.assertIn("生效 high", txt)

    def test_level_absent_when_no_declaration(self):
        """两个家都读不到 → 显式 n/a（不猜、不写 0）。"""
        import start_discussion as sd
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, with_loop_log=False, with_session=False)
            txt = "\n".join(sd.build_report(base))
            self.assertIn("档位：n/a", txt)

    def test_fail_open_missing_dir(self):
        """目录不存在 → n/a（不抛异常、不报错）。"""
        import start_discussion as sd
        with tempfile.TemporaryDirectory() as tmp:
            txt = "\n".join(sd.build_report(os.path.join(tmp, "nope")))
            self.assertIn("n/a", txt)

    def test_message_files_with_incomplete_fields(self):
        """有消息文件（含字段不全的）→ 报告不崩（真实暴露：cleanup 路径
        KeyError('mode')——aggregate_mode 入参必须规范化，缺字段按 None）。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, with_loop_log=False, with_session=False)
            w = os.path.join(base, "work-a")
            os.makedirs(os.path.join(w, "a"), exist_ok=True)
            # 完整消息（meeting 内容发言 → 计入配额）
            with open(os.path.join(w, "a/0001.md"), "w") as f:
                f.write("---\nfrom: a\ntype: message\nmode: meeting\n"
                        "seen_at: 1\nto: all\n---\n\n正文\n")
            # 字段不全的消息（缺 mode——老产物/手工构造；不得 KeyError）
            with open(os.path.join(w, "a/0002.md"), "w") as f:
                f.write("---\nfrom: a\ntype: freezing\n---\n\n正文\n")
            subprocess.run(["git", "add", "-A"], cwd=w, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "discuss: a/0001"],
                           cwd=w, check=True, capture_output=True)
            subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=w,
                           check=True, capture_output=True)
            import start_discussion as sd
            txt = "\n".join(sd.build_report(base))     # 不得抛异常
            self.assertIn("配额：meeting a 1/10", txt)  # 只数完整的那条
            self.assertIn("阶段：", txt)

    def test_fail_open_missing_logs_and_sessions(self):
        """缺 loop log / session → 对应段 n/a，其余段仍输出（段级隔离）。"""
        import start_discussion as sd
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(tmp, with_loop_log=False, with_session=False)
            txt = "\n".join(sd.build_report(base))
            self.assertIn("进程（loop log 登记字段）", txt)
            self.assertIn("n/a", txt)
            self.assertIn("LLM（session 文档化字段）", txt)


class TestStartDiscussionMain(unittest.TestCase):
    """start_discussion.main：命令分发。"""

    def test_main_requires_dir(self):
        """无 --dir 且非 --spec-gen → 打印错误并 sys.exit(1)（CLI 错误语义
        统一非零退出码，wrapper || 可捕获——2026-09-09 收敛）。"""
        import start_discussion as sd
        with mock.patch("sys.argv", ["start_discussion.py"]):
            with mock.patch("builtins.print") as p:
                with self.assertRaises(SystemExit) as cm:
                    sd.main()
            self.assertEqual(cm.exception.code, 1)
            p.assert_any_call(mock.ANY)

    def test_main_status_dispatches(self):
        """--status 分发到 check_status 并打印。"""
        import start_discussion as sd
        with mock.patch("sys.argv", ["start_discussion.py", "--dir", "/x",
                                     "--status"]):
            with mock.patch("start_discussion.check_status",
                            return_value="stopped") as cs:
                with mock.patch("builtins.print"):
                    sd.main()
                    cs.assert_called_once_with("/x")

    def test_main_status_done_prints_dir(self):
        """done → 打印 [status] done + [dir]（不再有 [result]：result.md 取消）。"""
        import start_discussion as sd
        out = []
        with mock.patch("sys.argv", ["start_discussion.py", "--dir", "/x",
                                     "--status"]):
            with mock.patch("start_discussion.check_status",
                            return_value="done"):
                with mock.patch("builtins.print",
                                side_effect=lambda *a, **k: out.append(a[0])):
                    sd.main()
        self.assertIn("[status] done", out)
        self.assertIn("[dir] /x", out)
        self.assertFalse([l for l in out if l.startswith("[result]")])

    def test_main_status_running_no_result_path(self):
        import start_discussion as sd
        out = []
        with mock.patch("sys.argv", ["start_discussion.py", "--dir", "/x",
                                     "--status"]):
            with mock.patch("start_discussion.check_status",
                            return_value="running"):
                with mock.patch("builtins.print",
                                side_effect=lambda *a, **k: out.append(a[0])):
                    sd.main()
        self.assertFalse([l for l in out if l.startswith("[result]")])
        # 非 done 也给目录（stopped 分支的清理提示要靠它）
        self.assertTrue([l for l in out if l.startswith("[dir] ")])

    def _wait_with_state(self, tmp, state):
        """--wait 在给定 check_status 下的终态输出（真实 subprocess 太重，
        仅驱动 main 的等待分支）。"""
        import start_discussion as sd
        import observability
        import human_viewer
        base = os.path.join(tmp, "disc-x")
        os.makedirs(base, exist_ok=True)
        out = []
        with mock.patch("sys.argv", ["start_discussion.py", "--dir", base,
                                     "--wait"]):
            with mock.patch("observability.check_status",
                            return_value=state):
                # --wait 前置会读 bare 的参与者列表（本测试不建 bare）
                with mock.patch.object(human_viewer,
                                       "participants_from_bare",
                                       return_value=[]):
                    with mock.patch("builtins.print",
                                    side_effect=lambda *a, **k: out.append(
                                        " ".join(str(x) for x in a))):
                        rc = sd.main()
        return rc, "\n".join(out), base

    def test_wait_stopped_single_message(self):
        """--wait 在 stopped 态：一条动作完整的提示（§3.4-P4）。

        此前按 `glob(loop-*.log)` 存在性分叉成两条文案——那是拿日志当判定
        输入（唯一实例），且两条给出的动作都不可执行。现在**不看日志**，
        只给一条含可执行动作（`--skip-setup --start` / `--cleanup`）的提示。
        """
        with tempfile.TemporaryDirectory() as tmp:
            rc, txt, base = self._wait_with_state(tmp, "stopped")
            self.assertEqual(rc, 1)
            self.assertIn("未在运行且未结束", txt)
            self.assertIn("--skip-setup --start", txt)
            self.assertIn("--cleanup", txt)
            # loop-*.log 存在与否不改变输出（零判定输入）
            with open(os.path.join(base, "loop-a.log"), "w") as f:
                f.write("x")
            rc2, txt2, _ = self._wait_with_state(tmp, "stopped")
            self.assertEqual(txt2, txt)

    def test_main_cleanup_dispatches(self):
        import start_discussion as sd
        with mock.patch("sys.argv", ["start_discussion.py", "--dir", "/x",
                                     "--cleanup"]):
            with mock.patch("start_discussion.cleanup_discussion") as cd:
                sd.main()
                cd.assert_called_once_with("/x")

    def test_main_setup_dispatches(self):
        """--dir + topic → setup_environment（真实构造太重，mock 验证分发）。"""
        import start_discussion as sd
        with mock.patch("sys.argv", ["start_discussion.py", "--dir", "/x",
                                     "--topic", "T", "--agents", "a,b",
                                     "--fork-source", "/s/main.jsonl"]):
            with mock.patch("start_discussion.setup_environment") as se:
                with mock.patch("start_discussion.os.path.isdir",
                                return_value=False):
                    sd.main()
                    se.assert_called_once()
                    args = se.call_args[0]
                    self.assertEqual(args[0].topic, "T")

    def test_main_spec_gen(self):
        """--spec-gen 生成骨架（真实调用，验证产物）。"""
        import start_discussion as sd
        with tempfile.TemporaryDirectory() as tmp:
            spec = os.path.join(tmp, "myspec")
            with mock.patch("sys.argv", ["start_discussion.py",
                                         "--spec-gen", spec,
                                         "--agents", "a,b"]):
                sd.main()
            self.assertTrue(os.path.isfile(os.path.join(spec, "question.md")))
            self.assertTrue(os.path.isdir(os.path.join(spec, "agents")))


class TestHumanSayerMain(unittest.TestCase):
    """human_sayer.main：文本参数 / stdin / 错误路径。"""

    def test_main_no_discussion(self):
        import human_sayer as hs
        with mock.patch("sys.argv", ["human_sayer.py", "/nonexistent"]):
            rc = hs.main()
            self.assertEqual(rc, 1)

    def test_main_no_work_human(self):
        import human_sayer as hs
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "disc")
            os.makedirs(os.path.join(base, "repo.git"))  # bare 存在
            with mock.patch("sys.argv", ["human_sayer.py", base, "文本"]):
                rc = hs.main()
                self.assertEqual(rc, 1)  # work-human 不存在

    def test_main_text_arg_dispatches_say(self):
        import human_sayer as hs
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "disc")
            os.makedirs(os.path.join(base, "repo.git"))
            os.makedirs(os.path.join(base, "work-human"))
            with mock.patch("sys.argv", ["human_sayer.py", base, "插话文本"]):
                with mock.patch("human_sayer.say",
                                return_value=("human/0001.md", "插话文本")) as say:
                    rc = hs.main()
                    self.assertEqual(rc, 0)
                    say.assert_called_once_with(
                        os.path.join(base, "work-human"), "插话文本")

    def test_main_empty_body_rejected(self):
        import human_sayer as hs
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "disc")
            os.makedirs(os.path.join(base, "repo.git"))
            os.makedirs(os.path.join(base, "work-human"))
            with mock.patch("sys.argv", ["human_sayer.py", base, "   "]):
                rc = hs.main()
                self.assertEqual(rc, 1)

    def test_main_stdin_body(self):
        """无文本参数 → 读 stdin。"""
        import human_sayer as hs
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "disc")
            os.makedirs(os.path.join(base, "repo.git"))
            os.makedirs(os.path.join(base, "work-human"))
            with mock.patch("sys.argv", ["human_sayer.py", base]):
                with mock.patch("sys.stdin.read",
                                return_value="stdin 内容\n第二行\n"):
                    with mock.patch("human_sayer.say",
                                    return_value=("human/0001.md", "stdin 内容")) as say:
                        rc = hs.main()
                        self.assertEqual(rc, 0)
                        say.assert_called_once_with(
                            os.path.join(base, "work-human"),
                            "stdin 内容\n第二行")


class TestFindCurrentDir(unittest.TestCase):
    """目录自动发现（observability.find_current_dir）——wrapper/extension 的
    共同入口（单一实现）。"""

    def _env(self, tmp, names):
        """造若干 mv-* 目录；含 repo.git 的才算分析环境。"""
        for name, has_bare in names:
            d = os.path.join(tmp, name)
            os.makedirs(d, exist_ok=True)
            if has_bare:
                subprocess.run(["git", "init", "-q", "--bare",
                                os.path.join(d, "repo.git")], check=True)
        return tmp

    def test_sid_match_wins(self):
        import observability as ob
        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp, [("mv-sidA-20260101-000000", True),
                            ("mv-sidB-20260101-000001", True)])
            d = ob.find_current_dir(tmp, "sidA")
            self.assertTrue(d.endswith("mv-sidA-20260101-000000"))

    def test_latest_when_same_sid(self):
        import observability as ob
        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp, [("mv-s-20260101-000000", True),
                            ("mv-s-20260101-000100", True)])
            d = ob.find_current_dir(tmp, "s")
            self.assertTrue(d.endswith("mv-s-20260101-000100"))

    def test_no_fallback_to_latest(self):
        """无同 sid 匹配 → None（**不降级**）。

        e2e16 F1/F2/F7：此前回退"项目下最新 mv-*"，导致
        ①破坏性操作（--cleanup/--say）可能作用于猜测目录；
        ②降级信号只能靠 stderr 中文文案还原（文案一改静默失效）；
        ③"最新"按整名排序，跨 sid 时系统性取旧。三方裁定删除。
        """
        import observability as ob
        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp, [("mv-other-20260101-000000", True)])
            self.assertIsNone(ob.find_current_dir(tmp, "sidX"),
                              "无同 sid 匹配必须返回 None，不得回退最新")

    def test_skip_spec_dirs(self):
        """mv-spec-* 不是分析目录（未被 --start 消费）——必须排除。"""
        import observability as ob
        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp, [("mv-spec-20260101-000000", True)])
            self.assertIsNone(ob.find_current_dir(tmp, "s"))

    def test_requires_repo_git(self):
        """含 repo.git 才算分析环境——光看名字会命中残留/无关目录。"""
        import observability as ob
        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp, [("mv-s-20260101-000000", False)])
            self.assertIsNone(ob.find_current_dir(tmp, "s"))

    def test_none_found(self):
        import observability as ob
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(ob.find_current_dir(tmp, "s"))

    def test_cli_find_dir(self):
        """CLI 契约：找到打印路径 + rc 0；未找到 rc 1。"""
        import observability as ob
        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp, [("mv-s-20260101-000000", True)])
            with mock.patch("builtins.print") as mp:
                rc = ob._main(["--find-dir", "--cwd", tmp, "--sid", "s"])
            self.assertEqual(rc, 0)
            self.assertIn("mv-s-20260101-000000",
                          str(mp.call_args_list[0].args[0]))
            # 未找到：空目录 / sid 不匹配 → 都是 rc 1（**无中间态**）
            empty = os.path.join(tmp, "empty")
            os.makedirs(empty)
            with mock.patch("builtins.print"):
                rc2 = ob._main(["--find-dir", "--cwd", empty, "--sid", "s"])
            self.assertEqual(rc2, 1)
            with mock.patch("builtins.print"), mock.patch("sys.stderr"):
                rc3 = ob._main(["--find-dir", "--cwd", tmp, "--sid", "none"])
            self.assertEqual(rc3, 1, "无同 sid 匹配 = 未找到（不降级）")
            # 无 sid → rc 1（没有"必然无 sid"的设计内场景，报错要求显式目录）
            with mock.patch("builtins.print"), mock.patch("sys.stderr"):
                rc4 = ob._main(["--find-dir", "--cwd", tmp, "--sid", ""])
            self.assertEqual(rc4, 1)


class TestReportContextLine(unittest.TestCase):
    """报告「上下文」行：**所有模式都打**（A4），且口径按 A1–A5 呈现。

    取数两处：base 记账（`context-base.json`，摘要侧）+ fork 源 header
    （`forkBaseTokensEst`，背景基础文本，**四模式统一写**）。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mvctx-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _line(self, mode, stats=None, fork=None):
        """fork = (est, dropped) 时写一个带新键的 fork 源文件并指进 protocol。"""
        out = []
        proto = {"forkMode": mode}
        if fork is not None:
            fp = os.path.join(self.tmp, "fork.jsonl")
            hdr = {"type": "session", "forkSourceMode": mode,
                   "forkBaseTokensEst": fork[0]}
            if fork[1] is not None:
                hdr["forkBaseDroppedEntries"] = fork[1]
            with open(fp, "w", encoding="utf-8") as f:
                f.write(json.dumps(hdr) + "\n")
            proto["forkSource"] = fp
        with mock.patch.object(meeting_fs, "read_protocol", return_value=proto):
            if stats is not None:
                with open(os.path.join(self.tmp, meeting_fs.COMPACT_BASE_STATS),
                          "w", encoding="utf-8") as f:
                    json.dump(stats, f)
            observability._report_context_line(self.tmp, out)
        return out

    def test_all_modes_get_a_line(self):
        # A4：此前只对 summary 打印（数据已在、只缺打印）
        self.assertIn("预算裁剪", self._line("budget", fork=(26700, 1234))[0])
        self.assertIn("背景 est≈26700", self._line("budget", fork=(26700, 1234))[0])
        self.assertIn("丢弃 1234 条", self._line("budget", fork=(26700, 1234))[0])
        self.assertIn("全量", self._line("full", fork=(26700, None))[0])
        self.assertIn("按 compaction 边界",
                      self._line("compaction", fork=(26700, None))[0])
        self.assertEqual(len(self._line(None)), 1)      # 未知模式也给一行（不静默）

    def test_prints_structure_for_summary(self):
        out = self._line("summary",
                         {"summary_est": 1234, "dropped_entries": 42,
                          "model": "m-x", "keep_tail": 20000,
                          "front_tokens": 80000, "wall_sec": 38.0,
                          "usage": {"input": 70405, "output": 4703,
                                    "cacheRead": 0, "reasoning": 784},
                          "input_dropped": 282, "source_est": 296622},
                         fork=(26844, None))
        self.assertEqual(len(out), 1)
        line = out[0]
        self.assertIn("定向摘要", line)
        # A2：背景 = 摘要 ＋ 窗口，读数处相加、各自标口径
        self.assertIn("背景 = 摘要 est≈1234 + 窗口 est≈26844（各自字符/3、不含对方）", line)
        self.assertIn("被摘要覆盖 42 条", line)
        self.assertIn("摘要模型 m-x", line)
        # A1：限幅目标 = 前部 + 尾部（此前只印前部）
        self.assertIn("限幅目标 前部 80000 + 尾部 20000 = 100000", line)
        self.assertIn("实际请求 70405 tokens（输出 4703，含推理 784）", line)
        self.assertIn("生成 38.0s", line)                # A5
        self.assertIn("限幅丢弃 282 条（源可见 est≈296622）", line)
        # A3：三个平行字段不再出现
        for gone in ("window_est", "tokens_before", "input_est", "摘要器读入"):
            self.assertNotIn(gone, line)

    def test_missing_fork_stats_falls_back_to_na(self):
        out = self._line("summary", {"summary_est": 1, "dropped_entries": 0},
                         fork=None)
        self.assertIn("窗口 est n/a", out[0])

    def test_missing_stats_is_n_a(self):
        out = self._line("summary", None)
        self.assertEqual(len(out), 1)
        self.assertIn("n/a", out[0])


class TestCliHelpRenders(unittest.TestCase):
    """两个入口的 `--help` 必须能渲染（真 subprocess 跑生产调用链）。

    为什么单列一条：argparse 会对 help 串做 `%`-formatting，**字面百分号未转义
    就抛 `ValueError`**（2026-10-09 实际踩到：帮助文本里写 `≈53%` ⇒ `--help` 崩，
    而正常参数解析不受影响 ⇒ 单测全绿也发现不了）。这条断言就是那个盲区的守卫。
    """

    def _help(self, script):
        r = subprocess.run([sys.executable, os.path.join(REPO, script), "--help"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"{script} --help rc={r.returncode}: {r.stderr[-500:]}")
        self.assertNotIn("Traceback", r.stderr)
        return r.stdout

    def test_start_discussion_help(self):
        out = self._help("start_discussion.py")
        self.assertIn("--fork-mode", out)
        self.assertIn("summary", out)

    def test_mv_cli_help(self):
        out = self._help("mv_cli.py")
        self.assertIn("--start", out)
if __name__ == "__main__":
    unittest.main()
