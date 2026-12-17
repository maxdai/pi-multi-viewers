#!/usr/bin/env python3
"""human_viewer.py —— 只读展示分析进展。

human 通道的展示进程（docs/pi-helper-design.md §5.2）：纯 bare 只读，
无写路径。增量输出 `--since <ref>` 之后的新消息 + 状态变化（mode 切换）。

用法:
  python3 human_viewer.py <base>                  # 当前状态 + 全部消息
  python3 human_viewer.py <base> --since <ref>    # 增量（ref 之后）
  python3 human_viewer.py <base> --follow         # 循环展示直到分析结束

输出契约（稳定文本，供壳/主 pi 消费）：
  【状态】<mode>
  [<path>] <from> (<type>): <summary 若有>
  <正文>
  ---

--follow 模式：游标持久化 <base>/.viewer-cursor（记录的 ref），重启不丢；
分析 done（mode == concluded）→ 打印 result.md 路径后退出。

复用边界：frontmatter 解析/正文提取/消息文件判定/git log 输出解析全部
来自 meeting_fs（单一实现）；本模块只做 bare 只读组装与展示格式。
"""

import argparse
import json
import os
import sys
import time

import meeting_core
import meeting_fs
from meeting_fs import (run_git, git_show, git_head, is_message_file,
                        parse_log_nameonly, extract_body, parse_frontmatter)
from meeting_core import (
    aggregate_mode as core_aggregate_mode,
    frozen_agents,
    meeting_speak_count,
)
from meeting_engine import each_agent_last, each_agent_messages


def participants_from_bare(bare):
    """参与者列表（单一事实源 = bare HEAD 的 protocol.json）。"""
    return meeting_fs.read_protocol(bare).get("participants") or None



def new_messages(bare, since):
    """since 之后的新消息文件（commit 拓扑序，旧→新）。

    返回: list[(commit, path)]——只含消息文件（作者/NNNN.md，含 human/）。
    since: git ref（""/None = 全部）
    """
    if since:
        r = run_git(bare, "log", f"{since}..HEAD", "--name-only",
                    "--format=%H", "--reverse", check=False)
    else:
        r = run_git(bare, "log", "HEAD", "--name-only",
                    "--format=%H", "--reverse", check=False)
    result = []
    for commit, fls in parse_log_nameonly(r.stdout):
        for f in fls:
            if is_message_file(f):
                result.append((commit, f))
    return result


def format_message(path, content):
    """消息 → 展示行。返回 str | None（frontmatter 不可用）。"""
    fm = parse_frontmatter(content)
    if not fm:
        return None
    body = extract_body(content) or ""
    header = f"[{path}] {fm.get('from', '?')} ({fm.get('type', '?')})"
    if fm.get("summary"):
        header += f": {fm['summary']}"
    if body:
        return f"{header}\n{body}\n---"
    return f"{header}\n---"


def is_finished(bare, agents, mode=None):
    """分析是否**结束**（`--wait`/viewer/`--status` 共用的唯一判据）。

    定义（决策 25）= 有终局标记：任一参与者最后一条消息 type == concluded
    （loop 确定性写；不再看 result.md —— result 已取消）。
    为什么落 viewer：它是唯一增量实现的持有者，也是观察端判据的家。
    """
    if mode is None:
        mode = core_aggregate_mode(each_agent_last(bare, agents))
    return mode == meeting_core.M_CONCLUDED


def render_transcript(base, bare=None):
    """transcript 文本（决策 25 一等产物）：头部 + 索引 + 逐条消息。

    纯脚本（**零 LLM**）——消息来源 = bare（唯一事实源）；逐条格式复用
    format_message（同一实现）；**不含**【状态】行（运行状态看 -report.txt）。
    由 `--cleanup` 导出为 `<分析目录>-transcript.md`（主 pi 之后直接 read 它）。
    """
    bare = bare or meeting_fs.bare_of_base(base)
    if os.path.isdir(bare):
        proto = meeting_fs.read_protocol(bare) or {}
        items = []
        for commit, path in new_messages(bare, None):
            content = git_show(bare, commit, path)
            if content is None:
                continue
            fm = parse_frontmatter(content) or {}
            items.append((path, fm, format_message(path, content)))
    else:
        proto, items = {}, []
    agents = proto.get("participants") or []
    topic = (proto.get("topic") or "").strip()
    out = ["# 讨论过程（transcript）", ""]
    out.append(f"- 主题：{topic or '（无）'}")
    out.append(f"- 参与人：{'、'.join(agents)}")
    out.append(f"- 消息数：{len(items)}")
    out.append("")
    out.append("## 索引")
    for path, fm, _ in items:
        line = f"- [{path}] {fm.get('from', '?')} ({fm.get('type', '?')})"
        if fm.get("summary"):
            line += f" · {fm['summary']}"
        out.append(line)
    out.append("")
    out.append("## 全文")
    for _, _, s2 in items:
        if s2:
            out.append(s2)
    return "\n".join(out) + "\n"


def incremental(bare, agents, since, max_meeting=None):
    """单次增量读取。

    返回: (mode, lines: list[str], head, done, progress)
    - mode: 当前聚合 mode（meeting / concluded；决策 25 只有两层）
    - lines: 新消息展示行（旧→新）
    - head: 当前 HEAD
    - done: 分析是否结束（有终局标记 concluded）
    - progress: 进度行文本（两样观测面，见 progress_text）

    **单次读取**：一次 each_agent_messages → 派生 mode 与全部三样观测面
    （mode 判定、freezing 集合、meeting 配额），不重复读 bare。
    """
    msgs = each_agent_messages(bare, agents)
    lasts = {a: (msgs[a][-1] if msgs[a] else None) for a in agents}
    mode = core_aggregate_mode(lasts)
    lines = []
    for commit, path in new_messages(bare, since):
        content = git_show(bare, commit, path)
        if content is None:
            continue
        s = format_message(path, content)
        if s:
            lines.append(s)
    head = git_head(bare)
    return (mode, lines, head, is_finished(bare, agents, mode),
            progress_text(bare, agents, msgs, lasts, mode, max_meeting))


def progress_text(bare, agents, msgs, lasts, mode, max_meeting=None):
    """进度行：三样观测面（**状态名一律用协议术语**，不翻译）。

    形态：`meeting 7/10 · 6/10 ｜ freezing 2/3（性能、简单）`

    - `meeting`：配额消耗/上限（`meeting_core.meeting_speak_count` 口径
      ——"type:message"的发言轮；上限来自 protocol，调用方传入；
      未传则只显示消耗数）。
    - `freezing`：已冻结数/总数（`meeting_core.frozen_agents`）。
    （决策 25：删 RR/pass 后不再有 `rr → <下一位>`。）

    **为什么用协议术语而非中文**（用户 2026-09-11）：状态名是协议的
    一等概念（`meeting`/`freezing`），翻译成中文会引入第二套命名——
    协议名在代码、消息 frontmatter、`--report`、viewer 里只有一个说法。

    判定全部复用 core 的单一实现（与 `--report` 同一份），且共用
    调用方已读的 msgs——**零新增 bare 读取**。
    """
    types = {a: (lasts[a].get("type") if lasts[a] else None) for a in agents}
    parts = []
    counts = " · ".join(f"{meeting_speak_count(msgs, a)}"
                        + (f"/{max_meeting}" if max_meeting else "")
                        for a in agents)
    parts.append(f"meeting {counts}")
    frozen = frozen_agents(agents, types)
    parts.append(f"freezing {len(frozen)}/{len(agents)}"
                 + (f"（{'、'.join(frozen)}）" if frozen else ""))
    return " ｜ ".join(parts)


def _cursor_path(base):
    return os.path.join(base, ".viewer-cursor")


def _read_cursor(base):
    try:
        with open(_cursor_path(base)) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _write_cursor(base, ref):
    with open(_cursor_path(base), "w") as f:
        f.write(ref + "\n")


# 观察端刷新节奏（**有意独立于状态机的空闲重试节奏**）：
# meeting_engine.POLL_INTERVAL 是 loop 的空闲轮询（与 API/CPU 成本相关），
# 这里是"观察者多久看一眼"（与 UX 延迟相关）——共享值 ≠ 共享概念。
# 若直接绑定 engine 的常量，将来调 loop 节奏会**静默改变观察契约**
# （动作-远距离耦合）。两者当前同为 2.0s 只是巧合，改一个不影响另一个。
# 下界 ≥1s：每次刷新 ≈3 个 git 子进程 + /proc 扫描；调到 0.1s 会变成
# ~30% 单核的无谓开销。
OBSERVER_POLL_INTERVAL = 2.0


def follow(base, bare, agents, max_meeting=None,
           poll_interval=OBSERVER_POLL_INTERVAL):
    """--follow：循环展示（tail -f 式）直到分析结束。

    状态名用协议术语（`【状态】meeting` / `concluded`；决策 25 只有两层）
    / `concluded`）；进度行见 progress_text。
    """
    since = _read_cursor(base)
    last_mode = None
    last_progress = None
    while True:
        mode, lines, head, done, progress = incremental(
            bare, agents, since, max_meeting)
        if mode != last_mode:
            print(f"【状态】{mode}", flush=True)
            last_mode = mode
        # 进度行只在**变化时**打印（每轮都打会刷屏；冻结/配额
        # 置在两次消息之间本就不变）
        if progress != last_progress:
            print(f"【进度】{progress}", flush=True)
            last_progress = progress
        for s in lines:
            print(s, flush=True)
        if head != since:
            _write_cursor(base, head)
            since = head
        if done:
            # 收尾时**再对一次游标**。不变式：退出时游标 = 退出那一刻的 HEAD。
            # 原因：上面这次 incremental 读 HEAD 之后可能又有提交落下（done 判据
            # 本身就可能由新提交带来的结果成立）⇒ 差一条会让重启重放一条已看过的
            # 消息（良性但语义不干净，也让"游标==最终HEAD"无法被断言）。
            head2 = git_head(bare)
            if head2 != since:
                _write_cursor(base, head2)
            print("【分析已结束】", flush=True)
            _print_report(base)
            return
        time.sleep(poll_interval)


def _print_report(base):
    """分析结束时打印观测报告（**用户通道自带**，不依赖任何 LLM 动作）。

    为什么在这里：`--follow` 是用户直接执行的通道（`!!` 命令），结束时
    自动附报告 = 用户零操作看到运行事实（提交/墙钟/配额/进程/LLM 用量），
    而不是指望主 pi 记得去跑 `--report` 再转述（LLM 依赖，可能漏）。
    `--report` 独立入口与 `--cleanup` 的打印保持不变（不同场景各看一次）。

    **延迟 import observability**：该模块顶层 import 本模块
    （wait_for_completion 用 incremental），顶层反向 import 会成环。本函数
    只在 done 分支执行一次（冷路径），函数内 import 是标准解法。

    fail-open：报告是附加信息，生成失败绝不阻断观看退出（契约同
    observability.build_report——任何一段读不出显示 n/a）。
    """
    try:
        from observability import build_report
        print("【分析报告】", flush=True)
        for line in build_report(base):
            print(line, flush=True)
    except Exception as e:                      # noqa: BLE001
        # 宽捕获是刻意的：报告在观看主循环的退出路径上，任何异常
        # （含未预期）都不该让用户失去"分析已结束"这个关键信息
        print(f"【分析报告】生成失败（不影响观看）：{e}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="human 分析展示（只读）")
    parser.add_argument("base", help="分析目录（含 repo.git）")
    parser.add_argument("--since", default=None, help="增量起点 ref（git ref）")
    parser.add_argument("--follow", action="store_true", help="循环展示直到结束")
    args = parser.parse_args()

    base = os.path.abspath(os.path.expanduser(args.base))
    bare = meeting_fs.bare_of_base(base)
    if not os.path.isdir(bare):
        print(f"错误: 分析不存在: {base}", file=sys.stderr)
        return 1

    proto = meeting_fs.read_protocol(bare)   # 一次读取：参与者 + 配额上限
    agents = proto.get("participants") or None
    if not agents:
        print(f"错误: 无法读取 protocol.json（分析未初始化?）: {base}",
              file=sys.stderr)
        return 1
    max_meeting = proto.get("maxMeetingRounds")

    sys.stdout.reconfigure(line_buffering=True)
    if args.follow:
        follow(base, bare, agents, max_meeting=max_meeting)
    else:
        mode, lines, _, done, progress = incremental(
            bare, agents, args.since, max_meeting)
        print(f"【状态】{mode}", flush=True)
        print(f"【进度】{progress}", flush=True)
        print(f"【状态】{mode}", flush=True)
        for s in lines:
            print(s, flush=True)
        if done:
            print("【分析已结束】", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        # 管道消费者提前关闭（如 `| head` 截断）：静默退出，不打印 traceback
        # ——viewer 是工具，被主 pi/wrapper 管道消费时输出截断是正常场景。
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        sys.exit(0)
