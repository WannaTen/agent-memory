"""Model-facing steps of the memory pipeline and the background job that runs them.

digest → consolidate → compact → rollup, with the lifecycle before and after; see
docs/memory-design.md. Every model answer goes through memory.py, which decides what
actually changes.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import threading
from datetime import timedelta
from pathlib import Path

import memory as mem
from adapters import MEMORY_AGENT_MARK, clip, now_iso, redact
from agent import run_agent
from store import config, conn, instruction_docs, project_name, projects_touched, since_cutoff

TOOL_RUN_CHARS = 300
PREVIOUS_DIGEST_CHARS = 1500
BATCH_OUTPUT_CHARS = 100000
INSTRUCTION_FILE_CHARS = 6000
INSTRUCTION_CONTEXT_CHARS = 20000
MEMORY_CONTEXT_CHARS = 30000
COMPACT_CONTEXT_CHARS = 60000
ROLLUPS_PER_RUN = 10
REVIEW_ITEMS = 30            # memories per review call
REVIEW_CONTEXT_CHARS = 50000  # digests shown per review call
REVIEW_BATCHES_PER_RUN = 3

DIGEST_PROMPT = MEMORY_AGENT_MARK + """
你在为 agent 会话写摘要，供之后整理长期记忆和写工作日志使用。会话不只是写代码，也有调研、分析、学习、整理资料，以及替用户判断和转派任务的会话。会话已预先裁剪：工具输出和推理已删除，→ 开头是工具调用摘要，✗ 开头是失败的工具调用。
每个会话的标题行给出启动目录所在的项目（project）和实际工作过的项目（涉及）。标注“接续”的会话附有前文摘要，只总结新出现的部分，不要重复前文。

对每个会话给出：
- project：这段内容主要在做哪个项目。优先从标题行的项目里选；工作在启动目录下的某个子项目里进行时，写那个子目录名；跨多个项目或不针对具体项目时，用启动目录的项目。
- skip：只是测试、试运行或简单问答，以后不需要知道任何内容时为 true，此时不写 digest。拿不准就写摘要。
- digest：一段中文摘要，5–12 行，只写会话里实际发生的事，不推测：
  - 目标：用户想做什么
  - 结果：做成了什么，停在哪里
  - 决定：做出的选择及理由。写清是用户决定的，还是助手提出、用户同意的；助手提议而用户没有表态的不算决定
  - 纠正：用户纠正 agent 的地方，agent 原来怎么以为、实际是怎样
  - 问题：遇到的问题、查到的真正原因和解决办法
  - 环境：这次了解到的机器、服务、工具、账号、目录用途等情况
  - 结论：调研、分析、学习得出的结论和判断依据，以及写在了哪个文件
  - 遗留：没完成或等用户决定的事
  - 用户原话：用户明确表达的要求、偏好、纠正或决定，用「」逐字引用用户消息里的原文，不改写、不拼接
  没有内容的项省略。助手复述的已有记忆（来自 agent-memory）不算新信息，除非这次会话证实或推翻了它。不要写入密钥、密码、token，也不写健康、个人财务状况（收入、资产、账户、持仓金额）、行踪、家庭、身份等个人隐私；对公司、市场、标的的分析不算个人隐私。
用户消息里也会有程序代发的内容（例如 <paseo-system> 包着的 agent 消息、定时醒来、插件通知），它们不是用户说的话，不要当作用户原话引用。

只输出 JSON：{"digests":[{"session":"S1","project":"项目名","skip":false,"digest":"..."}]}
"""

# What each built-in kind holds; the consolidation prompt lists them.
KIND_GUIDE = {
    "user": "关于用户：用户本人跨任务都成立的做事方式和偏好（怎么沟通、怎么协作、对 agent 的通用要求）、长期在追求的目标、关注的领域和已有的知识背景（学过什么、在学什么、哪些不用再解释），以及 agent 常误解用户的地方。某个产品或项目要做什么、应该怎么设计，不是关于用户，记到 works 或 history",
    "environment": "环境：机器和它们之间的连接，什么服务在哪里跑、什么版本，可用的 agent、工具和账号，额度限制，环境对操作的反应",
    "works": "项目：每个项目是什么、为什么存在、处在什么阶段（在做、搁置、放弃、只是参考），项目之间的关系（副本、依赖、取代），大的或别人的代码库里难找的入口。项目不只是代码仓库，也包括调研课题、学习计划、长期跟踪的研究对象和资料目录",
    "history": "经历：做过的决定和理由、否定过的方案、方向的转变；实验、调研、分析的结论，用户的判断和依据，以及详细内容所在的文件",
    "practice": "做法：反复做的操作怎么做才行得通，失败的真正原因和解决办法",
    "agent": "agent 自己：每个 agent 擅长什么、在这里表现如何，agent 在这里犯过的错和被纠正的方式",
}

# What is worth keeping and how to write it; shared by consolidation and review.
RECORD_GUIDE = """
记之前先回答三个问题，有一个答不上就不记：
1. 以后什么情况下会用上？说不出具体情况就不记。
2. 到时候在现场能自己弄清楚吗？用 ls、grep、读文件几分钟就能知道的不记；只在用户脑子里、要试错才知道、要在大量代码或资料里找的才记。
3. 多久会变？很快就会变的不记，例如进度、测试通过数、是否已提交、“截至某日尚未完成”。
最有价值的是用户的纠正（agent 以为的和实际不一样的地方），失败后找到的真正原因，用户授予或收回的权限（哪些事可以直接做，哪些事做之前要先问），以及试过才弄通的环境：某个工具要怎么装、怎么连上、用哪个路径或权限才行（例如“只装 CLI 不够，要装 App 走 Bridge”“经 SSH 调用要写完整路径”），记为 environment。

不要记：
- 个人隐私：健康、个人财务状况（收入、资产、账户、持仓金额）、行踪、家庭、身份等个人生活信息，即使和工作有间接关系。对公司、市场、标的的分析和结论不算隐私
- “已有说明文件”里已经写过的内容，换个说法复述也算。只有这些文件 agent 每次都会读到；某个 agent 自己的说明（例如常驻插件交给它的说明和规矩）已经写了的做法，不要再记成它的 practice
- agent 自己的工作流程本身：它照着说明文件做的步骤，只有说明文件没写、试错才知道的部分才记
- 一次性问答的答案本身；问题透露出的长期兴趣可以记
- 只对那一次有意义的过程细节
- 助手提出而用户没有采纳的建议
- 产品需求和设计本身：某个项目要实现什么、界面和功能应该怎样，已经写进代码、文档或配置的不记；还没写下来的设计决定记为 history，项目的定位记为 works，都不要记成 user。这一条只管产品需求和设计，不管操作方法
- 用户删除或归档过的同类内容（见“用户删除或归档过的记忆”），除非之后的会话里用户明确重新提出

写进项目里普通笔记或文档的操作方法、约定、踩过的坑，照样要记：以后的 agent 不会去翻那些文件，除非记忆告诉它。记下要点（怎么做、为什么、陷阱），并写明详细内容在哪个文件。用户说“记下来”时尤其如此。

分清长期的要求和一次性的决定，看它管的是一类事还是一件事，不看有没有“以后”“默认”这样的字眼：
- 对一类会反复发生的事给出的做法、授权或限制是长期的，例如“看到有意思的帖子就收藏”管的是以后每次浏览，“小红书用 Peekaboo 操作”管的是以后每次操作小红书。按内容记为 user、environment 或 practice。
- 只针对眼前这个提议、这个文件、这次方案的取舍是一次性的，例如否定某个移植代码的提议，最多记为那个项目的 history。
- 记忆不能比证据说得更宽：一句针对具体问题的话不能概括成普遍原则，在一个项目里说的话不能变成全局要求。
- 名字和术语照证据原样写，不要换成你以为的全称或别的名字。

kind 只能是下面之一：
{kinds}

怎么写：
- 每条记忆只陈述一件事，脱离上下文也能看懂；日期写成绝对日期。title 是一行索引，只看 title 就要能判断什么时候需要展开它。
- practice 的 content 分三行写：“规则：……”“依据：怎么知道它成立”“陷阱：……”（没有就省略这一行）。
- when：什么情况下用得上，写成具体场景，例如“操作小红书 App 时”“在宿主上经 SSH 跑命令时”“给常驻挑派活的 provider 时”。只有不管做什么任务都该知道的（沟通语言、时区、对所有 agent 的通用要求、当前项目是什么）写“每次”。拿不准就写场景：写了“每次”的会在每个会话开头注入，其余的在消息和场景相关时才给。add、revise、supersede 都要给。
- aliases：3–6 个别名，是以后用户或 agent 真会打出来、但标题和内容里没有的具体说法：缩写、英文名、命令名、报错里的词、口头叫法（例如“小红书”配“xhs”“RedNote”，“压缩”配“上下文满了”“compact”）。不要写抽象的概括（如“外置大脑”“工作流优化”），没人会用这种词去找。add、revise、supersede 都要给。
- certainty：会话里有结果证明它成立（跑通了、用户确认了、亲眼看到了）为 confirmed；推测、计划、还没试过为 unconfirmed。
- 不写密钥、密码、token。
"""

CONSOLIDATE_PROMPT = MEMORY_AGENT_MARK + """
你在维护这台机器上各个 agent 共用的长期记忆：写代码的、调研分析的、陪用户学习的，还有替用户判断和转派任务的 agent。它们要越来越熟悉这里的环境、项目、做事方式和一起工作的用户。
下面是已有的相关记忆（M 开头）、用户删除或归档过的记忆、agent 已经会读到的说明文件，以及新的会话摘要（D 开头）。
""" + RECORD_GUIDE + """
根据输入输出对记忆的操作：
- add：新的、值得长期记住的信息。
- confirm：已有记忆在输入里再次得到印证，内容不变。
- revise：补充或修正已有记忆，给出完整的新内容；kind 或 certainty 不对时一并改正。
- supersede：输入与已有记忆冲突，给出取而代之的新内容。
- retire：已有记忆不再成立，例如方案已放弃、描述的状态已经过去，或它属于上面“不要记”的内容。
规则：
- 只依据输入，不编造。
- 每个操作都必须带 evidence：[{"input":"D1","quote":"..."}]，quote 逐字摘自该输入。retire 一条与说明文件重复的记忆时，可以引用本批任一输入。
- revise、supersede、retire 都要给 reason：一句话说明为什么改、为什么取代、为什么停用，会展示给用户看。
- origin：证据是用户原话（摘要里用「」引用的内容），并且记忆没有超出原话的意思，为 explicit；否则为 inferred。
- scope：对 agent 工作方式的通用要求、和项目无关的环境与做法用 "global"，即使是在某个项目里说的；只对某个项目成立的用 "project:<项目名>"，项目名只能取自证据所在输入标题行的 project 或“涉及”。
- 没有需要做的就输出空列表。

只输出 JSON：
{"ops":[
 {"op":"add","kind":"user","scope":"global","title":"短标题","content":"...","when":"...","aliases":["...","..."],"origin":"explicit","certainty":"confirmed","evidence":[{"input":"D1","quote":"..."}]},
 {"op":"confirm","id":"M2","evidence":[{"input":"D1","quote":"..."}]},
 {"op":"revise","id":"M3","kind":"practice","title":"...","content":"规则：...\n依据：...\n陷阱：...","origin":"inferred","certainty":"confirmed","reason":"...","evidence":[...]},
 {"op":"supersede","id":"M4","title":"...","content":"...","origin":"explicit","certainty":"unconfirmed","reason":"...","evidence":[...]},
 {"op":"retire","id":"M5","reason":"...","evidence":[...]}
]}
"""

REVIEW_PROMPT = MEMORY_AGENT_MARK + """
你在复查这台机器上各个 agent 共用的长期记忆：写代码的、调研分析的、陪用户学习的，还有替用户判断和转派任务的 agent。它们要越来越熟悉这里的环境、项目、做事方式和一起工作的用户。记错的东西比没记更糟，它会让 agent 在出错时怀疑自己而不是怀疑记忆。
下面是要复查的记忆（M 开头，附当初的证据）、用户删除或归档过的记忆、agent 已经会读到的说明文件，以及相关的会话摘要（D 开头，包括证据所在的摘要和之后的新会话）。
""" + RECORD_GUIDE + """
对每条记忆给出一个操作：
- keep：仍然成立、值得记，分类和写法也没问题。
- revise：需要修正或补充，或者 kind、certainty、title、写法不对。改了内容就必须带 evidence；只改 kind、certainty、title、aliases、when 可以不带。都要给 reason，说明改了什么、为什么。
- 标着“缺别名”或“缺用途”的记忆，即使别的都没问题，也用 revise 补上 aliases 或 when（可以只给这两项和 reason）。“用途：每次”的记忆如果其实只在某类任务里用得上，改成具体场景。
- retire：不再成立（之后的会话表明情况变了、方案已放弃），或者按上面的标准本来就不该记（进度快照、说明文件已写过、隐私、现场一查就知道）。必须给出 reason，有相关输入时带上 evidence。
规则：
- 之后的会话和记忆矛盾时，以较新的为准。
- 拿不准是否还成立时选 keep 或 revise，并把 certainty 标为 unconfirmed，不要直接 retire。
- kind 不对的改 kind：产品需求和设计决定从 user 改为 history 或 works；已经实现、写进代码或文档的，或者后来被推翻的，retire。
- 和“用户删除或归档过的记忆”是同一类内容的，retire，reason 写明和哪条同类。
- 每条附有 agent 用到它的次数（按消息补充、被搜到、被展开）。没被用到过不等于没用，有的事很久才遇到一次；但如果它只针对很窄、多半不会再遇到的一次性情况，或者内容别处已经写过，就 retire。用得上的场景写得太窄或太宽，导致该给的时候没给、不该给的时候给了，就改 when。
- 带“agent 报告”的记忆，是有 agent 在用它时发现和现场不符。报告是线索，不是证据：会话摘要能证实时 revise 或 retire；证实不了时至少把 certainty 标为 unconfirmed，并在 reason 里说明。
- evidence 的 quote 逐字摘自所引用的输入；origin 规则与写入时相同：证据是用户原话且没有超出原话的意思为 explicit，否则为 inferred。

只输出 JSON：
{"ops":[
 {"op":"keep","id":"M1"},
 {"op":"revise","id":"M2","kind":"practice","certainty":"confirmed","title":"...","content":"规则：...\n依据：...","reason":"...","evidence":[{"input":"D1","quote":"..."}]},
 {"op":"revise","id":"M3","kind":"environment","certainty":"unconfirmed","reason":"..."},
 {"op":"revise","id":"M5","aliases":["...","..."],"when":"...","reason":"补别名和用途"},
 {"op":"retire","id":"M4","reason":"..."}
]}
"""

COMPACT_PROMPT = MEMORY_AGENT_MARK + """
下面是同一范围（{scope}）里的记忆。找出说的是同一件事、可以合并的条目：
- 只合并确实重复、或描述同一事实的条目；相关但不同的事不要合并，也不要概括成一条。
- 合并后的内容必须保留各条的全部具体信息。
- 每组给 reason，一句话说明为什么它们说的是同一件事，会展示给用户看。
- 没有可合并的就输出空列表。

只输出 JSON：{"merges":[{"ids":["M1","M4"],"title":"...","content":"...","reason":"..."}]}
"""

ROLLUP_PROMPT = MEMORY_AGENT_MARK + """
把下面 {project} 在 {period} 的工作记录汇总成一段中文工作日志，5–15 行：做了哪些事、结果如何、重要决定、还没完成的事。只依据记录，不推测。

只输出 JSON：{"summary":"..."}
"""


def stage_prompt(cfg: dict, stage: str, base: str) -> str:
    """Keep the output contract and recursion marker while adding user preferences."""
    extra = cfg.get(stage + "_instructions", "").strip()
    if not extra:
        return base
    return base + "\n## 用户补充要求\n" + extra + "\n\n继续遵守上述 JSON 输出结构、证据和隐私规则。仅处理下方提供的输入，不调用工具。\n"


# ---- context building -------------------------------------------------------------

def event_line(e) -> str:
    if e["kind"] == "tool_call":
        return f"  → {e['body']}"
    if e["kind"] == "tool_error":
        return f"  ✗ {e['body']}"
    return f"[{(e['ts'] or '')[:16].replace('T', ' ')}] {e['role']}: {e['body']}"


def tool_run(run) -> tuple[int, str, str]:
    label = f"  → {len(run)} 次工具调用：" if len(run) > 1 else "  → "
    return run[-1][0], label + clip("; ".join(body for _, body, _ in run), TOOL_RUN_CHARS), run[-1][2]


def context_units(rows):
    """Yield (last_seq, text, ts) per record; a run of consecutive tool calls becomes one capped line."""
    run = []
    for seq, group in itertools.groupby(rows, key=lambda r: r["seq"]):
        group = list(group)
        if all(r["kind"] == "tool_call" for r in group):
            run += [(seq, r["body"], r["ts"]) for r in group]
            continue
        if run:
            yield tool_run(run)
            run = []
        yield seq, "\n".join(event_line(r) for r in group), group[-1]["ts"]
    if run:
        yield tool_run(run)


def start_batch(c, kind, trigger) -> int:
    bid = c.execute("INSERT INTO batches(kind, trigger, started_at, status) VALUES(?,?,?,'running')", (kind, trigger, now_iso())).lastrowid
    c.commit()
    return bid


def record_trace(c, bid, stats=None, **data):
    """What a batch worked on and what became of each op, for diagnose.py; results leave the stats."""
    if stats is not None and "results" in stats:
        data["results"] = stats.pop("results")
    c.execute("UPDATE batches SET trace=? WHERE id=?", (json.dumps(data, ensure_ascii=False), bid))


def prompt_version(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:10]


def ask(c, bid, command, prompt, timeout) -> dict:
    """Run the agent and keep its parsed answer on the batch, so a run can be checked afterwards."""
    result = run_agent(command, prompt, timeout)
    c.execute("UPDATE batches SET output=? WHERE id=?", (clip(json.dumps(result, ensure_ascii=False), BATCH_OUTPUT_CHARS), bid))
    return result


def finish_batch(c, bid, status, stats=None, error=None):
    c.execute("UPDATE batches SET finished_at=?, status=?, stats=?, error=? WHERE id=?",
              (now_iso(), status, json.dumps(stats or {}, ensure_ascii=False), error, bid))
    c.commit()


def in_batch(c, kind, trigger, work):
    """Run work(batch_id) in one transaction; a failure rolls everything back and is recorded."""
    bid = start_batch(c, kind, trigger)
    tracking = JOB["running"] and threading.current_thread().ident == JOB.get("thread_id")
    if tracking:
        JOB["batch_started_at"] = now_iso()
    try:
        stats = work(bid)
        finish_batch(c, bid, "ok", stats)
        if tracking:
            JOB["batch_counts"] = {**JOB["batch_counts"], kind: JOB["batch_counts"].get(kind, 0) + 1}
        return stats
    except Exception as e:
        c.rollback()
        finish_batch(c, bid, "error", error=str(e)[:2000])
        raise
    finally:
        if tracking:
            JOB["batch_started_at"] = None


def last_ok(c, kind):
    row = c.execute("SELECT MAX(finished_at) FROM batches WHERE kind=? AND status='ok'", (kind,)).fetchone()
    return row[0]


# ---- 1. session digests -------------------------------------------------------------

def digest_candidates(c, cfg, now=None):
    """Sessions with undigested content that have gone idle, or that already hold a full chunk.
    Returns (eligible, waiting) where waiting counts sessions still in progress."""
    p, now = cfg["pipeline"], now or now_iso()
    idle_before = mem.iso_days_before(now, p["digest_idle_minutes"] / 1440)
    rows = c.execute("""SELECT s.*,
          (SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.role='user' AND e.kind='message') AS user_msgs,
          (SELECT COALESCE(SUM(LENGTH(body)), 0) FROM events e WHERE e.session_id=s.id AND e.seq > s.digested_seq) AS pending_chars
        FROM sessions s WHERE s.last_seq > s.digested_seq AND COALESCE(s.updated_at, '') >= ? ORDER BY s.updated_at""",
                     (since_cutoff(cfg),)).fetchall()
    eligible, waiting = [], 0
    for s in rows:
        if s["user_msgs"] < p["digest_min_user_messages"]:
            continue
        if (s["updated_at"] or "") <= idle_before or s["pending_chars"] >= p["digest_context_chars"]:
            eligible.append(s)
        else:
            waiting += 1
    return eligible, waiting


def build_digest_batch(c, sessions, budget):
    picked, blocks, room = [], [], budget
    for s in sessions:
        rows = c.execute("SELECT seq, ts, role, kind, body FROM events WHERE session_id=? AND seq>? ORDER BY seq, sub",
                         (s["id"], s["digested_seq"])).fetchall()
        if not rows:
            continue
        alias = f"S{len(picked) + 1}"
        touched = [p for p in projects_touched(c, s["id"], rows[0]["seq"], rows[-1]["seq"]) if p != s["project"]]
        head = f"### {alias} · {s['source']} · project={s['project'] or '-'}" + (f" · 涉及：{'、'.join(touched)}" if touched else "")
        if s["digested_seq"] >= 0:
            prev = c.execute("SELECT body FROM digests WHERE session_id=? ORDER BY to_seq DESC LIMIT 1", (s["id"],)).fetchone()
            head += " · 接续" + (f"\n前文摘要：\n{clip(prev['body'], PREVIOUS_DIGEST_CHARS)}\n新内容：" if prev else "")
        room -= len(head) + 2
        lines, last, ts_end = [], None, ""
        for seq, text, ts in context_units(rows):
            if len(text) + 1 > room:
                if not picked and not lines:  # one oversized record: send what fits
                    lines.append(text[:max(room, 0)])
                    last, ts_end = seq, ts
                break
            lines.append(text)
            room -= len(text) + 1
            last, ts_end = seq, ts
        if not lines:
            break
        picked.append({"alias": alias, "session": s, "from_seq": rows[0]["seq"], "to_seq": last, "touched": touched,
                       "ts_start": rows[0]["ts"], "ts_end": ts_end or s["updated_at"]})
        blocks.append(head + "\n" + "\n".join(lines))
        if room <= 0:
            break
    return picked, blocks


def digest_projects(c, s, touched, claimed) -> list[str]:
    """The project a digest is filed under, first, then the others it touched. The model's choice
    stands only if the session worked there, it is a folder under the launch directory, or it is a known project."""
    allowed = [p for p in dict.fromkeys([s["project"], *touched]) if p]
    name = str(claimed or "").strip().removeprefix("project:").strip()
    if name and name not in allowed:
        child = Path(s["cwd"] or "") / name
        if s["cwd"] and "/" not in name and name not in (".", "..") and child.is_dir():
            name = project_name(str(child))
        elif not c.execute("SELECT 1 FROM sessions WHERE project=? UNION SELECT 1 FROM digests WHERE project=?", (name, name)).fetchone():
            name = ""
    if not name:
        return allowed
    return [name, *(p for p in allowed if p != name)]


def digest_step(cfg, trigger) -> dict | None:
    c = conn()
    try:
        candidates, _ = digest_candidates(c, cfg)
        picked, blocks = build_digest_batch(c, candidates, cfg["pipeline"]["digest_context_chars"])
        if not picked:
            return None

        def work(bid):
            base = stage_prompt(cfg, "digest", DIGEST_PROMPT)
            result = ask(c, bid, cfg["digest_agent_command"] or cfg["memory_agent_command"], base + "\n" + "\n\n".join(blocks),
                               cfg["memory_agent_timeout_seconds"])
            answers = {str(d.get("session")): d for d in result.get("digests") or [] if isinstance(d, dict)}
            done = skipped = 0
            sessions = {p["alias"]: {"session": p["session"]["id"], "from_seq": p["from_seq"], "to_seq": p["to_seq"]} for p in picked}
            for p in picked:
                d, s = answers.get(p["alias"]) or {}, p["session"]
                body = str(d.get("digest") or "").strip()
                if d.get("skip") is True and not body:
                    c.execute("UPDATE sessions SET digested_seq=? WHERE id=?", (p["to_seq"], s["id"]))
                    sessions[p["alias"]]["outcome"] = "skip"
                    skipped += 1
                    continue
                if not body:
                    sessions[p["alias"]]["outcome"] = "missing"
                    continue
                projects = digest_projects(c, s, p["touched"], d.get("project"))
                c.execute("""INSERT INTO digests(session_id, project, projects, from_seq, to_seq, ts_start, ts_end, body, batch_id, created_at)
                             VALUES(?,?,?,?,?,?,?,?,?,?)""",
                          (s["id"], projects[0] if projects else s["project"], json.dumps(projects, ensure_ascii=False), p["from_seq"],
                           p["to_seq"], p["ts_start"], p["ts_end"], redact(clip(body, 4000)), bid, now_iso()))
                sessions[p["alias"]].update(outcome="digest", digest=c.execute("SELECT last_insert_rowid()").fetchone()[0])
                c.execute("UPDATE sessions SET digested_seq=? WHERE id=?", (p["to_seq"], s["id"]))
                done += 1
            record_trace(c, bid, inputs=sessions, prompt=prompt_version(base))
            return {"sessions": len(picked), "digests": done, "skipped": skipped}

        return in_batch(c, "digest", trigger, work)
    finally:
        c.close()


def redigest(c, cfg) -> dict:
    """Drop the digests of sessions within summarize_since_days so they are written again under the
    current prompt. Memories keep their evidence, which points at session lines, not at digests."""
    ids = [r[0] for r in c.execute("SELECT id FROM sessions WHERE COALESCE(updated_at, '') >= ?", (since_cutoff(cfg),))]
    marks = ",".join("?" * len(ids))
    dropped = c.execute(f"DELETE FROM digests WHERE session_id IN ({marks})", ids).rowcount if ids else 0
    if ids:
        c.execute(f"UPDATE sessions SET digested_seq=-1 WHERE id IN ({marks})", ids)
    return {"sessions": len(ids), "digests": dropped}


# ---- 2. consolidation ------------------------------------------------------------------

def pending_inputs(c) -> list[dict]:
    """Unconsumed digests, oldest first. Other agents' own memories are shown in the UI, not consolidated."""
    items = [digest_item(d) for d in c.execute("SELECT d.*, s.source FROM digests d LEFT JOIN sessions s ON s.id=d.session_id WHERE d.consumed_at IS NULL")]
    items.sort(key=lambda i: i["observed_at"] or "")
    return items


def digest_item(d) -> dict:
    """A digest as consolidation sees it: header line, text and projects."""
    projects = [p for p in dict.fromkeys([d["project"], *json.loads(d["projects"] or "[]")]) if p]  # project wins after a rename
    also = f" · 涉及：{'、'.join(projects[1:])}" if len(projects) > 1 else ""
    return {"type": "digest", "row": d, "observed_at": d["ts_end"] or d["created_at"], "projects": projects,
            "header": f"会话摘要 · {d['source'] or '-'} · project={d['project'] or '-'}{also} · {(d['ts_end'] or '')[:10]}",
            "text": d["body"]}


def consolidate_prompt(c, cfg, blocks, scopes, projects, mem_text, instructions=None) -> tuple[str, str]:
    """(base, full prompt). instructions replaces the configured extra instructions, to try a rule before saving it."""
    stage_cfg = cfg if instructions is None else {**cfg, "consolidate_instructions": instructions}
    base = stage_prompt(stage_cfg, "consolidate", CONSOLIDATE_PROMPT.replace("{kinds}", kind_list(cfg), 1))
    prompt = (base
              + "\n## 已有记忆\n" + mem_text + "\n\n## 用户删除或归档过的记忆\n" + REJECTED_NOTE + rejected_context(c, scopes)
              + "\n\n## 已有说明文件\n" + instruction_context(c, cfg, projects)
              + "\n\n## 输入\n" + "\n\n".join(blocks))
    return base, prompt


def user_text(c, session_id, from_seq, to_seq) -> str:
    """What the user actually typed in a digested range, to check quotes claimed as theirs."""
    return "\n".join(r[0] for r in c.execute("SELECT body FROM events WHERE session_id=? AND role='user' AND kind='message' AND seq BETWEEN ? AND ?",
                                                (session_id, from_seq, to_seq)))


def kind_list(cfg) -> str:
    """Built-in kinds with what they hold, then any custom kind from the policy table."""
    kinds = [k for k in cfg["memory_policies"] if k != "default"]
    return "\n".join(f"- {k}：{KIND_GUIDE.get(k, '自定义类型')}" for k in kinds)


def instruction_context(c, cfg, projects) -> str:
    """Global instruction files first, then those of the batch's projects, within INSTRUCTION_CONTEXT_CHARS."""
    out, used = [], 0
    for d in instruction_docs(c, cfg, projects, INSTRUCTION_FILE_CHARS):
        block = f"### {d['path']}（{'全局' if d['scope'] == 'global' else '项目 ' + d['scope']}）\n{d['text']}"
        if used + len(block) > INSTRUCTION_CONTEXT_CHARS:
            continue  # a smaller file further down may still fit
        out.append(block)
        used += len(block) + 2
    return "\n\n".join(out) or "（无）"


def rejected_context(c, scopes) -> str:
    rows = mem.rejected_by_user(c, scopes)
    return "\n".join(f"- [{r['kind']}] {r['scope']} · {r['title']}：{clip(r['content'] or '', 200)}（{r['how']}于 {(r['deleted_at'] or '')[:10]}）"
                     for r in rows) or "（无）"


REJECTED_NOTE = "用户亲手删掉或归档的记忆，说明这类内容不该记，或者已经不成立。\n"


def memory_context(c, cfg, scopes):
    """Live memories in the given scopes, labelled M1..Mn, within MEMORY_CONTEXT_CHARS."""
    aliases, lines, used = {}, [], 0
    marks = ",".join("?" * len(scopes))
    for m in c.execute(f"SELECT * FROM memories WHERE status IN ('active','stale') AND scope IN ({marks}) ORDER BY pinned DESC, last_confirmed_at DESC",
                       tuple(scopes)):
        alias = f"M{len(aliases) + 1}"
        notes = [f"{mem.source_count(c, m['id'])} 个来源", f"最近确认 {(m['last_confirmed_at'] or '')[:10]}"]
        notes += [label for flag, label in ((m["status"] == "stale", "已过期"), (m["pinned"], "已固定"), (m["origin"] == "explicit", "用户明确表达"),
                                            (m["certainty"] == "unconfirmed", "未验证"), (m["certainty"] == "confirmed", "已验证"))
                  if flag]
        notes += [f"用途：{m['applies']}"] if m["applies"] else []
        line = f"{alias} [{m['kind']}] {m['scope']} · {m['title']}：{clip(m['content'], 500)}（{'，'.join(notes)}）"
        if used + len(line) > MEMORY_CONTEXT_CHARS:
            break
        aliases[alias] = m["id"]
        lines.append(line)
        used += len(line) + 1
    return aliases, "\n".join(lines) or "（暂无）"


def consolidate_step(cfg, trigger) -> dict | None:
    c = conn()
    try:
        items = pending_inputs(c)
        if not items:
            return None
        picked, blocks, inputs, room = [], [], {}, cfg["pipeline"]["consolidate_context_chars"]
        for it in items:
            block_len = len(it["header"]) + len(it["text"]) + 10
            if picked and (block_len > room or len(picked) >= cfg["pipeline"]["consolidate_max_inputs"]):
                break
            alias = f"D{len(picked) + 1}"
            row = it["row"]
            inputs[alias] = {"source_kind": "session", "ref": row["session_id"], "from_seq": row["from_seq"], "to_seq": row["to_seq"],
                             "text": it["text"], "observed_at": it["observed_at"], "projects": it["projects"],
                             "user_text": user_text(c, row["session_id"], row["from_seq"], row["to_seq"])}
            blocks.append(f"### {alias} · {it['header']}\n{it['text']}")
            picked.append(it)
            room -= block_len
        scopes = {"global"} | {f"project:{p}" for it in picked for p in it["projects"]}
        mem_aliases, mem_text = memory_context(c, cfg, sorted(scopes))
        base, prompt = consolidate_prompt(c, cfg, blocks, scopes, {p for it in picked for p in it["projects"]}, mem_text)

        def work(bid):
            result = ask(c, bid, cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
            stats = mem.apply_ops(c, cfg, result.get("ops"), inputs, mem_aliases, bid)
            now = now_iso()
            for it in picked:
                c.execute("UPDATE digests SET consumed_at=?, consumed_batch=? WHERE id=?", (now, bid, it["row"]["id"]))
            record_trace(c, bid, stats, inputs={f"D{i + 1}": {"digest": it["row"]["id"]} for i, it in enumerate(picked)},
                         memories=mem_aliases, prompt=prompt_version(base))
            stats["demoted"] = mem.enforce_caps(c, cfg, bid)
            stats["inputs"] = len(picked)
            return stats

        return in_batch(c, "consolidate", trigger, work)
    finally:
        c.close()


def should_consolidate(c, cfg, trigger) -> bool:
    n = len(pending_inputs(c))
    if not n:
        return False
    if trigger != "auto" or n >= cfg["pipeline"]["consolidate_min_inputs"]:
        return True
    last = last_ok(c, "consolidate")
    return not last or mem.days_between(last, now_iso()) * 24 >= cfg["pipeline"]["consolidate_interval_hours"]


# ---- 3. review ---------------------------------------------------------------------------

def review_due(c, cfg, now=None) -> list:
    """Live, unpinned memories an agent reported as wrong since their last review, or whose kind's
    review_after_days has passed; reported ones first, then never-reviewed, then the longest unreviewed."""
    now = now or now_iso()
    flagged = mem.flagged_ids(c)
    due = [m for m in c.execute("SELECT * FROM memories WHERE status IN ('active','stale') AND pinned=0")
           if m["id"] in flagged or not m["reviewed_at"] or mem.days_between(m["reviewed_at"], now) >= mem.policy(cfg, m["kind"])["review_after_days"]]
    return sorted(due, key=lambda m: (m["id"] not in flagged, m["reviewed_at"] or "", m["scope"]))


def should_review(c, cfg, trigger) -> bool:
    if not review_due(c, cfg):
        return False
    if trigger != "auto":
        return True
    last = last_ok(c, "review")
    return not last or mem.days_between(last, now_iso()) * 24 >= cfg["pipeline"]["review_interval_hours"]


def overlapping_digests(c, ref, from_seq, to_seq):
    return c.execute("SELECT d.*, s.source FROM digests d LEFT JOIN sessions s ON s.id=d.session_id WHERE d.session_id=? AND d.from_seq<=? AND d.to_seq>=?",
                     (ref, to_seq, from_seq)).fetchall()


def usage_note(c, m) -> str:
    """How agents used it, for the reviewer: briefs give everything, so only the other ways count."""
    rows = dict(c.execute(f"SELECT op, COUNT(*) FROM recalls WHERE memory_id=? AND op IN ({','.join('?' * len(mem.USED_OPS))}) GROUP BY op",
                          (m["id"], *mem.USED_OPS)).fetchall())
    if mem.every_session(m):
        return "每次进简报"
    days = mem.days_between(m["created_at"], now_iso())
    used = "、".join(f"{label} {rows[op]} 次" for op, label in (("prompt", "按消息补充"), ("search", "被搜到"), ("show", "被展开")) if rows.get(op))
    return f"写入 {days:.0f} 天来" + (used or "没被用到过")


def build_review_batch(c, cfg, memories):
    """Memory lines with their evidence, plus the digests behind that evidence and the later digests
    of the same projects (newest first), within REVIEW_CONTEXT_CHARS."""
    inputs, blocks, room, digest_alias = {}, [], REVIEW_CONTEXT_CHARS, {}

    def add_digest(d) -> str | None:
        nonlocal room
        if d["id"] in digest_alias:
            return digest_alias[d["id"]]
        projects = [p for p in dict.fromkeys([d["project"], *json.loads(d["projects"] or "[]")]) if p]
        block = f"### D{len(inputs) + 1} · 会话摘要 · {d['source'] or '-'} · project={d['project'] or '-'} · {(d['ts_end'] or '')[:10]}\n{d['body']}"
        if len(block) > room:
            return None
        alias = f"D{len(inputs) + 1}"
        room -= len(block) + 2
        digest_alias[d["id"]] = alias
        inputs[alias] = {"source_kind": "session", "ref": d["session_id"], "from_seq": d["from_seq"], "to_seq": d["to_seq"], "digest": d["id"],
                         "text": d["body"], "observed_at": d["ts_end"] or d["created_at"], "projects": projects,
                         "user_text": user_text(c, d["session_id"], d["from_seq"], d["to_seq"])}
        blocks.append(block)
        return alias

    aliases, lines = {}, []
    for m in memories:
        alias = f"M{len(aliases) + 1}"
        aliases[alias] = m["id"]
        notes = [f"最近确认 {(m['last_confirmed_at'] or '')[:10]}", "用户明确表达" if m["origin"] == "explicit" else "推断"]
        notes += [{"confirmed": "已验证", "unconfirmed": "未验证"}[m["certainty"]]] if m["certainty"] else []
        notes += ["已过期"] if m["status"] == "stale" else []
        notes += [f"别名：{'、'.join(mem.aliases_of(m))}" if mem.aliases_of(m) else "缺别名"]
        notes += [f"用途：{m['applies']}" if m["applies"] else "缺用途"]
        notes += [usage_note(c, m)]
        lines.append(f"{alias} [{m['kind']}] {m['scope']} · {m['title']}：{m['content']}（{'，'.join(notes)}）")
        for f in c.execute("SELECT * FROM recalls WHERE op='flag' AND memory_id=? AND at>=? ORDER BY at", (m["id"], m["reviewed_at"] or "")):
            lines.append(f"  agent 报告（{(f['at'] or '')[:10]} {f['agent'] or '-'}，用这条记忆时发现）：{clip(f['query'], 300)}")
        for e in c.execute("SELECT * FROM evidence WHERE memory_id=? ORDER BY observed_at", (m["id"],)).fetchall():
            where = ""
            if e["source_kind"] == "session":
                where = "、".join(a for d in overlapping_digests(c, e["ref"], e["from_seq"], e["to_seq"]) if (a := add_digest(d)))
            lines.append(f"  证据：「{clip(e['quote'], 200)}」" + (f"（{where}）" if where else "（来源摘要已不在）" if e["source_kind"] == "session" else "（来自 agent 自带记忆）"))
    projects = {m["scope"][8:] for m in memories if m["scope"].startswith("project:")}
    since = min((m["last_confirmed_at"] or m["created_at"] or "") for m in memories)
    later = c.execute("SELECT d.*, s.source FROM digests d LEFT JOIN sessions s ON s.id=d.session_id WHERE COALESCE(d.ts_end, d.created_at) > ? ORDER BY COALESCE(d.ts_end, d.created_at) DESC",
                      (since,)).fetchall()
    has_global = any(m["scope"] == "global" for m in memories)
    for d in later:
        touched = {d["project"], *json.loads(d["projects"] or "[]")}
        if has_global or touched & projects:
            add_digest(d)
    return aliases, "\n".join(lines), inputs, blocks, projects


def review_step(cfg, trigger, scope=None) -> dict | None:
    """Re-check one batch of due memories against their evidence and later sessions. With a scope,
    its live unpinned memories are reviewed whether due or not, least recently reviewed first (manage.py review)."""
    c = conn()
    try:
        if scope:
            due = c.execute("SELECT * FROM memories WHERE status IN ('active','stale') AND pinned=0 AND scope=? ORDER BY COALESCE(reviewed_at,'')",
                            (scope,)).fetchall()[:REVIEW_ITEMS]
        else:
            due = review_due(c, cfg)[:REVIEW_ITEMS]
        if not due:
            return None
        aliases, mem_text, inputs, blocks, projects = build_review_batch(c, cfg, due)
        base = stage_prompt(cfg, "review", REVIEW_PROMPT.replace("{kinds}", kind_list(cfg), 1))
        prompt = (base
                  + "\n## 要复查的记忆\n" + mem_text
                  + "\n\n## 用户删除或归档过的记忆\n" + REJECTED_NOTE + rejected_context(c, {"global"} | {f"project:{p}" for p in projects})
                  + "\n\n## 已有说明文件\n" + instruction_context(c, cfg, projects)
                  + "\n\n## 会话摘要\n" + ("\n\n".join(blocks) or "（无）"))

        def work(bid):
            result = ask(c, bid, cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
            stats = mem.apply_review(c, cfg, result.get("ops"), inputs, aliases, bid)
            stats["reviewed"] = len(aliases)
            record_trace(c, bid, stats, inputs={a: {"digest": v["digest"]} for a, v in inputs.items()}, memories=aliases, prompt=prompt_version(base))
            return stats

        return in_batch(c, "review", trigger, work)
    finally:
        c.close()


ALIAS_PROMPT = MEMORY_AGENT_MARK + """
下面是这台机器上各个 agent 共用的长期记忆。给每条补上：
- aliases：3–6 个别名，是以后用户或 agent 真会打出来、但标题和内容里没有的具体说法，例如缩写、英文名、命令名、报错里的词、口头叫法（“小红书”配“xhs”“RedNote”，“压缩”配“上下文满了”“compact”）。不要写抽象的概括（如“外置大脑”“工作流优化”），没人会用这种词去找。
- when：什么情况下用得上，写成具体场景，例如“操作小红书 App 时”“在宿主上经 SSH 跑命令时”“给常驻挑派活的 provider 时”。只有不管做什么任务都该知道的（沟通语言、时区、对所有 agent 的通用要求、某个项目是什么）写“每次”；写了“每次”的会在每个会话开头注入，所以拿不准就写场景。
已经有的那一项可以不给。不要改记忆本身。

只输出 JSON：{"tags":{"M1":{"aliases":["...","..."],"when":"..."},"M2":{"when":"每次"}}}
"""


def alias_step(cfg, limit=60) -> dict:
    """Give aliases and `when` to live memories missing either; one call. Neither changes what a memory says."""
    c = conn()
    try:
        rows = c.execute("""SELECT * FROM memories WHERE status IN ('active','stale') AND (COALESCE(aliases,'') IN ('','[]') OR COALESCE(applies,'')='')
                            ORDER BY last_confirmed_at DESC LIMIT ?""", (limit,)).fetchall()
        if not rows:
            return {"tagged": 0}
        aliases = {f"M{i + 1}": m for i, m in enumerate(rows)}
        prompt = ALIAS_PROMPT + "\n" + "\n".join(
            f"{a} [{m['kind']}] {m['scope']} · {m['title']}：{m['content']}"
            + "".join(f"（已有{label}：{v}）" for label, v in (("别名", "、".join(mem.aliases_of(m))), ("用途", m["applies"])) if v)
            for a, m in aliases.items())

        def work(bid):
            result = ask(c, bid, cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
            done = 0
            for a, tags in (result.get("tags") or {}).items():
                m = aliases.get(str(a))
                if not m or not isinstance(tags, dict):
                    continue
                fields = {}
                if (names := mem.clean_aliases(tags.get("aliases"))) and not mem.aliases_of(m):
                    fields["aliases"] = json.dumps(names, ensure_ascii=False)
                if (when := mem.clean_applies(tags.get("when"))) and not m["applies"]:
                    fields["applies"] = when
                if fields:
                    mem.update_memory(c, m["id"], "model", "aliases", bid, note="补别名和用途", **fields)
                    done += 1
            return {"tagged": done, "asked": len(rows)}

        return in_batch(c, "aliases", "manual", work)
    finally:
        c.close()


# ---- 4. compaction -----------------------------------------------------------------------

def compact_scopes(c, cfg) -> tuple[list[str], bool]:
    """Scopes to compact: any over its cap, plus all sizeable scopes when the weekly pass is due."""
    p = cfg["pipeline"]
    last = last_ok(c, "compact")
    weekly = not last or mem.days_between(last, now_iso()) >= p["compact_interval_days"]
    scopes = set()
    for g in c.execute("SELECT scope, kind, COUNT(*) AS n FROM memories WHERE status IN ('active','stale') GROUP BY scope, kind"):
        if g["n"] > mem.policy(cfg, g["kind"])["max_per_scope"] or (weekly and g["n"] >= p["compact_min_items"]):
            scopes.add(g["scope"])
    return sorted(scopes), weekly


def compact_step(cfg, trigger) -> dict | None:
    """One batch per scope, so no transaction stays open across model calls."""
    c = conn()
    try:
        scopes, weekly = compact_scopes(c, cfg)
        if not scopes and not weekly:
            return None
        totals = {"scopes": len(scopes), "merged": 0, "rejected": []}
        if not scopes:  # record the weekly pass so it is not re-checked every run
            in_batch(c, "compact", trigger, lambda bid: dict(totals))
        for scope in scopes:
            aliases, lines, used = {}, [], 0
            for m in c.execute("SELECT * FROM memories WHERE scope=? AND status IN ('active','stale') ORDER BY last_confirmed_at DESC", (scope,)):
                alias = f"M{len(aliases) + 1}"
                line = f"{alias} [{m['kind']}] {m['title']}：{m['content']}"
                if used + len(line) > COMPACT_CONTEXT_CHARS:
                    break
                aliases[alias] = m["id"]
                lines.append(line)
                used += len(line) + 1
            if len(aliases) < 2:
                continue
            prompt = stage_prompt(cfg, "compact", COMPACT_PROMPT.replace("{scope}", scope)) + "\n" + "\n".join(lines)

            def work(bid):
                result = ask(c, bid, cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
                r = mem.apply_merges(c, scope, result.get("merges"), aliases, bid)
                r["demoted"] = mem.enforce_caps(c, cfg, bid)
                return r

            r = in_batch(c, "compact", trigger, work)
            totals["merged"] += r["merged"]
            totals["rejected"] += [f"{scope} {x}" for x in r["rejected"]]
        return totals
    finally:
        c.close()


# ---- 5. rollups ----------------------------------------------------------------------------

def week_start(ts: str) -> str:
    d = mem.parse_ts(ts)
    return (d - timedelta(days=d.weekday())).date().isoformat() if d else ""


def due_rollups(c, cfg, now=None) -> list[dict]:
    """Weekly rollups for finished weeks older than rollup_weekly_after_days; monthly ones from
    weekly rollups once the month is older than rollup_monthly_after_days."""
    p, now = cfg["pipeline"], now or now_iso()
    weekly_cutoff = mem.iso_days_before(now, p["rollup_weekly_after_days"])[:10]
    monthly_cutoff = mem.iso_days_before(now, p["rollup_monthly_after_days"])[:10]
    have = {(r["period"], r["period_start"], r["project"]) for r in c.execute("SELECT period, period_start, project FROM rollups")}
    groups = {}
    for d in c.execute("SELECT * FROM digests WHERE ts_end IS NOT NULL AND ts_end != '' ORDER BY ts_end"):
        start = week_start(d["ts_end"])
        end = (mem.parse_ts(start + "T00:00:00Z") + timedelta(days=7)).date().isoformat() if start else ""
        if start and end <= weekly_cutoff and ("week", start, d["project"] or "") not in have:
            groups.setdefault(("week", start, d["project"] or ""), []).append(d)
    for r in c.execute("SELECT * FROM rollups WHERE period='week' ORDER BY period_start"):
        month = r["period_start"][:7]
        y, m = int(month[:4]), int(month[5:])
        month_end = f"{y + m // 12:04d}-{m % 12 + 1:02d}-01"
        if month_end <= monthly_cutoff and ("month", month + "-01", r["project"]) not in have:
            groups.setdefault(("month", month + "-01", r["project"]), []).append(r)
    return [{"period": k[0], "period_start": k[1], "project": k[2], "rows": v} for k, v in groups.items()]


def rollup_step(cfg, trigger) -> dict | None:
    c = conn()
    try:
        due = due_rollups(c, cfg)[:ROLLUPS_PER_RUN]
        for g in due:
            if g["period"] == "week":
                text = "\n\n".join(f"[{(d['ts_end'] or '')[:10]}]\n{d['body']}" for d in g["rows"])
                sessions = sorted({d["session_id"] for d in g["rows"]})
                label = f"{g['period_start']} 这一周"
            else:
                text = "\n\n".join(f"[{r['period_start']} 这一周]\n{r['body']}" for r in g["rows"])
                sessions = sorted({s for r in g["rows"] for s in json.loads(r["session_ids"] or "[]")})
                label = g["period_start"][:7]
            prompt = stage_prompt(cfg, "rollup", ROLLUP_PROMPT.replace("{project}", g["project"] or "未归属项目").replace("{period}", label)) + "\n" + text

            def work(bid, g=g, sessions=sessions, prompt=prompt):
                result = ask(c, bid, cfg["digest_agent_command"] or cfg["memory_agent_command"], prompt, cfg["memory_agent_timeout_seconds"])
                c.execute("INSERT OR REPLACE INTO rollups(period, period_start, project, body, session_ids, batch_id, created_at) VALUES(?,?,?,?,?,?,?)",
                          (g["period"], g["period_start"], g["project"], redact(clip(str(result.get("summary") or ""), 6000)),
                           json.dumps(sessions), bid, now_iso()))
                return {"period": g["period"], "period_start": g["period_start"], "project": g["project"]}

            in_batch(c, "rollup", trigger, work)
        return {"rollups": len(due)} if due else None
    finally:
        c.close()


# ---- the job ----------------------------------------------------------------------------------

JOB = {"running": False, "step": "", "trigger": None, "started_at": None, "finished_at": None, "result": None, "error": None,
       "completed_steps": [], "batch_counts": {}, "batch_started_at": None, "progress": None}
JOB_LOCK = threading.Lock()


def lifecycle() -> dict:
    c = conn()
    try:
        stats = mem.run_lifecycle(c, config())
        c.commit()
        return stats
    finally:
        c.close()


def has_pending_work(cfg=None, trigger="manual") -> bool:
    """Recheck eligibility even without new files: idle sessions and failed work can become due."""
    cfg = cfg or config()
    c = conn()
    try:
        eligible, _ = digest_candidates(c, cfg)
        requests = c.execute("SELECT COUNT(*) FROM remember_requests WHERE status='pending'").fetchone()[0]
        return bool(eligible or requests or (pending_inputs(c) and should_consolidate(c, cfg, trigger)) or should_review(c, cfg, trigger))
    finally:
        c.close()


def run_pipeline(trigger="manual") -> dict:
    """digest (until nothing is eligible) → consolidate (until inputs are used up) → review → compact → rollup."""
    if not JOB_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "记忆流水线已在运行"}
    JOB.update(running=True, step="lifecycle", trigger=trigger, started_at=now_iso(), finished_at=None, result=None, error=None,
               completed_steps=[], batch_counts={}, batch_started_at=None, progress=None,
               thread_id=threading.current_thread().ident)
    totals = {"digests": 0, "skipped_sessions": 0, "consolidations": 0, "ops": {}, "rejected": 0, "proposals": 0, "reviewed": 0,
              "review": {}, "merged": 0, "rollups": 0}
    def report():
        JOB["progress"] = {**totals, "ops": dict(totals["ops"]), "review": dict(totals["review"])}

    def advance(step):
        JOB["completed_steps"] = [*JOB["completed_steps"], JOB["step"]]
        JOB["step"] = step
        report()

    try:
        cfg = config()
        if not cfg["memory_agent_command"].strip():
            raise ValueError("请先在 Settings 配置 code agent command")
        if not has_pending_work(cfg, trigger):
            JOB["result"] = totals
            return {"ok": True, "skipped": True, "reason": "unchanged", **totals}
        totals["lifecycle"] = lifecycle()
        import remember  # noqa: PLC0415 - remember imports this module
        totals["remember_requests"] = remember.process_pending(cfg)  # left over, e.g. from before a restart
        advance("digest")
        while (r := digest_step(cfg, trigger)) and (r["digests"] or r["skipped"]):
            totals["digests"] += r["digests"]
            totals["skipped_sessions"] += r["skipped"]
            report()
        advance("consolidate")
        c = conn()
        try:
            due = should_consolidate(c, cfg, trigger)
        finally:
            c.close()
        while due and (r := consolidate_step(cfg, trigger)):
            totals["consolidations"] += 1
            for op in mem.OPS[:-1]:
                totals["ops"][op] = totals["ops"].get(op, 0) + r.get(op, 0)
            totals["rejected"] += len(r["rejected"])
            totals["proposals"] += r["proposals"]
            report()
        advance("review")
        c = conn()
        try:
            due = should_review(c, cfg, trigger)
        finally:
            c.close()
        for _ in range(REVIEW_BATCHES_PER_RUN if due else 0):
            if not (r := review_step(cfg, trigger)):
                break
            totals["reviewed"] += r["reviewed"]
            for k in ("kept", "revise", "retire"):
                totals["review"][k] = totals["review"].get(k, 0) + r[k]
            totals["rejected"] += len(r["rejected"])
            totals["proposals"] += r["proposals"]
            report()
        advance("compact")
        if r := compact_step(cfg, trigger):
            totals["merged"] = r["merged"]
        advance("rollup")
        if r := rollup_step(cfg, trigger):
            totals["rollups"] = r["rollups"]
        report()
        JOB["completed_steps"] = [*JOB["completed_steps"], JOB["step"]]
        JOB["result"] = totals
        return {"ok": True, **totals}
    except Exception as e:
        JOB["error"] = str(e)[:2000]
        return {"ok": False, "error": JOB["error"], **totals}
    finally:
        report()
        JOB.update(running=False, finished_at=now_iso(), batch_started_at=None)
        JOB_LOCK.release()


def start_pipeline(trigger="manual") -> bool:
    if JOB["running"]:
        return False
    threading.Thread(target=run_pipeline, args=(trigger,), daemon=True).start()
    return True
