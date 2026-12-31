"""PMA 运行期配置。

所有可调数字集中在此，且带 CONFIG_VERSION —— 报告与 eval_runs 里记录该版本号，
保证「指标是在哪套权重下测出来的」可回溯。
可用环境变量覆盖，便于试验而不改代码。
"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field

# 载荷/接口版本（与 DB 迁移版本分开：DB 版本管表结构，这个管 JSON 契约）
# P9：新增 /ui 与静态资源、挂 CORS。JSON 契约本身没变，但「服务端能听懂什么」
# 变了（多了一个页面入口），故升到 p9.0。
# P9.1：/cards 多了 kind_group 与 event_type 两个筛选参数、响应多了 facets /
# kind / facet 字段，并新增 GET /objects/{card_id} —— 契约确实变了，升 p9.1。
# P9.2：/cards 增加 detail_total（正文卡张数）。加字段也是契约变化：
# 不升版本，调用方无法从 /health 判断自己拿到的是不是带这个字段的响应。
# P9.3：状态型卡片（project_status / progress）滚动更新。新增 POST /cards/update、
# /cards 的 include_superseded 参数、检索响应的 freshness 与 stale_status_cards；
# 且 /search 与 /cards **默认不再返回已被取代的卡** —— 这是行为变化，必须升版本，
# 否则调用方没法从 /health 知道「我看到的这堆卡为什么少了几张」。
# p9.4: explicit degraded retrieval and cached embedding readiness.
# p9.5: explain direct-evidence ranking preferences in response components.
# p9.6: task identity, correction aliases, protected content versions and monitoring.
API_SCHEMA_VERSION = "p9.6"
# 卡片载荷本身在 P5 没有变化（P4 的 pinned / state_changed_at、P5 的 capability 都不在载荷里），
# 故**不跟着升**：content_hash 把 schema_version 算进了去重键，改一下版本号
# 会让同一段原文被当成新卡重复写入（P1 起就是这么设计的）。见 D-039。
CARD_SCHEMA_VERSION = "p3.0"
# 仍接受旧载荷：P1/P2 的调用方与测试不必同步改，写入时按当前规则补默认敏感级
SUPPORTED_CARD_SCHEMA_VERSIONS = ("p3.0", "p2.0", "p1.1")
CONFIG_VERSION = "p9.6-cfg1"  # explicit direct-evidence preference over weak body matches
# MCP 工具 schema 版本：工具名/参数/返回结构变了就要升，并同步更新 DSH 侧配置。
# P6 新增 pma_insights（action 分发 + 洞察结构：type / claim_kind / evidence / status）→ 升。
# P9 **不升**：这一卡只加了 HTTP 侧的 /ui 与 CORS，MCP 的 11 个工具、参数、返回结构一个字没动。
# 两个版本号分开正是为了这种情况 —— 一起升会让「MCP 那边到底变没变」只能去翻 diff。
# P9.3：新增 pma_card_update（状态卡就地更新）→ 升。
MCP_SCHEMA_VERSION = "p9.3"

DB_SCHEMA_VERSION = 18  # 002 敏感级+任务、003 eval holdout_p2、004 对象卡+装配计划、
                        # 005 audit 归因、006 edges、007 软遗忘+主动性、008 能力注册表+trace、
                        # 009 洞察/缺口/提议/影响日志 + 注册表加 proposal_id 与 pending、
                        # 010 错题本（模式/错题卡/复发记录）、
                        # 011 状态型卡片（subject_key / superseded_by / superseded_at）、
                        # 012 边关系扩到 18 种（对齐 card-taxonomy-v1）、
                        # 013 派单/节点/回报三表（D-166）、
                        # 014 insights.rule_card_id（洞察转规则后留下去向，D-197 补记）、
                        # 015 insights.rule_link（区分自己转的 / 同规则旧快照，D-197 补记三）、
                        # 016 task_metadata_edits（任务元数据改动清单，含审批指纹）、
                        # 017 dispatch_reports.kind 加 'defer'（延期成为可数的事件，D-248）

# 卡片类型：事件卡两类 + 对象卡五类（角色/技能/资源类型/资源实例/安全规则）
EVENT_KINDS = ("event_index", "event_detail")
OBJECT_KINDS = ("role", "skill", "resource_type", "resource_instance", "safety")
CARD_KINDS = EVENT_KINDS + OBJECT_KINDS

# ---- 业务类型白名单（2026-11-07，card-taxonomy-v1 / D-162）----
#
# `kind` 与 `type` 分工：kind 只决定「主卡还是详情卡」，type 只决定「是哪一种卡」。
# 类型固定 12 种，不许私自新增 —— 增一种就要多一条检索规则、多一套判据，
# 而实际数据里往往只用到十来种。
CARD_TYPES = ("project", "task", "status", "event", "skill", "method",
              "capability", "actor", "constraint", "preference", "gap", "reference")

# 旧名一律作废。写入时直接拒收并给出正确名字 —— 「两个名字指同一件事」是这套系统
# 漏检索的头号原因：搜状态卡搜不到 progress，因为写的时候叫另一个名。
CARD_TYPE_ALIASES = {
    "progress": "status",
    "project_status": "status",
    "project_record": "event",
    "note": "event",
    "meeting": "event",
    "event_index": "event",
    "event_detail": "event",
    "memory_protocol": "constraint",
    "work_protocol": "constraint",
    "convention": "constraint",
    "object_safety": "constraint",
    "object_skill": "skill",
    "object_role": "actor",
    "object_resource_type": "capability",
    "object_resource_instance": "capability",
}

# 系统内部类型：不对外推荐，但代码确实会写，不能拒。
# `correction` 反馈更正、`promise` 承诺（遗忘扫描要读）、`probe` 探针、
# `conversation` 会话留痕、`decision` 决策、`plan` 计划、`feedback` 反馈。
CARD_TYPES_INTERNAL = ("correction", "promise", "probe", "conversation",
                       "decision", "plan", "feedback")

# 对象卡（kind）到业务类型（type）的映射：P3 起对象卡写的是 `object_skill` 这种
# 前缀名，2026-11-07 起直接写新名字，不再有第三套命名。
OBJECT_KIND_TO_TYPE = {
    "role": "actor",
    "skill": "skill",
    "resource_type": "capability",
    "resource_instance": "capability",
    "safety": "constraint",
}

# P4：边类型。depends_on 是 P5 预留（P4 只建表、不产生这类边）。
EDGE_TYPES = ("participated_by", "occurred_at", "located_in",
              "belongs_to", "purpose", "similar", "depends_on",
              # 012 起（card-taxonomy-v1）：卡片与卡片之间的 11 种关系。
              # 旧 7 种保留：前四种的末端是实体不是卡，换成卡关系会把
              # 「谁参与、在哪发生」塞进 purpose，等于没有关系类型。
              "related_to", "dispatched_to", "applies", "derived_from",
              "assigned_by", "evidenced_by", "scored_by", "answers",
              "blocks", "refines", "supersedes")
# 边的状态与卡片状态机对齐
EDGE_STATES = ("active", "cooling", "grayed", "archived")
# P4 落地四种状态；pending / resolved 是 P1/P2 就存在的历史取值，
# 仍允许写入与过滤（库里已有数据），但不再由代码产生。见 D-040。
CARD_STATES = ("active", "pending", "resolved", "cooling", "grayed", "archived")
FORGETTING_STATES = ("active", "cooling", "grayed", "archived")

# P9.3：状态型卡片。
#
# **不是「所有卡都要滚动」**。事件卡的不可变是它的价值：11-04 那天到底写了什么，
# 不该被 11-05 的进展覆盖掉。要滚动的只有「描述当前状态」的那几类 ——
# 它们的价值恰恰在于「现在是什么样」，留一堆历史快照等于没有答案。
#
# 白名单是显式的、可配的，不靠「标题里有『进展』两个字」这类内容猜测：
# 猜错方向两头都坏 —— 该滚的不滚（记忆失效），不该滚的滚了（历史被抹掉）。
# 加新类型前先回答：读者问「现在怎么样了」，应该拿到一张还是多张？
STATEFUL_EVENT_TYPES = tuple(
    t.strip() for t in os.environ.get(
        # 2026-11-07 加 `status`：迁移后状态卡的 event_type 会从 project_status /
        # progress 变成 status（D-162）。不改这一行，迁移完成当天所有状态卡都改不动。
        "PMA_STATEFUL_TYPES", "project_status,progress,status").split(",") if t.strip()
)

# 软状态型：**会变，但推不出主体不算错**。
#
# `preference` 在这里，不在上面那张表里。两条理由：
#
# 1. 偏好大多是互不相干的小事实（称呼、推送渠道、作息），一张一个主体。强制写主体
#    等于给每次「记住我喜欢什么」加一道必填项，结果是人干脆不写卡 —— 闸拦住的是
#    记录本身，不是错误。
# 2. 但偏好里确实有同一条线的演进：2026-11-02「今后所有记忆写入 PMA」，
#    11-03 收缩成「只本项目用 PMA，其他项目保留」。两张都留在 active 里，
#    检索命中的很可能是已被推翻的那一张 —— 而它自己不知道，也不会报错。
#
# 所以：带了主体就滚动（旧卡 superseded），不带就照旧并存；可就地更新；
# **不参与陈旧闸** —— 「三天没改过的偏好」不是问题，报它只会把真正过期的状态卡淹掉。
SOFT_STATEFUL_EVENT_TYPES = tuple(
    t.strip() for t in os.environ.get(
        # 2026-11-07 加 `reference`（D-161）：定义卡、自律卡是「同一件事改一版」，
        # 每改一次就新建一张会留下一串取代链，而它们不进陈旧闸 —— 三天没改的定义
        # 不算过期，报它只会淹掉真正过期的状态卡。
        # 同日加 `constraint`（D-172）：约定/口径卡（旧名 convention / memory_protocol /
        # work_protocol 全归 constraint）也要就地更新——约定/口径卡就是
        # constraint，它的更新规程就是「当天就地改、旧值进 revisions」。
        "PMA_SOFT_STATEFUL_TYPES", "preference,reference,constraint").split(",") if t.strip()
)
# 状态型卡片的系统态。**不在 CARD_STATES 里**：调用方不能显式写入它，
# 它只由「同主体建了新卡」这一个动作产生（见 status.supersede）。
SUPERSEDED_STATE = "superseded"
# 读取侧要排除的状态：已被取代的卡不是「错」，只是「过期」。
# 它们仍然可查（include_superseded / filters.state），但默认不出现在结果里 ——
# 默认可见就等于默认可信，而一张过期状态卡被当成现状引用，比查不到更糟。
# 2026-11-07 加 `archived`（D-173，用户拍板「不含历史挡 archived」）：看板与检索的
# 默认口径回到「现在有什么」。曾出现「任务 49」= 8 在办 + 41 已归档，迁移清理掉的
# 误派生卡全被数了回来。回忆路径不变：含历史开关 / filters.state=archived / expand。
HIDDEN_BY_DEFAULT_STATES = (SUPERSEDED_STATE, "archived")

# P4：主动性级别。数值越大越主动，L0 只回答不主动出声。
PROACTIVITY_LEVELS = ("L0", "L1", "L2", "L3")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434")
EMBED_MODEL = os.environ.get("PMA_EMBED_MODEL", "nomic-embed-text")
EMBED_DIM = int(os.environ.get("PMA_EMBED_DIM", "768"))
# 落库时记录用；向量写入 card_embeddings.model，模型换了必须回填，否则相似度不可比
EMBED_TIMEOUT_S = float(os.environ.get("PMA_EMBED_TIMEOUT", "60"))


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _i(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Weights:
    """score = w_sim*sim + w_importance*importance + w_recency*recency
             + w_confidence*confidence - w_decay*decay
    """

    w_sim: float = _f("PMA_W_SIM", 0.65)
    w_importance: float = _f("PMA_W_IMPORTANCE", 0.12)
    w_recency: float = _f("PMA_W_RECENCY", 0.10)
    w_confidence: float = _f("PMA_W_CONFIDENCE", 0.08)
    w_decay: float = _f("PMA_W_DECAY", 0.10)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Config:
    config_version: str = CONFIG_VERSION
    db_path: str = os.environ.get("PMA_DB", os.path.join(ROOT, "data", "pma.db"))
    audit_dir: str = os.path.join(ROOT, "audit")

    # 写入侧
    weights: Weights = field(default_factory=Weights)
    # importance 达到该值才额外生成 event_detail 详情卡
    detail_importance_threshold: float = _f("PMA_DETAIL_THRESHOLD", 0.70)
    # 单卡 raw 长度上限（字符），超限拒绝而不是静默截断
    max_raw_chars: int = _i("PMA_MAX_RAW_CHARS", 20000)
    max_title_chars: int = _i("PMA_MAX_TITLE_CHARS", 200)
    max_summary_chars: int = _i("PMA_MAX_SUMMARY_CHARS", 2000)

    # 检索侧
    # sim 由向量余弦与词法得分混合；此值为向量占比
    sim_vector_share: float = _f("PMA_SIM_VEC_SHARE", 0.70)
    # 词法归一化 lex = rel/(rel+K)，rel = -bm25
    lex_k: float = _f("PMA_LEX_K", 0.60)
    # recency = 0.5 ** (Δ天 / 半衰期)
    recency_half_life_days: float = _f("PMA_RECENCY_HALF_LIFE", 30.0)
    # 命中判定（两条通道，任一条满足即算命中）
    # A. 字符覆盖：查询去掉功能字与库内已有人物/地点后，内容字符落在卡片上的比例；
    #    同时要求至少 min_matched_bigrams 个共有 2 字组，排除单字巧合。
    min_char_coverage: float = _f("PMA_MIN_CHAR_COVERAGE", 0.45)
    min_matched_bigrams: int = _i("PMA_MIN_MATCHED_BIGRAMS", 1)
    # A2. 正文覆盖（2026-11-08）：正文进了 FTS 之后，「标题里没有、正文里有」的词
    #     也得能命中。这条门比 A 严：正文比标题长得多，同一个覆盖率门槛下长卡会
    #     天然占便宜（它包含的字更多），所以要求更高的覆盖率 + 至少 2 个共有 2 字组。
    min_body_coverage: float = _f("PMA_MIN_BODY_COVERAGE", 0.70)
    min_body_bigrams: int = _i("PMA_MIN_BODY_BIGRAMS", 2)
    # B. 向量：余弦够高，且明显高于本次候选的余弦均值（对比度）
    min_sim_cos: float = _f("PMA_MIN_SIM_COS", 0.80)
    min_cos_contrast: float = _f("PMA_MIN_COS_CONTRAST", 0.15)
    # 余弦映射到 [0,1] 的标定区间：低于 floor 记 0，高于 ceil 记 1。
    # 取值来自 seed 数据实测分布（见 reports/p1.md「阈值标定」一节），换 embedding 模型必须重测。
    sim_cos_floor: float = _f("PMA_SIM_COS_FLOOR", 0.60)
    sim_cos_ceil: float = _f("PMA_SIM_COS_CEIL", 0.90)
    default_top_k: int = _i("PMA_TOP_K", 5)
    max_top_k: int = 20

    # 展开侧
    max_raw_expand_chars: int = _i("PMA_MAX_EXPAND_CHARS", 1200)
    max_detail_expand_chars: int = _i("PMA_MAX_DETAIL_EXPAND_CHARS", 4000)

    # ---- P2：敏感级硬边界 ----
    # 未显式标记 api_ok 的卡片一律 local_only。开启该开关等于允许「未标记也发云」，
    # 只应由人工在明确知情时打开，且每次写入都留 audit 警告。
    allow_cloud_for_unmarked: bool = os.environ.get("PMA_ALLOW_CLOUD_UNMARKED", "0") == "1"
    # 入库默认级：2026-11-02 起改为 api_ok（D-132），此前是 local_only。
    # 理由：原文没有标注渠道时，卡片的实际去向由「怎么用」决定，不由入库时猜。
    # 注意两件事没变：① 缺 sensitivity 字段的运行期归一化仍按 local_only（fail-closed，
    # 见 sensitivity.normalize）；② 显式标 local_only 的卡照旧被云视角过滤。
    # 想恢复旧行为：`PMA_DEFAULT_SENSITIVITY=local_only`。
    default_sensitivity: str = os.environ.get("PMA_DEFAULT_SENSITIVITY", "api_ok")

    # ---- P2：任务通道单独标定的阈值（不复用事件通道，见 reports/p2.md §0.4）----
    task_min_sim_cos: float = _f("PMA_TASK_MIN_SIM_COS", 0.90)
    task_min_cos_contrast: float = _f("PMA_TASK_MIN_COS_CONTRAST", 0.15)
    task_min_char_coverage: float = _f("PMA_TASK_MIN_CHAR_COVERAGE", 0.50)
    task_min_struct_score: float = _f("PMA_TASK_MIN_STRUCT", 0.34)
    # 任务通道里余弦与结构化信号的混合比例：结构化为主，向量只作辅助
    task_struct_share: float = _f("PMA_TASK_STRUCT_SHARE", 0.70)

    # ---- P2：任务状态机 ----
    # done 必须有验收记录（artifact 或 acceptance 字段），置 False 仅供调试
    require_acceptance_for_done: bool = os.environ.get("PMA_REQUIRE_ACCEPTANCE", "1") == "1"

    # ---- P2：路由 ----
    route_confidence_threshold: float = _f("PMA_ROUTE_CONF", 0.60)

    # ---- P3：对象类卡片的默认敏感级 ----
    # 规则来自「这张卡里到底是什么内容」，不是「谁写的」：
    #   safety / role / skill / resource_type 是**规则与定义**，本身不含用户隐私，
    #   云端模型装配时需要看到它们，故默认 api_ok；
    #   resource_instance 是**具体的资源**（哪台机器、哪个账号、哪个数据库），
    #   描述本身就带环境信息，默认 local_only。
    # 写入时可显式覆盖；未标记一律按这里的默认，不靠内容推断（推断不可复核）。
    object_sensitivity_defaults: dict = field(default_factory=lambda: {
        "safety": os.environ.get("PMA_SENS_SAFETY", "api_ok"),
        "role": os.environ.get("PMA_SENS_ROLE", "api_ok"),
        "skill": os.environ.get("PMA_SENS_SKILL", "api_ok"),
        "resource_type": os.environ.get("PMA_SENS_RESOURCE_TYPE", "api_ok"),
        "resource_instance": os.environ.get("PMA_SENS_RESOURCE_INSTANCE", "local_only"),
    })

    # ---- P3：装配 ----
    # 计划 hash 一致性要求的重复次数（正文第 24 条：同输入 20 次一致率 100%）
    plan_hash_repeat: int = _i("PMA_PLAN_HASH_REPEAT", 20)
    # 单次装配最多选多少个候选技能/资源（防爆炸；也防一次装配吃掉全部上下文）
    max_skill_candidates: int = _i("PMA_MAX_SKILL_CANDIDATES", 8)

    # ---- P4：记忆图（第 2–8 条）----
    # 边的敏感级 = max(两端节点)，没有默认值、也不接受调用方显式降低。
    edge_min_confidence: float = _f("PMA_EDGE_MIN_CONF", 0.45)
    edge_top_per_type: int = _i("PMA_EDGE_TOP_PER_TYPE", 5)
    # 权重衰减只影响排序，不改 state（第 8 条）
    edge_decay_half_life_days: float = _f("PMA_EDGE_DECAY_HALF_LIFE", 30.0)
    # similar 建边条件（第 7 条）：同一 event_type 且 bigram 覆盖 ≥ 0.70，或余弦 ≥ 0.92。
    #
    # P4.5 §3 上调（原 0.60 / 0.85）。真实库 72 张事件卡的实测（`tmp/sim_similar.py`，
    # 模拟器先用旧阈值复现出现状 309 条才开始预测）：
    #   cov/cos = 0.60/0.85 → similar 309 条，占全图 85%（其中一半是同一条边的镜像行）
    #   cov/cos = 0.70/0.90 → 87 条，61.7%（任务卡未达「≤50%」）
    #   cov/cos = 0.70/0.92 → 52 条，49.1%  ← 取这一档：满足完成定义的 ≤50%
    #   cov/cos = 0.70/0.95 → 16 条，22.9%（只剩真近重复，但漏掉「换了说法」的同主题卡）
    # 关键实测结论：**bigram 门槛在这批数据上不构成约束**（0.70 与 0.85 结果完全相同），
    # 幸存边全部由余弦决定；而短任务标题（「下周一前…」）的余弦在 0.93–0.98 之间扎堆，
    # 所以真正的旋钮是 similar_min_cos，0.90 到 0.92 之间正好卡在这个簇的边上。
    similar_min_bigram_coverage: float = _f("PMA_SIMILAR_MIN_COVERAGE", 0.70)
    similar_min_cos: float = _f("PMA_SIMILAR_MIN_COS", 0.92)
    # 防边爆炸：单卡 similar 边上限（人工评审项 2）。similar 是 O(n²) 的边类，
    # 不设上限时一张卡能连出几十条边，图扩展就会被相似边淹没。
    similar_max_per_card: int = _i("PMA_SIMILAR_MAX_PER_CARD", 5)
    # 实体节点的敏感级取值方式（P4.5 §4，R2 决策 = B，见 D-060）：
    #   strict  —— 取「提到它的所有卡」里最严的那一级（P4 原状）。一条 local_only 卡
    #              就能把人物节点封成 local_only，进而封掉它名下全部边 → cloud 图扩展恒为 0；
    #   relaxed —— 只要有一张 api_ok 的卡提到它，节点就算 api_ok；边仍按两端取 max。
    # 实测（真实库 5 条查询，`scripts/p45_r2_measure.py`）：strict 下 cloud 2hop 扩出 0 张卡，
    # relaxed 下扩出 18 张 / 用 59 条边，且返回的卡全部 api_ok（0 泄漏）。
    # 注意切换口径后必须重算一次既有边的敏感级（`edges.refresh_sensitivity`）：
    # 边的敏感级是建边时算好存下来的，只翻这个开关而不刷边，效果等于零。
    entity_sensitivity_mode: str = os.environ.get("PMA_ENTITY_SENS_MODE", "relaxed")
    # 图扩展打分（第 12 条）：score = seed*0.7 + edge*0.2 + recency*0.1
    graph_seed_share: float = _f("PMA_GRAPH_SEED_SHARE", 0.70)
    graph_edge_share: float = _f("PMA_GRAPH_EDGE_SHARE", 0.20)
    graph_recency_share: float = _f("PMA_GRAPH_RECENCY_SHARE", 0.10)

    # ---- P4：软遗忘（第 17–22 条）----
    cooling_after_days: float = _f("PMA_COOLING_AFTER_DAYS", 14.0)
    grayed_after_days: float = _f("PMA_GRAYED_AFTER_DAYS", 30.0)
    archived_after_days: float = _f("PMA_ARCHIVED_AFTER_DAYS", 90.0)
    pinned_importance_threshold: float = _f("PMA_PINNED_IMPORTANCE", 0.85)
    # 复活门槛（第 20 条）：强线索 = 实体命中 + 边置信度，或用户显式查询的高置信命中
    revive_min_edge_confidence: float = _f("PMA_REVIVE_MIN_EDGE_CONF", 0.70)
    revive_min_char_coverage: float = _f("PMA_REVIVE_MIN_COVERAGE", 0.60)
    revive_min_cos: float = _f("PMA_REVIVE_MIN_COS", 0.85)

    # ---- P4：主动性（第 27–31 条）----
    proactivity_level: str = os.environ.get("PMA_PROACTIVE_LEVEL", "L1")
    daily_proactive_limit: int = _i("PMA_DAILY_PROACTIVE_LIMIT", 3)
    night_start_hour: int = _i("PMA_NIGHT_START", 22)
    night_end_hour: int = _i("PMA_NIGHT_END", 7)
    commitment_due_hours: int = _i("PMA_COMMITMENT_DUE_HOURS", 24)

    # ---- P5：多 Agent 协同（第一部分 / 第二部分）----
    # 一次 delegate 最多并行几个能力。不设上限时，「一次意图」会退化成
    # 「把全部专业 Agent 都叫起来」—— 成本与不确定性随能力数量线性增长，
    # 而多出来的那些能力并没有被意图命中，只是陪跑。
    delegate_max_agents: int = _i("PMA_DELEGATE_MAX_AGENTS", 3)
    # 主 Agent 检索候选数。授权层还要按各自 max_cards 裁到 1~3 张，
    # 而被权限剔除的卡片**不会补位**，所以这里必须留余量。
    delegate_retrieve_k: int = _i("PMA_DELEGATE_RETRIEVE_K", 6)

    # ---- P6：导师与受控自进化 ----
    # 洞察生成时的检索候选数。矛盾检测要「找得到两张说得上是同一件事的卡」，
    # 所以比 delegate 宽：那边是派活（候选越多越可能派错），这边是找反例（候选越少越可能漏）。
    insight_retrieve_k: int = _i("PMA_INSIGHT_RETRIEVE_K", 12)
    # 反依赖指标的统计窗口（天）。7 天是任务卡规定的，留成配置是为了能在
    # 语料变多后用同一段代码看 30 天的形状，而不是把 7 写死在查询里。
    anti_dependency_window_days: int = _i("PMA_ANTI_DEPENDENCY_DAYS", 7)
    # 干预率的两条告警线。低于低线 = 用户几乎从不反对（过度信任）；
    # 高于高线 = 提议大多被否（Agent 价值不足）。两者都是「协作失衡」，方向相反。
    intervention_low: float = _f("PMA_INTERVENTION_LOW", 0.15)
    intervention_high: float = _f("PMA_INTERVENTION_HIGH", 0.70)

    # ---- P7：每日巡检 ----
    # 巡检的扫描池上限。「全库最近 N 条」里的 N：太大则每次扫描都要把整库读进内存，
    # 太小则久未更新的老卡永远进不了巡检。200 覆盖当前语料（108 张）且留一倍余量。
    digest_scan_limit: int = _i("PMA_DIGEST_SCAN_LIMIT", 200)
    # 到期窗口（天）。0 表示只报「今天及以前」；默认 3 天，留出赶工时间。
    digest_due_horizon_days: int = _i("PMA_DIGEST_HORIZON_DAYS", 3)
    # 月精度条目的单独窗口（P7.1 / P3）。「月底」解析成月末那天，按 3 天窗口只会在
    # 最后三天才出现，而这类任务通常需要提前准备，所以放宽到 7 天。
    digest_month_horizon_days: int = _i("PMA_DIGEST_MONTH_HORIZON_DAYS", 7)

    # ---- P8：批量摄入 ----
    # 单批上限。设上限不是为了省资源，是为了让「一次失败要重试多少条」有界：
    # 一批 5000 条里第 4000 条炸了，调用方很难只重跑那一截。
    batch_ingest_max_items: int = _i("PMA_BATCH_MAX_ITEMS", 200)

    # ---- P9.3：状态型卡片的滚动与新鲜度 ----
    # 状态卡「多久没更新就该被怀疑」的天数。默认 3 天：短于它，日报/周报级别的
    # 项目节奏会让每张卡都在报警；长于它，一周前的状态会被当成今天的事实。
    #
    # **这个数是告警线，不是过期线**：过线不隐藏、不改状态，只在这张卡旁边挂一句
    # 「已 N 天未更新」。理由：系统不知道项目到底动没动 —— 悄悄降权等于替用户判断，
    # 而把话说在明面上，读的人自己知道该不该去核对。
    stale_status_days: float = _f("PMA_STALE_STATUS_DAYS", 3.0)
    # 停更提醒一次最多报几条。默认 3：2026-11-16 一天冒出 9 条同模板的
    # 「已经 3 天没有更新」，占满整个面板，人看见一屏一样的问句不会动手去打钩，
    # 等于全部失效。上限之外的那些不是不报，是留到前一批处理完再报。
    stale_nudge_limit: int = _i("PMA_STALE_NUDGE_LIMIT", 3)
    # 同一主体两次停更提醒之间至少隔几天。默认 14：卡没更新这件事本身不会因为
    # 被提醒一次就改变，没有冷却期就等于每轮重报同一条（D-241）。
    stale_nudge_cooldown_days: float = _f("PMA_STALE_NUDGE_COOLDOWN_DAYS", 14.0)
    # 就地更新时保留多少条旧版本。保留的是「摘要首段 + 时间」，不是全文 ——
    # 目的是回答「上一次记的是什么」，不是把整段原文再存一遍（原文在 raw_segments）。
    status_revision_keep: int = _i("PMA_STATUS_REVISION_KEEP", 10)
    # 状态意图加权（D-164）：**当前未使用，保留给以后调参**。
    # 第一版按常数加分（+0.10），实测会把「别的项目的状态卡」顶到第一位
    # （无关的状态卡被推到第一），已改成「放宽入闸门 + 靠命中数」，
    # 不加分。留这个字段是为了不必再改一次结构就能试权重。
    status_intent_boost: float = _f("PMA_STATUS_INTENT_BOOST", 0.0)
    # 滚动替代时，把旧卡的摘要承接进新卡 meta.history，最多留几条。
    status_history_keep: int = _i("PMA_STATUS_HISTORY_KEEP", 8)
    # 每条 history / revision 里摘要的截断长度。太短看不出差别，太长会把 meta 撑爆
    # （meta_json 本身有 4000 字符的写入上限）。200 大约是一段进展的核心句。
    status_snippet_chars: int = _i("PMA_STATUS_SNIPPET_CHARS", 200)

    # ---- P2：模型路由 ----
    extract_model: str = os.environ.get("PMA_EXTRACT_MODEL", "deepseek-chat")
    route_model: str = os.environ.get("PMA_ROUTE_MODEL", "deepseek-chat")
    chat_model: str = os.environ.get("PMA_CHAT_MODEL", "deepseek-chat")
    # 降级链：云 → 本地小模型 → 本地规则 → blocked。`ollama:<model>` 形式才启用，
    # 解析不出等于「没有本地兜底」，行为退回到 P10 之前的 blocked（见 pma/local_model.py）。
    fallback_model: str = os.environ.get("PMA_FALLBACK_MODEL", "ollama:qwen3:8b")
    # num_ctx 必须显式传：qwen3:8b 默认 4096，router 的 system prompt + schema 会被
    # 悄悄截断，表现成「答非所问」而不是报错。这里放大到 8192，够放 schema 与卡片摘要。
    local_num_ctx: int = _i("PMA_LOCAL_NUM_CTX", 8192)
    # 8B 模型冷启动首 token 可能要十几秒，超时按分钟级给；超过就如实记 timeout 并 blocked。
    local_timeout_s: float = _f("PMA_LOCAL_TIMEOUT", 90.0)
    deepseek_base_url: str = os.environ.get("PMA_DEEPSEEK_BASE", "https://api.deepseek.com")
    deepseek_timeout_s: float = _f("PMA_DEEPSEEK_TIMEOUT", 30.0)
    deepseek_max_retries: int = _i("PMA_DEEPSEEK_RETRIES", 2)

    # ---- P2：MCP 暴露模式 ----
    # cloud：云模型会话，过滤/拒绝 local_only；local：本地模型会话，可返回
    exposure: str = os.environ.get("PMA_EXPOSURE", "local")

    # HTTP
    host: str = os.environ.get("PMA_HOST", "127.0.0.1")
    port: int = _i("PMA_PORT", 8077)
    token_file: str = os.environ.get("PMA_TOKEN_FILE", os.path.join(ROOT, "data", "pma.token"))

    def as_dict(self) -> dict:
        d = asdict(self)
        d["weights"] = self.weights.as_dict()
        return d


CONFIG = Config()


# ---------------------------------------------------------------- 审计路径闸

# 裸跑拒写闸（D-186 D）。21:09 事故的复发口：脚本把业务库指到副本，却忘了设
# `PMA_AUDIT_DIR`，于是审计 JSONL 照旧写进项目 `audit/` —— 副本上的演练、遗忘清理、
# 标定全部记成生产历史，事后只能按 ts+action+target 三元组一条条挖出来（D-182 挖了 224 行）。
#
# 判据与开关都放这里，是因为它们描述的是「这台机器上的库与项目是什么关系」，
# 属于配置事实；`audit._guard_isolation` 只负责在写审计时问一次。
# 关掉的口子留一行注释：`PMA_AUDIT_PATH_GATE=0`。开关存在本身进 decisions.md。
AUDIT_PATH_GATE_ENV = "PMA_AUDIT_PATH_GATE"
_FALSY = ("0", "false", "off", "no", "disabled")


def path_outside_root(path: str | None = None) -> bool:
    """这个库路径是否在项目根目录之外（副本库、/tmp 冒烟库、别的项目里的库）。"""
    target = os.path.abspath(os.path.expanduser(path or CONFIG.db_path))
    root = os.path.abspath(ROOT) + os.sep
    return not target.startswith(root)


def audit_path_gate_enabled() -> bool:
    """裸跑拒写闸是否开启（默认开启；显式给 0/false/off/no/disabled 才关）。"""
    raw = (os.environ.get(AUDIT_PATH_GATE_ENV) or "1").strip().lower()
    return raw not in _FALSY
