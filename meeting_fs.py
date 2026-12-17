"""meeting 模式文件/git 操作层（I/O 封装）——meeting_core 的配套。

职责三类（设计原则 RR 教训）：
- 纯逻辑在 meeting_core（无 I/O），本模块只做文件/git 操作
- 每 commit 一条消息（约束 3.1）：commit 顺序 = 消息顺序
- 读取点从消息链 seen_at 推导（无本地游标状态）
- 所有 git 操作用 subprocess（与生产 local_loop 一致）
- **agent 对话历史不继承主 session**（决策 26）：每个视角从零新建自己的
  session（`pi --session-id` 由 pi 创建）；本模块不再读写主 session 文件
"""

import json
import os
import re
import subprocess
import time
from datetime import datetime

# ---------------------------------------------------------------
# 产品级常量（跨模块的单一约定）
# ---------------------------------------------------------------

def transcript_path(base):
    """transcript（讨论过程）的固定落盘位（`<分析目录>-transcript.md`）。

    决策 25：过程是一等产物 —— `--cleanup` 用脚本从 bare 导出（零 LLM），
    与 `-report.txt`（运行状态）同级存放；导出失败 ⇒ **不删目录**（响亮报错）。
    """
    return f"{base}-transcript.md"


def report_path(base):
    """分析报告的固定落盘位（`<分析目录>-report.txt`，与 transcript 同级）。

    报告原本只在 `--cleanup` 时往终端打一次，目录一删就再也拿不到——复盘
    （时长口径、配额、provider 失败这类）时无据可查（用户 2026-09-25 复盘
    回算不出实际时长，正是此缺口）。观测数字应当可复查，故随清理落盘一份。
    `--report` 命令本身仍不持久化（冷路径视图，三个出口共享同一实现）。
    """
    return f"{base}-report.txt"

# 协议参数默认值（gen_protocol 固化进 protocol.json）——**唯一声明点**：
# CLI default、engine 签名默认、observability 的兜底读取都引用这里
# （此前 10/7 在三处各写一遍，改一处不改另一处就会漂移）。
DEFAULT_MAX_MEETING = 15   # meeting 阶段**每 agent** 发言配额
# 无进展超时兜底（秒）——同上（engine/fake_agent 的签名默认与 CLI default 同源）。
DEFAULT_STALL_TIMEOUT = 600

# thinking 档位缺省值——**唯一声明点**：models.md 的 variant 槽（缺省）
# 、CLI --models 路径、pi-agent.json 的写入与兑底都引用它。
# 为什么是 max 而不是最便宜的档：兑底值是"没探测到就按主 pi 默认"的
# 产物，翻到便宜侧会让"探测失败"以另一种姿态静默（e2e17 评审 §7.3）；
# 正确的处方是**让失败可见**（探测失败时 spec_gen 打提示、spec 永远写
# 显式档位），不是把默认值挪到便宜侧。
DEFAULT_THINKING = "max"

# ---------------------------------------------------------------
# 启动参数的「默认值」配置（用户级）——`/multi-viewers-config` 与
# `mv.sh --set-default` 写的就是它
# ---------------------------------------------------------------
# 为什么需要：配额此前只能在 `--start` 那一刻用命令行 flag 指定，而
# `/multi-viewers` 这条主路径不带 flag → 永远拿 argparse 的 default。
# 用户要的是"设一次默认值，以后每次生成 spec 就沿用"（2026-09-27 定）。
#
# **取值优先级（唯一实现见 spec_gen.resolve_startup）**：
#   命令行显式 flag > spec/startup.md > 本配置文件 > 内置默认
# 运行时权威仍是 protocol.json（--start 固化；loop 只读它、不接 flag）。
#
# 文件位置 = pi agent 目录下（`$PI_CODING_AGENT_DIR` 或 `~/.pi/agent`）——
# 复用 `pi_agent_dir()` 单一实现，测试靠改该环境变量重定向（不新增测试专用开关）。
# 形状：`{"max-meeting": 20, "stall-timeout": 900}`
# （键名与 CLI flag 同名，少一层映射）。
STARTUP_DEFAULTS = {            # 键名 → 内置默认（引用上方常量，不重复字面量）
    "max-meeting": DEFAULT_MAX_MEETING,
    "stall-timeout": DEFAULT_STALL_TIMEOUT,
}



def startup_config_path(agent_dir=None):
    """用户级启动参数配置文件的路径（单一实现）。"""
    return os.path.join(agent_dir or pi_agent_dir(), "multi-viewers.json")


def read_startup_config(agent_dir=None):
    """读用户级配置 → (overrides, error)。

    只保留**已知键**且值合法（正整数）——未知键忽略但**可见**（warning），
    坏文件返回 ({} , 原因) 由调用方决定如何提示（fail-open，不阻断分析）。
    """
    path = startup_config_path(agent_dir)
    if not os.path.exists(path):
        return {}, ""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        return {}, f"读不到/解析失败 {path}: {e}"
    if not isinstance(raw, dict):
        return {}, f"{path} 顶层不是对象"
    out, unknown = {}, []
    for k, v in raw.items():
        # 校验复用**同一实现**（此前这里自己写了一遍 int 校验，两处口径会漂）
        val, err = parse_startup_kv(k, v)
        if err:
            unknown.append(k)
            continue
        out[k] = val
    warn = f"{path} 里这些键被忽略（未知或非法）：{', '.join(unknown)}" if unknown else ""
    return out, warn


def write_startup_config(key, value, agent_dir=None):
    """把 `key: value` 写进用户级配置（保留其它键）→ (path, error)。

    校验在调用方（`parse_startup_kv`）——本函数只管读改写。
    """
    path = startup_config_path(agent_dir)
    cur, _err = read_startup_config(agent_dir)
    cur[key] = value
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cur, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except OSError as e:
        return path, f"写不了 {path}: {e}"
    return path, ""


def parse_startup_kv(key, raw):
    """校验启动参数的 `key: value` → (value, error)。**唯一实现**。

    三个调用点共用：`--set-default`、`spec/startup.md` 的读取、用户级配置的读取
    （此前配置读取自己写了一遍 int 校验 ⇒ 两处口径；现在只有这一处）。
    全部键是**正整数**（配额 / 超时秒数）。
    """
    if key not in STARTUP_DEFAULTS:
        return None, (f"未知的键 {key!r}——合法键："
                      + "、".join(STARTUP_DEFAULTS))
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None, f"{key} 需要整数，收到 {raw!r}"
    if n < 1:
        return None, f"{key} 需要 ≥1，收到 {n}"
    return n, ""


def _entry_source(entry):
    """pi 的 packages 条目 → 源字符串（两种形态共用；非字符串形态 → ""）。

    形态（实测）：裸字符串 `"npm:@scope/name"` / 相对路径 `"../../repo"`；
    对象形态 `{"source": "..."}`。**单一实现**（此前包目录解析与 MC 匹配各写
    一遍、宽严不一）。
    """
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        src = entry.get("source")
        return src.strip() if isinstance(src, str) else ""
    return ""


def _npm_package_name(source):
    """`npm:` 源 → 裸包名（去版本后缀）；非 npm 源 → ""。

    `npm:@scope/name@1.2.3` → `@scope/name`；`npm:name` → `name`。
    （F5：包匹配必须**按裸包名精确相等**，不能用子串——`in` 会把
    `@cortexkit/pi-magic-context-legacy` 也命中。）
    """
    if not source.startswith("npm:"):
        return ""
    body = source[len("npm:"):]
    if body.startswith("@"):                 # scoped：@scope/name[@ver]
        at = body.rfind("@")
        return body[:at] if at > 0 else body
    at = body.find("@")                      # 非 scoped：name[@ver]
    return body[:at] if at > 0 else body


def _package_dir(source, agent_dir):
    """源字符串 → 包目录（不存在 → None）。

      "npm:@scope/name"  → <agent_dir>/npm/node_modules/@scope/name
      "../../repo-name"  → 相对 <agent_dir> 解析（绝对路径原样）
    """
    if not source:
        return None
    if source.startswith("npm:"):
        name = _npm_package_name(source)
        if not name:
            return None
        cand = os.path.join(agent_dir, "npm", "node_modules", *name.split("/"))
    else:
        cand = source if os.path.isabs(source) else os.path.join(agent_dir, source)
    cand = os.path.normpath(cand)
    return cand if os.path.isdir(cand) else None


def _packages_of(pkg_name, agent_dir=None):
    """在 pi 的 packages 里找声明了 `pkg_name` 的包：返回 (candidates, err)。

    candidates = [(source, pkg_dir)]，按注册顺序（可能有多个候选——包名相同但
    来源不同）；err = 读注册表失败的原因（此时 candidates 为空）。

    **匹配按裸包名精确相等**（F5）：不能用子串——`in` 会把
    `@cortexkit/pi-magic-context-legacy` 也命中。npm 源直接比裸名；路径源读
    它的 package.json.name。**遍历全部候选**（F6：首个匹配不可解析时继续看
    后面的候选，否则"装着也报没装"，文案误导）。
    """
    agent_dir = agent_dir or pi_agent_dir()
    try:
        with open(os.path.join(agent_dir, "settings.json"), encoding="utf-8") as f:
            pkgs = json.load(f).get("packages") or []
    except (OSError, ValueError) as e:
        return [], f"读不到 pi 的 packages（{agent_dir}/settings.json）: {e}"
    out = []
    for entry in pkgs:
        source = _entry_source(entry)
        if not source:
            continue
        pkg_dir = _package_dir(source, agent_dir)
        if not pkg_dir:
            continue
        name = _npm_package_name(source)
        if not name:               # 路径源：读它的包名（读不到就跳过）
            try:
                with open(os.path.join(pkg_dir, "package.json"),
                          encoding="utf-8") as f:
                    name = json.load(f).get("name") or ""
            except (OSError, ValueError):
                name = ""
        if name == pkg_name:
            out.append((source, pkg_dir))
    return out, ""


def _declared_extensions(pkg_name, agent_dir=None):
    """包名 → (pkg_dir, exts, err)：包目录 + 它自己声明的扩展入口（已归一为列表）。

    exts 来自包 package.json 的 `pi.extensions`（判据**由上游声明**，不硬编码布局）；
    字符串形态归一为单元素列表（F7：直接取首字符会解析出错误路径）。
    """
    cands, err = _packages_of(pkg_name, agent_dir)
    if err:
        return None, [], err
    if not cands:
        return None, [], f"packages 里没有 {pkg_name}（pi install npm:{pkg_name}）"
    last = ""
    for source, pkg_dir in cands:
        try:
            with open(os.path.join(pkg_dir, "package.json"), encoding="utf-8") as f:
                man = json.load(f)
        except (OSError, ValueError) as e:
            last = f"读不到 {pkg_name} 的 package.json: {e}"
            continue
        exts = (man.get("pi") or {}).get("extensions")
        if isinstance(exts, str):
            exts = [exts]
        if not isinstance(exts, list) or not exts or not all(
                isinstance(x, str) and x for x in exts):
            last = f"{pkg_name} 的 pi.extensions 形态不可用（版本不兼容？）"
            continue
        return pkg_dir, exts, ""
    return None, [], (last or f"{pkg_name} 的扩展入口不可用")


def resolve_mc_tools_entry(agent_dir=None):
    """解析 MC 的**只读工具入口**（`dist/subagent-entry.js`）——"mc-tools" 档用。

    路径推理：MC 自己就是用"主入口的**兄弟文件**"（其源码
    `resolveSiblingEntryPath("subagent-entry.js")`）定位它；我们等价地读它声明的
    扩展入口（`pi.extensions[0]`），再取同目录下的 subagent-entry.js。

    失败语义：任一步缺失返回 `(None, 原因)` ——**由调用方按策略决定**：loop
    生产态做**可见降级**（本档唯一"可失败"的入口就是它；内置 MCP 入口是常量），
    严格态（`MV_MC_TOOLS_STRICT=1`）直接报错。
    """
    pkg_dir, exts, err = _declared_extensions(MC_PACKAGE, agent_dir)
    if err:
        return None, err
    cand = os.path.normpath(
        os.path.join(pkg_dir, os.path.dirname(exts[0]), "subagent-entry.js"))
    if os.path.isfile(cand):
        return cand, ""
    return None, (f"{MC_PACKAGE} 的只读工具入口不存在"
                  f"（{os.path.relpath(cand, pkg_dir)}）——上游版本可能改了布局")


def pi_agent_dir():
    """pi 的 agent 目录（`$PI_CODING_AGENT_DIR` 或 `~/.pi/agent`）——**单一实现**。

    **单一实现**：spec_gen / 本模块（会话登记日志、扩展入口解析）都走本函数
    （F9：此前 spec_gen 自持常量、两处各拼一次；测试改为 patch 环境变量）。
    """
    return os.environ.get("PI_CODING_AGENT_DIR") or os.path.expanduser("~/.pi/agent")


# ---------------------------------------------------------------
# git 基础操作
# ---------------------------------------------------------------

def bare_of_base(base):
    """讨论根目录 → bare 仓库路径（`<base>/repo.git`）。

    **bare 路径推导的唯一入口（按持有物分两个具名函数）**：持有讨论根目录
    的调用方用本函数；持有某个 agent 工作目录的用 `bare_of_workdir`。
    为什么不合成一个"接受 workdir 或 base"的函数：那要靠值的形状猜语义
    （哪个是 base 哪个是 workdir 无法从字符串判断）——与本项目已立的
    "外部契约按字段拼接、不按值形状猜"同一禁令（见 `_join_model_ref`）。
    """
    return os.path.join(base, "repo.git")


def bare_of_workdir(workdir):
    """agent 工作目录 → bare 仓库路径（`dirname(workdir)/repo.git`）。"""
    return bare_of_base(os.path.dirname(workdir))


def run_git(workdir, *args, check=True, timeout=30):
    """执行 git 命令。

    -c core.quotepath=false：所有输出（log/ls-tree/diff 的路径）原样
    UTF-8 不带引号转义——中文视角名（viewers 核心）下 quotepath 默认
    转义会让路径解析全部失效（is_message_file 不匹配带引号路径 → 消息
    读不到 → 无限首启/RR 死锁，2026-09-09 实测）。一处统一，全部命令
    生效（各调用点的 -z 双保险）。
    """
    r = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args], cwd=workdir,
        capture_output=True, text=True, timeout=timeout
    )
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args} 失败: out={r.stdout.strip()[:200]!r} err={r.stderr.strip()[:200]!r}")
    return r


def log(agent, msg):
    """流程事件日志（**唯一实现**，落 fs = IO owner）。

    格式契约：`[YYYY-MM-DDTHH:MM:SS.mmm] <agent>: <msg>`，行尾 flush。
    写者是 loop 与 engine（各自产生自己的事件），消费者是人（grep/肉眼）
    ——**格式只有一个实现**，此前 loop 与 engine 各有一份逐字相同的副本
    （重复即漂移源）。这一行**不参与任何流程判定**（观测面契约见
    docs/design.md）。

    时间戳含日期与毫秒（§3.5-P10）：秒级 `HH:MM:SS` 无法跨天 join、无法与
    session/commit 时间对齐，同一秒内的多个事件也无法排序。毫秒是**人类
    排错的排序精度**；度量精度由登记字段 `elapsed_ms` 承担（两者口径不同，
    不可互替——见 design.md 的"一个数字一个口径"）。
    """
    ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
    print(f"[{ts}] {agent}: {msg}", flush=True)


def read_protocol(bare):
    """读取共享协议（`HEAD:protocol.json`）——**协议读取的唯一实现**。

    为什么是单一来源、且必须走 bare：protocol.json 是**共享事实**
    （loop/engine/viewer/wrapper 都依据它），只有 setup 写过一次并
    commit+push 进 bare；work-<agent> 下的本地副本是工作副本，LLM 有
    bash 工具可以改动它——若判定读本地，LLM 就能影响流程判定。
    走 bare HEAD = 判定只认已提交事实（与"状态从 git 共享事实推导"一致）。

    任何失败（bare 不存在 / 无 HEAD / 文件缺失 / JSON 坏）→ 返回 {}：
    调用方各自决定失败语义（loop 门 `[fatal]`、engine 响亮抛错、
    viewer 显示"未初始化"）——原语本身不做政策。
    """
    r = run_git(bare, "show", "HEAD:protocol.json", check=False)
    if r.returncode != 0:
        return {}
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def git_head(workdir):
    """当前 HEAD。"""
    return run_git(workdir, "rev-parse", "HEAD").stdout.strip()


def git_pull(workdir):
    """pull（--rebase 自动处理分叉）。"""
    return run_git(workdir, "pull", "--rebase", "--autostash", check=False)


def git_commit(workdir, files, subject):
    """提交指定文件（每 commit 一条消息约束）。

    files: list[相对路径]
    subject: commit subject
    """
    run_git(workdir, "add", "--", *files)
    run_git(workdir, "commit", "-m", subject)


def git_push(workdir):
    """push，带并发容错：非快进失败 → pull --rebase → 重推。

    meeting 并发写场景：多个 agent 可能同时 push（如同时写 af），
    后到者 push 非快进失败——必须 pull 合并后重推，保证消息进 bare。
    check=False 静默吞失败会导致消息卡在本地 → 共享事实（bare）
    不完整 → 收敛死锁（复现现场：全员 af 卡死，can_start_rr 永不满足）。
    """
    for attempt in range(5):
        r = run_git(workdir, "push", check=False)
        if r.returncode == 0:
            return r
        # 非快进（并发别人先推）→ pull --rebase 合并 → 重推
        run_git(workdir, "pull", "--rebase", "--autostash", check=False)
        time.sleep(0.2 * (attempt + 1))
    # 重试耗尽：抛异常（不再静默/仅打印——消息滞留本地会让 bare 不完整，
    # 收敛死锁。审核 E。统一由 agent_loop 顶层异常边界处理。）
    raise RuntimeError(
        f"git_push 重试耗尽: {r.stdout.strip()} {r.stderr.strip()}")


def git_ls_files(workdir, agent_dir):
    """列出某 agent 目录下已提交的消息文件（含序号排序）。

    -z：git 默认转义非 ASCII 路径（quotepath，中文路径输出成
    "\\346\\200..." 带引号）——中文视角名（viewers 核心）会拿到
    带引号路径 → read_message 读不到 → list_my_messages 恒空 → is_first
    恒 True → 无限首启（2026-09-09 实测：freezing 卡死根因）。-z
    （NUL 分隔）不做引号转义，输出原始 UTF-8 路径。
    """
    r = run_git(workdir, "ls-files", "-z", agent_dir, check=False)
    out = r.stdout.rstrip("\0")
    return sorted(out.split("\0")) if out else []


def git_show(workdir, commit, path):
    """读取某 commit 中某文件的内容。"""
    r = run_git(workdir, "show", f"{commit}:{path}", check=False)
    if r.returncode != 0:
        return None
    return r.stdout


# ---------------------------------------------------------------
# frontmatter 解析
# ---------------------------------------------------------------

def _frontmatter_end(content):
    """frontmatter 块闭合行号（开 `---` + 闭 `---` 完整才返回；否则 None）。

    块边界确认**只此一份**（parse_frontmatter / extract_body 共用）——
    先边界后解析（review5 A1 根治，用户方法：先确认块边界与完整性再读取）。
    """
    if not content.startswith("---"):
        return None
    lines = content.splitlines()
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return i
    return None


def parse_frontmatter(content):
    """先确认 frontmatter 块完整（开 `---` + 闭 `---`），再解析字段
    （review5 A1 根治，用户方法：先边界后解析）。

    返回 None = 无 frontmatter 或块不完整（不可用）——调用方据此跳过
    （读路径）或删除重写（写路径 commit_new_files）。
    块完整 → dict（字段可信，不会把正文当字段吞掉）。

    旧实现"只查开头、遍历到文件尾"：缺闭合 `---` 时返回部分解析结果
    （1-2 字段）→ 调用方 if not fm 判不出"完整 vs 残缺"→ 误当成功
    → serialize None → 原样 commit → 确定性修复丢失（A1 根因）。
    """
    end = _frontmatter_end(content)
    if end is None:
        return None          # 无 frontmatter 或块不完整 → 不可用
    lines = content.splitlines()
    fm = {}
    for line in lines[1:end]:
        m = re.match(r"^([a-zA-Z_]+):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val.startswith('"') and val.endswith('"') and len(val) >= 2:
                val = val[1:-1]   # 对齐 serialize_message 的剥引号（审核#17）
            fm[key] = val
    return fm


def extract_body(content):
    """frontmatter 块之后的正文（块不完整 → None）。

    与 parse_frontmatter 共用 _frontmatter_end（块边界只此一份）。
    human_viewer 展示用（读 bare 内容，非工作区文件）。
    """
    end = _frontmatter_end(content)
    if end is None:
        return None
    lines = content.splitlines()
    return "\n".join(lines[end + 1:]).strip()


def remove_message(workdir, path):
    """删除工作区文件（原语；调用方决定政策——engine 删除无效消息文件）。

    fs 只做"删一个文件"的机械动作；为什么删、删了之后等谁重写，
    都是 engine 的判定职责（L16 边界：IO 归 fs）。
    """
    os.remove(os.path.join(workdir, path))


def write_text(workdir, path, text):
    """写文本文件（原语；原子性不做——调用方随后 commit 才是权威化点）。"""
    with open(os.path.join(workdir, path), "w") as f:
        f.write(text)


def file_size(workdir, path):
    """文件字节数；不存在/不可读 → -1（调用方按"无效"处理）。

    合并"存在性 + 大小"两次系统调用为一个判定接口：调用方（result.md
    有效性校验）原本是 exists() + getsize() 两步，两步之间文件可能变化。
    """
    try:
        return os.path.getsize(os.path.join(workdir, path))
    except OSError:
        return -1


def cat_batch(bare, paths):
    """`git cat-file --batch` 批量读（一次进程读多个 rev:path）——批量读取原语。

    **必须二进制模式读**（用户 9343 现场修复）：cat-file 的 size 是**字节数**，
    text 模式 read(size) 读**字符数**——中文 UTF-8 3 字节/字符 → 错位 →
    后续 header 全乱 → readline 阻塞等数据 → 挂起死锁（真实 LLM 讨论中文，
    FakeAgent 测试 ASCII 单字节所以本地测试没抓到——R1 根因复发）。
    异常安全：try/finally 保证 stdin.close() + wait()（异常不泄漏进程，
    否则 cat-file 常驻等 stdin EOF——top 3 个常驻进程即死锁现场）。

    返回 {path: content}。为什么保留批量形态：调用方每轮循环顶都要读全部
    消息（O(n) 次 git_show = 16.8× 回归，实测 733ms vs 43.6ms@498 条）。
    """
    if not paths:
        return {}
    proc = subprocess.Popen(
        ["git", "-C", bare, "cat-file", "--batch"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    result = {}
    try:
        for p in paths:
            proc.stdin.write(f"HEAD:{p}\n".encode())
            proc.stdin.flush()
            header = proc.stdout.readline()   # 二进制：按字节读行
            if not header:
                break
            header = header.decode("utf-8", "replace").strip()
            parts = header.split()
            # header 格式："<sha> <type> <size>" 或 "<rev> missing"
            if len(parts) != 3 or parts[1] == "missing":
                continue
            try:
                size = int(parts[2])
            except ValueError:
                continue
            content = proc.stdout.read(size)   # 二进制：按字节读 content
            proc.stdout.readline()             # 消费块尾换行
            result[p] = content.decode("utf-8", "replace")
    finally:
        proc.stdin.close()
        proc.wait()
        # 关输出管道：Popen 的 pipe 是文件对象，不关会留 ResourceWarning
        # （wait() 之后 close 安全——进程已退出，无未读数据风险）
        proc.stdout.close()
    return result


def read_message(workdir, path):
    """读消息文件（工作区），返回 (frontmatter, body)。"""
    full = os.path.join(workdir, path)
    if not os.path.exists(full):
        return None, None
    with open(full) as f:
        content = f.read()
    return parse_frontmatter(content), content


def _fm_to_lines(frontmatter):
    """frontmatter → 行列表（review5 F4：write_message 与 serialize_message
    共用清洗规则——值单行化 + 剥引号，避免两处实现漂移）。"""
    lines = ["---"]
    for k, v in frontmatter.items():
        s = str(v).replace("\n", " ").replace("\r", " ").strip()
        if s.startswith('"') and s.endswith('"') and len(s) >= 2:
            s = s[1:-1]
        lines.append(f"{k}: {s}")
    lines.append("---")
    return lines


def write_message(workdir, path, frontmatter, body):
    """写消息文件（frontmatter + body）。"""
    full = os.path.join(workdir, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as f:
        f.write("\n".join(_fm_to_lines(frontmatter)) + "\n\n" + body + "\n")


def serialize_message(frontmatter, original_content):
    """替换原文件 frontmatter 部分（保留 body），返回新内容。

    original_content: 原文件全文
    返回: 新全文（frontmatter 按给定 dict 重写，body 保留）

    边界语义与 parse_frontmatter **不同**（刻意分离，用户 2026-08-30）：
    原实现用 `lines[0].strip() != "---"`（允许前导空格），_frontmatter_end
    是 `startswith`（严格）——统一会改变 serialize_message 的行为（核心
    写路径，commit_new_files 用），保持各自原语义。
    """
    lines = original_content.splitlines()
    # 找到第一个 --- 和第二个 ---
    if not lines or lines[0].strip() != "---":
        return None
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return None
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return "\n".join(_fm_to_lines(frontmatter)) + "\n\n" + body + "\n"


# ---------------------------------------------------------------
# 消息目录操作
# ---------------------------------------------------------------

def list_my_messages(workdir, agent_dir):
    """列出某 agent 的全部消息（含 frontmatter），按序号升序。"""
    paths = git_ls_files(workdir, agent_dir)
    msgs = []
    for p in paths:
        fm, _ = read_message(workdir, p)
        if fm:
            msgs.append(fm)
    return msgs


def next_msg_id(workdir, agent_dir):
    """下一个消息序号（已有消息最大序号 + 1，4 位补零）。

    用 max+1 不用 len+1：LLM 跳号（写 0005 但只有 0001-0003）时
    len+1=4 会与已写序号错位，且写流程信号时可能覆盖 LLM 的跳号
    消息（审核 G4）。max+1 根治。
    """
    paths = git_ls_files(workdir, agent_dir)
    nums = [int(p.split("/")[-1].split(".")[0]) for p in paths
            if p.split("/")[-1][:4].isdigit()]
    n = (max(nums) if nums else 0) + 1
    return f"{n:04d}"


def commit_message(agent, msg_id):
    """commit subject 格式。"""
    return f"discuss: {agent}/{msg_id}"


# ---------------------------------------------------------------
# 读取点（从消息链推导，无本地状态）
# ---------------------------------------------------------------

def setup_commit(workdir):
    """讨论起点 = 仓库根 commit（setup 提交，question.md 诞生点）。

    用途：无历史 agent（从未 responder 成功）写协议信号的 seen_at 兜底——
    固定锚点，从起点读一条不漏。head 兜底会随并发 push 漂移，把从未
    读过的消息虚假标记已读（实测 2026-09-03 crash_recovery flaky 根因）。
    """
    r = run_git(workdir, "rev-list", "--max-parents=0", "HEAD")
    return r.stdout.strip()


def read_point(workdir, agent_dir):
    """读取点 = 我最后一条参与消息的 seen_at（跳 freezing）。

    返回: str（"" = 从根读起）
    """
    from meeting_core import read_point_seen_at
    msgs = list_my_messages(workdir, agent_dir)
    return read_point_seen_at(msgs)


def list_new_messages(workdir, since_ref):
    """since 之后的新消息文件（路径列表）。

    since_ref: git ref（"" = 全部）
    返回: list[str]
    """
    if not since_ref:
        # 无读取点：列出全部消息文件
        r = run_git(workdir, "ls-tree", "-r", "-z", "--name-only", "HEAD", check=False)
        files = r.stdout.rstrip("\0").split("\0") if r.stdout.strip() else []
    else:
        r = run_git(workdir, "diff", "-z", "--name-only",
                    f"{since_ref}..HEAD", check=False)
        files = r.stdout.rstrip("\0").split("\0") if r.stdout.strip() else []
    # 只保留消息文件（作者目录/NNNN.md）
    return [f for f in files if is_message_file(f)]   # P7：统一（L8 漏 fs 这处）


def new_messages_with_meta(workdir, since_ref, me=None):
    """新消息（带元数据）：path / from / to / type / seen_at / stale。

    阶段 4：seen_at 陈旧检测（设计文档 3.3）——对每条消息标注
    "该消息的 seen_at 之后是否有更新"（git diff --name-only seen_at..HEAD 非空 = 陈旧）。

    me: 本 agent 名——提供时过滤自己的消息（审核#15：build_wake_prompt
    不列自己刚 commit 的消息，避免 prompt 噪音 + token 浪费；触发判定
    本身已过滤 from==me，不受影响；list_new_messages 保持全量语义）。
    since_ref: 读取点（git ref）
    返回: list[dict]：{path, from, to, type, seen_at, stale}
    """
    paths = list_new_messages(workdir, since_ref)
    result = []
    for p in paths:
        fm, _ = read_message(workdir, p)
        if not fm:
            continue
        if me is not None and fm.get("from") == me:
            continue
        seen = fm.get("seen_at", "")
        stale = False
        if seen:
            # 陈旧 = 该消息的 seen_at 之后有**其他**消息更新（commit 拓扑序）。
            # 注意：作者写消息时取 seen_at，自身 commit 紧随其后——自身 commit
            # 不算"后续更新"。判定：seen_at..HEAD 的 diff 中，除本消息外还有
            # 其他消息文件（别人的新消息或更新）→ stale。
            r = run_git(workdir, "diff", "-z", "--name-only",
                        f"{seen}..HEAD", check=False)
            changed = (r.stdout.rstrip("\0").split("\0")
                       if r.stdout.strip() else [])
            others = [f for f in changed
                      if is_message_file(f) and f != p]
            stale = bool(others)

        result.append({
            "path": p,
            "from": fm.get("from", p.split("/")[0]),
            "to": fm.get("to", "all"),
            "type": fm.get("type"),
            "seen_at": seen,
            "stale": stale,
        })
    return result


def is_message_file(path):
    """判断路径是否为消息文件（作者/NNNN.md）。

    作者目录不限 ASCII：viewers 中文视角名是产品核心（可读性/效率/…）。
    约束对齐 agent 名校验（禁 / 与空白；目录名不匹配即非消息文件——
    human/、protocol.json 等天然排除）。
    """
    return bool(re.match(r"^[^/\s]+/\d{4}\.md$", path))


def parse_log_nameonly(output):
    """解析 `git log --name-only --format=%H` 输出 → [(commit, [files])]。

    按 commit 拓扑序（输出顺序）；每个 commit 的文件列表含其变更文件。
    引擎（rr_next_speaker 回退路径）与 human_viewer（new_messages）共用
    ——git 输出解析只此一份，避免两处实现漂移。
    """
    commits = []
    cur = None
    files = []
    for line in output.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        if len(line) == 40 and all(c in "0123456789abcdef" for c in line):
            if cur is not None:
                commits.append((cur, files))
            cur, files = line, []
        else:
            files.append(line)
    if cur is not None:
        commits.append((cur, files))
    return commits

# ---- agent 进程的扩展策略（design.md 决策 20）----
# 三种语义（勿混）：EXTENSION_POLICIES 是**合法值域**（分派与值域守卫引它）；
# DEFAULT_EXTENSION_POLICY 是**缺省填谁**（全仓引此常量）。
#   mc-tools : **默认**——只要 MC 的**只读检索工具**（ctx_search）。为什么默认它：
#              agents 需要主项目背景（背景蒸馏机制已移除），这是它的补充通道；
#              该入口 = **工具注册 + 两个生命周期钩子**（开/关 DB），**无** historian/压缩执行钩子
#              （真场计数 historian 0：e2e24 0/3、e2e25 0；ctx_search 可用；成本未测得显著差异）。
#              代价：MC 那份入口**允许而非要求**（缺它 = 可见降级；严格模式见
#              MC_TOOLS_STRICT_ENV）；内置 MCP 是常量入口、恒在
#   none     : 零扩展——最快、**零依赖**（不依赖任何扩展；无 MC 的机器/CI 用这档）
#   all      : 走 pi 默认扩展发现（A/B 实验与显式 opt-in 用）
# （顺序只影响 CLI 帮助的罗列——**不承载语义**，勿按下标取值：
#  默认档看 DEFAULT_EXTENSION_POLICY）
EXTENSION_POLICIES = ("mc-tools", "none", "all")
DEFAULT_EXTENSION_POLICY = "mc-tools"
# mc-tools 档**允许而非要求** MC 那份入口（ctx_search）——它现在是唯一"可失败"的
# 入口（内置 MCP 是常量、恒在），缺失时**可见**（登记行点名原因）；
# 语义清单见 docs/design.md 决策 20——无静默铁律。
# 测试/探针要保真（确认"本场确实带着 ctx_search 在跑"）时，用环境变量把它变严格：
#   MV_MC_TOOLS_STRICT=1 → 解析失败即报错退出（测试环境准确性优先，用户 2026-09-14 定）
MC_TOOLS_STRICT_ENV = "MV_MC_TOOLS_STRICT"


def mc_tools_strict():
    """严格模式？（仅测试/探针用；生产默认 False = 允许降级）

    为什么需要它：降级是**可见的**，但"没降级"这件事在测试里必须能被断言——
    否则一个测试可能"通过"而实际上 ctx_search 从未安装（测试环境准确性）。
    """
    return os.environ.get(MC_TOOLS_STRICT_ENV) == "1"
# "mc-tools" 档引用的包（该档 = 那个包的能力，故具名引用而非通用机制：
# 入口是它的内部文件，路径解析见 resolve_mc_tools_entry 的 docstring）
MC_PACKAGE = "@cortexkit/pi-magic-context"

# mc-tools 档的第二份入口 = pi 的**内置** MCP 扩展（pi 0.99+ 自带，无第三方包）。
# 为什么写成常量：它不需要"解析"——名字由 pi 自己注册（`builtin:` 前缀 + 名字）；
# 这是有意去掉一个外部依赖（`pi-mcp-adapter` 的入口解析/版本漂移全没了）。
# 为什么必须显式 `-e`：`--no-extensions` 关的是"扩展发现**与内置扩展**"（pi --help
# 原文）——内置 MCP 也在关停范围；证据：上游 `core/extensions/index.ts` 里
# `{ name: "mcp", builtin: true }`，`core/resource-loader.ts` 在 noExtensions 时
# 只保留 CLI 显式 `-e` 的扩展（2026-09-30 读源码核实）。
BUILTIN_MCP_ENTRY = "builtin:mcp"

# mc-tools 档的**第三份**入口 = pi 的 `codemode` 工具（同样是内置扩展）。
# 为什么必需：MCP server 若用 pi 默认的 `exposure: codemode`，其工具**不声明**给模型，
# 只能从 codemode 脚本里调用（pi 在 server 连上时会自动激活 codemode 工具）；而
# `codemode` 是**独立的内置扩展**（上游 `core/extensions/index.ts` 的
# `{ name: "codemode", builtin: true }`），`--no-extensions` 会一并关掉它 —— 于是
# MCP 扩展的 `ensureDiscoveryActive` 找不到 codemode 工具，只发一条 `ui.notify`
# 警告（"MCP tools are only reachable from the codemode or tool_search tool…
# they cannot be called."），而我们的非交互模式里 notify 是 no-op ⇒ 工具注册了却
# 调不到、且**静默**（2026-09-30 读源码 + 用户裁决走 pi 原生方式）。
# 同样是常量：名字由 pi 注册，无需解析（零第三方依赖）。
BUILTIN_CODEMODE_ENTRY = "builtin:codemode"
