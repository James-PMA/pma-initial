"""真实执行的落盘安全层：文件名净化 + 目录逃逸校验。

P8 之前，PMA 的一切「输出」都只停留在返回值里。P8 起 DocAgent 会把内容写进磁盘，
这是**外部数据第一次影响到系统调用的参数**（标题来自卡片与用户输入），
所以校验只能有一份实现 —— 散到各 Agent 里，迟早出现一处用 `startswith`、
另一处忘了 `realpath`，那等于没有校验。

两道关，职责不同：

- `safe_filename` 把「一段文本」变成「一个文件名」：拒绝带 `..` 段、绝对路径、NUL。
  这三种都不是文档标题该有的东西，所以**报错而不是静默改写** —— 静默把
  `../../etc/passwd` 改写成 `.._.._etc_passwd.md` 虽然也没出目录，但调用方会以为
  它写到了自己给的那个路径上，下一个调用方照着改法再传一次就没人拦了。
- `resolve_under` 把「一个名字」落到「一个目录下」：先 `realpath` 展开符号链接，
  再用 `commonpath` 判包含。因此 `docs/link -> /etc` 这种符号链接逃逸也拦得住 ——
  只判字符串前缀的实现拦不住它。
"""
from __future__ import annotations

import os
import re
import unicodedata

# 文件名里不允许出现的字符（路径分隔符也在内：标题里的 `/` 是合法写法，
# 但它不是路径，所以在这里按非法字符处理成 `_`，不走「拒绝」那条路）。
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_STEM = 80


class UnsafePath(ValueError):
    """目标名会逃出允许的根目录，或含有不能接受的东西（`..` 段 / 绝对路径 / NUL）。"""


def _reject_traversal(name: str, *, what: str) -> None:
    """名字层面的三件事：NUL、绝对路径、`..` 段。三件都必须拒绝，不能净化。"""
    if "\x00" in name:
        raise UnsafePath(f"{what}含 NUL 字节")
    if name.startswith(("/", "\\")):
        raise UnsafePath(f"{what}是绝对路径：{name[:60]!r}")
    # 按两种分隔符拆段再比：`..\\..\\etc` 在 POSIX 上是一整段，
    # 只按 `/` 拆会漏掉它（迟早有人把这段代码搬到 Windows 或反过来）。
    for part in re.split(r"[\\/]", name):
        if part == "..":
            raise UnsafePath(f"{what}含上跳段 '..'：{name[:60]!r}")


def safe_filename(title: str, *, fallback: str = "untitled", max_len: int = _MAX_STEM) -> str:
    """把标题变成可以安全拼进路径的文件名主干（不含扩展名）。"""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    _reject_traversal(raw, what="文件名")
    stem = _ILLEGAL.sub("_", raw)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    if not stem:
        stem = fallback
    return stem[:max_len].rstrip(" .") or fallback


def resolve_under(base: str, name: str) -> str:
    """把 `name` 解析成 `base` 下的绝对路径；解析结果若不在 `base` 内就报错。

    `name` 可以是相对路径（含子目录），但不能是绝对路径、不能含 `..` 段，
    且展开符号链接后必须仍在 `base` 内。
    """
    if not isinstance(name, str) or not name.strip():
        raise UnsafePath("文件名为空")
    _reject_traversal(name, what="目标路径")

    base_real = os.path.realpath(base)
    target = os.path.realpath(os.path.join(base_real, name))
    try:
        inside = os.path.commonpath([base_real, target]) == base_real
    except ValueError:
        # 不同盘符 / 不同挂载点，commonpath 直接抛错 —— 那必然不在一起。
        inside = False
    if not inside:
        raise UnsafePath(f"目标逃出允许目录 {base_real}：{target}")
    return target
