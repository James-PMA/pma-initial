"""错题本：把「我说错了什么」变成可统计、可拦截的数据。

## 这个模块要解决的不是「记录」

记错很容易，写一段 markdown 就够了。难的是三件事，本模块的手段一一对应：

1. **同类错认得出来。** 所以模式（`error_patterns`）必须先注册、再引用，不允许
   随手起新标签。模式集合有限且可枚举，才谈得上「这一类错出现几次」。
2. **记下来能拦住下一次。** 所以 `status` 是进度而非标签：`open` 记了没措施、
   `text_only` 只有文字规矩（靠自觉，最弱）、`guarded` 有机械校验或对手方判据、
   `accepted` 明确接受。声称 `guarded` 必须写 `guard_ref`，由 CHECK 强制。
3. **复发看得见。** 复发单独记事件，父卡计数由触发器维护 —— 记事件忘改计数，
   本身就是这个本子要治的那类错。

## 一条边界

错题本治的是**可判定的错**：结论与事实不符、数字算错、动作未生效、扫错目录。
它治不了**方向选错**——那类问题不是「答错了题」，是「答了另一道题」，要靠洞察与
用户裁决，不靠错题卡。把方向问题塞进来，会让这本册子失去「可核对」的性质。

## 另一条边界

它只能记我**察觉到**的错。真正的瓶颈是察觉率，不是记录率。所以 `found_by` 是列：
`user` / `tool` / `agent` 占比越高，说明我的自查越不可靠，该改的是自查机制。
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import audit

STATUSES = ("open", "text_only", "guarded", "accepted")
SEVERITIES = ("P0", "P1", "P2")

# 状态的「处理进度」二分：**唯一口径在这里**，界面与统计都不许另算一份。
# 未处理好 = 没有机械拦截（open 记了没措施、text_only 只有文字规矩，两类都会再犯）；
# 已处理 = 有机械校验或对手方判据（guarded）、或者明确决定不改（accepted —— 注意它
# **不是**「拦住了」，只是「认下不修」，所以标签必须写实话，见 STATUS_LABELS）。
PENDING_STATUSES = ("open", "text_only")
HANDLED_STATUSES = ("guarded", "accepted")

# 中文标签：一处定义，界面直接读（D-190 口径统一：标签不许中英混排，
# 四种状态的地道说法只在这里维护，前端不再自带一份映射）。
STATUS_LABELS = {
    "open": "未处理",
    "text_only": "仅文字规矩",
    "guarded": "已拦住",
    "accepted": "已认下不修",
}

# 「先处理这几条」的排序说明随数据一起返回，避免界面写一份、代码排一份，
# 改了一边另一边不知情（这正是 D-190 要治的那类混淆）。
WEAK_SORT_RULE = "复发次数多优先 → 严重度 P0>P1>P2 → 发生时间早优先"
FOUND_BY = ("self", "user", "tool", "agent")

# 严重度的定义写死在这里，避免每次凭感觉分档：
#   P0 已经交出去 —— 用户看到了，或据此采取过行动
#   P1 说出口但当场被拦 —— 我或用户在同一次对话里纠回来了
#   P2 只发生在内部推理里，没有外泄
_SEVERITY_HINT = {
    "P0": "已经交付/用户已看到",
    "P1": "说出口但当场被拦",
    "P2": "只在内部推理，未外泄",
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _new_id(prefix: str = "err") -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    return f"{prefix}_{stamp}"


# ---------------------------------------------------------------- 模式


def upsert_pattern(conn, *, key: str, label: str, root_cause: str,
                   countermeasure: str) -> dict:
    """注册或更新一个错误模式。模式是有限集合，新增必须显式。"""
    key = (key or "").strip()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("pattern key 不能为空，也不能含空格（它是统计口径）")
    for name, value in (("label", label), ("root_cause", root_cause),
                        ("countermeasure", countermeasure)):
        if not (value or "").strip():
            raise ValueError(f"模式 {key} 的 {name} 不能为空：模式表要能单独读懂，"
                             "缺了根因或对策它就退化成标签云")
    now = _now()
    conn.execute(
        "INSERT INTO error_patterns(key, label, root_cause, countermeasure, created_at)"
        " VALUES (?,?,?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET label=excluded.label,"
        " root_cause=excluded.root_cause, countermeasure=excluded.countermeasure",
        (key, label, root_cause, countermeasure, now),
    )
    conn.commit()
    audit.append(action="error_pattern.upsert", target=f"error_pattern/{key}",
                 detail=f"label={label}")
    return get_pattern(conn, key)


def get_pattern(conn, key: str) -> dict | None:
    row = conn.execute("SELECT * FROM error_patterns WHERE key = ?", (key,)).fetchone()
    return dict(row) if row else None


def list_patterns(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT p.*, COUNT(c.id) AS cards FROM error_patterns p"
        " LEFT JOIN error_cards c ON c.pattern_key = p.key"
        " GROUP BY p.key ORDER BY cards DESC, p.key").fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 错题卡


def add_card(conn, *, scene: str, claim: str, truth: str, evidence: str,
             pattern_key: str, severity: str = "P1", found_by: str = "self",
             status: str = "open", guard_ref: str | None = None,
             occurred_at: str | None = None) -> dict:
    """写一张错题卡。

    参数校验故意在写库之前做完：CHECK 能拦，但抛出来是 IntegrityError，
    看不出缺的是哪一个字段、为什么缺。
    """
    for name, value in (("scene", scene), ("claim", claim), ("truth", truth),
                        ("evidence", evidence)):
        if not (value or "").strip():
            raise ValueError(f"{name} 不能为空：错题卡的每一栏都是判据，"
                             "空着它就只剩一句情绪")
    if severity not in SEVERITIES:
        raise ValueError(f"severity 只能是 {SEVERITIES}；{_SEVERITY_HINT}")
    if found_by not in FOUND_BY:
        raise ValueError(f"found_by 只能是 {FOUND_BY}")
    if status not in STATUSES:
        raise ValueError(f"status 只能是 {STATUSES}")
    if status != "open" and not (guard_ref or "").strip():
        raise ValueError(
            f"status={status} 必须写 guard_ref（拦在哪：文件#节、判据编号、脚本路径）。"
            "只有文字规矩靠自觉的，用 text_only；说不出拦在哪就不算已拦。")
    if not get_pattern(conn, pattern_key):
        keys = ", ".join(p["key"] for p in list_patterns(conn)) or "（空）"
        raise ValueError(f"未注册的模式 {pattern_key!r}。现有模式：{keys}。"
                         "新模式要先 upsert_pattern，否则统计会碎成一堆一次性标签。")

    now = _now()
    card_id = _new_id()
    occurred = occurred_at or now
    conn.execute(
        "INSERT INTO error_cards(id, occurred_at, scene, claim, truth, evidence,"
        " pattern_key, severity, found_by, status, guard_ref, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (card_id, occurred, scene, claim, truth, evidence, pattern_key, severity,
         found_by, status, guard_ref, now, now),
    )
    conn.commit()
    audit.append(action="error_card.create", target=f"error_card/{card_id}",
                 detail=(f"pattern={pattern_key} severity={severity} found_by={found_by}"
                         f" status={status}"))
    return get_card(conn, card_id)


def add_recurrence(conn, error_id: str, note: str, *, occurred_at: str | None = None) -> dict:
    """记一次复发。父卡的计数与最近复发时间由触发器维护，调用方不必也不该自己 +
    1 —— 两处同时改必然有一天不同步。"""
    if not get_card(conn, error_id):
        raise ValueError(f"错题卡不存在：{error_id}")
    if not (note or "").strip():
        raise ValueError("复发必须写清这一次是什么形态；只写「又犯了」等于没记，"
                         "看不出是同一个坑还是同一个模式的不同坑")
    now = _now()
    conn.execute(
        "INSERT INTO error_recurrences(error_id, occurred_at, note, created_at)"
        " VALUES (?,?,?,?)",
        (error_id, occurred_at or now, note, now),
    )
    conn.commit()
    audit.append(action="error_card.recur", target=f"error_card/{error_id}",
                 detail=f"note={note[:80]}")
    return get_card(conn, error_id)


def set_status(conn, error_id: str, status: str, *, guard_ref: str | None = None) -> dict:
    """推进闭环状态。text_only 是一种如实的自我评价，不是失败。"""
    if status not in STATUSES:
        raise ValueError(f"status 只能是 {STATUSES}")
    card = get_card(conn, error_id)
    if not card:
        raise ValueError(f"错题卡不存在：{error_id}")
    ref = (guard_ref or card.get("guard_ref") or "").strip()
    if status != "open" and not ref:
        raise ValueError(f"status={status} 必须写 guard_ref")
    conn.execute(
        "UPDATE error_cards SET status = ?, guard_ref = ?, updated_at = ? WHERE id = ?",
        (status, ref or None, _now(), error_id),
    )
    conn.commit()
    audit.append(action="error_card.status", target=f"error_card/{error_id}",
                 detail=f"{card['status']}->{status} guard_ref={ref or '-'}")
    return get_card(conn, error_id)


def get_card(conn, error_id: str) -> dict | None:
    row = conn.execute(
        "SELECT c.*, p.label AS pattern_label, p.countermeasure AS countermeasure"
        " FROM error_cards c JOIN error_patterns p ON p.key = c.pattern_key"
        " WHERE c.id = ?", (error_id,)).fetchone()
    if not row:
        return None
    card = dict(row)
    card["recurrences"] = [dict(r) for r in conn.execute(
        "SELECT occurred_at, note FROM error_recurrences WHERE error_id = ?"
        " ORDER BY occurred_at", (error_id,)).fetchall()]
    return card


def list_cards(conn, *, status: str | None = None, pattern: str | None = None,
               severity: str | None = None, found_by: str | None = None,
               limit: int = 50) -> list[dict]:
    where, args = [], []
    if status:
        where.append("c.status = ?")
        args.append(status)
    if pattern:
        where.append("c.pattern_key = ?")
        args.append(pattern)
    if severity:
        where.append("c.severity = ?")
        args.append(severity)
    if found_by:
        where.append("c.found_by = ?")
        args.append(found_by)
    sql = ("SELECT c.*, p.label AS pattern_label FROM error_cards c"
           " JOIN error_patterns p ON p.key = c.pattern_key")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY c.occurred_at DESC LIMIT ?"
    args.append(int(limit))
    return [_with_label(dict(r)) for r in conn.execute(sql, args).fetchall()]


def _with_label(card: dict) -> dict:
    """补上中文状态标签。卡里存的是机器值（open/guarded...），
    标签由 `STATUS_LABELS` 单点给出 —— 前端不要再写一份映射。"""
    card["status_label"] = STATUS_LABELS.get(card.get("status"), card.get("status"))
    return card


# ---------------------------------------------------------------- 统计


def pattern_stats(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM v_error_pattern_stats ORDER BY occurrences DESC, pattern_key").fetchall()
    return [dict(r) for r in rows]


def summary(conn) -> dict:
    """错题本的整体状态。这是「我到底在变好还是只在变熟练地道歉」的判据。"""
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM error_cards GROUP BY status").fetchall()
    by_status = {r["status"]: int(r["n"]) for r in rows}
    total = sum(by_status.values())
    by_found = {r["found_by"]: int(r["n"]) for r in conn.execute(
        "SELECT found_by, COUNT(*) AS n FROM error_cards GROUP BY found_by").fetchall()}
    by_sev = {r["severity"]: int(r["n"]) for r in conn.execute(
        "SELECT severity, COUNT(*) AS n FROM error_cards GROUP BY severity").fetchall()}
    patterns = pattern_stats(conn)
    repeated = [p for p in patterns if p["occurrences"] and p["occurrences"] >= 2]
    pending = sum(by_status.get(s, 0) for s in PENDING_STATUSES)
    handled = sum(by_status.get(s, 0) for s in HANDLED_STATUSES)
    external = sum(by_found.get(k, 0) for k in ("user", "tool", "agent"))
    return {
        "total": total,
        "by_status": by_status,
        "by_status_label": {STATUS_LABELS.get(k, k): v for k, v in by_status.items()},
        "by_severity": by_sev,
        "by_found_by": by_found,
        # 二分口径只认 PENDING_STATUSES / HANDLED_STATUSES，不接受任何地方自己再算一遍。
        "pending": pending,
        "handled": handled,
        "guarded": by_status.get("guarded", 0),
        "accepted": by_status.get("accepted", 0),
        "status_labels": dict(STATUS_LABELS),
        # 自查发现率：越接近 1 说明我的自查越管用；多数靠别人翻出来，说明加多少条
        # 文字规矩都没用，要换机制。
        "self_found_ratio": round(by_found.get("self", 0) / total, 3) if total else None,
        "external_found": external,
        "patterns": len(patterns),
        "repeated_patterns": [
            {"pattern_key": p["pattern_key"], "label": p["label"],
             "cards": p["cards"], "recurrences": p["recurrences"],
             "occurrences": p["occurrences"]}
            for p in repeated
        ],
    }


# 复发闸的判据，口径只在这里：`repeat = recurrences + cards - 1`（首次不算复发，
# 后面每多一条同类卡或一次复发各加一次）。阈值 2 = 「首次 + 两次同类再出现」。
# 不取 1：出现两次里有一半是「刚记下就顺手改掉」的正常节奏，天天报会把闸变成
# 噪音源，噪音一多就没人看（D-198）。不取 3：等到第三次才提醒，等于让已经被
# 证伪两次的措施再试一轮。
REPEAT_GATE_MIN = 2


def repeat_gate(conn, *, min_repeat: int = REPEAT_GATE_MIN) -> dict:
    """复发闸：反复出现、且现在还有没被机闸拦住的类。

    两个条件必须同时成立，少一个都会误报：

    - `repeat >= min_repeat`：这一类不是偶发。只犯过一次的类先去补第一道措施，
      不该被当成「措施失效」来催。
    - `unguarded >= 1`：现在还有 `open` / `text_only` 的卡。已经全拦住的类即使
      历史上复发过也不点名 —— 那会让人回头重查已经修好的地方。

    历史上有复发、但现在全拦住的类放在 `settled` 里，只作信息，不算命中。

    这个闸的意义：`guarded` 的定义是「有机械校验」，而一张写着「每新增一类同类错
    就把判据加进 guard.py」的规则卡，在真有一个可跑的检查之前只是一句 `text_only`
    的话（D-197 补记三如实交代过这个缺口）。
    """
    if min_repeat < 1:
        raise ValueError(f"min_repeat 至少为 1，收到 {min_repeat}")
    stats = {r["pattern_key"]: dict(r) for r in
             conn.execute("SELECT * FROM v_error_pattern_stats").fetchall()}
    marks = ",".join("?" * len(PENDING_STATUSES))
    pending_by: dict[str, list[dict]] = {}
    for r in conn.execute(
            f"SELECT id, pattern_key, severity, claim, occurred_at FROM error_cards"
            f" WHERE status IN ({marks}) ORDER BY occurred_at DESC", PENDING_STATUSES).fetchall():
        pending_by.setdefault(r["pattern_key"], []).append(dict(r))

    items, settled = [], []
    for key, p in stats.items():
        repeat = int(p["recurrences"]) + int(p["cards"]) - 1
        if repeat < min_repeat:
            continue
        entry = {
            "pattern_key": key,
            "label": p["label"],
            "cards": int(p["cards"]),
            "recurrences": int(p["recurrences"]),
            "repeat": repeat,
            "unguarded": int(p["unguarded"] or 0),
            "last_at": p["last_at"],
        }
        mine = pending_by.get(key, [])
        if not mine:
            settled.append(entry)
            continue
        entry["pending"] = [
            {"card_id": m["id"], "severity": m["severity"],
             "occurred_at": m["occurred_at"], "claim": (m["claim"] or "")[:60]}
            for m in mine[:3]
        ]
        entry["pending_more"] = max(0, len(mine) - 3)
        items.append(entry)

    order = {"P0": 0, "P1": 1, "P2": 2}

    def _key(e: dict) -> tuple:
        sev = min((order.get(m["severity"], 3) for m in e.get("pending", [])), default=3)
        return (-e["repeat"], -e["unguarded"], sev, e["last_at"] or "")

    items.sort(key=_key)
    settled.sort(key=lambda e: (-e["repeat"], e["last_at"] or ""))
    return {"min_repeat": min_repeat, "count": len(items),
            "items": items, "settled": settled}


def weak_spots(conn, *, limit: int = 3, statuses: tuple[str, ...] | None = None) -> list[dict]:
    """该先处理哪几条：先看复发，再看无拦截，最后看严重度。

    排序理由：复发说明上一轮措施已经被证伪，重复同样的处理不会有新结果；
    无拦截说明这条错随时可能再犯；严重度只影响我怎么讲，不影响怎么排。

    `statuses` 为空表示全量参与排序（老口径）。界面按「未处理好 / 已处理」两区取值时
    传 `PENDING_STATUSES` / `HANDLED_STATUSES` —— 每一区内部「是否无拦截」这一键恒等，
    实际生效的键是「复发 → 严重度 → 时间」，与 `WEAK_SORT_RULE` 的措辞一致。
    """
    if statuses is not None:
        unknown = [s for s in statuses if s not in STATUSES]
        if unknown:
            raise ValueError(f"unknown status {unknown}, 允许值 {STATUSES}")
    cards = list_cards(conn, limit=200)
    if statuses is not None:
        cards = [c for c in cards if c["status"] in statuses]
    order = {"P0": 0, "P1": 1, "P2": 2}
    cards.sort(key=lambda c: (-int(c["recurrence"]),
                              0 if c["status"] in PENDING_STATUSES else 1,
                              order.get(c["severity"], 3),
                              c["occurred_at"]))
    return cards[:limit]
