"""流程组合测试——用真实 API 拼出完整讨论流程（决策 25 之后）。

把各 API 拼接在一起走完整流程，检查输入输出衔接是否符合设计流程。
逐 API 显式调用拼装，断链点 = 清单或实现的漏洞。

拼接链：setup → 判定数据 → 写入 → 配额/冻结 → 终局 concluded → done → 清理
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import meeting_fs
import meeting_loop
import start_discussion as sd
from meeting_fs import (git_head, git_show, next_msg_id,
                        write_message)
from meeting_core import (aggregate_mode as core_aggregate_mode,
                          has_new_messages_for_me,
                          is_discussion_done,
                          validate_and_fix)
from meeting_core import meeting_speak_count
from meeting_engine import (participants, each_agent_messages,
                            each_agent_last,
                            write_protocol_signal, write_concluded,
                            commit_new_files)


class Args:
    """setup_environment 的 args 替身（CLI 参数结构）。"""

    def __init__(self, topic="组合测试主题", agents="a,b",
                 stances=None, background=None, questions=None,
                 models=None, max_meeting=10,
                 extension_policy=meeting_fs.DEFAULT_EXTENSION_POLICY,
                 stall_timeout=600):
        self.topic = topic
        self.agents = agents
        self.stances = stances
        self.background = background
        self.questions = questions
        self.models = models
        self.max_meeting = max_meeting
        self.extension_policy = extension_policy
        self.stall_timeout = stall_timeout


class FakeResponder:
    """模拟 LLM responder：写一条 message/freezing 内容文件。"""

    def __init__(self, type_="message", body="回应"):
        self.type_ = type_
        self.body = body
        self.calls = 0

    def __call__(self, workdir, agent, head, meta, is_first, retry):
        self.calls += 1
        mid = next_msg_id(workdir, agent)
        path = f"{agent}/{mid}.md"
        fm = {
            "from": agent,
            "type": self.type_,
            "summary": f"[测试] {self.body}",
        }
        write_message(workdir, path, fm, self.body)
        return True


class TestFlowComposition(unittest.TestCase):
    """组合链的动态拼接验证。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="flow-compose-")
        self.base = os.path.join(self.tmp, "disc")
        self.args = Args()
        self.participants = ["a", "b"]
        sd.setup_environment(self.args, self.participants, self.base)
        self.bare = os.path.join(self.base, "repo.git")
        self.wa = os.path.join(self.base, "work-a")
        self.wb = os.path.join(self.base, "work-b")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- 链 1：setup → 判定数据 ----

    def test_chain1_setup_to_judgment(self):
        """setup 产物 → participants 读取一致 → 状态判定（两层）。"""
        ps = participants(self.wa)
        self.assertEqual(ps, ["a", "b"])
        messages = each_agent_messages(self.bare, ps)
        self.assertEqual(messages, {"a": [], "b": []})
        lasts = each_agent_last(self.bare, ps)
        self.assertEqual(lasts, {"a": None, "b": None})
        self.assertEqual(core_aggregate_mode(lasts), "meeting")
        # 决策 25：protocol 里没有 resultWriter / maxRRRounds
        proto = json.load(open(os.path.join(self.wa, "protocol.json")))
        self.assertNotIn("resultWriter", proto)
        self.assertNotIn("maxRRRounds", proto)

    # ---- 链 2：写入（responder → commit_new_files → bare 可见）----

    def test_chain2_write_path(self):
        head = git_head(self.wa)
        resp = FakeResponder(body="链 2 测试")
        resp(self.wa, "a", head, [], False, False)
        ok = commit_new_files(self.wa, "a", head, "meeting")
        self.assertTrue(ok)
        messages = each_agent_messages(self.bare, ["a", "b"])
        self.assertEqual(len(messages["a"]), 1)
        fm = messages["a"][0]
        self.assertEqual(fm["from"], "a")
        self.assertEqual(fm["mode"], "meeting")
        self.assertEqual(fm["to"], "all")
        self.assertEqual(fm["seen_at"], head)
        self.assertIn("type", fm)

    # ---- 链 3：判定数据流（写 → 终局判定）----

    def test_chain3_judgment_pipeline(self):
        """写 message → meeting；全员 freezing 且无人未读 → 终局判据成立。"""
        resp = FakeResponder()
        head = git_head(self.wa)
        resp(self.wa, "a", head, [], True, False)
        commit_new_files(self.wa, "a", head, "meeting")
        resp(self.wb, "b", head, [], False, False)
        commit_new_files(self.wb, "b", head, "meeting")
        lasts = each_agent_last(self.bare, ["a", "b"])
        self.assertEqual(core_aggregate_mode(lasts), "meeting")

        # 全员 freezing → 判据：都读到最新（unseen 全 False）→ 终局
        write_protocol_signal(self.wa, "a", "freezing", "meeting")
        write_protocol_signal(self.wb, "b", "freezing", "meeting")
        lasts2 = each_agent_last(self.bare, ["a", "b"])
        types = {a: lasts2[a]["type"] for a in lasts2}
        self.assertTrue(is_discussion_done(types, {"a": False, "b": False}))
        self.assertFalse(is_discussion_done(types, {"a": False, "b": True}))

        # 有未读 message → 触发判定为真（会再被唤醒）
        resp(self.wb, "b", git_head(self.wb), [], False, False)
        commit_new_files(self.wb, "b", git_head(self.wb), "meeting")
        meta = meeting_fs.new_messages_with_meta(
            self.wa, meeting_fs.read_point(self.wa, "a"), "a")
        self.assertTrue(has_new_messages_for_me(meta, "a"))

    # ---- 链 4：配额（计数，不含 human 增量）----

    def test_chain4_quota(self):
        resp = FakeResponder()
        head = git_head(self.wa)
        resp(self.wa, "a", head, [], True, False)
        commit_new_files(self.wa, "a", head, "meeting")
        messages = each_agent_messages(self.bare, ["a", "b"])
        self.assertEqual(meeting_speak_count(messages, "a"), 1)
        from human_sayer import say
        wh = os.path.join(self.base, "work-human")
        path, summ = say(wh, "human 插话测试")
        self.assertEqual(path, "human/0001.md")
        # 决策 25：human 插话不参与配额（上限 = max_meeting）
        self.assertLess(meeting_speak_count(messages, "a"),
                        self.args.max_meeting)
        # 人类消息类型是 message，来自 human（不在 participants）——
        # 决策 25：判定只认参与者（has_new_messages_for_me 传 participants）
        # ⇒ human 不触发唤醒、不阻断终局；信息层仍可见（meta 含 human 路径）
        msgs = each_agent_messages(self.bare, ["a", "b"])
        self.assertNotIn("human", msgs)
        meeting_fs.git_pull(self.wa)
        meta = meeting_fs.new_messages_with_meta(
            self.wa, meeting_fs.read_point(self.wa, "a") or "", "a")
        self.assertIn("human/0001.md", [m["path"] for m in meta])
        self.assertFalse(has_new_messages_for_me(meta, "a", ["a", "b"]))

    def test_chain4b_human_does_not_wake_or_block_terminal(self):
        """human 插话（决策 25 方案 A）：不触发唤醒、不阻断终局、仍进 transcript 源。"""
        from human_sayer import say
        # 全员已 freezing（a/b 写协议信号）
        write_protocol_signal(self.wa, "a", "freezing", "meeting")
        write_protocol_signal(self.wb, "b", "freezing", "meeting")
        # human 在全员冻结后插话
        wh = os.path.join(self.base, "work-human")
        say(wh, "终局前的插话")
        lasts = each_agent_last(self.bare, ["a", "b"])
        types = {a: lasts[a]["type"] for a in lasts}
        unseen = {}
        meeting_fs.git_pull(self.wa)
        for a in ("a", "b"):
            seen = lasts[a].get("seen_at") or ""
            meta = meeting_fs.new_messages_with_meta(self.wa, seen, a)
            unseen[a] = has_new_messages_for_me(meta, a, ["a", "b"])
        self.assertEqual(unseen, {"a": False, "b": False})
        self.assertTrue(is_discussion_done(types, unseen))
        # 信息层不丢：transcript 渲染包含 human 消息
        import human_viewer
        tr = human_viewer.render_transcript(self.base)
        self.assertIn("human/0001.md", tr)

    # ---- 链 5：冻结 → 终局（starter 写 concluded）→ status done ----

    def test_chain5_terminal_concluded(self):
        """全员 freezing ⊂ 都读到最新 → starter 写 concluded → status done。"""
        write_protocol_signal(self.wa, "a", "freezing", "meeting")
        write_protocol_signal(self.wb, "b", "freezing", "meeting")
        lasts = each_agent_last(self.bare, ["a", "b"])
        types = {a: lasts[a]["type"] for a in lasts}
        self.assertTrue(is_discussion_done(types, {a: False for a in types}))
        self.assertTrue(write_concluded(self.bare, self.wa, "a"))
        # 幂等：第二个人看到 concluded 不再写
        self.assertFalse(write_concluded(self.bare, self.wb, "b"))
        last_a = each_agent_last(self.bare, ["a", "b"])["a"]
        self.assertEqual(last_a["type"], "concluded")
        from start_discussion import check_status
        self.assertEqual(check_status(self.base), "done")

    # ---- 链 6：human 通道（say → 计数 + viewer 增量可见）----

    def test_chain6_human_channel(self):
        from human_sayer import say
        from human_viewer import new_messages, format_message, incremental
        wh = os.path.join(self.base, "work-human")
        path, summ = say(wh, "human 插话第一行\n第二行")
        self.assertEqual(path, "human/0001.md")
        self.assertEqual(summ, "human 插话第一行")
        msgs = new_messages(self.bare, "")
        self.assertIn(("human/0001.md",), [(p,) for _, p in msgs])
        content = git_show(self.bare, "HEAD", "human/0001.md")
        s = format_message("human/0001.md", content)
        self.assertIsNotNone(s)
        self.assertIn("human 插话第一行", s)
        mode, lines, head, done, _p = incremental(self.bare, ["a", "b"], "")
        self.assertEqual(mode, "meeting")
        self.assertTrue(any("human/0001.md" in l for l in lines))
        self.assertFalse(done)

    # ---- 链 7：清理（导出 transcript → 删目录；无终局标记也导出）----

    def test_chain7_cleanup_exports_transcript(self):
        resp = FakeResponder(body="清理前要保住的过程")
        head = git_head(self.wa)
        resp(self.wa, "a", head, [], True, False)
        commit_new_files(self.wa, "a", head, "meeting")
        base_name = os.path.basename(self.base)
        parent = os.path.dirname(self.base)
        sd.cleanup_discussion(self.base)
        self.assertFalse(os.path.isdir(self.base))
        tpath = os.path.join(parent, f"{base_name}-transcript.md")
        self.assertTrue(os.path.exists(tpath), "cleanup 必须导出 transcript")
        txt = open(tpath, encoding="utf-8").read()
        self.assertIn("清理前要保住的过程", txt)
        self.assertIn("组合测试主题", txt)
        self.assertIn("a/0001.md", txt)
        self.assertFalse(os.path.exists(
            os.path.join(parent, f"{base_name}-result.md")))

    def test_chain7b_cleanup_unstarted_still_exports(self):
        """未开始（无消息）的讨论 cleanup：也导出 transcript（0 条消息的头部）。"""
        sd.cleanup_discussion(self.base)
        self.assertFalse(os.path.isdir(self.base))
        base_name = os.path.basename(self.base)
        parent = os.path.dirname(self.base)
        tpath = os.path.join(parent, f"{base_name}-transcript.md")
        self.assertTrue(os.path.exists(tpath))
        self.assertIn("消息数：0", open(tpath, encoding="utf-8").read())


class TestEnginePassesParticipants(unittest.TestCase):
    """源码结构锁：meeting_engine 的 has_new_messages_for_me 调用必须传
    participants——漏传会静默恢复旧行为（human 触发唤醒/阻断终局）。"""

    def test_call_sites_pass_participants(self):
        import ast
        import inspect
        import meeting_engine
        tree = ast.parse(inspect.getsource(meeting_engine))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name)
                 and n.func.id == "has_new_messages_for_me"]
        self.assertGreaterEqual(len(calls), 2)
        for c in calls:
            kw = {k.arg for k in c.keywords}
            self.assertTrue(len(c.args) >= 3 or "participants" in kw,
                            ast.dump(c)[:200])


if __name__ == "__main__":
    unittest.main()
