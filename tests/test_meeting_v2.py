"""meeting 状态机测试（决策 25 之后的语义）。

验证：
1. 完整链路（FakeAgent 多进程）：发言 → 冻结 → 终局（concluded）；无 result.md
2. seen_at 由 loop 正确填写
3. 无遗漏处理（processed 完整）
4. **freezing 可恢复**：冻结后被新 message 唤醒可再写 message
5. 配额耗尽 → 确定性 freezing 且不再响应（配额是硬上限）
6. 终局 = 全员 freezing 且都读到最新（由 starter 写 concluded）
7. 异常路径的未提交产出可见化（孤儿日志）
"""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from meeting_fs import run_git
from tests.test_meeting_concurrency import setup_env, types_at_head


class TestFullChain(unittest.TestCase):
    """端到端完整链路（FakeAgent 多进程，2-agent）。"""

    def _run(self, name, agents, max_meeting=2, timeout=120):
        from tests.test_meeting_concurrency import spawn_agents, wait_all
        base, bare, wd = setup_env(name, agents, max_meeting=max_meeting)
        procs, _ = spawn_agents(wd, agents, {}, {})
        all_exit, alive = wait_all(procs, timeout)
        return base, bare, all_exit, alive

    def test_two_agent_full_chain(self):
        """2-agent 完整链路：发言 → 冻结 → 终局 concluded（无 RR / 无 result.md）。"""
        base, bare, all_exit, alive = self._run("v2-chain", ["a", "b"])
        try:
            self.assertTrue(all_exit, f"进程未退出: {alive}")
            types = types_at_head(bare)
            self.assertIn("concluded", types, f"应有终局标记: {types}")
            self.assertIn("freezing", types, f"应出现 freezing: {types}")
            self.assertNotIn("pass", types, f"决策 25：不应再有 pass: {types}")
            self.assertNotIn("all-freezing",
                             types, f"决策 25：不应再有 all-freezing: {types}")
            # result.md 已取消（决策 25：过程即产物）
            r = run_git(bare, "ls-tree", "-r", "--name-only", "HEAD",
                        check=False)
            self.assertNotIn("result.md", r.stdout)
            # 配额硬上限：每个 agent 的 message 数 ≤ max_meeting（2）
            import collections
            from meeting_fs import is_message_file
            by_agent = collections.Counter()
            modes = collections.Counter()
            r = run_git(bare, "ls-tree", "-r", "--name-only", "HEAD")
            for f in r.stdout.strip().splitlines():
                if is_message_file(f):
                    r3 = run_git(bare, "show", f"HEAD:{f}", check=False)
                    for line in r3.stdout.splitlines():
                        if line.startswith("type:"):
                            t = line.split(":", 1)[1].strip()
                            if t == "message":
                                by_agent[f.split("/")[0]] += 1
                            break
                        if line.startswith("mode:"):
                            modes[line.split(":", 1)[1].strip()] += 1
            for a in ("a", "b"):
                self.assertLessEqual(by_agent[a], 2,
                                     f"{a} 的 message 超配额: {dict(by_agent)}")
            self.assertNotIn("round-robin", modes,
                             f"不应再有 round-robin 阶段: {dict(modes)}")
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_seen_at_loop_filled(self):
        """loop 填写的 seen_at 正确性（FakeAgent 完整链路）。

        seen_at 由 loop 写（validate_and_fix 补全 / write_protocol_signal
        写前取 head）——FakeAgent responder 只写 type，不写 seen_at，
        所以最终消息的 seen_at 全是 loop 的产物，可直接验证（无需 LLM）。

        断言：每条消息都有非空 seen_at，且它是该消息 commit 的祖先。
        """
        base, bare, all_exit, alive = self._run("v2-seen", ["a", "b"])
        try:
            self.assertTrue(all_exit, f"进程未退出: {alive}")
            from meeting_fs import is_message_file
            r = run_git(bare, "ls-tree", "-r", "--name-only", "HEAD")
            msg_files = [f for f in r.stdout.strip().splitlines()
                         if is_message_file(f)]
            self.assertGreater(len(msg_files), 0, "无消息文件")
            for f in msg_files:
                rl = run_git(bare, "log", "--format=%H", "--all", "--", f,
                             check=False)
                commit = rl.stdout.strip().splitlines()[0] if rl.stdout.strip() else ""
                self.assertTrue(commit, f"找不到 {f} 的 commit")
                rs = run_git(bare, "show", f"{commit}:{f}", check=False)
                seen_at = ""
                for line in rs.stdout.splitlines():
                    if line.startswith("seen_at:"):
                        seen_at = line.split(":", 1)[1].strip()
                        break
                self.assertTrue(seen_at, f"{f} 缺 seen_at（loop 未填?）")
                ra = run_git(bare, "merge-base", "--is-ancestor", seen_at,
                             commit, check=False)
                self.assertEqual(
                    ra.returncode, 0,
                    f"{f} 的 seen_at {seen_at[:8]} 不是 commit {commit[:8]} 的祖先")
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_processed_complete(self):
        """每个 agent 处理了其他 agent 的 message/freezing，无遗漏。"""
        base, bare, all_exit, alive = self._run("v2-proc", ["a", "b"],
                                                max_meeting=8)
        try:
            self.assertTrue(all_exit, f"进程未退出: {alive}")
            from tests.test_meeting_concurrency import assert_processed_complete
            assert_processed_complete(self, bare, base, ["a", "b"])
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestScriptedEngine(unittest.TestCase):
    """线程内引擎 + 脚本化 responder：锁死决策 25 的行为语义。"""

    def _run(self, name, agents, responder, max_meeting=5,
             stall_timeout=600, timeout=60):
        from meeting_engine import agent_loop
        base, bare, wd = setup_env(name, agents, stall_timeout=stall_timeout)
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        threads = []
        for ag in agents:
            t = threading.Thread(
                target=agent_loop, args=(wd[ag], ag, responder),
                kwargs={"max_meeting": max_meeting,
                        "poll_interval": 0.05,
                        "stall_timeout": stall_timeout},
                daemon=True)
            t.start()
            threads.append(t)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if types_at_head(bare).get("concluded"):
                break
            time.sleep(0.1)
        for t in threads:
            t.join(timeout=5)
        msgs = {}
        from meeting_fs import is_message_file
        r = run_git(bare, "ls-tree", "-r", "--name-only", "HEAD")
        for f in r.stdout.strip().splitlines():
            if is_message_file(f):
                txt = run_git(bare, "show", f"HEAD:{f}", check=False).stdout
                t = ""
                for line in txt.splitlines():
                    if line.startswith("type:"):
                        t = line.split(":", 1)[1].strip()
                        break
                msgs.setdefault(f.split("/")[0], []).append(t)
        return base, bare, msgs

    def _writer(self, reply):
        """构造脚本化 responder：reply(agent, call_no) -> (type, body)。"""
        from meeting_fs import next_msg_id, write_message
        calls = {}

        def responder(workdir, agent, head, meta, is_first, retry):
            calls[agent] = calls.get(agent, 0) + 1
            t, body = reply(agent, calls[agent])
            mid = next_msg_id(workdir, agent)
            write_message(workdir, f"{agent}/{mid}.md",
                          {"type": t, "summary": f"{t} #{calls[agent]}"}, body)
            return True
        return responder

    def test_freezing_recoverable(self):
        """freezing 不是永久退场：被新 message 唤醒后可再写 message。"""
        def reply(agent, n):
            if agent == "a":
                return ("message", "首条") if n == 1 else ("freezing", "无话")
            # b：第一次冻结（无话），之后被 a 的 message 唤醒后可再发言
            return ("freezing", "先冻结") if n == 1 else ("message", "补充")

        resp = self._writer(reply)
        base, bare, msgs = self._run("v2-recover", ["a", "b"], resp,
                                     max_meeting=5)
        self.assertEqual(types_at_head(bare).get("concluded"), 1,
                         f"未收敛: {msgs}")
        self.assertIn("freezing", msgs["b"])
        self.assertIn("message", msgs["b"])
        self.assertLess(msgs["b"].index("freezing"), msgs["b"].index("message"),
                        f"b 应在 freezing 之后又能写 message: {msgs['b']}")

    def test_quota_is_hard_cap(self):
        """配额耗尽 ⇒ 确定性 freezing 且不再响应（message 数 == 配额）。"""
        def reply(agent, n):
            return ("message", f"第 {n} 条")   # 只会想发言，从不主动 freezing

        resp = self._writer(reply)
        base, bare, msgs = self._run("v2-quota", ["a", "b"], resp,
                                     max_meeting=2)
        self.assertEqual(types_at_head(bare).get("concluded"), 1,
                         f"未收敛: {msgs}")
        for a in ("a", "b"):
            self.assertEqual(msgs[a].count("message"), 2,
                             f"{a} message 应为配额 2: {msgs[a]}")
            body = [t for t in msgs[a] if t != "concluded"]
            self.assertEqual(body[-1], "freezing",
                             f"{a} 配额耗尽后应冻结: {msgs[a]}")

    def test_terminal_needs_all_frozen(self):
        """终局只在全员 freezing 且都读到最新后发生（starter 写 concluded）。"""
        def reply(agent, n):
            return ("message", "继续") if n <= 2 else ("freezing", "无话")

        resp = self._writer(reply)
        base, bare, msgs = self._run("v2-term", ["a", "b"], resp,
                                     max_meeting=10)
        self.assertEqual(types_at_head(bare).get("concluded"), 1,
                         f"未收敛: {msgs}")
        for a in ("a", "b"):
            body = [t for t in msgs[a] if t != "concluded"]
            self.assertEqual(body[-1], "freezing",
                             f"{a} 最后应为 freezing: {msgs[a]}")
        # concluded 由 starter（a）写
        r = run_git(bare, "ls-tree", "-r", "--name-only", "HEAD")
        conc = [f for f in r.stdout.strip().splitlines()
                if f.startswith("a/")]
        found = False
        for f in conc:
            txt = run_git(bare, "show", f"HEAD:{f}", check=False).stdout
            if "type: concluded" in txt:
                found = True
        self.assertTrue(found, "终局标记应由 starter（a）写")


class TestOrphanLogOnException(unittest.TestCase):
    """异常路径的「未提交产出」可见化（2026-10-03 自审批 (丙)）。"""

    def test_orphan_logged_when_responder_raises(self):
        import contextlib
        import io

        from meeting_engine import agent_loop
        from meeting_fs import next_msg_id, write_message

        base, bare, wd = setup_env("orphan-log", ["a", "b"])
        self.addCleanup(shutil.rmtree, base)
        raised = set()

        def responder(workdir, agent, head, meta, is_first, retry):
            if agent not in raised:
                raised.add(agent)
                mid = next_msg_id(workdir, agent)
                write_message(workdir, f"{agent}/{mid}.md",
                              {"type": "message", "summary": "写了但没提交"},
                              "正文")
                raise RuntimeError("模拟唤醒异常（超时被杀）")
            mid = next_msg_id(workdir, agent)
            write_message(workdir, f"{agent}/{mid}.md",
                          {"type": "freezing", "summary": "冻结"}, "无话")
            return True

        buf = io.StringIO()
        threads = []
        with contextlib.redirect_stdout(buf):
            for ag in ("a", "b"):
                t = threading.Thread(
                    target=agent_loop, args=(wd[ag], ag, responder),
                    kwargs={"max_meeting": 1, "poll_interval": 0.1},
                    daemon=True)
                t.start()
                threads.append(t)
            deadline = time.time() + 90
            while time.time() < deadline:
                if types_at_head(bare).get("concluded"):
                    break
                time.sleep(0.2)

        out = buf.getvalue()
        self.assertIn("⚠ 未提交产出将被同槽覆盖", out, "异常路径必须留下可见日志")
        self.assertIn("0001.md", out, "日志应点名被覆盖的槽位")
        self.assertIn("模拟唤醒异常", out, "原异常仍要记录（不吞异常）")
        from meeting_engine import _is_committed, _uncommitted_slots
        for ag in ("a", "b"):
            self.assertTrue(_is_committed(wd[ag], f"{ag}/0001.md"),
                            f"{ag}/0001.md 应已被提交（序号复用）")
            self.assertEqual(_uncommitted_slots(wd[ag], ag), [],
                             f"{ag}: 收敛后不应残留未提交槽位")


if __name__ == "__main__":
    unittest.main()
