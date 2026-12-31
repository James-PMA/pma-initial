"""任务卡与任务状态机（P2 的 E 部分）。

任务不是「又一种事件」，它有自己的状态与生命周期，因此单独建表（`tasks` / `task_events`），
但**来源仍然是一张事件卡**（`tasks.card_id`），这样「这句话是怎么变成任务的」永远可回溯。

三条不可放松的约束：
1. 状态机非法流转一律拒绝（不吞、不自动纠正），并写 audit；
2. `done` 需要验收记录（artifact 或 acceptance），否则只能停在 `in_progress`；
3. 任务敏感级取「源事件 + 涉及卡片」的最大级 —— 任务往往比原事件更接近真实意图。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import audit
from .config import CONFIG
from .sensitivity import LOCAL_ONLY, max_sensitivity, normalize

TASK_STATUSES = ("pending_confirm", "todo", "in_progress", "blocked", "done", "cancelled", "failed")

# 允许的流转。终态（done/cancelled）不可再变；failed 允许重试回 in_progress。
TRANSITIONS: dict[str, set[str]] = {
    "pending_confirm": {"todo", "cancelled"},
    "todo": {"in_progress", "blocked", "cancelled"},
    "in_progress": {"blocked", "done", "cancelled", "failed"},
    "blocked": {"in_progress", "cancelled", "failed"},
    "done": set(),
    "cancelled": set(),
    "failed": {"in_progress"},
}

# 记录类 event_type 不参与自动派生（D-139）。
# 这两类描述的是「长期有效的约定」与「已经发生的项目节点」，本身不表达「要去做某事」。
# 用词面猜它们是不是任务，等于按关键词猜意图：一段稍长的技术说明必然同时出现
# 「写」「脚本」「确认」，靠继续扩词表挡不住 —— 五条约定实测有 3 条过线。
# 需要在这两类下建任务时，显式改用 `task` 类型或走 pma_task_create。
#
# `project`（项目总卡）：总卡的 summary 必然同时出现「确认」「文档」
# 「状态」这类词，实测建第一张总卡时立刻派生出 `imperative:确认 + deliverable:文档`
# 的任务。总卡是索引，不是待办。
NON_TASK_EVENT_TYPES = ("preference", "project", "constraint",
                        # P9.3：状态与进度是**描述**，不是承诺。一条「63 个音频已产出」
                        # 里带「产出」「完成」这种词，会被任务信号误判成派活；
                        # 而它说的是已经发生的事。真正的待办要么写进 next_step，
                        # 要么单独建任务卡。
                        "status",
                        # 2026-11-07（D-167）：**`event` 也退出派生**。用户明确「把 event 排除」。
                        # 这是 D-162 留下的那个未闭合项的关闭：`event` 承接原 note，一直是
                        # 任务派生的主来源，代价是每写一张事件卡就多一张「任务：<同名>」——
                        # 11-07 一天归档了 3 张，库里还积着 9 张「任务：自律 · …」。
                        # 从此派生基本退役，真待办只有两条路：`POST /tasks`（或
                        # `pma_task_create`），或者 `scripts/dispatch.py open` 开单。
                        "event",
                        # 2026-11-07（D-163）：**对象性卡一律不派生任务**。
                        # 角色卡写「负责做、记、报」、技能卡写「先做什么再做什么」，
                        # 全是动词，靠文本信号必然被判成派活 —— 建一张角色卡就长一张
                        # 「任务：角色 · <助手名>（助手）」，这种卡没有任何在办信息。
                        # reference 同理（自律卡正文是教训，不是待办）；capability 是
                        # 「能干什么」，不是「要干什么」。
                        "actor", "skill", "method", "capability", "reference",
                        # 2026-11-07（D-166）：**已经是任务卡的，不许再派生一张任务卡**。
                        # `detect_task_signal` 对 event_type='task' 额外 +0.15 分，本意是
                        # 「说它是任务，那多半是任务」，结果写一张 task 卡会立刻多出一张
                        # 「任务：<同名>」，tasks 表出现两条指同一件事的待办。
                        # 派单要自己拿这张卡建 tasks 行（dispatch.py），不能被派生抢先。
                        "task",
                        # 2026-11-07（D-177）：**decision / correction 也退出派生**。
                        # D-167 声明「派生退役、待办只有两条路」时漏了这两种：
                        # 每写一张决策卡就多一张「任务：【决策 D-xx】」（今天连生 3 张），
                        # 纠正卡同样。决策是拍板记录，不是待办；纠正走更正流程。
                        # 派生还顺带从正文猜截止时间（「周五」这种字符串直接进
                        # due_time），待确认任务因此挂上没人认的过期截止——
                        # 这是 11-07 用户在看板上抓到的实锤。
                        "decision", "correction",
                        # 2026-11-07 类型改名（D-162）：旧名 project_record / convention /
                        # project_status / progress 换成 event / constraint / status。
                        # `event` 故意**不**进这张表：它承接原来的 note，而 note 一直是
                        # 任务派生的主来源，把它排除掉会让真待办不再成卡 —— 那是行为变更，
                        # 要单独拍板，混在改名里做等于悄悄改了产品逻辑。
                        )

# 任务信号（§E.17：祈使句 / 交付物 / 时间约束 / 明确委托）
IMPERATIVE = ("记得", "帮我", "请", "麻烦", "需要你", "安排", "准备", "提交", "发我", "给我",
              "整理", "写", "做", "改", "确认", "跟进", "联系", "约", "订", "补", "对齐",
              "拉个", "出个", "出一份", "跑一遍", "复盘", "完成", "回复", "修", "补齐")
DELIVERABLE = ("初稿", "方案", "报告", "文档", "清单", "表格", "PPT", "ppt", "邮件", "纪要",
               "预算", "合同", "原型", "排期", "报价", "用例", "脚本", "周报", "总结",
               "评估表", "对账", "材料", "说明")
# 单字祈使词会被更长的名词包含：「称呼约定」里的「约」、「做法说明」里的「做」。
# 命中的是那个单字，该否掉的却是复合词，所以先把复合词挖掉再判。
# 只收「几乎只作名词」的复合词：「修改」「改期」不挡，「修改方案」是真任务。
IMPERATIVE_BLOCKERS = {
    "约": ("约定", "大约", "约莫", "合约", "预约", "约束", "条约", "约占"),
    "做": ("做法", "做客", "做梦", "做饭", "做人", "做派"),
    "改": ("改天", "改日"),
    "写": ("写作", "写法", "写照"),
    "补": ("补充", "补贴", "补偿", "补丁"),
    "修": ("装修", "维修", "修理", "修建"),
    "订": ("订阅", "订正", "订书"),
}
# 祈使词紧跟在下列字后面时不是命令，是**叙述**：
#   被确认（被动，主语不是说话人）/ 不改、未联系（否定）/ 已确认、经确认（已完成）。
# 「待确认」不在此列 —— 那确实是个待办。词表只挡紧邻一个字，
# 不挡「虽然没想让张三整理」这种远距离否定：那句子本身就是命令，只是套了让步状语。
NEGATED_BEFORE = "不没未别勿被已经"
NEGATION_WORDS = ("无需", "不必", "不用", "尚未", "从未")
# 「（2026-11-01 确立）」里的日期是**记录时间**，不是截止时间。
# 只剔含元信息动词的括号，不碰「（2026-11-05 前提交）」这种真截止。
_META_PAREN = re.compile(
    r"[（(][^）)]*(?:确立|记录|创建|更新|录入|注明|备注|拟定|登记)[^）)]*[）)]")
# 「叫」单独一个字不能算委派：「叫什么」「叫我去开会」里它是疑问/转述。
# 改成「叫上」这种明确的指派说法，宁可少命中也不要误判任务。
DELEGATION = ("让", "叫上", "请", "安排", "转给", "委托")
# 词表按「具体 → 笼统」排，取**第一条命中**（不是最长命中）：
# 最长命中会把「下周一前」切成「周一前」，把「下」丢掉 —— 今天是周一时，
# 「下周一前」会被算成今天到期。所以「周前缀 + 周X + 前」必须先成一条一起匹配。
TIME_PATTERNS = (
    r"((下下周|下周|本周|这周)\s*[一二三四五六日天]\s*前?)",
    # 只认「时间词 + 前」这种真截止，不收裸的「前/之前/以前」：
    # 「之前提过的那个方案叫什么」里的「之前」是**回指**，不是期限。
    # 旧词表把回指当期限，导致回忆类问句被判成任务（实撞：score=0.62 误判 task）。
    r"((?:今天|明天|后天|本周|这周|下周|月底|月初|年底|周[一二三四五六日天])\s*前)",
    r"(今天|明天|后天|本周|这周|下周|下下周|本月|下月|月底|月初|年底)",
    r"(周[一二三四五六日天])",
    r"(\d{1,2}\s*月\s*\d{1,2}\s*[日号])",
    r"(\d{4}-\d{2}-\d{2})",
    r"(\d+\s*(天|小时|个工作日)内)",
)

# 「2026-11-02 16:20」是事情发生的**时刻**，「docs/baseline-2026-11-02.md」是文件名里的日期。
# 两者都不是期限：前者回答「什么时候发生的」，后者根本不是日期字段。
# 但「2026-11-05 14:00 前」带「前」，仍按截止算 —— 带时分不等于一定是记录时刻。
_MOMENT_AFTER = re.compile(r"^\s*\d{1,2}:\d{2}(?!\s*前)")
_IDENT_CHAR = re.compile(r"[A-Za-z0-9._/\\-]")


def _is_incidental_date(text: str, start: int, end: int) -> bool:
    """判断这个日期是不是「顺带出现的」，顺带的不算期限。"""
    if _MOMENT_AFTER.match(text[end:end + 10]):
        return True
    if start > 0 and _IDENT_CHAR.match(text[start - 1]):
        return True
    if end < len(text) and _IDENT_CHAR.match(text[end]):
        return True
    return False


class InvalidTransition(ValueError):
    def __init__(self, task_id: str, from_status: str, to_status: str):
        super().__init__(f"非法状态流转 {from_status} -> {to_status}")
        self.task_id = task_id
        self.from_status = from_status
        self.to_status = to_status


class TaskNotFound(LookupError):
    def __init__(self, task_id: str):
        super().__init__(task_id)
        self.task_id = task_id


@dataclass
class TaskSignal:
    score: float
    reasons: list[str] = field(default_factory=list)
    deliverable: str | None = None
    due_hint: str | None = None

    @property
    def is_task(self) -> bool:
        """分数达标，**且至少有一个非时间信号**。

        时间只说明「什么时候」，不说明「要不要做」。生日、归档日期、记录日期满地都是，
        凭一个日期就派生任务卡，任务列表会被噪声灌满（D-130）。
        现在纯时间最多 0.22，本来就过不了线；这条钉的是规则，不是当下的数字。
        """
        return self.score >= 0.5 and any(
            not reason.startswith("time:") for reason in self.reasons)

    def as_dict(self) -> dict:
        return {"score": round(self.score, 4), "reasons": self.reasons,
                "deliverable": self.deliverable, "due_hint": self.due_hint}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _strip_meta_parens(body: str) -> str:
    """去掉「（2026-11-01 确立）」这类**记录元信息**括号，留下正文。

    只处理含元信息动词的括号。括号里写「前提交」的那种照旧参与判定 ——
    真截止常被写在括号里，一刀切会把它们一起删掉。
    """
    return _META_PAREN.sub(" ", body)


def _is_negated_at(body: str, pos: int) -> bool:
    """命中的位置是不是「被否定 / 被动 / 已完成」的语境。

    只看紧邻的前一个汉字与两个常见双字否定词。远距离否定不处理：
    「虽然没让他们整理」整句仍是命令句，掐掉「整理」反而丢召回。
    """
    if pos > 0 and body[pos - 1] in NEGATED_BEFORE:
        return True
    return any(body[max(0, pos - len(word)):pos] == word for word in NEGATION_WORDS)


def _imperative_hit(body: str) -> str | None:
    """返回命中的祈使词；被复合名词包含、或被否定/被动语境包裹的单字不算命中。

    同时命中多个时返回最长的那个 —— 权重一样，但审计日志里指到「复盘」比指到「约」
    更能说明这句话为什么被判成任务。
    """
    best: str | None = None
    for word in IMPERATIVE:
        if word not in body:
            continue
        scoped = body
        if len(word) == 1:
            # 单字词才需要处理「被更长结构包含」：多字词本身就是词，不会误配。
            # `X得…` 是补语评价（「文档写得比较粗略」），不是祈使。
            scoped = body.replace(f"{word}得", " ")
            for blocker in IMPERATIVE_BLOCKERS.get(word, ()):
                scoped = scoped.replace(blocker, " ")
        # 出现多次时只要有一处不是否定语境就算命中：
        # 「不改敏感级」是否定，但「改完发我」是命令，不能因为第一处被否就整词放掉。
        hit = False
        start = 0
        while True:
            pos = scoped.find(word, start)
            if pos < 0:
                break
            if not _is_negated_at(scoped, pos):
                hit = True
                break
            start = pos + len(word)
        if not hit:
            continue
        if best is None or len(word) > len(best):
            best = word
    return best


def detect_task_signal(text: str, *, event_type: str | None = None, explicit: bool = False) -> TaskSignal:
    """规则型任务信号识别（不调模型）。

    为什么规则在前：路由/抽取要能在云端不可用时降级，而降级后仍必须给出可解释的判断。
    权重是按「哪类信号最能区分任务与叙述」实测调整的（见 §0.4 标定）。
    """
    if explicit:
        return TaskSignal(1.0, ["explicit_flag"], None, None)
    body = (text or "").strip()
    if not body:
        return TaskSignal(0.0, [])
    scoped = _strip_meta_parens(body)
    reasons: list[str] = []
    score = 0.0

    imperative = _imperative_hit(scoped)
    if imperative:
        score += 0.40
        reasons.append(f"imperative:{imperative}")
    deliverable = next((word for word in DELIVERABLE if word in scoped), None)
    if deliverable:
        score += 0.30
        reasons.append(f"deliverable:{deliverable}")
    due = None
    for pattern in TIME_PATTERNS:
        for m in re.finditer(pattern, scoped):
            if _is_incidental_date(scoped, m.start(), m.end()):
                continue        # 时刻 / 文件名里的日期，换个位置继续找
            due = m.group(0)
            score += 0.22
            reasons.append(f"time:{due}")
            break
        if due:
            break
    if any(word in scoped for word in DELEGATION):
        score += 0.10
        reasons.append("delegation")
    if event_type in ("task", "request", "commitment"):
        score += 0.15
        reasons.append(f"event_type:{event_type}")

    return TaskSignal(round(min(score, 1.0), 4), reasons, deliverable, due)


def task_id_for(card_id: str, title: str) -> str:
    return "tk_" + hashlib.sha256(f"{card_id}|{title}".encode("utf-8")).hexdigest()[:20]


def create_task(
    conn,
    *,
    card_id: str,
    title: str,
    status: str = "pending_confirm",
    deliverable: str | None = None,
    due_time: str | None = None,
    acceptance: str | None = None,
    confidence: float = 0.5,
    origin: str = "rule",
    extra_levels: list[str] | None = None,
    source_event_id: str | None = None,
    actor: str = "agent",
) -> dict:
    if status not in TASK_STATUSES:
        raise ValueError(f"未知状态 {status}")
    card = conn.execute("SELECT id, sensitivity, sensitivity_reason FROM cards WHERE id = ?",
                        (card_id,)).fetchone()
    if card is None:
        raise TaskNotFound(card_id)

    levels = [normalize(card["sensitivity"])] + [normalize(x) for x in (extra_levels or [])]
    sensitivity = max_sensitivity(levels)
    reason = (
        f"取最大敏感级：源卡 {card['sensitivity']}"
        + (f" + 涉及卡片 {extra_levels}" if extra_levels else "")
    )
    task_id = task_id_for(card_id, title)
    now = _now()
    existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if existing:
        audit.append(action="task.create", target=task_id,
                     detail=f"已存在，跳过（status={existing['status']}）", actor=actor,
                     card_id=card_id)
        return dict(existing)

    # pending_confirm 是用户还没点头的状态，先不用写 task_events（没有流转）
    conn.execute(
        """
        INSERT INTO tasks(id, card_id, source_event_id, title, status, deliverable, due_time,
                          acceptance, sensitivity, sensitivity_reason, confidence, origin,
                          created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (task_id, card_id, source_event_id or card_id, title, status, deliverable, due_time,
         acceptance, sensitivity, reason, confidence, origin, now, now),
    )
    conn.commit()
    audit.append(
        action="task.create",
        target=task_id,
        detail=(f"card={card_id} status={status} sensitivity={sensitivity} "
                f"confidence={confidence} origin={origin} due={due_time or '-'}"),
        actor=actor,
        card_id=card_id,
    )
    return dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())


def _record_event(conn, task_id: str, from_status: str | None, to_status: str, actor: str,
                  note: str | None, now: str) -> None:
    event_id = "te_" + hashlib.sha256(f"{task_id}|{to_status}|{now}|{actor}".encode()).hexdigest()[:16]
    conn.execute(
        "INSERT INTO task_events(id, task_id, from_status, to_status, actor, note, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (event_id, task_id, from_status, to_status, actor, note, now),
    )


def update_status(
    conn,
    *,
    task_id: str,
    to_status: str,
    actor: str = "user",
    note: str | None = None,
    acceptance: str | None = None,
) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise TaskNotFound(task_id)
    from_status = row["status"]
    if to_status not in TASK_STATUSES:
        raise ValueError(f"未知状态 {to_status}")

    allowed = TRANSITIONS.get(from_status, set())
    if to_status not in allowed:
        audit.append(
            action="task.transition",
            target=task_id,
            detail=f"拒绝非法流转 {from_status} -> {to_status}（允许 {sorted(allowed) or '无'}）",
            result="fail",
            actor=actor,
            card_id=row["card_id"],
        )
        raise InvalidTransition(task_id, from_status, to_status)

    if to_status == "done" and CONFIG.require_acceptance_for_done:
        merged = (acceptance or "").strip() or (row["acceptance"] or "").strip()
        if not merged:
            audit.append(
                action="task.transition",
                target=task_id,
                detail="拒绝 done：缺少验收记录（artifact/acceptance）",
                result="fail",
                actor=actor,
                card_id=row["card_id"],
            )
            raise InvalidTransition(task_id, from_status, "done 需要验收记录")

    now = _now()
    conn.execute(
        "UPDATE tasks SET status = ?, acceptance = COALESCE(?, acceptance), updated_at = ? WHERE id = ?",
        (to_status, (acceptance or None), now, task_id),
    )
    _record_event(conn, task_id, from_status, to_status, actor, note, now)
    conn.commit()
    audit.append(
        action="task.transition",
        target=task_id,
        detail=f"{from_status} -> {to_status} actor={actor} note={(note or '-')[:60]}",
        actor=actor,
        card_id=row["card_id"],
    )
    return dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())


def load_task(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise TaskNotFound(task_id)
    return dict(row)


def task_sensitivity(conn, task_id: str) -> str:
    row = conn.execute("SELECT sensitivity FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return normalize(row["sensitivity"]) if row else LOCAL_ONLY


def suggest_task_from_card(card_row) -> TaskSignal:
    """从卡片字段判断它是否该生成任务卡。原文也参与判断（原文最接近用户原话）。"""
    raw = ""
    if card_row["raw_segment_id"]:
        raw = card_row["raw_text"] or ""
    text = " ".join(x for x in (card_row["title"], card_row["summary"], raw) if x)
    return detect_task_signal(text, event_type=card_row["event_type"])
