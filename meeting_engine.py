#!/usr/bin/env python3
"""meeting_engine.py —— Meeting 模式唯一状态机引擎（v3，决策 25）。

决策 25（2026-11）：**只留 meeting 阶段 · 不做强制收敛 · 过程即产物**。
- 无 RR 轮转 / pass / all-freezing / resultWriter（result.md 取消）
- `freezing` = "我此刻无话"（**可恢复**：有新的 `message` 就再被唤醒）
- 触发 = 有别人的新 `message`（freezing 不触发）
- 终局 = 全员 freezing **且都读到最新**（每人 last 的 seen_at 之后没有别人的
  新 message）/ 配额耗尽（每个 agent 写满 max_meeting 条 message）/ stall 接管
- 终局标记 = `concluded`（由 loop 确定性写：starter 写正常终局；stall 兜底任一
  loop 可写，pull 后重检"无 concluded 才写"）

设计原则（用户确认 2026-08-09：合理是第一原则）：
- 状态机只此一份——fake_agent 与 meeting_loop 通过注入 responder 复用
- 协议信号（freezing/concluded）由引擎确定性写，不经过 responder
- responder 只负责"响应一轮"（LLM 唤醒或随机决策）
- 判定函数集中 core，引擎只做 bare 组装

responder 接口：
    responder(workdir, agent, head, meta, is_first, retry)
    - is_first=True → 首启（无新消息，直接产出第一条视角分析）
    - retry=True    → 上一轮无产出，强制表态
    - 返回值被忽略（审核#12 死契约）：产出判定靠 _produced（消息文件数）
"""

import json
import os
import random
import re
import time

from meeting_fs import (
    git_head, git_pull, git_commit, git_push,
    list_my_messages, new_messages_with_meta, next_msg_id,
    read_point, read_message, write_message, commit_message, setup_commit,
    run_git, parse_frontmatter, serialize_message,
    git_show, is_message_file, parse_log_nameonly,
    read_protocol, cat_batch, remove_message, write_text, file_size,
    bare_of_base, bare_of_workdir, log,
    DEFAULT_STALL_TIMEOUT, DEFAULT_MAX_MEETING,
)
from meeting_core import (
    meeting_speak_count as core_meeting_speak_count,
    validate_and_fix,
    has_new_messages_for_me,
    all_frozen, is_concluded, is_discussion_done,
    T_FREEZING, T_CONCLUDED,
    M_MEETING, M_CONCLUDED,
)
POLL_INTERVAL = 2.0
JITTER = 0.3


def _poll_sleep_seconds(poll_interval):
    """轮询等待时长（带抖动）。**下界夹到 0**：抖动是绝对值（`JITTER`），
    当 `poll_interval` 比它小时（测试常把间隔传成 0.05–0.1）表达式会变负，
    而 `time.sleep(负值)` 抛 ValueError——被异常边界吞成一条日志、循环照常
    继续，但会让时序敏感的测试偶发失败（2026-10-13 定位：一次全量里 1 次
    `ValueError: sleep length must be non-negative`）。生产默认 2.0s 碰不到。
    """
    return max(0.0, poll_interval + random.uniform(-JITTER, JITTER))
MAX_RETRY = 3


# ---------------------------------------------------------------
# 判定辅助（集中于此，fake/loop 不重复实现）
# ---------------------------------------------------------------

def participants(bare):
    """参与者列表（order）——单一来源 = bare HEAD 的 protocol.json。

    **收 bare 而非 workdir**（调用方用 `meeting_fs.bare_of_workdir` 推）：
    统一契约，避免"函数体内自推路径"成为第三种约定（另两种：调用方推、
    按值形状猜）。读 bare 而非本地副本的理由见 meeting_fs.read_protocol
    docstring（LLM 有 bash，可改本地副本）。
    """
    return list(read_protocol(bare).get("participants", []))


def each_agent_messages(bare, agents):
    """bare 树中每个 agent 的完整消息列表（frontmatter dict，按序号升序）。

    所有 bare 读取的单一入口（审核 D：不搞两套读取——_each_agent_last
    由本函数派生）。供 core 判定使用（设计 10.2 状态机只此一份：
    引擎只做 bare 组装，判定归 core）。
    批量读（review5 M3）：git cat-file --batch 一次进程读全部，
    不用每消息一次 git_show（O(n) subprocess）。
    """
    r = run_git(bare, "ls-tree", "-r", "-z", "--name-only", "HEAD", check=False)
    files = [f for f in r.stdout.rstrip("\0").split("\0") if f]
    msg_files = [f for f in files if is_message_file(f)]
    if not msg_files:
        return {a: [] for a in agents}
    # 批量读内容（git cat-file --batch：一次进程读全部消息文件）
    contents = cat_batch(bare, msg_files)
    by_agent = {}
    for f in msg_files:
        ag, name = f.split("/")
        by_agent.setdefault(ag, []).append((name, f))
    result = {}
    for a in agents:
        entries = sorted(by_agent.get(a, []))
        msgs = []
        for name, path in entries:
            c = contents.get(path)
            if c is None:
                continue
            fm = parse_frontmatter(c)
            if fm:
                msgs.append(fm)
        result[a] = msgs
    return result


def each_agent_last(bare, agents):
    """bare 树中每个 agent 最后一条消息的 {type, mode, next}。

    由 _each_agent_messages（唯一 bare 读取）派生：取每 agent 列表末尾。
    这是状态判定的数据源（设计 11.8）。
    """
    messages = each_agent_messages(bare, agents)
    result = {}
    for a in agents:
        msgs = messages.get(a, [])
        if not msgs:
            result[a] = None
            continue
        fm = msgs[-1]
        result[a] = {
            "type": fm.get("type"),
            "mode": fm.get("mode"),
            "next": fm.get("next"),
        }
    return result


def human_msg_count(bare):
    """bare 中 human 插话数（**决策 25 后暂不参与**：不再计入配额上限）。

    human 消息 = human/ 目录下的消息文件（human 不在 participants）。
    从共享事实（bare 树）推导——无状态传递、崩溃安全。
    决策 25：human 插话暂不参与（新状态机不为它设分支；--say 代码先留着）。
    """
    r = run_git(bare, "ls-tree", "-r", "-z", "--name-only", "HEAD", check=False)
    files = [f for f in r.stdout.rstrip("\0").split("\0") if f]
    return sum(1 for f in files
               if f.startswith("human/") and is_message_file(f))


def _produced(workdir, agent, before):
    return len(list_my_messages(workdir, agent)) > before


# ---------------------------------------------------------------
# 协议信号（引擎确定性写，不经过 responder）
# ---------------------------------------------------------------

def write_concluded(bare, workdir, agent):
    """写终局标记 `concluded`（幂等 + 并发安全）。

    pull 后重检：**已有 concluded 就放弃**（他人已写）——决定必须基于最新
    共享事实（旧模式 write_af_if_no_rr 的同款教训）。stall 兜底时任一 loop 可写
    ⇒ 毫秒级并发窗口存在（可能两条 concluded 都落地）——无害：下游只认
    "有 concluded"（同决策 11 软仲裁的残余窗口）。正常终局只由 starter 写
    （单一写者，无竞争）。
    返回是否真的写了。
    """
    git_pull(workdir)
    agents = participants(bare)
    if is_concluded(each_agent_last(bare, agents)):
        return False
    write_protocol_signal(workdir, agent, T_CONCLUDED, M_CONCLUDED)
    return True


def write_protocol_signal(workdir, agent, type_, mode):
    """写流程控制消息（freezing / concluded）并 commit+push。

    写前同步（review5 F1/L1）：pull 后自取 head——调用方 head 可能是
    pull 前的旧值（F1 双路径不一致）；统一"写前同步"（pull + 重取 head）。

    seen_at 沿用上一个（用户 10030 定案）：loop 自己生成的新消息不能更新
    seen_at（seen_at = LLM 处理过的最新消息位置）；loop 消息的 seen_at
    = 当前读取点（LLM 最后处理点），不推进。
    """
    # 写前同步：pull 带回并发新 commit（F1）
    git_pull(workdir)
    # seen_at = 当前读取点（LLM 最后处理点，loop 消息不推进）——
    # 无历史（agent 从未 responder 成功）→ 兜底到讨论起点（仓库根 commit
    # = setup 提交，大家读到 question.md 的时刻）。不用 head：head 随并发
    # push 漂移，会把 agent 从未读过的消息虚假标记已读（实测 2026-09-03
    # crash_recovery flaky 根因）；起点固定，从起点读一条不漏。
    seen_at = read_point(workdir, agent) or setup_commit(workdir)
    head = git_head(workdir)  # validate_and_fix 用（协议信号正文不含 head 语义）
    msg_id = next_msg_id(workdir, agent)
    fm = {
        "from": agent,
        "type": type_,
        "mode": mode,
        "seen_at": seen_at,
        "summary": f"[loop] {type_}",
    }
    # 协议信号路径：放行引擎专用 type（concluded），M1；
    # seen_at 保留（loop 消息沿用上一个，不强制为 head，用户 10030）
    fixed, _ = validate_and_fix(fm, agent, mode, head,
                                allow_protocol_types=True,
                                loop_message=True)
    path = f"{agent}/{msg_id}.md"
    write_message(workdir, path, fixed, f"loop protocol signal: {type_}")
    git_commit(workdir, [path], commit_message(agent, msg_id))
    git_push(workdir)
    log(agent, f"[loop] 写流程控制 {type_} ({path})")


def respond_with_fallback(workdir, agent, responder, head, meta, is_first,
                          retry):
    """一次响应轮：responder 写内容文件 → 引擎补全提交 → 查产出。

    职责分离：responder（LLM）只写内容文件；补全字段/commit/push
    由本函数（引擎）调用 commit_new_files 接管。无产出则重试，
    重试仍失败 → loop 代写 freezing（无静默铁律的完整性）。
    """
    mode = M_MEETING
    before = len(list_my_messages(workdir, agent))
    # ① responder 写内容文件
    responder(workdir, agent, head, meta, is_first, retry)
    # ② 引擎补全提交（responder 只写，流程归引擎）
    commit_new_files(workdir, agent, head, mode)
    if _produced(workdir, agent, before):
        return True
    for _ in range(MAX_RETRY):
        log(agent, "无产出（无静默铁律）——重试")
        responder(workdir, agent, head, meta, is_first, True)
        commit_new_files(workdir, agent, head, mode)
        if _produced(workdir, agent, before):
            return True
    # ③ responder 始终无法产出 → loop 代写 freezing（保证流程完整）
    log(agent, "responder 无法产出——loop 代写 freezing")
    write_protocol_signal(workdir, agent, T_FREEZING, M_MEETING)
    # 代写 = 无产出（设计 11.1：只数 responder 成功产出的轮，
    # 代写不耗配额）——返回 False（审核#1：原先 return True 让 C' 修复失效）
    return False


# ---------------------------------------------------------------
# 唯一状态机
# ---------------------------------------------------------------

def commit_new_files(workdir, agent, head, mode):
    """loop 接管流程：校验/补全 agent 写的内容文件 + commit + push。

    LLM（responder）只写内容文件（最小 frontmatter，可能漏字段），
    loop 在此确定性补全协议字段并提交：
    - from/seen_at/mode：validate_and_fix 修复（mode 无条件覆盖为当前阶段）
    - 决策 25 后：没有 RR 轮转 / next 链（只有 meeting 一个阶段）。

    mode: 当前阶段（meeting）。
    返回值被忽略（调用点用 _produced 判定产出，review4 L1）——
    new_files 非空即 True，即使全部被校验拦截删除。
    """
    agent_dir = os.path.join(workdir, agent)
    if not os.path.isdir(agent_dir):
        return False
    files = sorted(os.listdir(agent_dir))
    new_files = [f for f in files
                 if re.match(r"^\d{4}\.md$", f)
                 and not _is_committed(workdir, f"{agent}/{f}")]
    if not new_files:
        return False
    for f in new_files:
        path = os.path.join(agent_dir, f)
        fm, content = read_message(workdir, f"{agent}/{f}")   # IO 归 fs（L16）
        if content is None:
            continue
        if not fm:
            log(agent, f"[fix] {f} 无 frontmatter 或块不完整（parse 返回 None，A1），删除等待重写")
            remove_message(workdir, f"{agent}/{f}")
            continue
        fixed, errors = validate_and_fix(fm, agent, mode, head)
        if errors:
            # 语义字段（type）非法——拦截，不提交（坏消息不进 bare，
            # 设计 11.4）+ 删除滞留文件（审核#14：否则孤儿未跟踪文件每轮
            # 重扫白耗重试；删除后序号复用，responder 重写自然接续）
            log(agent, f"[fix] {f} 校验失败: {errors}——删除，等待重写")
            remove_message(workdir, f"{agent}/{f}")
            continue
        new_content = serialize_message(fixed, content)
        if new_content and new_content != content:
            write_text(workdir, f"{agent}/{f}", new_content)
        git_commit(workdir, [f"{agent}/{f}"],
                   commit_message(agent, f.split(".")[0]))
    git_push(workdir)
    log(agent, f"提交并推送 {len(new_files)} 条新消息")
    return True


def _uncommitted_slots(workdir, agent):
    """列出**写了但未提交**的消息槽位（`NNNN.md`）——用于异常路径的可见化。

    为什么需要它（2026-10-03 自审批 (丙)）：异常路径（超时/被杀/git 异常）走不到
    `commit_new_files`，而 agent 可能**已经写出了合法消息**。那条文件留在工作树里，
    序号又由**已提交**文件推导（`next_msg_id` 源 `git ls-files`）⇒ 下一唤醒会写
    **同一槽位**覆盖它：既不提交、也不回收、**loop 侧零日志**。

    代价上限有界（内容已在会话层，下次唤醒同 sid 可重建 ≈ 一次短生成），所以修法
    按**比例相称**取"日志级"：**只记一行**，不建进度记忆 / 恢复机制——那等于把库内
    状态塞进状态机（本地版），正是"运行时归属不转移"红线禁止的（本场自审批 §4）。
    """
    agent_dir = os.path.join(workdir, agent)
    if not os.path.isdir(agent_dir):
        return []
    return sorted(f for f in os.listdir(agent_dir)
                  if re.match(r"^\d{4}\.md$", f)
                  and not _is_committed(workdir, f"{agent}/{f}"))


def _is_committed(workdir, path):
    """文件是否已提交（tracked）。

    用 git ls-files（tracked = 已提交过），不用 git status --porcelain：
    status 会把"已提交但被 LLM 覆盖修改"的文件显示为 modified → 被当新
    消息重新提交 → 消息不可变（设计 3.1）被破坏（审核 G3）。
    tracked 文件即使 modified 也拒绝提交。
    -z：中文路径不带引号转义（2026-09-09 引号 bug——git quotepath 默认
    转义非 ASCII，引号路径永远不匹配 → 已提交文件被当新文件重复提交）。
    """
    r = run_git(workdir, "ls-files", "-z", "--", path, check=False)
    return path in r.stdout.rstrip("\0").split("\0")


def _stall_elapsed(bare, agents, last_head, last_head_time, head):
    """无进展累计（秒）——review5 M1 重写，去 %ct 墙钟依赖。

    旧实现用 bare HEAD 的 %ct（commit 时间）与 time.time() 比较——四失真源：
    ① 跨机时钟快 → %ct 未来值 → stall 永不触发（死锁无兜底）；② 跨机时钟
    慢 → 原生 commit %ct 偏旧 → 活跃期误触发；③ 同机 pull --rebase 重放
    更新 %ct → 系统性推迟；④ setup commit 起点 → 创建与启动间隔 >600s
    即空转收尾。

    新语义：HEAD 变化是共享事实（无时钟参与），本地墙钟只测"相邻两轮
    看到的 HEAD 未变的等待累计"。仅当 bare 存在消息文件（讨论真正开始，
    setup commit 不算）后累计。返回 (累计秒, 新的 last_head, 新的起始时间)。
    """
    r = run_git(bare, "ls-tree", "-r", "-z", "--name-only", "HEAD", check=False)
    has_msg = any(is_message_file(f)
                  for f in r.stdout.rstrip("\0").split("\0"))
    if not has_msg:
        return 0.0, head, time.time()   # 讨论未开始（setup 阶段）→ 不累计
    if head == last_head:
        return time.time() - last_head_time, last_head, last_head_time
    return 0.0, head, time.time()


def agent_loop(workdir, agent, responder,
               max_meeting=DEFAULT_MAX_MEETING,
               poll_interval=POLL_INTERVAL,
               stall_timeout=DEFAULT_STALL_TIMEOUT):
    """主状态机（v3，决策 25）：只留 meeting 阶段。

    stall_timeout: 无进展超时兜底（秒，默认 600=10 分钟）。任一 loop
    检测到 bare 无新 commit 超过此时间 → 写终局标记（pull 后重检无才写）。
    """
    log(agent, f"meeting engine v3 启动（meeting 配额={max_meeting}，无 RR）")
    agents = participants(bare_of_workdir(workdir))
    # meeting 发言轮数不存 RAM——每轮从 bare 重算（meeting_speak_count）：
    # loop 崩溃/重启不丢配额（审核#1，状态从共享事实推导）
    # stall 无进展累计：本地墙钟 + HEAD 观测（review5 M1，无 %ct 依赖）
    last_head, last_head_time = None, time.time()

    while True:
        # 讨论被清理（cleanup 删除目录）→ 退出。loop 生命周期跟随其服务
        # 对象，不依赖 cleanup 杀进程（职责边界，用户 2026-08-31 定）。
        # repo.git 是讨论存在的唯一标志。
        bare = bare_of_workdir(workdir)
        if not os.path.isdir(bare):
            log(agent, "讨论目录已移除（cleanup）——退出")
            return
        try:
            git_pull(workdir)
            head = git_head(workdir)
            bare = bare_of_workdir(workdir)
            # 循环顶一次全量 bare 读取（L-M2）
            messages = each_agent_messages(bare, agents)
            lasts = {a: (messages[a][-1] if messages[a] else None)
                     for a in agents}
            all_last = {a: (lasts[a].get("type") if lasts[a] else None)
                        for a in agents}

            # ===== ① 已有终局标记 → 退出 =====
            if any(t == T_CONCLUDED for t in all_last.values()):
                log(agent, "讨论已收尾（concluded），退出")
                return

            # ===== ② 无进展超时兜底（任何 loop 都可写，pull 后重检无才写）=====
            stall, last_head, last_head_time = _stall_elapsed(
                bare, agents, last_head, last_head_time, head)
            if stall > stall_timeout:
                log(agent, f"无进展超过 {stall_timeout}s——超时兜底")
                write_concluded(bare, workdir, agent)
                time.sleep(_poll_sleep_seconds(poll_interval))
                continue

            # ===== ③ 终局判据（决策 25）：全员 freezing 且都读到最新 =====
            if all_frozen(all_last):
                unseen = {}
                for a in agents:
                    seen = lasts[a].get("seen_at") or ""
                    meta_a = new_messages_with_meta(workdir, seen, a)
                    unseen[a] = has_new_messages_for_me(meta_a, a)
                exhausted = {a: core_meeting_speak_count(messages, a) >= max_meeting
                             for a in agents}
                if is_discussion_done(all_last, unseen, exhausted):
                    # 全员无话且都读到了最新（或已配额耗尽）⇒ 静默态：
                    # 写终局标记（starter 单一写者）
                    if agent == agents[0]:
                        log(agent, "全员 freezing 且都读到最新——写终局标记")
                        write_concluded(bare, workdir, agent)
                    time.sleep(_poll_sleep_seconds(poll_interval))
                    continue
                # 有人还没读到新 message → 他会走"触发"那条路，我继续

            # ===== ④ 我该做什么 =====
            rp = read_point(workdir, agent)
            # is_first = 从未写过任何消息（含 freezing）——不能 read_point==""，
            # 因为 read_point 跳 freezing（冻结不推进已读，Q1 语义）
            is_first = (len(list_my_messages(workdir, agent)) == 0)
            meta = new_messages_with_meta(workdir, rp, agent)

            # ④.1 首启（全 starter 语义：question.md 出现 = 全员启动信号）
            if is_first:
                log(agent, "首启——参与讨论")
                respond_with_fallback(workdir, agent, responder, head, meta,
                                      True, False)
                continue

            # ④.2 配额耗尽 → 确定性 freezing（一次），此后**不再响应**任何新
            # message（配额是硬上限：freezing 可恢复不等于配额可超）
            quota = max_meeting
            if core_meeting_speak_count(messages, agent) >= quota:
                if all_last.get(agent) != T_FREEZING:
                    log(agent, f"meeting 配额耗尽（{quota} 轮）——确定性 freezing")
                    write_protocol_signal(workdir, agent, T_FREEZING, M_MEETING)
                else:
                    time.sleep(_poll_sleep_seconds(poll_interval))
                continue

            # ④.3 触发判断：有别人的新 message（freezing 不触发——决策 25）
            others_frozen = all(all_last.get(o) == T_FREEZING
                                for o in agents if o != agent)
            triggered = has_new_messages_for_me(meta, agent)
            # 其他人都已冻结且无新消息 → 确定性 freezing（否则我要等
            # 一个永不到来的新消息，直到 stall 超时）
            if others_frozen and not triggered and all_last.get(agent) != T_FREEZING:
                log(agent, "其他人都已冻结且无新消息——确定性 freezing")
                write_protocol_signal(workdir, agent, T_FREEZING, M_MEETING)
                continue
            if not triggered:
                time.sleep(_poll_sleep_seconds(poll_interval))
                continue

            # ④.4 触发：responder（message / freezing 二选一；无"发言锁"——
            # 冻结过的 agent 有新 message 也会走到这里，可恢复发言）
            log(agent, f"触发——新消息 {len(meta)} 条")
            respond_with_fallback(workdir, agent, responder, head, meta,
                                  False, False)
        except Exception as e:
            # 统一异常边界（审核 A3+G1/E）：responder（wake_llm timeout）
            # 或 git 异常穿透 while True → loop 崩溃 → agent 永久失联。
            # 单次异常不终止讨论：记 log + 下一轮继续（设计 11.4）。
            log(agent, f"异常（不终止讨论）: {type(e).__name__}: {e}")
            # 未提交产出的可见化（2026-10-03 自审批 (丙)）
            orphans = _uncommitted_slots(workdir, agent)
            if orphans:
                log(agent, "⚠ 未提交产出将被同槽覆盖: " + "、".join(orphans)
                           + "（内容在会话层，下次唤醒可重建）")
            time.sleep(poll_interval)
