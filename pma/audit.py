"""audit 追加器（PMA 与 scripts/audit.py 共用一份实现）。

存储是双写：

1. `audit/audit-YYYY-MM-DD.jsonl` —— 追加文件，**事实来源**。进程崩了、库被锁了，
   记录仍在；每行一条 JSON，一行一条不容易被编辑器/工具重排。
2. `audit` 表（migration 005 起）—— 可查询的镜像，供归因查询使用。
   写不进去不阻断业务（审计不该让写操作失败），但会在 JSONL 行里标
   `db_indexed=false`，所以「映射漏了哪几条」是可以查出来的，不是黑箱。

归因字段在 P3.5 从 `card`（自由文本，实际被默认值填成了 P1）换成 `card_id`（真实卡片 id）：

- `card` 列**冻结**：历史值一个不动，新写入一律写 `'legacy'`（列是 NOT NULL，
  新记录没有这个信息，用 'legacy' 明示「这列对新记录无意义」）；
- `append()` 不再接受 `card=`，传了直接 TypeError —— 默认值消失后，
  「没填归因」表现为 NULL，而不是伪装成某张卡；
- 新查询走视图 `v_audit_attribution`：它**不暴露** `card` 列，只给 `card_id` 与
  `attribution_note`（attributed / unattributed / legacy_unattributable）。

`actor` 是**受控词表**（P2 任务卡要求按 user/agent/calibrate/eval/system 区分归因）：
一旦允许随手写字符串，事后就无法按来源切分，审计会退化成流水账。
不是这五个值的一律拒绝写入 —— 宁可写不进去，也不要写进去一条归不了因的记录。

注意这条约束的**边界**：它是写入期规则，不是数据层规则。P2 之前写入的 31.7k 行
用的是进程级 actor（`pma` / `moro` / `seed_demo` / `seed_p2`），不在词表里。
所以 `audit` 表**不加** actor 的 CHECK —— 加了就只能二选一：改掉历史值，或者丢掉历史。
两者都不可接受。写入期由 append() 把关，历史行原样留着。

## 隔离检查（P4.5 §2）

`PMA_AUDIT_DIR` 未设置时按 actor 分流：

- `eval` / `calibrate` —— **抛 `AuditIsolationError`**，一个字节都不写。评测与标定应当跑在
  副本上；它们混进真实审计会直接污染两类判据：归因统计，以及 `proactivity` 的
  「今天已经主动发过几条」这种**用当天审计行数当预算账本**的逻辑（P4 就踩过，见 D-047）。
  所以这里选择吵着失败，而不是安静地写进去。
- `user` / `agent` / `system` —— 允许写默认目录（服务进程本来就该写真实审计），
  但额外追加一条 `audit.warn`；如果进程显式声明了 `PMA_AUDIT_REAL=1`（变更类脚本：
  迁移、建边、手动 audit CLI 本来就该写真实轨迹），则不提醒 —— 否则每次 CLI 调用都会
  留下一条 warn，真实审计反而更难读。这个声明只免提醒，**不放行** `eval` / `calibrate`。

`audit.warn` **每个进程每个 actor 只发一次**（不是每条前置一行）。理由：uvicorn 服务进程
从不设 `PMA_AUDIT_DIR`，若逐条告警，真实审计会被翻倍成「一条动作 + 一条告警」的噪声流，
告警本身也就失去信号意义。一次进程级提醒足以说明「这个进程没做隔离」，且不会改变
审计的可读性与数量级。真实审计里已有 30k+ 行属于这种正常写入，不需要为此多出 30k 行告警。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

_LOCK = threading.Lock()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# user      —— 用户在界面上直接触发的动作（反馈、确认）
# agent     —— 模型/智能体发起的动作（路由、建任务、改状态）
# calibrate —— 阈值标定
# eval      —— 评测
# system    —— 系统自身（启动、迁移、种子数据、边界拒绝）
ACTORS = ("user", "agent", "calibrate", "eval", "system")
DEFAULT_ACTOR = "system"

# 冻结列的填充值：新记录不再有「属于哪张任务卡」这个信息，写 'legacy' 而不是继续编一个 P1。
CARD_PLACEHOLDER = "legacy"

# 归因查询走视图，别直接查 audit.card（那一列对新记录恒为 'legacy'，查它等于自欺）。
ATTRIBUTION_VIEW = "v_audit_attribution"

# 镜像写失败时最多等这么久。审计是旁路，不能因为库里有长事务就把接口拖住 10 秒。
DB_WRITE_TIMEOUT_S = 0.25

# 隔离开关：设置了它才算「这个进程明确知道自己的审计写到哪」。
ISOLATION_ENV = "PMA_AUDIT_DIR"
# 「本进程就是要写真实审计」的显式声明（变更类脚本用）。它只免掉 warn，不放行 eval/calibrate。
REAL_ENV = "PMA_AUDIT_REAL"
# 这两类身份只允许写隔离目录：它们的存在意义就是「跑在副本上」。
STRICT_ACTORS = ("eval", "calibrate")
# 已经提醒过「未隔离」的 actor（进程级）。逐条告警会把真实审计翻倍成噪声，见模块 docstring。
_WARNED_UNISOLATED: set[str] = set()


class AuditIsolationError(RuntimeError):
    """未设置 PMA_AUDIT_DIR 却以评测/标定身份写审计 —— 拒绝落盘。"""


class AuditPathError(AuditIsolationError):
    """业务库在项目根之外（副本/临时库）却没隔离审计 —— 拒绝落盘。

    继承 `AuditIsolationError` 是刻意的（同族）：所有「没隔离就别写」的调用方
    与测试，用同一个 except 就能同时接住两种原因，不必挨个改。
    """


def is_isolated() -> bool:
    """当前进程是否显式指定过审计目录。"""
    return bool(os.environ.get(ISOLATION_ENV))


def real_audit_declared() -> bool:
    """当前进程是否显式声明「就是要写真实审计」（`PMA_AUDIT_REAL=1`）。"""
    return os.environ.get(REAL_ENV) == "1"


def audit_dir() -> str:
    """默认 audit/，可用 PMA_AUDIT_DIR 覆盖（单测用它隔离，避免污染当日真实审计）。"""
    return os.environ.get("PMA_AUDIT_DIR", os.path.join(ROOT, "audit"))


def audit_path(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc).astimezone()
    return os.path.join(audit_dir(), f"audit-{now:%Y-%m-%d}.jsonl")


def db_path() -> str:
    """镜像库路径。

    `PMA_AUDIT_DB` 优先（单测把镜像指到临时库，避免测试行落进真实库）；
    否则用 CONFIG.db_path（它本身已读 PMA_DB）。
    """
    override = os.environ.get("PMA_AUDIT_DB")
    if override:
        return override
    from .config import CONFIG  # 局部导入：db 模块顶层 import 了 audit，顶层互引会炸

    return CONFIG.db_path


def _insert_row(record: dict) -> tuple[bool, str]:
    """把一行写进 audit 表。失败返回 (False, 原因)，由调用方记在 JSONL 行里。"""
    try:
        conn = sqlite3.connect(db_path(), timeout=DB_WRITE_TIMEOUT_S)
    except sqlite3.Error as exc:
        return False, f"{type(exc).__name__}: {exc}"
    try:
        conn.execute("PRAGMA busy_timeout = %d" % int(DB_WRITE_TIMEOUT_S * 1000))
        conn.execute(
            "INSERT INTO audit(ts, card, card_id, actor, action, target, result, detail,"
            " audit_schema_version) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                record["ts"], CARD_PLACEHOLDER, record["card_id"], record["actor"],
                record["action"], record["target"], record["result"], record["detail"],
                record["audit_schema_version"],
            ),
        )
        conn.commit()
        return True, ""
    except sqlite3.Error as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


def _emit(record: dict) -> dict:
    """落盘一条已经构造好的记录：先表镜像，再 JSONL。"""
    indexed, why = _insert_row(record)
    record["db_indexed"] = indexed
    if not indexed:
        record["db_error"] = why

    path = audit_path(datetime.fromisoformat(record["ts"]))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = json.dumps(record, ensure_ascii=False)
    with _LOCK:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return record


def _build(now: datetime, *, actor: str, action: str, target: str, detail: str,
           result: str = "ok", card_id: str | None = None,
           audit_schema_version: int = 2) -> dict:
    return {
        "ts": now.isoformat(timespec="seconds"),
        "card": None,
        "card_id": card_id or None,
        "audit_schema_version": audit_schema_version,
        "actor": actor,
        "action": action,
        "target": target,
        "result": result,
        "detail": " ".join(str(detail).splitlines()).strip(),
    }


def _guard_path(action: str, target: str) -> None:
    """裸跑拒写（D-186 D）：业务库不在项目根下、又没设 PMA_AUDIT_DIR → 拒绝落盘。

    判的是**业务库与项目的相对关系**，不是身份。21:09 那次事故的 actor 是 `system`，
    按身份白名单（STRICT_ACTORS）根本拦不住：脚本明明指着副本库，审计却照旧写进
    项目 `audit/`，一次演练把 224 行记成了生产历史。

    库在项目外 ⇒ 这次运行的对象是副本/临时库 ⇒ 它的审计也该落在副本这边。
    开关与判据都在 `pma/config.py`（`PMA_AUDIT_PATH_GATE=0` 可显式关），默认开。
    """
    from .config import CONFIG, audit_path_gate_enabled, path_outside_root

    if not audit_path_gate_enabled() or not path_outside_root():
        return
    raise AuditPathError(
        f"业务库 {CONFIG.db_path} 在项目根目录之外，但未设置 {ISOLATION_ENV}："
        f"审计会写进项目真实审计（action={action!r} target={target!r} 未落盘）。\n"
        f"跑副本/临时库时先调 scripts/_audit_isolation.isolate_audit()（或自己导出 "
        f"{ISOLATION_ENV} 与 PMA_AUDIT_DB）；确实不需要隔离时，显式设 PMA_AUDIT_PATH_GATE=0。"
    )


def _guard_isolation(now: datetime, actor: str, action: str, target: str) -> None:
    """未隔离时的分流：库在项目外或身份是评测/标定，直接拒绝；其余允许但提醒一次。"""
    if is_isolated():
        return
    _guard_path(action, target)
    if actor in STRICT_ACTORS:
        raise AuditIsolationError(
            f"actor={actor!r} 写审计但未设置 {ISOLATION_ENV}：评测/标定必须跑在副本上"
            f"（action={action!r} target={target!r} 未落盘）。"
            f"脚本入口请先调用 scripts/_audit_isolation.isolate_audit()。"
        )
    if real_audit_declared():
        # 变更类脚本（迁移、建边、手动 audit CLI）本来就是往真实审计里写，
        # 它们用 PMA_AUDIT_REAL=1 声明过意图 —— 再提醒一遍只是给每次 CLI 调用加噪声。
        return
    with _LOCK:
        if actor in _WARNED_UNISOLATED:
            return
        _WARNED_UNISOLATED.add(actor)
    _emit(_build(
        now, actor="system", action="audit.warn", target=audit_dir(),
        detail=(f"actor={actor} 在未设置 {ISOLATION_ENV} 的进程里写真实审计"
                f"（本进程首次，后续不再重复提醒）；若这是一次性脚本，应改用 "
                f"scripts/_audit_isolation.isolate_audit() 把审计写到临时目录"),
    ))


def append(
    action: str,
    target: str,
    detail: str = "",
    result: str = "ok",
    actor: str = DEFAULT_ACTOR,
    *,
    card_id: str | None = None,
    audit_schema_version: int = 2,
) -> dict:
    """追加一条审计记录：先写表镜像，再写 JSONL，最后返回落盘的那条记录。

    detail 里的换行会被压平成单个空格，保证一行一条。
    `card_id` 只接受字符串或 None：允许随便塞别的类型，归因就会混进 0 / False / dict。
    """
    if result not in ("ok", "fail", "skip"):
        raise ValueError(f"invalid audit result: {result}")
    if actor not in ACTORS:
        raise ValueError(f"invalid audit actor: {actor!r}，只允许 {ACTORS}")
    if card_id is not None and not isinstance(card_id, str):
        raise TypeError(f"card_id 必须是 str 或 None，收到 {type(card_id).__name__}")
    if audit_schema_version < 2:
        # 1 是「迁移前写入」的历史版本号，append 写入的记录不可能是历史记录。
        raise ValueError(f"append 只能写 audit_schema_version>=2，收到 {audit_schema_version}")

    now = datetime.now(timezone.utc).astimezone()
    _guard_isolation(now, actor, action, target)
    record = _build(now, actor=actor, action=action, target=target, detail=detail,
                    result=result, card_id=card_id,
                    audit_schema_version=audit_schema_version)
    return _emit(record)


def read_all(path: str | None = None) -> list[dict]:
    path = path or audit_path()
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def read_attribution(conn, *, action: str | None = None,
                     note: str | None = None, limit: int = 200) -> list[dict]:
    """按视图查归因（新查询的唯一入口；不碰 audit.card）。"""
    sql = f"SELECT * FROM {ATTRIBUTION_VIEW}"
    where, params = [], []
    if action:
        where.append("action = ?")
        params.append(action)
    if note:
        where.append("attribution_note = ?")
        params.append(note)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]
