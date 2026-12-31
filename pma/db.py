"""SQLite 连接与 schema 迁移（可升可降）。

迁移文件约定：pma/migrations/NNN_name.up.sql / NNN_name.down.sql
NNN 为版本号（升序），迁移记录落在 schema_migrations，含 checksum。
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from datetime import datetime, timezone

from . import audit
from .config import CONFIG

MIGRATION_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")
_NAME_RE = re.compile(r"^(\d{3})_(.+)\.(up|down)\.sql$")

# 迁移脚本可用这一行声明「需要临时关闭外键」。
# 只有 SQLite 官方 12 步 ALTER 程序（改 CHECK / 改列类型）才需要：
# 那种重建必须 DROP 原表，而 DROP TABLE 在外键开启时会按 ON DELETE CASCADE
# 清掉所有子行 —— 静默数据丢失。标记后由 _run_script 负责关/开与完整性校验。
FK_OFF_MARKER = "-- requires: foreign_keys=off"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(path: str | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    path = path or CONFIG.db_path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    if not readonly:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _bootstrap(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version    INTEGER PRIMARY KEY,
          name       TEXT NOT NULL,
          checksum   TEXT NOT NULL,
          applied_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def available() -> list[tuple[int, str, str, str]]:
    """返回 [(version, name, up_sql, down_sql)]，按 version 升序。"""
    ups: dict[int, tuple[str, str]] = {}
    downs: dict[int, str] = {}
    for fname in sorted(os.listdir(MIGRATION_DIR)):
        m = _NAME_RE.match(fname)
        if not m:
            continue
        version, name, direction = int(m.group(1)), m.group(2), m.group(3)
        path = os.path.join(MIGRATION_DIR, fname)
        with open(path, encoding="utf-8") as fh:
            sql = fh.read()
        if direction == "up":
            ups[version] = (name, sql)
        else:
            downs[version] = sql
    out = []
    for version in sorted(ups):
        name, sql = ups[version]
        out.append((version, name, sql, downs.get(version, "")))
    return out


def applied(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    _bootstrap(conn)
    rows = conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
    return {r["version"]: r for r in rows}


def status(conn: sqlite3.Connection) -> dict:
    done = applied(conn)
    return {
        "db_path": conn.execute("PRAGMA database_list").fetchone()["file"],
        "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "applied": [dict(v) for v in done.values()],
        "pending": [v for v, *_ in available() if v not in done],
    }


def _run_script(conn: sqlite3.Connection, sql: str, *, label: str) -> None:
    """在一个事务里执行整段迁移；失败整体回滚。

    `executescript` 会自行 commit，破坏「建表 + 登记」的原子性，
    故逐句执行并显式包事务。

    带 FK_OFF_MARKER 的脚本（重建表以改 CHECK）：
      - 事务外关闭 foreign_keys（PRAGMA 在事务内是 no-op，必须先关再 BEGIN）；
      - 提交前跑 `PRAGMA foreign_key_check`，有悬挂引用就不提交；
      - 无论如何都恢复 foreign_keys=ON —— 连接会被后续请求复用，
        忘了恢复等于给整个进程开了静默的完整性豁免。
    """
    fk_off = FK_OFF_MARKER in sql
    if fk_off:
        conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN")
        for stmt in _split_statements(sql):
            conn.execute(stmt)
        if fk_off:
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(
                    f"{label} 重建后存在外键悬挂引用 {len(violations)} 处："
                    f"{[tuple(v) for v in violations[:5]]}"
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if fk_off:
            conn.execute("PRAGMA foreign_keys = ON")


def migrate_up(conn: sqlite3.Connection, target: int | None = None) -> list[int]:
    done = applied(conn)
    plan = [m for m in available() if m[0] not in done and (target is None or m[0] <= target)]
    ran = []
    for version, name, up_sql, _down in plan:
        checksum = hashlib.sha256(up_sql.encode()).hexdigest()[:16]
        _run_script(conn, up_sql, label=f"{version:03d}_{name}")
        # 登记与脚本分开提交（理由同 migrate_down）。
        # 极端情况下脚本已生效而登记未写入，表现为「pending 里还有它」，
        # 重跑会因 CREATE TABLE 已存在而失败并显式报错 —— 可发现，不会静默错位。
        conn.execute(
            "INSERT INTO schema_migrations(version, name, checksum, applied_at) VALUES (?,?,?,?)",
            (version, name, checksum, _now()),
        )
        conn.commit()
        ran.append(version)
        audit.append(
            action="db.migrate.up",
            target=f"schema_migrations/{version:03d}_{name}",
            detail=f"checksum={checksum} db={CONFIG.db_path}",
        )
    return ran


def migrate_down(conn: sqlite3.Connection, steps: int = 1) -> list[int]:
    done = applied(conn)
    if not done:
        return []
    lookup = {v: (n, d) for v, n, _u, d in available()}
    plan = sorted(done, reverse=True)[:steps]
    ran = []
    for version in plan:
        name, down_sql = lookup[version]
        if not down_sql.strip():
            raise RuntimeError(f"migration {version} has no down script")
        _run_script(conn, down_sql, label=f"{version:03d}_{name}")
        # 删除登记行放在脚本之后单独提交：脚本自身可能带事务语义（PRAGMA 等），
        # 失败时不应留下「已回滚但登记已删」的错位。
        conn.execute("DELETE FROM schema_migrations WHERE version = ?", (version,))
        conn.commit()
        ran.append(version)
        audit.append(
            action="db.migrate.down",
            target=f"schema_migrations/{version:03d}_{name}",
            detail=f"db={CONFIG.db_path}",
        )
    return ran


def _split_statements(sql: str) -> list[str]:
    """按分号切 SQL，跳过注释行与空句。

    迁移脚本里没有字符串内含分号的情况，故不引入完整 SQL 解析器。
    """
    stmts, buf = [], []
    for raw in sql.splitlines():
        line = raw.split("--", 1)[0].rstrip()
        if not line.strip():
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip().rstrip(";").strip()
            if stmt:
                stmts.append(stmt)
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def init_db(path: str | None = None) -> sqlite3.Connection:
    conn = connect(path)
    migrate_up(conn)
    return conn
