"""meeting_core 单测 —— 决策 25 之后的核心判定（纯函数，无 I/O）。

运行：python3 -m unittest discover -s tests -v
"""

import unittest
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from meeting_core import (
    last_message_type,
    all_last_types,
    is_concluded, aggregate_mode, all_frozen, is_discussion_done,
    read_point_seen_at,
    validate_and_fix, MEETING_TYPES, LLM_TYPES,
    has_new_messages_for_me, meeting_speak_count, frozen_agents,
    T_MESSAGE, T_FREEZING, T_CONCLUDED,
    M_MEETING, M_CONCLUDED,
)

HEAD = "abc123"
HEAD2 = "def456"


def msg(type_, seen_at=HEAD, mode="meeting", from_="x", to=None):
    """构造一条消息 dict。"""
    d = {"type": type_, "seen_at": seen_at, "mode": mode, "from": from_}
    if to is not None:
        d["to"] = to
    return d


# ---------------------------------------------------------------
# 1. 冻结 / 终局判定
# ---------------------------------------------------------------

class TestFreeze(unittest.TestCase):

    def test_last_message_type_basic(self):
        self.assertEqual(last_message_type([]), None)
        self.assertEqual(last_message_type([msg("message")]), "message")
        self.assertEqual(last_message_type([msg("message"), msg("freezing")]), "freezing")

    def test_all_frozen_true(self):
        by_agent = {
            "a": [msg("message"), msg("freezing")],
            "b": [msg("message"), msg("freezing")],
            "c": [msg("message"), msg("freezing")],
        }
        self.assertTrue(all_frozen(all_last_types(by_agent)))

    def test_all_frozen_false_any_message(self):
        by_agent = {
            "a": [msg("freezing")],
            "b": [msg("freezing")],
            "c": [msg("message")],
        }
        self.assertFalse(all_frozen(all_last_types(by_agent)))

    def test_all_frozen_false_silent(self):
        # c 从未发言 → 判定不成立（不能视为冻结）
        by_agent = {"a": [msg("freezing")], "b": [msg("freezing")], "c": []}
        self.assertFalse(all_frozen(all_last_types(by_agent)))

    def test_monotonicity(self):
        # 冻结后别人发言 → 全员冻结不再成立（可恢复 = 有 message 就再被唤醒）
        by_agent = {"a": [msg("freezing")], "b": [msg("freezing")]}
        self.assertTrue(all_frozen(all_last_types(by_agent)))
        by_agent["b"].append(msg("message"))
        self.assertFalse(all_frozen(all_last_types(by_agent)))

    def test_all_last_types(self):
        by_agent = {"a": [msg("message")], "b": [msg("freezing")], "c": []}
        self.assertEqual(all_last_types(by_agent),
                         {"a": "message", "b": "freezing", "c": None})


class TestTerminal(unittest.TestCase):
    """决策 25 终局：concluded 标记 / 全员 freezing / 都读到最新。"""

    def test_is_concluded(self):
        self.assertTrue(is_concluded({"a": {"type": T_CONCLUDED}, "b": {"type": T_FREEZING}}))
        self.assertFalse(is_concluded({"a": {"type": T_FREEZING}, "b": None}))

    def test_aggregate_mode_two_layers(self):
        self.assertEqual(aggregate_mode({"a": {"type": T_MESSAGE}}), M_MEETING)
        self.assertEqual(aggregate_mode({"a": {"type": T_CONCLUDED}}), M_CONCLUDED)

    def test_all_frozen(self):
        self.assertTrue(all_frozen({"a": T_FREEZING, "b": T_FREEZING}))
        self.assertFalse(all_frozen({"a": T_FREEZING, "b": T_MESSAGE}))
        self.assertFalse(all_frozen({"a": T_FREEZING, "b": None}))
        self.assertFalse(all_frozen({}))

    def test_is_discussion_done(self):
        frozen = {"a": T_FREEZING, "b": T_FREEZING}
        # 都读到最新 → 终局
        self.assertTrue(is_discussion_done(frozen, {"a": False, "b": False}))
        # 有人还没读到新 message → 不算终局
        self.assertFalse(is_discussion_done(frozen, {"a": False, "b": True}))
        # 有人还没冻结 → 不算终局
        self.assertFalse(is_discussion_done({"a": T_FREEZING, "b": T_MESSAGE},
                                            {"a": False, "b": False}))


# ---------------------------------------------------------------
# 2. 读取点（seen_at）
# ---------------------------------------------------------------

class TestReadPoint(unittest.TestCase):

    def test_read_point_seen_at(self):
        msgs = [msg("message", seen_at=HEAD), msg("freezing", seen_at=HEAD2)]
        self.assertEqual(read_point_seen_at(msgs), HEAD2)

    def test_read_point_loop_msg_carries_over(self):
        # loop 消息沿用上一个 seen_at（不推进）
        msgs = [msg("message", seen_at=HEAD), msg("freezing", seen_at=HEAD)]
        self.assertEqual(read_point_seen_at(msgs), HEAD)

    def test_read_point_empty(self):
        self.assertEqual(read_point_seen_at([]), "")

    def test_read_point_missing_field(self):
        self.assertEqual(read_point_seen_at([{"type": "message"}]), "")


# ---------------------------------------------------------------
# 3. 校验器
# ---------------------------------------------------------------

class TestValidator(unittest.TestCase):

    def test_valid_message(self):
        fm, errs = validate_and_fix({"type": "message", "summary": "x"}, "a", "meeting", HEAD)
        self.assertEqual(errs, [])
        self.assertEqual(fm["from"], "a")
        self.assertEqual(fm["seen_at"], HEAD)
        self.assertEqual(fm["mode"], "meeting")

    def test_valid_freezing(self):
        fm, errs = validate_and_fix({"type": "freezing"}, "a", "meeting", HEAD)
        self.assertEqual(errs, [])

    def test_deterministic_fix_from_wrong(self):
        fm, _ = validate_and_fix({"type": "message", "from": "b"}, "a", "meeting", HEAD)
        self.assertEqual(fm["from"], "a")

    def test_deterministic_fix_seen_at_wrong(self):
        fm, _ = validate_and_fix({"type": "message", "seen_at": "old"}, "a", "meeting", HEAD)
        self.assertEqual(fm["seen_at"], HEAD)

    def test_mode_overwritten_to_current_stage(self):
        fm, _ = validate_and_fix({"type": "message", "mode": "whatever"}, "a", "meeting", HEAD)
        self.assertEqual(fm["mode"], "meeting")

    def test_to_directed_forced_all(self):
        fm, _ = validate_and_fix({"type": "message", "to": "b"}, "a", "meeting", HEAD)
        self.assertEqual(fm["to"], "all")

    def test_invalid_type_reported(self):
        _, errs = validate_and_fix({"type": "pass"}, "a", "meeting", HEAD)
        self.assertEqual(len(errs), 1)

    def test_llm_types_valid(self):
        self.assertEqual(LLM_TYPES, {"message", "freezing"})

    def test_protocol_types_blocked_for_llm(self):
        # LLM 不能写 loop 专用类型 concluded（校验拦截）
        _, errs = validate_and_fix({"type": "concluded"}, "a", "meeting", HEAD)
        self.assertTrue(errs)

    def test_protocol_types_allowed_for_engine(self):
        _, errs = validate_and_fix({"type": "concluded"}, "a", "concluded", HEAD,
                                   allow_protocol_types=True, loop_message=True)
        self.assertEqual(errs, [])
        self.assertEqual(set(MEETING_TYPES), {"message", "freezing", "concluded"})

    def test_loop_message_keeps_seen_at(self):
        fm, _ = validate_and_fix({"type": "freezing", "seen_at": "old"}, "a", "meeting",
                                 HEAD, allow_protocol_types=True, loop_message=True)
        self.assertEqual(fm["seen_at"], "old")

    def test_loop_message_missing_seen_at_fallback_head(self):
        fm, _ = validate_and_fix({"type": "freezing"}, "a", "meeting", HEAD,
                                 allow_protocol_types=True, loop_message=True)
        self.assertEqual(fm["seen_at"], HEAD)

    def test_empty_frontmatter_all_fixed(self):
        fm, errs = validate_and_fix({}, "a", "meeting", HEAD)
        self.assertEqual(fm["from"], "a")
        self.assertEqual(fm["seen_at"], HEAD)
        self.assertEqual(fm["to"], "all")
        self.assertTrue(errs)     # type 缺失 → 报告

    def test_type_missing_reported(self):
        _, errs = validate_and_fix({"mode": "meeting"}, "a", "meeting", HEAD)
        self.assertTrue(errs)


# ---------------------------------------------------------------
# 4. 触发条件（决策 25：只有 message 触发，freezing 不触发）
# ---------------------------------------------------------------

class TestTrigger(unittest.TestCase):

    def test_own_message_no_trigger(self):
        self.assertFalse(has_new_messages_for_me(
            [msg("message", from_="a")], "a"))

    def test_other_message_trigger(self):
        self.assertTrue(has_new_messages_for_me(
            [msg("message", from_="b")], "a"))

    def test_freezing_does_not_trigger(self):
        # 决策 25：freezing 不吵醒别人（"我此刻无话"）
        self.assertFalse(has_new_messages_for_me(
            [msg("freezing", from_="b")], "a"))

    def test_to_all_default(self):
        self.assertTrue(has_new_messages_for_me(
            [msg("message", from_="b")], "a"))

    def test_to_me_only(self):
        self.assertFalse(has_new_messages_for_me(
            [msg("message", from_="b", to="c")], "a"))
        self.assertTrue(has_new_messages_for_me(
            [msg("message", from_="b", to="a")], "a"))

    def test_to_all_explicit(self):
        self.assertTrue(has_new_messages_for_me(
            [msg("message", from_="b", to="all")], "a"))

    def test_empty_no_trigger(self):
        self.assertFalse(has_new_messages_for_me([], "a"))

    def test_concluded_does_not_trigger(self):
        self.assertFalse(has_new_messages_for_me(
            [msg("concluded", from_="b")], "a"))

    def test_non_participant_human_does_not_trigger(self):
        """决策 25：human 插话不参与判定——不触发唤醒（信息层仍可见）。"""
        m = msg("message", from_="human")
        self.assertFalse(has_new_messages_for_me(
            [m], "a", participants=["a", "b"]))
        # 不给 participants 时不滤（老语义/其它调用点兼容）
        self.assertTrue(has_new_messages_for_me([m], "a"))
        # 参与者 message 照常触发
        self.assertTrue(has_new_messages_for_me(
            [m, msg("message", from_="b")], "a", participants=["a", "b"]))

    def test_human_not_blocking_terminal(self):
        """全员 freezing 后 human 插话不构成 unseen（不阻断终局）。"""
        m = msg("message", from_="human")
        unseen = {"a": has_new_messages_for_me([m], "a", ["a", "b"]),
                  "b": has_new_messages_for_me([m], "b", ["a", "b"])}
        self.assertEqual(unseen, {"a": False, "b": False})
        self.assertTrue(is_discussion_done({"a": T_FREEZING, "b": T_FREEZING},
                                           unseen))


# ---------------------------------------------------------------
# 5. 配额与冻结集合
# ---------------------------------------------------------------

class TestSpeakCount(unittest.TestCase):

    def test_counts_only_message(self):
        msgs = {"a": [msg("message"), msg("message"), msg("freezing"),
                      msg("concluded")]}
        self.assertEqual(meeting_speak_count(msgs, "a"), 2)

    def test_unknown_agent_zero(self):
        self.assertEqual(meeting_speak_count({}, "a"), 0)

    def test_frozen_agents(self):
        types = {"a": T_FREEZING, "b": T_MESSAGE, "c": T_FREEZING, "d": None}
        self.assertEqual(frozen_agents(["a", "b", "c", "d"], types), ["a", "c"])


if __name__ == "__main__":
    unittest.main()
