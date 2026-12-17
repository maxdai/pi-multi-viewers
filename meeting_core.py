"""meeting 模式核心逻辑（纯函数，无 I/O）——阶段 1 确定性单测对象。

设计原则（RR 教训）：
- 流程控制归确定性代码，不依赖 LLM
- 判定函数只吃数据结构（dict/list），I/O 在 meeting_fs.py（本模块不碰文件）
- 单调性：冻结判定只看"最后一条消息"，陈旧视图只会延迟不会误判

决策 25（2026-11）：**只留 meeting 阶段**，无 RR 轮转/pass/all-freezing；
`freezing` 可恢复（"我此刻无话"）；终局 = 全员 freezing 且都读到最新（或配额尽）。

消息 frontmatter 关键字段（meeting 模式）：
    from: 作者
    type: message | freezing | concluded（concluded 仅 loop 写＝终局标记）
    mode: meeting | concluded
    to:   目标（meeting 专用：单个 agent 或 all；缺省 = all）
    seen_at: 消息生成时的 git HEAD（= 作者已读到的位置）
"""

MEETING_TYPES = {"message", "freezing", "concluded"}
"""meeting 模式合法 type 集合（校验器白名单）"""

# ---------------------------------------------------------------
# 状态机词汇（**字面量的家**）——消息 type / 全局 mode 的合法值。
# 谁消费：core（全部判定）、engine（信号写点 + 分支）、loop（fatal 文案）、
# viewer（展示）、fake_agent（responder 决策池）。
# 为什么建家：这些字符串是**状态机的词表**，任何一处拼写漂移 = 判定静默
# 失效（e2e15 自审 S3：曾 46 处字面量散在 6 个文件）。
# 决策 25 后：删 `all-freezing` / `pass` / `round-robin`（无相位）✓
# 注意：**不要**为了用常量而替换注释/日志文案里的词（那是给人读的）——
# 只替换"参与判定的值"。
# ---------------------------------------------------------------
T_MESSAGE = "message"
T_FREEZING = "freezing"
T_CONCLUDED = "concluded"          # 终局标记（loop 确定性写）
M_MEETING = "meeting"
M_CONCLUDED = T_CONCLUDED

# LLM（responder）可写的 type 白名单（协议信号 concluded 只归 loop）
LLM_TYPES = {"message", "freezing"}


# ---------------------------------------------------------------
# 1. 冻结判定（阶段 1.1）
# ---------------------------------------------------------------

def last_message_type(messages):
    """给定某 agent 的全部消息（按序号排序），返回最后一条的 type。

    messages: list[dict]（每项含 type 字段，按时间/序号升序）
    返回: str | None（无消息 → None）
    """
    if not messages:
        return None
    return messages[-1].get("type")


def is_all_last(by_agent, predicate):
    """通用判定：所有参与者最后一条消息都满足 predicate。

    by_agent: {agent: list[dict]}（每个 agent 的完整消息列表，按序号升序）
    predicate: callable(type_str) -> bool
    返回: bool
    """
    for agent, msgs in by_agent.items():
        t = last_message_type(msgs)
        if t is None:          # 有人从未发言 → 判定不成立
            return False
        if not predicate(t):
            return False
    return True


def is_all_last_in(by_agent, types):
    """所有参与者最后一条消息 ∈ types。"""
    allowed = set(types)
    return is_all_last(by_agent, lambda t: t in allowed)


def all_last_types(by_agent):
    """{agent: type|None} —— 判定的入参形态（None = 从未发言）。"""
    return {a: last_message_type(msgs) for a, msgs in by_agent.items()}


def is_concluded(last_by_agent):
    """是否已有终局标记：任一参与者最后一条的 type == concluded。

    last_by_agent: {agent: {type, mode, ...}|None}（each_agent_last 产物）
    """
    return any(v is not None and v.get("type") == T_CONCLUDED
               for v in last_by_agent.values())


def aggregate_mode(last_by_agent):
    """全局模式（决策 25：只有两层）—— `concluded` 或 `meeting`。

    last_by_agent: {agent: {type, ...}|None}（each_agent_last 产物）。
    """
    return M_CONCLUDED if is_concluded(last_by_agent) else M_MEETING


def all_frozen(by_agent_types):
    """全员最后一条 = freezing（None = 从未发言 ⇒ False）。"""
    if not by_agent_types:
        return False
    if any(t is None for t in by_agent_types.values()):
        return False
    return all(t == T_FREEZING for t in by_agent_types.values())


def is_discussion_done(by_agent_types, unseen_by_agent, exhausted_by_agent=None):
    """终局判据（决策 25）：全员最后一条 = freezing，**且都读到最新**。

    by_agent_types: {agent: type|None}
    unseen_by_agent: {agent: bool} —— 该 agent 的 seen_at 之后是否还有别人的新
        `message`（由 engine 用 has_new_messages_for_me 预计算；纯判定在此）。
    exhausted_by_agent: {agent: bool} —— 该 agent 配额已耗尽（可选）。
        配额耗尽者不再响应任何新消息 ⇒ 它的 unseen 不阻挡终局
        （否则「全员配额耗尽」后会永远等不到终局、只能靠 stall 超时）。

    为什么需要"都读到最新"：有人冻结之后别人又写了 message ⇒ 他还没读过
    ⇒ 不算终局（会被唤醒读完再 freezing）。
    """
    if not all_frozen(by_agent_types):
        return False
    exhausted = exhausted_by_agent or {}
    for a, unseen in (unseen_by_agent or {}).items():
        if unseen and not exhausted.get(a):
            return False
    return True


# ---------------------------------------------------------------
# 2. 读取点（阶段 1.2）
# ---------------------------------------------------------------

def read_point_seen_at(messages):
    """读取点 = 最后一条消息的 seen_at（用户 10030 定案）。

    messages: list[dict]（按序号升序）
    返回: str | ""（无消息 → "" 从根读起）

    语义：seen_at = loop 交给 pi 处理的那批新消息、且 pi
    run 正确写入新消息后由 loop 填入的值。loop 自己写的新消息（协议信号）
    沿用上一个 seen_at、不推进——所以无论最后一条是 LLM 消息还是 loop
    消息，它的 seen_at 都是 LLM 最后处理点，直接取即可（用户 10024：
    不需要反序找 + 类型判断，直接通过 seen_at）。
    """
    if not messages:
        return ""
    return messages[-1].get("seen_at", "")


# ---------------------------------------------------------------
# 3. 校验器（阶段 1.3）
# ---------------------------------------------------------------

def validate_and_fix(frontmatter, agent, mode, head,
                     allow_protocol_types=False, loop_message=False):
    """校验并确定性修复一条消息的 frontmatter（meeting 版）。

    frontmatter: dict（agent 写的原始 frontmatter，可变）
    agent: 本 agent 名（from 应等于它）
    mode: 当前模式（meeting 等，确定性修复 mode 字段）
    head: 当前 git HEAD（seen_at 应等于它——仅 LLM 消息）
    allow_protocol_types: 是否放行引擎专用 type（concluded）。
        False（默认，LLM 路径 commit_new_files）：只放行 {message, freezing}
        ——协议信号全归 loop（设计 11.8），LLM 写引擎专用 type（如 concluded）
        会绕过引擎的终局判定（review4 M1）。
        True（协议信号路径 write_protocol_signal）：完整 MEETING_TYPES。
    loop_message: 是否 loop 自己写的消息（协议信号）。True 时 seen_at
        不强制为 head——沿用上一个（用户 10030 定案：seen_at = LLM 处理
        过的最新位置，loop 消息不推进）。

    确定性修复（不依赖 LLM 判断，直接写）：
      - from: 缺失/错误 → agent 名
      - seen_at: 缺失 → head（LLM 消息）；loop 消息保留沿用值
      - mode: 缺失 → 当前模式
    语义校验（非法 → 报告，由调用方决定重写唤醒）：
      - type: 必须在白名单内（按来源区分，M1）
      - to: 非法目标 → "all"（容错）

    返回: (fixed_frontmatter, errors: list[str])
    """
    errors = []

    # --- 确定性修复 ---
    if not frontmatter.get("from") or frontmatter.get("from") != agent:
        frontmatter["from"] = agent
    if loop_message:
        # loop 消息：seen_at 沿用（write_protocol_signal 已传读取点）——
        # 只兜底缺失（首条 loop 消息无读取点 → head），不强制为 head
        if not frontmatter.get("seen_at"):
            frontmatter["seen_at"] = head
    elif not frontmatter.get("seen_at") or frontmatter.get("seen_at") != head:
        # LLM 消息：seen_at = 该轮 head（LLM 确实处理到那了）
        frontmatter["seen_at"] = head
    # mode 无条件覆盖为当前阶段（LLM 不该决定状态）
    frontmatter["mode"] = mode

    # --- 语义校验 ---
    t = frontmatter.get("type")
    allowed = (MEETING_TYPES if allow_protocol_types else LLM_TYPES)
    if t not in allowed:
        errors.append(f"type '{t}' 非法，应为 {sorted(allowed)}")
    # to 无条件强制 all（审核#3）：设计决策"to 定向暂不启用，全 to all"——
    # 消除死参数（此前只容错非法，LLM 写其他值仍是无声死参数）
    frontmatter["to"] = "all"

    return frontmatter, errors


# ---------------------------------------------------------------
# 4. 触发条件（阶段 1.4）
# ---------------------------------------------------------------

def has_new_messages_for_me(new_messages, me):
    """meeting 触发条件：有别人新写的 **`message`**（freezing 不触发）。

    new_messages: list[dict]（每条含 from/to/type 字段）
    me: 本 agent 名
    返回: bool
    定向匹配：to == me 或 to == all 或 to 缺省（缺省 = all）
    为什么只算 `message`（决策 25）：`freezing` 只是"我此刻无话"——拿它
    去吵醒别人没有意义（此前连 freezing 也算触发，白白多一轮唤醒）。
    """
    for m in new_messages:
        f = m.get("from")
        if f == me:
            continue                      # 自己的消息不触发
        if m.get("type") != T_MESSAGE:
            continue                      # 只 message 触发（freezing/concluded 不算）
        to = m.get("to", "all")
        if to == me or to == "all":
            return True
    return False


# ---------------------------------------------------------------
# 5. 配额与冻结集合
# ---------------------------------------------------------------

def meeting_speak_count(messages, agent):
    """该 agent 的发言轮（**配额消耗口径**，单一实现）。

    数 `type == message` 的消息——LLM 的内容发言。freezing / concluded 等
    流程信号不计入（设计 11.1）。从共享事实（bare 派生的 messages）推导——
    loop 崩溃/重启不丢配额。

    messages: {agent: [frontmatter_dict, ...]}（engine.each_agent_messages 的产物）。
    **这是唯一实现**：此前 engine 私有一份 `_meeting_speak_count`，而
    `--report` 又按 commit subject 另数一遍（两套口径，实测报告出过
    "meeting 6/2" 的超限假象——6 是消息总数、2 是配额上限）。
    """
    return sum(1 for fm in messages.get(agent, [])
               if fm.get("type") == T_MESSAGE)


def frozen_agents(agents, all_last_types_map):
    """已冻结的 agent 列表（按 participants 顺序）——**冻结集合单一实现**。

    all_last_types_map: {agent: type|None}（all_last_types 的产物）。
    冻结 = 最后一条 type == freezing（决策 25：没有 all-freezing 了）。
    消费者：`--report`（现场算冻结进度）；engine 的 others_frozen 判定仍
    就地写（热路径、语义是"除我之外全冻结"）。
    """
    return [a for a in agents
            if all_last_types_map.get(a) == T_FREEZING]
