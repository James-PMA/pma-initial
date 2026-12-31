"""两道机械闸：把两条「只能靠记着」的规矩，换成会返回非零的退出码。

对应错题本里的两类错：

  partial_change        范围没界全 —— 改了一批，只验了改过的那一处
  side_effect_leftover  副作用没清理 —— 想写 A，结果多出了 B

为什么必须做成机械的：错题本把 `status` 分四档，`guarded` 的定义是「有机械校验
或对手方判据」，`text_only` 是「只有文字规矩，靠自觉」。这两类错此前都停在
`text_only`（其中 `partial_change` 一条连措施都没有）。文字规矩是否生效，取决于
我有没有读到、有没有想起来；闸不取决于任何人。

## 两道闸各管什么

**残留闸（residue）** 回答：改完之后，旧值还在不在别的地方活着。
批量改名只改 `name` 不改 `prompt`，就是残留；通配扫进备份目录，也是范围外的东西
被当成了目标。闸的做法是把「不该再出现的串」拿去扫全库/全树，逐行给 `位置:行号`。

**副作用闸（side_effect）** 回答：这次写操作，除了它声称要写的东西，还动了什么。
做法是写前写后各拍一次全表指纹，差集里凡是没申报的表，一律列出来。
它**不负责撤销** —— 目标路径大多在内部已经 commit，撤不回来。它负责的是「当场
看见」，而不是「过两天偶然发现」。

## 一条必须说清的边界

闸只能拦**它被调用时**的错，管不了「什么时候该调用」。所以残留闸是充分条件而非
必要条件：跑了并通过，说明没残留；没跑，什么都不能说明。调用时机属于流程，写在
AGENTS.md 的收尾清单里，不在这份代码里 —— 把它写进代码就等于假装自动。

## 命中不是结论（2026-11-05 补，血的教训）

**文字匹配只能定位，不能定性，也不算证据。** 它告诉你「这里有这个串」，仅此而已。
一个串算不算问题，取决于它在**上下文里干什么活**——那只能读出来，不能算出来。

命中分三类：

1. **功能性引用** —— 会被执行、会被读成值、决定行为。脚本名 `vp_three_pool.py`、
   表名、字段值、调度表达式。这一类是**真 bug**，改漏了会跑错口径。
2. **约束性提及** —— 禁止清单、边界声明。「不许改某几个池的文件」属于这一类：
   它点名的那几个对象**本来就该是那几个**，改成新名字反而会把约束扩大到不该管的地方。
3. **说明性留档** —— 注释、文档、历史记录里提到旧名字，属于可接受。

判据只有一条：**说得出「不改会怎样」的具体后果，才算问题。** 说不出，就是没问题。

实例：某条约束写着「不改前三个阶段任何文件」，闸命中了「阶段」类字串；但该约束
禁止的是污染已跑定的前序产物，而流程本身需要写自己的输出文件。闸报得没错（串确实
在），定性错了（那是第 2 类）。见错题本 `raw_hit_overread`。

**所以命中输出一律保留完整原文，不截断。** 曾经截到 240 字，恰好切掉了判断所需的
上下文——断章取义的机制就是截断，不是心态。宁可输出长，也不要给一个能读错的东西。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from typing import Iterable

from . import audit

# 四个字母及以内的 ASCII 词自动加词边界。这条规则不是洁癖，是 `evidece_gap`
# 那张卡的直接产物：`fee` 命中 `feedback`、`pay` 命中 `payload`、`rate` 命中
# `generate`。短词不加边界，命中率很高、准确率很低。
WORD_BOUNDARY_MAX = 4

# 扫描时默认跳过的目录：这些是产物或依赖，扫它们只会制造噪声。
DEFAULT_IGNORE_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".next", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".idea", ".DS_Store",
    "_raw", "backup", "backups",
})


class GuardError(RuntimeError):
    """闸自己出问题（参数不对、路径不存在），不是被闸拦下的错。"""


class UnexpectedSideEffect(GuardError):
    """写操作动了没申报的表。"""


# ---------------------------------------------------------------- 模式编译


def compile_patterns(patterns: Iterable[str], *,
                     force_boundary: bool | None = None) -> list[tuple[str, re.Pattern]]:
    """把待查的串编译成「原文 + 正则」。

    `force_boundary` 默认按长度自动决定；显式传 True/False 可覆盖。
    中文串不加 `\\b` —— Python 的 `re` 里 `\\b` 只在 ASCII 词与边界之间成立，
    给中文加边界等于把匹配条件改成「前面必须是英文」，是错的。
    """
    out: list[tuple[str, re.Pattern]] = []
    for raw in patterns:
        term = (raw or "").strip()
        if not term:
            continue
        is_ascii_word = bool(re.fullmatch(r"[A-Za-z0-9_./:-]+", term))
        need_boundary = (force_boundary if force_boundary is not None
                         else is_ascii_word and len(term) <= WORD_BOUNDARY_MAX)
        flags = re.IGNORECASE if is_ascii_word else 0
        body = re.escape(term)
        out.append((term, re.compile(rf"\b{body}\b" if need_boundary else body, flags)))
    if not out:
        raise GuardError("至少给一个待查的串；空清单会永远「通过」，那比不跑更危险")
    return out


# ---------------------------------------------------------------- 残留闸


def _hit(where: str, lineno: int | None, pattern: str, text: str,
         column: str | None = None) -> dict:
    # 原文不截断。这里原本截到 240 字，正好把 `不改前三池任何文件` 所在那段 prompt
    # 的上下文切掉了 —— 短的那 240 字里看不出这个自动化自己要写 s3_cand.json，
    # 于是我把一句范围约束读成了改名残留。断章取义的机制就是截断，不是心态。
    return {
        "where": where,
        "line": lineno,
        "column": column,
        "pattern": pattern,
        "text": text.strip(),
    }


def scan_text(text: str, patterns, *, where: str,
              column: str | None = None) -> list[dict]:
    """逐行扫一段文本。保留整行原文，因为「命中词被更长的词包住」这个判断
    只能由人看着原文做 —— 这正是 `evidence_gap` 那张卡的核心。"""
    hits: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for term, rx in patterns:
            if rx.search(line):
                hits.append(_hit(where, lineno, term, line, column))
    return hits


def residue_in_files(paths, patterns, *, suffixes=None,
                     ignore_dirs=DEFAULT_IGNORE_DIRS,
                     ignore_lines=(),
                     limit: int = 500) -> list[dict]:
    """扫文件树。`paths` 可以是文件也可以是目录。"""
    compiled = compile_patterns(patterns)
    ignore_rx = [re.compile(p) for p in ignore_lines]
    hits: list[dict] = []
    for root in paths:
        root = os.path.expanduser(root)
        if not os.path.exists(root):
            raise GuardError(f"路径不存在：{root}")
        walk = [(os.path.dirname(root), [], [os.path.basename(root)])] if os.path.isfile(root) \
            else os.walk(root)
        for dirpath, dirnames, filenames in walk:
            dirnames[:] = [d for d in dirnames if d not in ignore_dirs]
            for name in filenames:
                if suffixes and not name.endswith(tuple(suffixes)):
                    continue
                full = os.path.join(dirpath, name)
                try:
                    with open(full, encoding="utf-8", errors="strict") as fh:
                        text = fh.read()
                except (UnicodeDecodeError, OSError):
                    continue
                for h in scan_text(text, compiled, where=full):
                    if any(rx.search(h["text"]) for rx in ignore_rx):
                        continue
                    hits.append(h)
                    if len(hits) >= limit:
                        return hits
    return hits


def residue_in_db(conn: sqlite3.Connection, patterns, *,
                  tables=None, limit: int = 500) -> list[dict]:
    """扫 SQLite 全库的所有 TEXT 列。

    为什么扫全部列而不是指定列：改名漏改 `prompt` 那次，正是因为我只看了
    `name`。闸如果也要我先说清「查哪几列」，它就退化成同一种自我确认。
    """
    compiled = compile_patterns(patterns)
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        " ORDER BY name").fetchall()
    names = [r[0] for r in rows] if tables is None else list(tables)
    hits: list[dict] = []
    for table in names:
        try:
            cols = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        except sqlite3.DatabaseError:
            continue
        text_cols = [c[1] for c in cols
                     if (c[2] or "").upper().startswith("TEXT") or c[2] in ("", None)]
        if not text_cols:
            continue
        has_id = any(c[1] == "id" for c in cols)
        select = ", ".join(f'"{c}"' for c in (["id"] if has_id else []) + text_cols)
        try:
            data = conn.execute(
                f'SELECT {select} FROM "{table}" LIMIT 5000').fetchall()
        except sqlite3.DatabaseError:
            continue
        for row in data:
            keys = row.keys()
            row_id = row["id"] if "id" in keys else "?"
            for col in text_cols:
                value = row[col]
                if not isinstance(value, str):
                    continue
                for h in scan_text(value, compiled,
                                   where=f"{table}#{row_id}", column=col):
                    hits.append(h)
                    if len(hits) >= limit:
                        return hits
    return hits


# ---------------------------------------------------------------- 副作用闸

# FTS 影子表的行 id 由 SQLite 内部维护（段合并、docsize 计数都会自己动），
# 不带业务语义。列成常量而不是散在判断里，是为了**排除清单可枚举、可测试**：
# 多排一张表、少排一张表，都能在 review 和测试里被看见。
SHADOW_TABLES = (
    "cards_fts_data",
    "cards_fts_idx",
    "cards_fts_content",
    "cards_fts_docsize",
    "cards_fts_config",
)


def _table_names(conn, tables=None) -> list[str]:
    if tables is not None:
        return list(tables)
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        " ORDER BY name") if r[0] not in SHADOW_TABLES]


def _norm_cell(value) -> str:
    """把单元格规范成一个可比较的字符串。

    带类型前缀是刻意的：`1`（整数）与 `'1'`（文本）在 SQLite 里不相等，
    规范化后也不该相等 —— 否则一次类型改动会被当成「没变」。
    """
    if value is None:
        return "null"
    if isinstance(value, bytes):
        return "blob:" + hashlib.sha256(value).hexdigest()
    if isinstance(value, bool):
        return "int:1" if value else "int:0"
    if isinstance(value, int):
        return f"int:{value}"
    if isinstance(value, float):
        return f"real:{value!r}"
    return "text:" + str(value)


def _row_hashes(conn, table: str) -> frozenset[str] | None:
    """一张表所有行的内容指纹集合。行序无关，所以先排序再哈希。"""
    try:
        cur = conn.execute(f'SELECT * FROM "{table}"')
    except sqlite3.DatabaseError:
        return None
    names = [d[0] for d in cur.description or ()]
    if not names:
        return None
    out = set()
    for row in cur:
        body = json.dumps([_norm_cell(v) for v in row], ensure_ascii=False)
        out.add(hashlib.sha256(body.encode("utf-8")).hexdigest())
    return frozenset(out)


def snapshot(conn, tables=None, *, content: bool = False) -> dict[str, dict]:
    """给每张表拍一次指纹。

    `content=False`（写路径默认）记 id 集合，便宜；没有 `id` 列的表只能记行数。
    `content=True`（CLI 默认）记**规范化后的行哈希集合**：行内任何一列改了都会变，
    所以「改一条已有行」也能被抓到，而不只是「多一条少一条」。

    id 一律转成字符串：快照要能落成 JSON（`guard.py snap --out`），JSON 读回来
    数字会变字符串。2026-11-08 之前的实现没做这步转换，于是「静置连拍两次」
    也报 `audit +1186 -1186` —— int 集合与 str 集合求差，全表恒不相等。
    闸误报比没有闸更糟：它训练人忽略闸。
    """
    out: dict[str, dict] = {}
    for table in _table_names(conn, tables):
        try:
            cols = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            if not cols:
                continue
            if content:
                hashes = _row_hashes(conn, table)
                if hashes is None:
                    continue
                out[table] = {"count": len(hashes), "ids": None, "hashes": hashes}
                continue
            has_id = any(c[1] == "id" for c in cols)
            if has_id:
                ids = frozenset(str(r[0]) for r in conn.execute(f'SELECT id FROM "{table}"'))
                out[table] = {"count": len(ids), "ids": ids, "hashes": None}
            else:
                n = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                out[table] = {"count": int(n), "ids": None, "hashes": None}
        except sqlite3.DatabaseError:
            continue
    return out


def _changed_rows(before: dict, after: dict):
    """两边都带同一口径的指纹时返回 (added, removed)，否则 None。"""
    if before.get("hashes") is not None and after.get("hashes") is not None:
        return after["hashes"] - before["hashes"], before["hashes"] - after["hashes"]
    if before.get("ids") is not None and after.get("ids") is not None:
        return set(after["ids"]) - set(before["ids"]), set(before["ids"]) - set(after["ids"])
    return None


def diff_snapshots(before: dict, after: dict) -> dict[str, dict]:
    """返回发生变化（或新增/消失）的表。没变化的表不进结果，避免噪声。

    比较口径按「两边都有什么」自动选：都有行哈希就按内容比（能抓到改一行），
    否则退回 id 集合，再退回行数。这样旧格式的快照文件仍然可用。
    """
    out: dict[str, dict] = {}
    for table in sorted(set(before) | set(after)):
        b, a = before.get(table), after.get(table)
        if b is None:
            out[table] = {"added": a["count"], "removed": 0, "created_table": True}
            continue
        if a is None:
            out[table] = {"added": 0, "removed": b["count"], "dropped_table": True}
            continue
        pair = _changed_rows(b, a)
        if pair is not None:
            added, removed = pair
            if added or removed:
                out[table] = {"added": len(added), "removed": len(removed),
                              "added_ids": sorted(map(str, added))[:20]}
        elif b["count"] != a["count"]:
            out[table] = {"added": max(0, a["count"] - b["count"]),
                          "removed": max(0, b["count"] - a["count"])}
    return out


class WriteScope:
    """一次写操作的副作用账本。退出上下文后才算完，因为差异要等写完。"""

    def __init__(self, *, label: str, allow: frozenset[str]):
        self.label = label
        self.allow = allow
        self.diff: dict[str, dict] = {}
        self.unexpected: dict[str, dict] = {}

    @property
    def clean(self) -> bool:
        return not self.unexpected

    def as_dict(self) -> dict:
        return {"label": self.label, "changed": self.diff, "unexpected": self.unexpected}


@contextmanager
def write_scope(conn, *, allow, label: str = "write", raise_on_unexpected: bool = False):
    """包一次写操作，退出时对账。

    默认不抛异常：多数写路径内部已经 commit，此刻抛错会让调用方以为没写成功，
    于是重试 —— 从「多了两条任务」变成「多了四条任务」。所以默认行为是如实上报
    `unexpected`，由调用方决定怎么处置；需要硬失败时显式传 `raise_on_unexpected=True`。
    """
    scope = WriteScope(label=label, allow=frozenset(allow))
    before = snapshot(conn)
    try:
        yield scope
    finally:
        scope.diff = diff_snapshots(before, snapshot(conn))
        scope.unexpected = {
            t: d for t, d in scope.diff.items()
            if t not in scope.allow and (d.get("added") or d.get("removed"))
        }
        # 审计的 result 只有 ok / fail / skip 三档（表里有 CHECK），没有 warn。
        # 泄漏记为 `fail` 是刻意的：这套审计里 fail 表示「这次动作没干净完成」，
        # 不是「数据没写进去」—— `sensitivity.py` 的拒绝、`evolution.py` 的校验不通过
        # 都记 fail，语义一致。写成功了但多动了表，同样属于没干净完成。
        audit.append(
            action="guard.side_effect",
            target=label,
            detail=(("未申报副作用：" if scope.unexpected else "")
                    + f"changed={sorted(scope.diff) or '-'} "
                      f"unexpected={sorted(scope.unexpected) or '-'}"),
            result="fail" if scope.unexpected else "ok",
        )
    if scope.unexpected and raise_on_unexpected:
        raise UnexpectedSideEffect(
            f"{label} 动了没申报的表：{sorted(scope.unexpected)}。")


# ---------------------------------------------------------------- 目标闸


class TargetMismatch(GuardError):
    """批量处理的目标清单与预期不符。"""


def assert_targets(actual, *, expect: int | None = None,
                   names: Iterable[str] | None = None,
                   label: str = "目标") -> list:
    """在处理之前先把清单钉死。

    这是 `partial_change` 第一起事故（通配把备份目录扫进批量循环，产出一个
    12.72 秒的畸形文件）的机械解：不是「下次别看错」，是「数量不对就别开工」。
    """
    actual = list(actual)
    if expect is not None and len(actual) != expect:
        raise TargetMismatch(
            f"{label} 数量不符：预期 {expect}，实际 {len(actual)}。"
            f"开工前先看清单，别先跑：{sorted(map(str, actual))[:10]}")
    if names is not None:
        want, got = set(map(str, names)), set(map(str, actual))
        if want != got:
            raise TargetMismatch(
                f"{label} 名单不符：多 {sorted(got - want)[:10]}，少 {sorted(want - got)[:10]}")
    return actual


# ---------------------------------------------------------------- 入库闸（敏感文件）

# 判定只看路径，不看内容。为什么：内容扫描（正则找 token 形态）会漏，token
# 有无数种写法；路径规则可枚举、可测试、不会随时间退化。**看不出来不等于没有**，
# 所以闸的职责是「这类文件一律别进仓库」，而不是「猜它里面有没有秘密」。
#
# 三类分开报，因为处置不同：
#   credential 删了可能把别人的运行环境弄坏，要先确认它是谁的
#   database   运行态数据，永远不该入库（含 local_only 正文）
#   backup     备份副本，体积大且内容等于某个库的当时快照
SENSITIVE_GLOBS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("credential", "凭据/私钥", (
        ".env", ".env.*", ".netrc", "id_rsa*", "id_ed25519*",
        "*.token", "*.key", "*.pem", "*.p12", "*.pfx", "*.jks", "*.keystore")),
    ("database", "运行态数据库", (
        "*.db", "*.db-wal", "*.db-shm", "*.db-journal", "*.sqlite", "*.sqlite3")),
    ("backup", "备份副本", (
        "*.bak", "*.bak-*", "*.db-*", "*.orig", "*.rej", "*.swp", "*~")),
)

# 豁免：模板文件里没有真实值，拦住它只会逼人加 --no-verify。
SENSITIVE_EXEMPT = ("*.example", "*.sample", "*.template", "*.dist", "*.example.*")

# 超过这个体积就当运行态产物看（只提醒、不拦 —— 大文件的合法来源太多，
# 比如测试样本、字体、截图。误拦的代价是有人开始习惯 --no-verify，那更糟）。
BIG_FILE_BYTES = 4 * 1024 * 1024

BLOCKING_KINDS = frozenset({"credential", "database", "backup"})


def sensitive_hits(paths: Iterable[str], *, root: str | None = None,
                   max_bytes: int | None = BIG_FILE_BYTES) -> list[dict]:
    """待入库清单里有没有「进了就还不回来」的文件。

    为什么必须有这道闸：`.gitignore` 管的是「新文件默认不进」，管不了另外三种 ——
    `git add -f`、改名后的旧文件、`.gitignore` 自己漏了一条。2026-11-05 就是第三种：
    `data/*.db` 匹配不到 `data/pma.db.bak-before-status-subjects-20261105`，
    12MB 的完整库副本已经进了暂存区。

    而一旦提交，删掉也不算干净 —— 历史里留着全文，只能 rewrite 才算消掉。
    所以闸必须卡在 commit 之前：`push` 之前已经晚了。

    `root` 用于解析相对路径的体积；找不到文件（已删除的条目）跳过而不报错。
    """
    hits: list[dict] = []
    for raw in paths:
        path = (raw or "").strip()
        if not path:
            continue
        base = os.path.basename(path.rstrip("/")).lower()
        if any(fnmatch.fnmatch(base, g) for g in SENSITIVE_EXEMPT):
            continue
        matched = False
        for kind, reason, globs in SENSITIVE_GLOBS:
            if any(fnmatch.fnmatch(base, g) for g in globs):
                hits.append({"path": path, "kind": kind, "reason": reason})
                matched = True
                break
        if matched or not max_bytes:
            continue
        full = os.path.join(root, path) if root else path
        try:
            size = os.path.getsize(full)
        except OSError:
            continue
        if size > max_bytes:
            hits.append({
                "path": path, "kind": "bloat", "size": size,
                "reason": f"{size / 1048576:.1f} MB，超 {max_bytes / 1048576:.0f} MB",
            })
    return hits


def blocking_hits(hits: Iterable[dict]) -> list[dict]:
    """挑出该拦的。体积告警（bloat）只提醒 —— 见 BIG_FILE_BYTES 的注释。"""
    return [h for h in hits if h["kind"] in BLOCKING_KINDS]


# ---------------------------------------------------------------- 已知写允许表

# `POST /cards` 会碰的表。超过这个集合就是未申报副作用。
# 这份清单本身也需要定期核对 —— 它一旦放宽成「所有表」，闸就失效了。
CARD_WRITE_ALLOW = frozenset({
    "cards", "cards_fts", "cards_fts_data", "cards_fts_idx",
    "cards_fts_content", "cards_fts_docsize", "cards_fts_config",
    "entities", "card_entities", "card_embeddings", "raw_segments",
    "tasks", "task_events", "audit", "sqlite_sequence",
})

# `POST /cards/update` 只改这张卡自己。**比 create 窄是故意的**：
# 就地更新不该顺手派生任务、也不该新增实体（内容换了不代表世界多了个人）。
# 少了这两张表，一旦 update 真的动了 tasks，闸会当场报出来而不是被白名单吞掉。
CARD_UPDATE_ALLOW = frozenset({
    "cards", "cards_fts", "cards_fts_data", "cards_fts_idx",
    "cards_fts_content", "cards_fts_docsize", "cards_fts_config",
    "card_embeddings", "raw_segments", "memory_versions", "audit", "sqlite_sequence",
})


# ---------------------------------------------------------------- 规则落卡闸

# 「这句话是要记住的规矩」的判据。命中即认为该条决策属于规则类，必须能在
# decisions.md 里指到一张 PMA 卡 —— 只写仓库文档不算记住：文档在压缩后最先丢，
# 也不会被 pma_search 检索到（2026-11-08 用户强调，同一天已复发一次）。
RULE_HINTS = ("规矩", "规则", "口径", "长期有效", "用户设定",
              "不许", "以后都", "约定", "标准动作")

# 卡号形态：ec_ + 足够长的十六进制。写短了容易和别的标识撞上，所以从 8 位起。
CARD_REF_RE = re.compile(r"ec_[0-9a-f]{8,}")

# 「这条规矩靠什么拦住」的判据。用户 2026-11-08 定的第二条硬要求：
# 建卡可以，但没有监督措施的卡等于没启用 —— 一条写在卡里、没人检查的规矩，
# 和写在聊天里没有区别。所以规则类条目除了卡号，还要指得出监督手段：
# 机闸脚本、退出码、被拒绝的提交、钉住它的测试，都算。
ENFORCEMENT_HINTS = ("监督", "机闸", "拦截", "拒收", "退出码", "guard.py", "钉成测试")

# 决策条目的标题行。只有「新建条目」才强制要卡号 —— 给老条目补一句话不拦，
# 否则第一次上线就会因为上百条历史决策无法提交。
DECISION_HEAD_RE = re.compile(r"^##\s+D-\d+")


def rule_blocks_missing_card(lines: Iterable[str]) -> tuple[list[dict], list[dict]]:
    """从「新增行」里找出规则类决策，看有没有落卡号、有没有监督措施。

    返回 `(violations, appends)`：

    - `violations`：新建的决策条目（首行是 `## D-xxx`）命中规则关键词，
      却缺 `ec_` 卡号或缺监督措施 —— 这些要拦。两种缺法语义不同：
      缺卡是「没记住」，缺监督是「记住了但没人查」，后者等于没启用
      （用户 2026-11-08：「不能建卡而没有监督执行的措施」）；
    - `appends`：不是在标题行起头的新增块（给老条目追加一行）。只提示不拦：
      老条目历史上没有卡号，全拦会让仓库寸步难行。

    为什么按「块」而不是按「行」判：一条规则常常写在三个 bullet 里，
    卡号写在最后一行。按行判会把同一条规则报三遍，人会开始习惯性忽略。
    """
    violations: list[dict] = []
    appends: list[dict] = []
    blocks: list[list[str]] = []
    current: list[str] = []
    for raw in lines:
        line = raw.rstrip("\n")
        if DECISION_HEAD_RE.match(line):
            if current:
                blocks.append(current)
            current = [line]
        elif current:
            current.append(line)
        else:
            current = [line]
    if current:
        blocks.append(current)

    for block in blocks:
        text = "\n".join(block).strip()
        if not text:
            continue
        hints = [h for h in RULE_HINTS if h in text]
        if not hints:
            continue
        head = block[0].strip()
        has_card = bool(CARD_REF_RE.search(text))
        has_enforcement = any(h in text for h in ENFORCEMENT_HINTS)
        item = {"head": head[:80], "hints": hints, "has_card": has_card,
                "has_enforcement": has_enforcement, "chars": len(text)}
        if not DECISION_HEAD_RE.match(head):
            appends.append(item)
            continue
        missing = []
        if not has_card:
            missing.append("card")
        if not has_enforcement:
            missing.append("enforcement")
        if missing:
            item["missing"] = missing
            violations.append(item)
    return violations, appends


def decisions_missing_card(text: str) -> list[dict]:
    """审计模式：扫整份 decisions.md，列出规则类却缺卡号或监督的条目。

    只报告不拦（CLI 用 --strict 才拦）：历史条目是在这条规矩之前写的，
    拿今天的规矩判旧账，只会训练出 `--no-verify` 的习惯。
    两个缺法分开报（`missing` 里写 card / enforcement），因为处理动作不同：
    缺卡要落卡，缺监督要补一条能被执行的检查 —— 后者不能靠「我以后注意」。
    """
    blocks: list[dict] = []
    current_head: str | None = None
    current: list[str] = []
    for line in text.splitlines():
        if DECISION_HEAD_RE.match(line):
            if current_head is not None:
                blocks.append({"head": current_head, "text": "\n".join(current)})
            current_head, current = line.strip(), [line]
        elif current_head is not None:
            current.append(line)
    if current_head is not None:
        blocks.append({"head": current_head, "text": "\n".join(current)})

    out = []
    for block in blocks:
        hints = [h for h in RULE_HINTS if h in block["text"]]
        if not hints:
            continue
        missing = []
        if not CARD_REF_RE.search(block["text"]):
            missing.append("card")
        if not any(h in block["text"] for h in ENFORCEMENT_HINTS):
            missing.append("enforcement")
        if missing:
            out.append({"head": block["head"][:80], "hints": hints,
                        "missing": missing, "chars": len(block["text"])})
    return out
