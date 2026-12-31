"""从文本里发现「已经登记过的名字」（D-145）。

**这不是实体抽取。** 系统里没有通用 NER，这里只做一件事：拿 `entities` 表里已有的
名字去文本里做匹配。所以它能发现的只有「你以前提过、并且已经进过实体表」的人或
地方，发现不了新名字。

为什么这样设计：

- **可复核**：命中就是命中了字符串，能直接指回原文的哪一处。换成模型抽，同一段
  文本两次可能给出不同结果，`card_entities` 会随机缺边，而图扩展的召回率就跟着抖。
- **不打破既有性质**：`extract_meta` 立下的「结构化字段只由规则产生」得以保住。
  洞察的 `claim_kind=fact` 依赖这条 —— 一个数字必须能顺着规则指回原文。
- **代价写在明处**：新名字第一次出现匹配不到，得先进实体表。这是这套机制的边界，
  不是缺陷。要突破它就得引入模型，那是另一个决策。

## 匹配规则

三条，都是从实际词表里看出来的：

1. **中文名按子串**，长度 ≥ 2。名字里带中文就走这条路 —— 包括 `王小明Tom` 这种
   中英混排的名字，按整体子串匹配。
2. **纯拉丁名要词边界**，长度 ≥ 3。实体表里有 `CAI` 这种 3 字母人名，不做词边界
   会命中 `CAIRO`、`cairn`。`qwen3` 这类带数字的同样按词边界（`(?<![A-Za-z0-9])`）。
3. **长名优先占位**：同一段字符被长名命中后，短名不再重复命中。否则「上海徐汇」
   会同时产出「上海」与「上海徐汇」两条关联，把同一件事记成两件。

## 为什么只在调用方没给实体时兜底

调用方显式传了 `entities` 就完全不插手。半自动混入会让「这张卡为什么有这条关联」
无法归因 —— 是调用方写的，还是匹配器猜的？出了问题查不清。要补就整批补，要么
调用方给全，要么让匹配器给全。
"""
from __future__ import annotations

import re

from .schema import Entity

# 中文名的最短长度。「张三」两个字是常见人名下限，一个字的名字（姓）不适合匹配。
MIN_CJK_LEN = 2

# 纯拉丁名的最短长度。3 个字母在技术语境里已经可能撞词（api / git / cpu），
# 靠词边界而不是靠长度来防误配 —— 长度只挡 1-2 个字母的缩写。
MIN_LATIN_LEN = 3

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _latin_pattern(name: str) -> re.Pattern[str]:
    """纯拉丁名的词边界模式。

    前后都不能是字母或数字：`CAI` 不该命中 `CAIRO`，`qwen3` 不该命中 `qwen30`。
    用 lookaround 而不是 `\\b`：`\\b` 把下划线也算词字符，`CAI_x` 与 `CAI` 在
    `\\b` 下是不同的词，但对我们来说它是同一个标识符的前缀。
    """
    return re.compile(
        r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


def _eligible(name: str) -> bool:
    if _has_cjk(name):
        return len(name) >= MIN_CJK_LEN
    return len(name) >= MIN_LATIN_LEN


def _spans(name: str, text: str) -> list[tuple[int, int]]:
    """name 在 text 里出现过的全部区间。"""
    if _has_cjk(name):
        out: list[tuple[int, int]] = []
        start = text.find(name)
        while start != -1:
            out.append((start, start + len(name)))
            start = text.find(name, start + 1)
        return out
    return [(m.start(), m.end()) for m in _latin_pattern(name).finditer(text)]


def match_known_entities(conn, text: str) -> list[Entity]:
    """返回文本里出现的已登记实体，按在文中首次出现的位置排序。

    词表按名字长度**降序**取，这样长名先占位 —— 见模块头的第 3 条规则。
    """
    if not isinstance(text, str) or not text.strip():
        return []

    rows = conn.execute(
        "SELECT name, norm_name, kind FROM entities ORDER BY length(name) DESC, name"
    ).fetchall()

    taken: list[tuple[int, int]] = []
    hits: list[tuple[int, Entity]] = []

    def _free(start: int, end: int) -> bool:
        return all(end <= s or start >= e for s, e in taken)

    for row in rows:
        name = row["name"]
        if not _eligible(name):
            continue
        for start, end in _spans(name, text):
            if not _free(start, end):
                continue
            taken.append((start, end))
            hits.append((start, Entity(
                name=name,
                norm_name=row["norm_name"],
                kind=row["kind"],
                # 地点类实体的 role 固定为 place：`cards.py` 拼 summary 时按这个
                # role 取地名，给成 mention 会让地点从摘要里消失。
                role="place" if row["kind"] == "place" else "mention",
            )))
            break   # 一个实体在一段文本里只建一条关联，重复出现不重复计数

    hits.sort(key=lambda item: item[0])
    return [entity for _, entity in hits]
