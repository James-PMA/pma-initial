"""中文/英文混合文本的分词工具。

FTS5 的 unicode61 把连续 CJK 当一个 token（中文没空格），直接用会让「卡片记忆」
这种查询永远匹配不到。这里做两件事：
  1. 索引侧把 CJK 片段切成字符 bigram，空格连接后作为独立列入 FTS；
  2. 查询侧做同样的切分，拼成 FTS5 MATCH 表达式。
拉丁词/数字原样保留（unicode61 自带词干与大写折叠）。
"""
from __future__ import annotations

import re
import unicodedata

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_LATIN_RE = re.compile(r"[A-Za-z0-9_]+")
_PUNCT_RE = re.compile(r"[\s\u3000-\u303f\uff00-\uffef!-/:-@\[-`{-~]+")


def cjk_runs(text: str) -> list[str]:
    return _CJK_RE.findall(text)


def latin_tokens(text: str) -> list[str]:
    return [t.lower() for t in _LATIN_RE.findall(text)]


def cjk_bigrams(text: str) -> list[str]:
    """每个 CJK 连续段内取相邻二字组合。

    单字段（如「张」）退化为该字本身，否则 1 字查询永远无词法信号。
    """
    out: list[str] = []
    for run in cjk_runs(text):
        if len(run) == 1:
            out.append(run)
            continue
        out.extend(run[i : i + 2] for i in range(len(run) - 1))
    return out


def index_text(text: str) -> str:
    """索引侧：bigram + 拉丁词，空格连接。"""
    parts = cjk_bigrams(text) + latin_tokens(text)
    # 去重保序，压缩索引体积
    seen, uniq = set(), []
    for p in parts:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return " ".join(uniq)


def fts_match_expr(text: str, *, max_terms: int = 24) -> str | None:
    """查询侧：把自然语言查询拼成 FTS5 MATCH 表达式。

    用 OR 连接而非 AND —— AND 会让长查询（bigram 全都要命中）几乎必然零命中；
    相关度交给 bm25 排序，再由分数融合阶段处理。
    """
    terms: list[str] = []
    seen = set()
    for term in cjk_bigrams(text) + latin_tokens(text):
        if term in seen:
            continue
        seen.add(term)
        terms.append(term)
        if len(terms) >= max_terms:
            break
    if not terms:
        return None
    # 双引号包住，避免 bigram 里的字符被当成 FTS 语法
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)


def normalize_name(name: str) -> str:
    """实体去重键：全半角折叠、去标点空格、小写。"""
    text = unicodedata.normalize("NFKC", name or "").strip().lower()
    return _PUNCT_RE.sub("", text)


# 高频功能字：查询里剔除它们，剩下的字才算「内容字符」。
# 这是没有分词器时的近似做法 —— 中文不切词，字符级匹配是能落地的最稳方案。
FUNCTION_CHARS = set(
    "的了什是在和我你他她它这那有个上下米来去就都也还要说会能对把被给让用不很太"
    "再又只才已经过地得而与或及以为于从到向按据每么样多少几谁哪吗呢吧啊呀着之其"
    "所聊次些等让什啥咋"
)


def content_chars(text: str) -> set[str]:
    """内容字符集合：仅 CJK，去掉功能字。"""
    return {ch for ch in text if "\u4e00" <= ch <= "\u9fff" and ch not in FUNCTION_CHARS}


def char_coverage(query_chars: set[str], card_text: str) -> float:
    if not query_chars:
        return 0.0
    card_chars = set(card_text)
    return len(query_chars & card_chars) / len(query_chars)


def count_bigram_hits(query: str, card_bigram_text: str) -> int:
    """查询与卡片共有的 2 字组个数，用来排除「只靠单字巧合」的命中。"""
    card_terms = set(card_bigram_text.split())
    return len(set(cjk_bigrams(query)) & card_terms)


# 标识符最短长度 4。3 个字符的 ASCII 词（api / git / cpu）在技术语境里太泛，
# 命中它不足以说明「这张卡在讲这件事」；4 个字符起（num_ctx / qwen3 / ollama）
# 才接近专名。`dsh` / `pma` 这类 3 字专名不靠这条门 —— 它们是中文句子里的高频
# 词，能靠中文覆盖命中。
IDENTIFIER_MIN_LEN = 4


def identifier_tokens(text: str) -> set[str]:
    """query 里长度达标的 ASCII 标识符（已小写）。"""
    return {t for t in latin_tokens(text) if len(t) >= IDENTIFIER_MIN_LEN}


def identifier_hits(query: str, card_terms: set[str]) -> list[str]:
    """哪些标识符在卡片索引里整体命中（排序后返回，便于在诊断里复现）。

    为什么单独成门，而不是并进 `count_bigram_hits`：后者数的是中文 2 字组，
    而 `char_coverage` 的分子与分母都**只算 CJK**（`content_chars`）。于是
    `num_ctx 设置` 这种 query 的英文部分在两个指标里都不出现，一个完整命中
    的专名被整条丢掉 —— 实测就是这里返回 `no_result`。一个 `num_ctx` 的信息量
    大于两个中文单字，必须能单独把门打开。
    """
    return sorted(identifier_tokens(query) & card_terms)


def strip_punct(text: str) -> str:
    return _PUNCT_RE.sub(" ", text).strip()
