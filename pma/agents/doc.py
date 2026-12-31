"""DocAgent：能力 `cap:doc`，允许读全部记忆（含 `local_only`）。

这是三个能力里授权最宽的一个，因此它必须给出**最强的限制说明**：
读全部 ≠ 可以外发。DocAgent 只在本机进程里工作（`exposure` 为 cloud 时
主 Agent 仍会按 cloud 规则过滤 payload，见 `master_agent._retrieve`）。

## P8：真实的「手」

`action="save_file"` 时把整理结果写进 `workspace/docs/`。三个设计选择：

1. **文档正文是确定性模板，不是模型生成的**。DocAgent 拿到的只有标题、摘要和
   白名单里的 meta（`spent`/`planned`），凑不出成篇的报告；让模型「照着这几张卡
   写一份总结」必然带进卡片里没有的内容，而落盘之后的文件是会被当证据看的。
   模板至少保证「文件里每一句都能指回某张卡或某条限制」。
2. **开关默认关**（`PMA_ALLOW_REAL_EXEC=1` 才写）。关着的时候仍然整理正文并
   在 conclusion 里明说没落盘 —— 不能既没写文件又不吭声。
3. **路径校验走 `pma.fs_safe`**，本模块不自己做字符串判断。
"""
from __future__ import annotations

import os
from datetime import datetime

from pma import audit, fs_safe
from pma.config import ROOT

from .base import (
    ACTION_SAVE_FILE,
    REAL_EXEC_ENV,
    AgentResult,
    AgentSpec,
    real_exec_enabled,
)

SPEC = AgentSpec(
    agent_id="doc",
    capability="cap:doc",
    input_schema={
        "type": "object",
        "properties": {
            "intent": {"type": "string"},
            "cards": {"type": "array"},
            "action": {"type": "string", "enum": [ACTION_SAVE_FILE]},
        },
        "required": ["intent"],
        "x-routing-keywords": ["文档", "报告", "总结", "整理", "纪要", "写作", "草稿", "周报", "方案"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "confidence": {"type": "number"},
            "conclusion": {"type": "string"},
            "verdict": {"type": "object"},
            "evidence": {"type": "array"},
            "limitations": {"type": "array"},
        },
        "required": ["confidence", "evidence", "limitations"],
    },
    sla={"timeout_ms": 6000, "cost_units": 1},
    permissions={
        # 读全部：本地文档整理需要看到私密记录，否则「整理我上周写的东西」做不到
        "sensitivity": "local_only",
        "memory_kinds": [],          # 空 = 不限类型
        "content_level": "snippet",
        "meta_keys": ["spent", "planned"],
        "max_cards": 3,
    },
    version="v1",
)

# 输出目录可用环境变量改。测试靠它把落盘引到 tmp_path ——
# 没有这个口子，跑一次测试就会往真实工作区里丢文件。
DOC_OUT_ENV = "PMA_DOC_OUT_DIR"


def out_dir() -> str:
    return os.environ.get(DOC_OUT_ENV) or os.path.join(ROOT, "workspace", "docs")


def _cell(text: str) -> str:
    """Markdown 表格单元格：竖线会把列切断，换行会切断整行。"""
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def render_document(*, title: str, intent: str, cards: list[dict],
                    conclusion: str, limitations: list[str],
                    generated_at: str) -> str:
    """把一次 DocAgent 的结果排成 Markdown。

    纯函数（`generated_at` 由调用方给），单测可以直接比字符串。
    """
    lines = [
        f"# {title}",
        "",
        f"> 由 PMA DocAgent 依据 {len(cards)} 张记忆卡整理",
        f"> 生成时间：{generated_at}",
        f"> 原始意图：{intent}",
        "",
        "## 结论",
        "",
        conclusion,
        "",
    ]

    if cards:
        lines += ["## 记忆依据", "", "| 卡片 | 标题 | 事件时间 | 敏感级 |",
                  "| --- | --- | --- | --- |"]
        for card in cards:
            lines.append(
                f"| `{card['card_id']}` | {_cell(card.get('title'))} | "
                f"{card.get('event_time') or '-'} | {card.get('sensitivity') or '-'} |"
            )
        lines.append("")

        amounts = [(c["card_id"], (c.get("meta") or {})) for c in cards
                   if (c.get("meta") or {})]
        if amounts:
            lines += ["## 金额", ""]
            for card_id, meta in amounts:
                if "planned" in meta:
                    lines.append(f"- `{card_id}` 计划：{meta['planned']}")
                if "spent" in meta:
                    lines.append(f"- `{card_id}` 实际：{meta['spent']}")
                if "planned" in meta and "spent" in meta:
                    delta = float(meta["spent"]) - float(meta["planned"])
                    lines.append(f"- `{card_id}` 差额（实际 − 计划）：{delta:+.2f}")
            lines.append("")

        lines += ["## 摘要", ""]
        for card in cards:
            summary = card.get("summary") or ""
            if summary:
                lines += [f"### {_cell(card.get('title')) or card['card_id']}", "", summary, ""]

    lines += ["## 限制", ""]
    lines += [f"- {item}" for item in limitations]
    lines.append("")
    lines += ["---", "",
              "本文件由 PMA 自动生成。模板只复述卡片里已有的字段，",
              "不含推断内容；卡片本身的准确性仍以原始记录为准。", ""]
    return "\n".join(lines)


class DocAgent:
    spec = SPEC

    def run(self, cards: list[dict], *, intent: str, context: dict | None = None,
            action: str | None = None) -> AgentResult:
        if action not in (None, ACTION_SAVE_FILE):
            return AgentResult(
                agent_id=self.spec.agent_id, capability=self.spec.capability, status="ok",
                confidence=0.2, conclusion=f"doc 能力不执行 action={action}",
                verdict={"action_supported": False},
                limitations=[f"本次 action={action} 与文档能力无关，只做了常规分析"],
            )
        result = self._analyze(cards)
        if action == ACTION_SAVE_FILE:
            self._save(cards, intent=intent, context=context or {}, result=result)
        return result

    # ------------------------------------------------------------ 分析（Mock 口径不变）

    def _analyze(self, cards: list[dict]) -> AgentResult:
        evidence = []
        spent, planned = [], []
        for card in cards:
            meta = card.get("meta") or {}
            if "spent" in meta:
                spent.append(float(meta["spent"]))
            if "planned" in meta:
                planned.append(float(meta["planned"]))
            evidence.append({
                "card_id": card["card_id"],
                "title": card.get("title") or "",
                "sensitivity": card.get("sensitivity"),
            })

        limitations = ["Mock 实现：不做真实文档生成，只按记忆里的 spent/planned 字段判断"]
        if not cards:
            return AgentResult(
                agent_id=self.spec.agent_id, capability=self.spec.capability,
                status="ok", confidence=0.2, conclusion="没有可用记忆，无法判断文档口径",
                verdict={}, evidence=[], limitations=limitations,
            )

        if spent and planned:
            over = max(spent) > max(planned)
            verdict = "overrun" if over else "sufficient"
            confidence = 0.71
            conclusion = ("按文档记录的实际花费已超出计划" if over
                          else "按文档记录的实际花费未超出计划")
        else:
            verdict = None
            confidence = 0.3
            conclusion = "记忆里没有花费/计划字段，只能确认相关文档存在"
            limitations.append("缺少 spent/planned，未给金额结论")

        # 读全部记忆意味着可能带着 local_only 内容工作 —— 这条限制必须每次都说明，
        # 否则「DocAgent 的结论」会被当成可外发的结论。
        limitations.append("本能力可读 local_only 记忆，结论仅限本机使用，不得直接外发")

        return AgentResult(
            agent_id=self.spec.agent_id, capability=self.spec.capability, status="ok",
            confidence=confidence, conclusion=conclusion,
            verdict={"budget": verdict} if verdict else {},
            evidence=evidence, limitations=limitations,
        )

    # ------------------------------------------------------------ 落盘

    def _save(self, cards: list[dict], *, intent: str, context: dict,
              result: AgentResult) -> None:
        """按 `action=save_file` 落盘。失败与「开关没开」都写进 result，不抛异常。

        不抛的理由：这个能力被派到时，主 Agent 期望拿到一条能转述给用户的结论。
        抛异常会变成 `degraded`，而用户需要知道的恰恰是「为什么没存成」的具体原因
        （路径不安全 / 目录不可写 / 开关没开），这三种处置方式完全不同。
        """
        title = (context.get("title") or (cards[0].get("title") if cards else "")
                 or intent or "未命名文档")

        if not real_exec_enabled():
            result.verdict.update({"saved": False, "reason": "real_exec_disabled"})
            result.conclusion += (
                "。文档正文已整理，但**未写入磁盘**：真实执行未开启"
                f"（{REAL_EXEC_ENV}≠1）"
            )
            result.limitations.append(
                f"未落盘：需要 {REAL_EXEC_ENV}=1 才会写文件；本次只返回结论，不返回正文"
            )
            return

        generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            stem = fs_safe.safe_filename(title, fallback="未命名文档")
        except fs_safe.UnsafePath as exc:
            self._reject(result, str(exc), raw=title)
            return

        name = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{stem}.md"
        base = out_dir()
        try:
            os.makedirs(base, exist_ok=True)
            path = fs_safe.resolve_under(base, name)
        except fs_safe.UnsafePath as exc:
            self._reject(result, str(exc), raw=name)
            return
        except OSError as exc:
            result.verdict.update({"saved": False, "reason": "mkdir_failed"})
            result.conclusion += f"。文档未能写入磁盘：输出目录不可用（{exc}）"
            result.limitations.append(f"未落盘：无法创建输出目录 {base}（{exc}）")
            audit.append(action="agent.doc_save", target=base,
                         detail=f"mkdir_failed err={exc}", result="fail", actor="agent")
            return

        document = render_document(
            title=stem, intent=intent, cards=cards, conclusion=result.conclusion,
            limitations=result.limitations, generated_at=generated_at,
        )
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(document)
        except OSError as exc:
            result.verdict.update({"saved": False, "reason": "write_failed"})
            result.conclusion += f"。文档未能写入磁盘：{exc}"
            result.limitations.append(f"未落盘：写入 {name} 失败（{exc}）")
            audit.append(action="agent.doc_save", target=name,
                         detail=f"write_failed err={exc}", result="fail", actor="agent")
            return

        size = len(document.encode("utf-8"))
        result.verdict.update({"saved": True, "path": path, "bytes": size})
        result.conclusion += f"。已写入 {path}（{size} 字节）"
        # 落盘本身是「让内容离开内存」，必须留痕：之后要回答「这份文件是谁在什么时候
        # 按哪几张卡写出来的」，只能靠这条审计。target 记绝对路径 —— 只记文件名的话，
        # 换一个输出目录之后就分不清两份同名文件是哪一份了。
        audit.append(
            action="agent.doc_save", target=path,
            detail=(f"bytes={size} cards={len(cards)} title={stem} dir={base} "
                    f"card_ids={[c['card_id'] for c in cards]}"),
            actor="agent",
        )

    def _reject(self, result: AgentResult, reason: str, *, raw: str) -> None:
        result.status = "error"
        result.error = "unsafe_output_path"
        result.verdict.update({"saved": False, "reason": "unsafe_path"})
        result.conclusion += f"。文档**未写入**：输出路径被拒绝（{reason}）"
        result.limitations.append(f"未落盘：{reason}")
        audit.append(action="agent.doc_save", target="(rejected)",
                     detail=f"unsafe_path reason={reason} input={raw[:80]!r}",
                     result="fail", actor="agent")
