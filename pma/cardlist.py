"""记忆卡片列表：看板默认视图用的三种固定排队口径 + 类型分类。

与 `/search` 的分工：这里**不检索**，只按既定顺序把卡排出来。搜索框仍然是主入口，
但「打开看板先看到东西」不能依赖用户先想出一个关键词 —— 那正是看板与搜索框的区别。

三个口径（与前端三个列标签一一对应）：

| sort     | 语义         | 纳入条件                     | 排序                                       |
|----------|--------------|------------------------------|--------------------------------------------|
| `recent` | 最近调用     | `last_accessed` 非空         | `last_accessed DESC`                       |
| `used`   | 调用次数最多 | `access_count > 0`           | `access_count DESC, 最后调用/入库时间 DESC` |
| `all`    | 全部卡片     | 当前 kind 范围全量            | `created_at DESC`（最近入库优先）           |

**「调用」的口径**：`access_count` / `last_accessed` 只在 `pma/expand.py` 里自增，
也就是「被 `/expand` 展开过」才算一次。检索命中**不计**。这条必须写进响应
（`access_rule`）与前端列提示，否则「最近调用」里没有刚搜过的卡会看起来像 bug。

**两层类型**（P9.1）：`cards.kind` 是存储层（`event_index` / `event_detail` 与五种对象卡），
`event_index` 再按 `event_type` 分业务类型（库里是 task / conversation / note，但
`schema` 只校验字符集不限定取值，脚本还会写 plan / meeting / decision 等）。
所以**分类必须从库里聚合出来**，写死三种类型换一批数据就空。

`kind_group` 控制看板列不列对象卡：

| kind_group | 范围 |
|------------|------|
| `index`    | 只有 `event_index`（默认，保持 P9 之前的行为） |
| `object`   | 五种对象卡 |
| `all`      | 两者都要（看板用这个） |

`event_type` 是细粒度筛选，`object` 是保留值（表示对象卡组）。两者叠加时
**`event_type` 优先**：它是「我要看哪一类」，比「要不要对象卡」更具体。

**为什么默认仍是 `index`**：P9 的 28 项口径测试与所有既有调用方都按 81 张索引卡断言。
默认值一改，那些断言的失败原因会从「口径变了」伪装成「功能坏了」。
看板自己显式传 `kind_group=all`。
"""

from __future__ import annotations

from . import status

SORTS = ("recent", "used", "all")
DEFAULT_SORT = "all"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

KIND_GROUPS = ("index", "object", "all")
DEFAULT_KIND_GROUP = "index"
# 分类条里「对象卡」这一格用的键。它不是任何一张卡的 event_type，
# 而是五种对象卡的合集 —— 前端靠它把「8 张角色/技能/资源/安全」折成一格。
OBJECT_FACET_KEY = "object"

# 分类条的**固定顺序**（2026-11-08，用户反馈：切 local / cloud 时格子会重排）。
# 以前按 `COUNT(*) DESC` 排，而数量随暴露面变 —— cloud 挡下 local_only 之后
# 同一类卡的相对名次翻转，整条就洗牌（实测 local 下第 3 位的「任务」在 cloud
# 下掉到第 8 位）。分类条的位置要是会动，肌肉记忆就没法形成，点击必然点错。
# 顺序取 docs/card-taxonomy-v1.md「二、主卡 12 种」的编号，再跟系统内部类型，
# 与开关无关；没列到的新类型垫在最后（按 key 字典序），保证「加了新类型」也
# 不会把已有格子挤走。
FACET_ORDER = (
    # 主卡 12 种，编号即文档里的 1~12
    "project", "task", "status", "event", "skill", "method",
    "capability", "actor", "constraint", "preference", "gap", "reference",
    # 兼容键：`note` 已并入 event，但旧数据里还有，位置紧挨 event
    "note",
    # 系统内部类型（pma/config.py CARD_TYPES_INTERNAL）：改口径的排前面
    # （更正 / 决策），过程与记录类往后
    "correction", "decision", "promise", "probe", "conversation", "plan", "feedback",
)
_FACET_RANK = {key: index for index, key in enumerate(FACET_ORDER)}

# 对象卡那一格的子项同理：五种 kind 也有固定顺序（安全规则紧跟角色/技能，
# 它是硬约束，不该出现在最末）。子项顺序不进 UI，但接口输出得可复现 ——
# 同一次查询跑两遍、换一个暴露面，输出的 JSON 必须一模一样。
OBJECT_KIND_ORDER = ("role", "skill", "safety", "resource_type", "resource_instance")
_OBJECT_RANK = {key: index for index, key in enumerate(OBJECT_KIND_ORDER)}

_INDEX_COND = "c.kind = 'event_index'"
_OBJECT_COND = ("c.kind IN ('role','skill','resource_type','resource_instance','safety')")
_KIND_COND = {
    "index": _INDEX_COND,
    "object": _OBJECT_COND,
    "all": f"({_INDEX_COND} OR {_OBJECT_COND})",
}

# 三个口径的「纳入条件」。kind 与 event_type 的部分**不写在这里**：
# 它们由 kind_group / event_type 参数拼进来，写死会让分类筛选只能做加法不能做替换。
_SORT_COND = {
    "recent": "COALESCE(c.last_accessed, '') != ''",
    "used": "COALESCE(c.access_count, 0) > 0",
    "all": "1 = 1",
}

# 三列的排序子句。id 兜在最后，保证同一个 last_accessed / access_count 下
# 多次请求的顺序一致 —— 分页时顺序会漂移的列表，翻页会漏行或重复行。
_ORDER = {
    "recent": "ORDER BY c.last_accessed DESC, c.access_count DESC, c.id ASC",
    "used": ("ORDER BY c.access_count DESC, "
             "COALESCE(c.last_accessed, c.created_at) DESC, c.id ASC"),
    "all": "ORDER BY c.created_at DESC, c.id ASC",
}

_COLUMNS = """
    c.id, c.kind, c.title, c.summary, c.event_type, c.state, c.event_time, c.place,
    c.importance, c.confidence, c.sensitivity, c.source,
    c.access_count, c.last_accessed, c.created_at, c.updated_at, c.subject_key, c.meta_json,
    (SELECT COUNT(*) FROM raw_segments rs WHERE rs.card_id = c.id) AS raw_count,
    (SELECT t.id FROM tasks t WHERE t.card_id = c.id LIMIT 1) AS task_id,
    (SELECT t.status FROM tasks t WHERE t.card_id = c.id LIMIT 1) AS task_status,
    (SELECT t.due_time FROM tasks t WHERE t.card_id = c.id LIMIT 1) AS task_due
"""


def check_sort(sort: str) -> str:
    if sort not in SORTS:
        raise ValueError(f"sort 允许值 {SORTS}，收到 {sort!r}")
    return sort


def check_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError(f"limit 期望 integer，收到 {type(limit).__name__}")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit 必须在 [1,{MAX_LIMIT}]，收到 {limit}")
    return limit


def check_offset(offset: int) -> int:
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise ValueError(f"offset 期望 integer，收到 {type(offset).__name__}")
    if offset < 0:
        raise ValueError(f"offset 不能为负，收到 {offset}")
    return offset


def check_kind_group(kind_group: str) -> str:
    if kind_group not in KIND_GROUPS:
        raise ValueError(f"kind_group 允许值 {KIND_GROUPS}，收到 {kind_group!r}")
    return kind_group


def check_event_type(event_type: str | None) -> str | None:
    """空表示不筛。保留值 `object` 表示对象卡组，其余按 `event_type` 精确匹配。

    字符集与 `schema.validate_card_payload` 对齐（字母数字与 `_`/`-`，上限 32）：
    这里是 SQL 参数化的，不拼串，所以不校验也不会注入；校验是为了让拼错的类型名
    返回 400 而不是静默返回空列表 —— 空列表会被误读成「这一类没有卡」。
    """
    if event_type is None:
        return None
    if not isinstance(event_type, str):
        raise ValueError(f"event_type 期望 string，收到 {type(event_type).__name__}")
    value = event_type.strip()
    if value == "":
        return None
    if len(value) > 32 or not all(c.isalnum() or c in "_-" for c in value):
        raise ValueError("event_type 仅允许字母数字与 _ -，上限 32 字符")
    return value


def _scope(kind_group: str, event_type: str | None) -> tuple[str, tuple]:
    """把 kind_group 与 event_type 折成一条 WHERE 片段 + 绑定参数。"""
    if event_type == OBJECT_FACET_KEY:
        return _OBJECT_COND, ()
    if event_type is not None:
        return "c.kind = 'event_index' AND c.event_type = ?", (event_type,)
    return _KIND_COND[kind_group], ()


def _facets(conn, kind_group: str, exposure: str) -> list[dict]:
    """分类条用的类型分布。**不受 `event_type` 影响**。

    选中「任务」后其他格子必须还在（带各自的数量），否则用户没法从任务切到对话 ——
    一个点一次就消失的分类条只能靠「全部」退回，等于把单选做成了单向门。

    P9.3：分类条默认不含已被取代的状态卡，与列表同口径 —— 条上说「进展 2」、
    列表里只有 1 行，是最典型的「数字对不上」投诉。

    顺序固定（`FACET_ORDER`），**不按数量排** —— 数量随暴露面变，按数量排会让
    同一块面板在 local / cloud 两档下顺序不一致。数量仍然照实报（两种档位不同），
    变的只是位置。
    """
    exp = " AND c.sensitivity != 'local_only'" if exposure == "cloud" else ""
    hidden = status.hidden_state_sql("c.state")
    if hidden:
        exp += f" AND {hidden}"
    hidden_params = status.hidden_state_params()
    out: list[dict] = []
    if kind_group in ("index", "all"):
        rows = conn.execute(
            "SELECT c.event_type AS k, COUNT(*) AS n FROM cards c "
            f"WHERE {_INDEX_COND}{exp} GROUP BY c.event_type",
            hidden_params,
        ).fetchall()
        for row in sorted(rows, key=lambda r: (_FACET_RANK.get(r["k"], len(_FACET_RANK)),
                                               r["k"])):
            out.append({"key": row["k"], "count": row["n"], "group": "index"})
    if kind_group in ("object", "all"):
        total = conn.execute(
            f"SELECT COUNT(*) FROM cards c WHERE {_OBJECT_COND}{exp}", hidden_params
        ).fetchone()[0]
        if total:
            child_rows = conn.execute(
                "SELECT c.kind AS k, COUNT(*) AS n FROM cards c "
                f"WHERE {_OBJECT_COND}{exp} GROUP BY c.kind",
                hidden_params,
            ).fetchall()
            children = [
                {"key": row["k"], "count": row["n"]}
                for row in sorted(child_rows,
                                  key=lambda r: (_OBJECT_RANK.get(r["k"], len(_OBJECT_RANK)),
                                                 r["k"]))
            ]
            out.append({"key": OBJECT_FACET_KEY, "count": total,
                        "group": "object", "children": children})
    return out


def _row_to_item(row, sort: str) -> dict:
    is_index = row["kind"] == "event_index"
    fresh = status.freshness(row)
    return {
        "card_id": row["id"],
        "kind": row["kind"],
        # 分类键：索引卡就是 event_type（task / conversation / note ...），
        # 对象卡统一折成 object。前端分组、打标签、切分类都认这一个键，
        # 不必在三个地方各写一次「kind == 'event_index' 才算索引卡」。
        "facet": row["event_type"] if is_index else OBJECT_FACET_KEY,
        "title": row["title"],
        "summary": row["summary"],
        "event_type": row["event_type"],
        "state": row["state"],
        "event_time": row["event_time"],
        "place": row["place"],
        # P9.3：状态卡的主体与新鲜度。非状态卡均为 None / 缺省。
        "subject": (fresh or {}).get("subject"),
        "freshness": fresh,
        "importance": row["importance"],
        "confidence": row["confidence"],
        "sensitivity": row["sensitivity"],
        "access_count": row["access_count"] or 0,
        "last_accessed": row["last_accessed"] or None,
        "created_at": row["created_at"],
        "source": {"origin": row["source"]},
        # 两类卡的展开链路不同：索引卡走 /expand（取出 detail 或 raw_segments），
        # 对象卡的正文在 content_json 里，走 GET /objects/{id}。
        # 标的不是「能不能点」，是「点了该打哪个接口」—— 前端据此选抽屉渲染方式。
        "expandable": {"detail": is_index, "raw": bool(row["raw_count"]),
                       "object": not is_index},
        "task": (
            {"task_id": row["task_id"], "status": row["task_status"],
             "due_time": row["task_due"]}
            if row["task_id"] else None
        ),
        # 这一行是按哪个口径排进来的。三列可能同时出现同一张卡（比如刚展开过、
        # 次数也最高），带着 sort 才能让「为什么它在这列」不用猜。
        "listed_as": sort,
    }


def list_cards(conn, *, sort: str = DEFAULT_SORT, limit: int = DEFAULT_LIMIT,
               offset: int = 0, exposure: str = "local",
               kind_group: str = DEFAULT_KIND_GROUP,
               event_type: str | None = None,
               include_superseded: bool = False) -> dict:
    """按 `sort` 口径返回一页卡片。`exposure='cloud'` 时挡掉 `local_only`。

    `include_superseded=False`（默认）时不含已被取代的状态卡：看板是「现在我
    有什么」，一堆历史快照混在里面，会把当前状态挤到第二屏去。要看历史显式传 True。
    """
    sort = check_sort(sort)
    limit = check_limit(limit)
    offset = check_offset(offset)
    kind_group = check_kind_group(kind_group)
    event_type = check_event_type(event_type)

    scope, scope_params = _scope(kind_group, event_type)
    where = f"({scope}) AND ({_SORT_COND[sort]})"
    params = list(scope_params)
    if not include_superseded:
        hidden = status.hidden_state_sql("c.state")
        if hidden:
            where += f" AND {hidden}"
            params.extend(status.hidden_state_params())
    # 暴露面过滤与 /search 一致：由服务端挡，不由前端藏。
    cloud_filter = " AND c.sensitivity != 'local_only'" if exposure == "cloud" else ""

    total = conn.execute(
        f"SELECT COUNT(*) FROM cards c WHERE {where}{cloud_filter}", params
    ).fetchone()[0]
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM cards c WHERE {where}{cloud_filter} "
        f"{_ORDER[sort]} LIMIT ? OFFSET ?",
        params + [limit, offset],
    ).fetchall()

    # 下面这几个是**全库口径**的解释性统计，刻意不随 event_type / sort 变化：
    # 「最近调用 4」旁边如果写着「共 4 张」，会让人以为记忆只有 4 条；
    # 它旁边应该一直是「共 81 张索引卡，其中 77 张从未被展开」这个背景值。
    never_filter = " AND c.sensitivity != 'local_only'" if exposure == "cloud" else ""
    never_accessed = conn.execute(
        "SELECT COUNT(*) FROM cards c WHERE c.kind = 'event_index' "
        "AND COALESCE(c.access_count, 0) = 0 AND COALESCE(c.last_accessed, '') = ''"
        f"{never_filter}"
    ).fetchone()[0]
    index_total = conn.execute(
        f"SELECT COUNT(*) FROM cards c WHERE c.kind = 'event_index'{never_filter}"
    ).fetchone()[0]
    # 派生任务卡单独计数：81 张索引卡里 51 张是 event_type='task'，它们同样算「全部卡片」，
    # 但按 created_at 倒序会霸占整个第一屏。不排除（排除就不是「全部」），
    # 但必须把这层构成写出来，并让每行能认出来 —— 否则这一列看起来就是任务列表。
    task_cards = conn.execute(
        "SELECT COUNT(*) FROM cards c WHERE c.kind = 'event_index' "
        f"AND c.event_type = 'task'{never_filter}"
    ).fetchone()[0]
    object_total = conn.execute(
        f"SELECT COUNT(*) FROM cards c WHERE {_OBJECT_COND}{never_filter}"
    ).fetchone()[0]
    # 正文卡的张数。它不进看板（没有独立详情、点开索引卡时随原文读取），
    # 但「/health 说 113 张、看板说 89 张」这个差就是它 —— 不把这个数报出来，
    # 两个页面的数字永远对不上账，读起来像少算了 24 张。
    detail_total = conn.execute(
        f"SELECT COUNT(*) FROM cards c WHERE c.kind = 'event_detail'{never_filter}"
    ).fetchone()[0]

    filtered_local_only = 0
    if exposure == "cloud":
        filtered_local_only = conn.execute(
            f"SELECT COUNT(*) FROM cards c WHERE {where} AND c.sensitivity = 'local_only'",
            params,
        ).fetchone()[0]

    # 被取代的状态卡张数。它不进列表（默认），但必须报出来 ——
    # 否则「/health 说 120 张、看板说 114 张」这个差又变成一个要解释的谜。
    superseded_total = conn.execute(
        "SELECT COUNT(*) FROM cards c WHERE c.kind = 'event_index'"
        " AND c.state = ?" + never_filter,
        (status.SUPERSEDED_STATE,),
    ).fetchone()[0]
    # 归档张数（D-168 遗忘链 + D-173 默认隐藏之后，归档卡也不进列表）。
    # 页脚报总数、含历史开关报隐藏量时都要拆出来：不拆的话「分类条全部 118」
    # 和「看板 173」对不上账，开关徽标也只报了被取代的一半。
    archived_total = conn.execute(
        "SELECT COUNT(*) FROM cards c WHERE c.kind = 'event_index'"
        " AND c.state = 'archived'" + never_filter,
    ).fetchone()[0]
    object_archived_total = conn.execute(
        f"SELECT COUNT(*) FROM cards c WHERE {_OBJECT_COND}"
        " AND c.state = 'archived'" + never_filter,
    ).fetchone()[0]

    return {
        "sort": sort,
        "total": total,
        "count": len(rows),
        "offset": offset,
        "limit": limit,
        "exposure": exposure,
        "kind_group": kind_group,
        "event_type": event_type,
        "include_superseded": include_superseded,
        "superseded_total": superseded_total,
        "archived_total": archived_total,
        "object_archived_total": object_archived_total,
        "index_total": index_total,
        "object_total": object_total,
        "detail_total": detail_total,
        "task_cards": task_cards,
        "never_accessed": never_accessed,
        "filtered_local_only": filtered_local_only,
        # 分类条的数据源。形状是扁平的，对象卡那一格带 children 说明 8 张的构成。
        "facets": _facets(conn, kind_group, exposure),
        # 口径写进响应体，不靠前端注释或报告传达：调用次数只在 /expand 自增，
        # 检索命中不计。看板上「刚搜过的卡没进最近调用」时必须能自证不是 bug。
        "access_rule": ("access_count 只在 /expand（展开原文）时 +1，检索命中不计；"
                        "对象卡走 GET /objects 只读查询，不计入调用次数"),
        "items": [_row_to_item(row, sort) for row in rows],
    }
