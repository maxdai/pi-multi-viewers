"""meeting_engine 单元测试（决策 25 之后的 API）。

agent_loop 是组合对象（分支行为由 test_meeting_v2 集成全链 +
test_flow_composition 组合链覆盖），本文件覆盖其判定依赖。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from meeting_core import meeting_speak_count as core_meeting_speak_count
from meeting_engine import (
    participants, each_agent_messages,
    each_agent_last, _produced, write_concluded,
    write_protocol_signal, respond_with_fallback, commit_new_files,
    _is_committed, _uncommitted_slots, _stall_elapsed,
    setup_commit,
    new_messages_with_meta,
    read_point,
)
from meeting_fs import (git_head, git_commit, write_message,
                        next_msg_id, cat_batch)


def make_env(participants_=("a", "b")):
    """建讨论环境（bare + work + protocol.json + setup commit）。"""
    tmp = tempfile.mkdtemp(prefix="eng-test-")
    base = os.path.join(tmp, "disc")
    bare = os.path.join(base, "repo.git")
    os.makedirs(base)
    subprocess.run(["git", "init", "--bare", bare], check=True,
                   capture_output=True)
    works = {}
    for p in participants_:
        w = os.path.join(base, f"work-{p}")
        subprocess.run(["git", "clone", bare, w], check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=w, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=w, check=True)
        works[p] = w
    proto = {"mode": "meeting", "protocol_version": 2, "topic": "t",
             "participants": list(participants_),
             "maxMeetingRounds": 10}
    with open(os.path.join(works[participants_[0]], "protocol.json"), "w") as f:
        json.dump(proto, f)
    subprocess.run(["git", "add", "-A"], cwd=works[participants_[0]],
                   check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "discuss: setup"],
                   cwd=works[participants_[0]], check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "HEAD"], cwd=works[participants_[0]],
                   check=True, capture_output=True)
    for p in participants_[1:]:
        subprocess.run(["git", "pull"], cwd=works[p], check=True,
                       capture_output=True)
    return tmp, base, bare, works


def write_and_commit(work, agent, n, fm_extra=None, body="正文"):
    """写一条消息并 commit+push（生产写路径形状，写前 pull）。"""
    subprocess.run(["git", "pull", "--rebase", "--autostash"], cwd=work,
                   check=True, capture_output=True)
    fm = {"from": agent, "type": "message", "mode": "meeting"}
    if fm_extra:
        fm.update(fm_extra)
    mid = f"{n:04d}"
    path = f"{agent}/{mid}.md"
    write_message(work, path, fm, body)
    git_commit(work, [path], f"discuss: {agent}/{mid}")
    subprocess.run(["git", "push", "origin", "HEAD"], cwd=work, check=True,
                   capture_output=True)
    return path


class TestProtocolRead(unittest.TestCase):
    """E1-E2。"""

    def test_participants(self):
        tmp, base, bare, works = make_env()
        try:
            self.assertEqual(participants(works["a"]), ["a", "b"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestBareRead(unittest.TestCase):
    """E3-E6。"""

    def testeach_agent_messages_empty(self):
        tmp, base, bare, works = make_env()
        try:
            self.assertEqual(each_agent_messages(bare, ["a", "b"]),
                             {"a": [], "b": []})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def testeach_agent_messages_assembly_and_order(self):
        tmp, base, bare, works = make_env()
        try:
            write_and_commit(works["a"], "a", 1)
            write_and_commit(works["b"], "b", 1)
            write_and_commit(works["a"], "a", 2)
            msgs = each_agent_messages(bare, ["a", "b"])
            self.assertEqual([m["type"] for m in msgs["a"]],
                             ["message", "message"])
            self.assertEqual(len(msgs["b"]), 1)
            self.assertIn("from", msgs["a"][0])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cat_batch_chinese_content(self):
        """E4：二进制字节读——中文消息不破坏块对齐（R1 根因回归）。"""
        tmp, base, bare, works = make_env()
        try:
            write_and_commit(works["a"], "a", 1, body="中文正文内容测试\n第二行")
            write_and_commit(works["b"], "b", 1, body="hello ascii")
            paths = ["a/0001.md", "b/0001.md"]
            contents = cat_batch(bare, paths)
            self.assertIn("中文正文内容测试", contents["a/0001.md"])
            self.assertIn("hello ascii", contents["b/0001.md"])
            self.assertEqual(cat_batch(bare, ["a/9999.md"]), {})
            self.assertEqual(cat_batch(bare, []), {})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def testeach_agent_last(self):
        tmp, base, bare, works = make_env()
        try:
            self.assertEqual(each_agent_last(bare, ["a", "b"]),
                             {"a": None, "b": None})
            write_and_commit(works["a"], "a", 1,
                             fm_extra={"next": "b", "seen_at": "h1"})
            lasts = each_agent_last(bare, ["a", "b"])
            self.assertEqual(lasts["a"], {"type": "message", "mode": "meeting",
                                          "next": "b"})
            self.assertEqual(lasts["b"], None)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_aggregate_mode_engine(self):
        """engine 不再有 aggregate_mode；判定在 core（两层：meeting/concluded）。"""
        import meeting_core
        tmp, base, bare, works = make_env()
        try:
            self.assertEqual(
                meeting_core.aggregate_mode(each_agent_last(bare, ["a", "b"])),
                "meeting")
            write_and_commit(works["a"], "a", 1,
                             fm_extra={"type": "concluded",
                                       "mode": "concluded"})
            self.assertEqual(
                meeting_core.aggregate_mode(each_agent_last(bare, ["a", "b"])),
                "concluded")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestQuota(unittest.TestCase):
    """E9-E11。"""

    def test_meeting_speak_count(self):
        tmp, base, bare, works = make_env()
        try:
            write_and_commit(works["a"], "a", 1)  # message
            write_and_commit(works["a"], "a", 2,
                             fm_extra={"type": "freezing", "mode": "meeting"})
            write_and_commit(works["a"], "a", 3,
                             fm_extra={"type": "message", "mode": "meeting"})
            msgs = each_agent_messages(bare, ["a", "b"])
            # 只数 type==message（决策 25：配额口径不再看 mode 字段）
            self.assertEqual(core_meeting_speak_count(msgs, "a"), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_produced(self):
        tmp, base, bare, works = make_env()
        try:
            self.assertFalse(_produced(works["a"], "a", 0))
            write_and_commit(works["a"], "a", 1)
            self.assertTrue(_produced(works["a"], "a", 0))
            self.assertFalse(_produced(works["a"], "a", 1))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestProtocolSignal(unittest.TestCase):
    """E12-E13。"""

    def test_uncommitted_slots(self):
        tmp, base, bare, works = make_env()
        try:
            wd = works["a"]
            self.assertEqual(_uncommitted_slots(wd, "a"), [])
            os.makedirs(os.path.join(wd, "a"), exist_ok=True)
            with open(os.path.join(wd, "a", "0001.md"), "w") as f:
                f.write("---\ntype: message\n---\n正文\n")
            with open(os.path.join(wd, "a", "notes.txt"), "w") as f:
                f.write("随手记\n")
            self.assertEqual(_uncommitted_slots(wd, "a"), ["0001.md"])
            subprocess.run(["git", "add", "-A"], cwd=wd, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-qm", "x"], cwd=wd, check=True,
                           capture_output=True)
            self.assertEqual(_uncommitted_slots(wd, "a"), [])
            self.assertEqual(_uncommitted_slots(wd, "nope"), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_write_protocol_signal_freezing(self):
        tmp, base, bare, works = make_env()
        try:
            head = git_head(works["a"])
            write_protocol_signal(works["a"], "a", "freezing", "meeting")
            msgs = each_agent_messages(bare, ["a", "b"])
            fm = msgs["a"][-1]
            self.assertEqual(fm["type"], "freezing")
            self.assertEqual(fm["mode"], "meeting")
            self.assertEqual(fm["from"], "a")
            self.assertEqual(fm["to"], "all")
            self.assertEqual(fm["seen_at"], head)  # make_env 后 head 即 setup
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_write_protocol_signal_no_history_falls_to_setup(self):
        """无历史兜底到讨论起点而非 head（2026-09-03 修复）。"""
        tmp, base, bare, works = make_env()
        try:
            write_message(works["b"], "b/0001.md",
                          {"from": "b", "type": "message"}, "M")
            commit_new_files(works["b"], "b", git_head(works["b"]), "meeting")
            m_head = git_head(bare)
            write_protocol_signal(works["a"], "a", "freezing", "meeting")
            msgs = each_agent_messages(bare, ["a", "b"])
            fm = msgs["a"][-1]
            setup = setup_commit(works["a"])
            self.assertEqual(fm["seen_at"], setup)
            self.assertNotEqual(fm["seen_at"], m_head)
            meta = new_messages_with_meta(works["a"],
                                          read_point(works["a"], "a"), "a")
            self.assertIn("b/0001.md", [m["path"] for m in meta])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_write_protocol_signal_concluded(self):
        tmp, base, bare, works = make_env()
        try:
            write_protocol_signal(works["a"], "a", "concluded", "concluded")
            msgs = each_agent_messages(bare, ["a", "b"])
            fm = msgs["a"][-1]
            self.assertEqual(fm["type"], "concluded")
            self.assertEqual(fm["mode"], "concluded")
            self.assertEqual(each_agent_last(bare, ["a", "b"])["a"]["type"],
                             "concluded")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_write_concluded_writes_once(self):
        """write_concluded 幂等/并发安全：已有 concluded 则不再写。"""
        tmp, base, bare, works = make_env()
        try:
            self.assertTrue(write_concluded(bare, works["a"], "a"))
            self.assertEqual(each_agent_last(bare, ["a", "b"])["a"]["type"],
                             "concluded")
            # 第二次（另一个 loop）→ 重检已有 concluded → 放弃
            self.assertFalse(write_concluded(bare, works["b"], "b"))
            msgs = each_agent_messages(bare, ["a", "b"])
            self.assertEqual(msgs["b"], [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRespondFallback(unittest.TestCase):
    """E14 respond_with_fallback。"""

    class WritingResp:
        """responder：每次都写一条消息（产出）。"""

        def __call__(self, workdir, agent, head, meta, is_first, retry):
            mid = next_msg_id(workdir, agent)
            write_message(workdir, f"{agent}/{mid}.md",
                          {"from": agent, "type": "message"}, "r")
            return True

    class SilentResp:
        """responder：从不写（无产出 → 重试 → 代写 freezing）。"""

        def __init__(self):
            self.calls = 0

        def __call__(self, *a, **k):
            self.calls += 1
            return True

    def test_produced_returns_true(self):
        tmp, base, bare, works = make_env()
        try:
            head = git_head(works["a"])
            ok = respond_with_fallback(works["a"], "a", self.WritingResp(),
                                       head, [], True, False)
            self.assertTrue(ok)
            msgs = each_agent_messages(bare, ["a", "b"])
            self.assertEqual(len(msgs["a"]), 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_production_retries_then_loop_write_meeting(self):
        """无产出 → 重试 MAX_RETRY → 代写 freezing → 返回 False。"""
        tmp, base, bare, works = make_env()
        try:
            head = git_head(works["a"])
            resp = self.SilentResp()
            ok = respond_with_fallback(works["a"], "a", resp, head, [],
                                       True, False)
            self.assertFalse(ok, "代写 = 无产出（不耗配额）")
            self.assertEqual(resp.calls, 1 + 3)  # 1 次 + MAX_RETRY 重试
            msgs = each_agent_messages(bare, ["a", "b"])
            self.assertEqual(msgs["a"][-1]["type"], "freezing")
            self.assertEqual(msgs["a"][-1]["mode"], "meeting")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestCommitNewFiles(unittest.TestCase):
    """E15-E16。"""

    def test_commit_normal(self):
        tmp, base, bare, works = make_env()
        try:
            head = git_head(works["a"])
            write_message(works["a"], "a/0001.md",
                          {"from": "a", "type": "message"}, "正文")
            ok = commit_new_files(works["a"], "a", head, "meeting")
            self.assertTrue(ok)
            msgs = each_agent_messages(bare, ["a", "b"])
            fm = msgs["a"][0]
            self.assertEqual(fm["from"], "a")
            self.assertEqual(fm["mode"], "meeting")
            self.assertEqual(fm["seen_at"], head)
            self.assertEqual(fm["to"], "all")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_commit_no_next_field(self):
        """决策 25：没有 RR ⇒ 任何消息都不带 next（LLM 写了也被...不补/不删）。"""
        tmp, base, bare, works = make_env()
        try:
            head = git_head(works["a"])
            write_message(works["a"], "a/0001.md",
                          {"from": "a", "type": "message"}, "m")
            commit_new_files(works["a"], "a", head, "meeting")
            msgs = each_agent_messages(bare, ["a", "b"])
            self.assertNotIn("next", msgs["a"][0])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_commit_no_frontmatter_deletes(self):
        tmp, base, bare, works = make_env()
        try:
            head = git_head(works["a"])
            os.makedirs(os.path.join(works["a"], "a"))
            with open(os.path.join(works["a"], "a/0001.md"), "w") as f:
                f.write("no frontmatter\n")
            ok = commit_new_files(works["a"], "a", head, "meeting")
            self.assertTrue(ok, "new_files 非空即 True（即使全部被拦截）")
            self.assertFalse(os.path.exists(
                os.path.join(works["a"], "a/0001.md")))
            self.assertEqual(each_agent_messages(bare, ["a", "b"])["a"], [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_commit_invalid_type_deletes(self):
        """type 非法（引擎专用类型 / 已废弃的 pass）→ 删除拦截。"""
        tmp, base, bare, works = make_env()
        try:
            head = git_head(works["a"])
            for n, t in ((1, "concluded"), (2, "pass"), (3, "all-freezing")):
                write_message(works["a"], f"a/{n:04d}.md",
                              {"from": "a", "type": t}, "x")
            commit_new_files(works["a"], "a", head, "meeting")
            for n in (1, 2, 3):
                self.assertFalse(os.path.exists(
                    os.path.join(works["a"], f"a/{n:04d}.md")), f"#{n}")
            self.assertEqual(each_agent_messages(bare, ["a", "b"])["a"], [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_commit_no_new_files(self):
        tmp, base, bare, works = make_env()
        try:
            self.assertFalse(commit_new_files(works["a"], "a",
                                              git_head(works["a"]), "meeting"))
            self.assertFalse(commit_new_files(works["a"], "nope",
                                              git_head(works["a"]), "meeting"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_is_committed(self):
        tmp, base, bare, works = make_env()
        try:
            self.assertFalse(_is_committed(works["a"], "a/0001.md"))
            write_and_commit(works["a"], "a", 1)
            self.assertTrue(_is_committed(works["a"], "a/0001.md"))
            with open(os.path.join(works["a"], "a/0001.md"), "a") as f:
                f.write("modified\n")
            self.assertTrue(_is_committed(works["a"], "a/0001.md"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestStall(unittest.TestCase):
    """E17-E18。"""

    def test_stall_no_messages(self):
        """讨论未开始（无消息文件）→ 不累计。"""
        tmp, base, bare, works = make_env()
        try:
            h = git_head(works["a"])
            sec, nh, nt = _stall_elapsed(bare, ["a", "b"], None, 0.0, h)
            self.assertEqual(sec, 0.0)
            self.assertEqual(nh, h)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_stall_accumulates_and_resets(self):
        tmp, base, bare, works = make_env()
        try:
            write_and_commit(works["a"], "a", 1)
            h = git_head(works["a"])
            t0 = 100.0
            sec, nh, nt = _stall_elapsed(bare, ["a", "b"], h, t0, h)
            self.assertGreater(sec, 0)
            self.assertEqual(nh, h)
            write_and_commit(works["b"], "b", 1)
            h2 = git_head(bare)
            sec2, nh2, nt2 = _stall_elapsed(bare, ["a", "b"], h, t0, h2)
            self.assertEqual(sec2, 0.0)
            self.assertEqual(nh2, h2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestPollSleepSeconds(unittest.TestCase):
    """轮询等待时长：抖动不得把 sleep 变成负数（否则 ValueError ⇒ 测试偶发失败）。"""

    def test_negative_jitter_is_clamped_to_zero(self):
        import meeting_engine as me
        with mock.patch.object(me.random, "uniform", return_value=-me.JITTER):
            self.assertEqual(me._poll_sleep_seconds(0.1), 0.0)
            self.assertEqual(me._poll_sleep_seconds(0.05), 0.0)

    def test_positive_jitter_is_kept(self):
        import meeting_engine as me
        with mock.patch.object(me.random, "uniform", return_value=me.JITTER):
            self.assertAlmostEqual(
                me._poll_sleep_seconds(2.0), 2.0 + me.JITTER, places=6)

    def test_never_negative_over_samples(self):
        import meeting_engine as me
        for interval in (0.0, 0.05, 0.1, 0.3, 2.0, 10.0):
            for _ in range(200):
                self.assertGreaterEqual(me._poll_sleep_seconds(interval), 0.0)

    def test_jitter_expression_lives_only_in_the_helper(self):
        """调用点锁：`random.uniform` 只允许出现在 `_poll_sleep_seconds` 内。"""
        import ast
        import inspect
        import meeting_engine as me

        tree = ast.parse(inspect.getsource(me))

        class V(ast.NodeVisitor):
            def __init__(self):
                self.stack = []
                self.holders = set()

            def visit_FunctionDef(self, node):
                self.stack.append(node.name)
                self.generic_visit(node)
                self.stack.pop()

            def visit_Call(self, node):
                f = node.func
                if (isinstance(f, ast.Attribute) and f.attr == "uniform"
                        and isinstance(f.value, ast.Name)
                        and f.value.id == "random"):
                    self.holders.add(self.stack[-1] if self.stack else "<module>")
                self.generic_visit(node)

        v = V()
        v.visit(tree)
        self.assertEqual(v.holders, {"_poll_sleep_seconds"}, v.holders)

    def test_loop_sleeps_via_helper(self):
        """`agent_loop` 内的 sleep 必须经 helper（值域被夹过的那个）。"""
        import ast
        import inspect
        import meeting_engine as me

        tree = ast.parse(inspect.getsource(me))
        holder = next((n for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef)
                       and n.name == "agent_loop"), None)
        self.assertIsNotNone(holder, "未找到 agent_loop")
        names = {n.func.id for n in ast.walk(holder)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertIn("_poll_sleep_seconds", names, names)


class TestLoopSnapshotConsistency(unittest.TestCase):
    """终局判据必须基于与 unseen 判定**同一个 HEAD 快照**。

    历史 bug（test_four_agent_crash 偶发）：循环顶 git_pull 后，状态用 live
    bare 读（可能已被别的 agent 推进一个 commit），unseen 却用本地 workdir
    HEAD（旧一档）算 diff ⇒ seen_at 之后的新 message 看不见 ⇒ 误判全员已读
    ⇒ starter 过早写 concluded，别的新消息从此不被处理。
    """

    def test_terminal_check_does_not_mix_bare_and_workdir_snapshot(self):
        import meeting_engine
        from meeting_fs import git_pull

        tmp, base, bare, works = make_env(("a", "b", "c", "d"))
        try:
            C0 = git_head(works["a"])
            # C1: c 写 message P（seen_at=C0）——b 尚未读到它
            write_and_commit(works["c"], "c", 1, {"seen_at": C0}, body="P")
            C1 = git_head(bare)
            for w in works.values():
                git_pull(w)
            # C2 (H1)：a/c/d 已读 P（seen_at=C1）→ freezing；b 未读（seen_at=C0）
            write_and_commit(works["a"], "a", 1,
                             {"type": "freezing", "seen_at": C1})
            write_and_commit(works["c"], "c", 2,
                             {"type": "freezing", "seen_at": C1})
            write_and_commit(works["d"], "d", 1,
                             {"type": "freezing", "seen_at": C1})
            write_and_commit(works["b"], "b", 1,
                             {"type": "freezing", "seen_at": C0})
            H1 = git_head(bare)
            for w in works.values():
                git_pull(w)
            # 并发窗口：a 的 loop 刚 pull 完 H1（workdir 停在 H1）后，
            # b 的另一进程把响应（message + freezing）推到 bare = H2
            write_and_commit(works["b"], "b", 2, {"seen_at": H1}, body="M")
            write_and_commit(works["b"], "b", 3,
                             {"type": "freezing", "seen_at": H1})

            class StopLoop(BaseException):
                pass

            called = []

            def fake_concluded(*args, **kwargs):
                called.append(args)
                return True

            with mock.patch.object(meeting_engine, "git_pull",
                                   side_effect=lambda _w: None), \
                 mock.patch.object(meeting_engine, "write_concluded",
                                   side_effect=fake_concluded), \
                 mock.patch.object(meeting_engine.time, "sleep",
                                   side_effect=lambda _s: (_ for _ in ()).throw(StopLoop())):
                try:
                    meeting_engine.agent_loop(
                        works["a"], "a", lambda *a, **k: True, max_meeting=4)
                except StopLoop:
                    pass
            self.assertEqual(
                called, [],
                "基于混合快照（bare=H2 vs workdir=H1）误判终局——b 的新 message 未被看见")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
