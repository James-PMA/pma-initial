"""回读：把「我改好了」换成「从目标处读回来，跟预期一致」。

对应错题本里 `unverified_completion` 的两种形态：

- 改完库里的状态，没再查一次就宣布完成 —— 用户手动停的 10 条自动化其实仍是
  `ACTIVE`，「现在剩 14 条会执行」这个结论当时并不成立；
- 在 A 环境装好依赖，脚本跑在 B 环境 —— `lameenc` 只装进了 base python，
  脚本实际跑在 `envs/default`，第一次批量直接失败。

两条的形状一样：**动作发出去了，结果没回来**。写入返回成功不等于目标变了 ——
中间隔着进程缓冲、另一份数据库、另一个解释器、另一台机器。回读是唯一能缩短
这段距离的动作，所以它得是代码，不能是「记得再看一眼」。

## 为什么不是「写的时候小心一点」

因为「小心」没有返回值。`open(...).write(...)` 成功只说明字节交给了内核；
磁盘满、路径是软链到别处、写到的是 `data/pma.db` 而服务读的是
`~/.workbuddy/workbuddy.db`，这些它都不报。回读把「写」变成「写 + 读 + 比」，
任何一环对不上就抛异常 —— 于是失败发生在写入那一行，而不是三天后被人发现。

## 边界

它只在**被调用时**有效，管不了「什么时候该调用」。所以它进 AGENTS.md 的收尾清单，
和 `guard.py readback` 这个命令一起存在：能被脚本调用、失败返回非零，才算 `guarded`。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3

# 报告里给一眼看的片段长度。判定不靠这段——判定靠 hash 与长度，
# 片段只是给人看的，所以这里截断不会造成误判（与残留闸的「不截断」不同：
# 那里要人读懂上下文才能定性，这里相等与否是机械结论）。
_PREVIEW = 80


class ReadbackError(RuntimeError):
    """读回来的东西与预期不一致，或者根本读不到。"""


def digest(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def _preview(value: str) -> str:
    text = str(value)
    flat = text.replace("\n", "⏎")
    if len(flat) <= _PREVIEW:
        return flat
    return f"{flat[:_PREVIEW]}…（共 {len(text)} 字）"


def _report(where: str, actual: str, *, expect_desc: str) -> dict:
    """不一致时的报告。带上 actual 的 hash 与长度，方便直接拿去 diff/搜索。"""
    return {
        "where": where,
        "expect": expect_desc,
        "actual_preview": _preview(actual),
        "actual_chars": len(actual),
        "actual_sha256": digest(actual),
    }


def write_verified(path: str, text: str, *, encoding: str = "utf-8",
                   fsync: bool = True) -> dict:
    """写文件，然后立刻读回来逐字节比对。不一致抛 `ReadbackError`。

    `fsync` 默认开：不 fsync 的写入只是进了内核页缓存，进程崩了或断电就没了，
    而「写成功」的返回值当时是真的。这是唯一能让返回值说实话的位置。
    """
    data = text.encode(encoding)
    with open(path, "wb") as fh:
        fh.write(data)
        if fsync:
            fh.flush()
            os.fsync(fh.fileno())
    got = verify_file(path, expect_bytes=len(data), expect_sha256=digest(data))
    return got


def verify_file(path: str, *, expect_sha256: str | None = None,
                expect_bytes: int | None = None,
                contains: str | None = None,
                encoding: str = "utf-8") -> dict:
    """读一次文件，与预期比对。不传任何预期就等于只报「实际是什么」。"""
    if not os.path.exists(path):
        raise ReadbackError(f"读不到 {path}：文件不存在。写到了别处，或者路径拼错了。")
    with open(path, "rb") as fh:
        raw = fh.read()
    actual_sha = digest(raw)
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        text = raw.decode(encoding, errors="replace")

    if expect_bytes is not None and len(raw) != expect_bytes:
        raise ReadbackError(
            f"{path} 字节数不符：预期 {expect_bytes}，实际 {len(raw)}。"
            "典型的形态是写入被截断（磁盘满、编码中途失败、编辑器缓冲没落盘）。")
    if expect_sha256 is not None and actual_sha != expect_sha256:
        raise ReadbackError(
            f"{path} 内容不符：预期 sha256 {expect_sha256[:12]}，实际 {actual_sha[:12]}；"
            f"实际 {len(raw)} 字节，开头『{_preview(text)}』。")
    if contains is not None and contains not in text:
        raise ReadbackError(
            f"{path} 里找不到『{_preview(contains)}』。"
            f"实际 {len(raw)} 字节，开头『{_preview(text)}』。")
    return {"path": path, "bytes": len(raw), "sha256": actual_sha, "match": True}


_UNSET = object()
# 公开别名：调用方用 `readback.UNSET` 表示「这条不校验」。
UNSET = _UNSET


def verify_value(conn: sqlite3.Connection, sql: str, params=(),
                 *, expect=_UNSET, contains: str | None = None,
                 label: str = "") -> dict:
    """查一次库，把读回来的值和「我以为我写进去的」比。

    为什么必须有这一步：`UPDATE` 的 rowcount 只说明「有 N 行被这个条件选中并改过」，
    不说明改成了什么。写错列、被触发器覆盖、写到了另一个库、事务没提交……都能过。
    """
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        raise ReadbackError(f"{label or sql} 读回来 0 行 —— 写入没生效，或者条件写错了。")
    actual = rows[0][0]
    text = "" if actual is None else str(actual)
    if expect is not _UNSET and text != str(expect):
        got = _report(label or sql, text, expect_desc=_preview(str(expect)))
        raise ReadbackError(
            f"{label or sql} 值不符：预期『{got['expect']}』，"
            f"实际『{got['actual_preview']}』（{got['actual_chars']} 字，"
            f"sha256 {got['actual_sha256'][:12]}）。")
    if contains is not None and contains not in text:
        got = _report(label or sql, text, expect_desc=f"含『{_preview(contains)}』")
        raise ReadbackError(
            f"{label or sql} 里找不到『{got['expect']}』；"
            f"实际『{got['actual_preview']}』（{got['actual_chars']} 字）。")
    return {
        "where": label or sql,
        "rows": len(rows),
        "actual_preview": _preview(text),
        "actual_chars": len(text),
        "actual_sha256": digest(text),
        "match": True,
    }
