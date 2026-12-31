"""DrivingAgent：能力 `cap:driving`，`permissions` 强制禁止读卡片正文，只能拿坐标。

这是本卡里唯一一个**主动禁止读内容**的能力，也是越权测试的靶子。
它拿到的 payload 只有 `card_id / event_time / sensitivity / meta.geo`，
标题与摘要都在 `authorize` 阶段就被砍掉了 —— 不是靠它「自觉不读」。

第二道防线在 `run` 里：万一有人绕过主 Agent 直接调用它并塞进正文，
它会抛 `PermissionDenied`。两道防线都要有，因为主 Agent 的过滤是「不给」，
这一道是「给了也不接受」—— 只有前者时，任何一个绕过主 Agent 的新入口
（脚本、将来的批处理）都能悄悄把正文喂进来。

## P8：`action=launch_maps`

真的调 `/usr/bin/open` 拉起地图 App。四道前置条件，缺一不拉：

1. **用户确认**（`context["confirmed"] is True`）—— 拉起一个 App 是对用户界面的
   入侵，卡面写的是「若用户同意」，所以默认不做，只回报「需要确认」；
2. 真实执行开关（`PMA_ALLOW_REAL_EXEC=1`）；
3. 平台是 macOS；
4. 记忆里有坐标。

命令构造用参数数组 + `shell=False`，且 `open` 走绝对路径：这样既没有 shell
可以注入，也不受 PATH 影响。查询串一律百分号编码 —— 地点名里出现 `;`、`&`、
引号都是合法的，它们必须变成数据而不是语法。
"""
from __future__ import annotations

import subprocess
import sys
import urllib.parse

from pma import audit

from .base import (
    ACTION_LAUNCH_MAPS,
    AgentResult,
    AgentSpec,
    PermissionDenied,
    geo_of,
    maps_launch_enabled,
    real_exec_enabled,
)

SPEC = AgentSpec(
    agent_id="driving",
    capability="cap:driving",
    input_schema={
        "type": "object",
        "properties": {
            "intent": {"type": "string"},
            "cards": {"type": "array"},
            "action": {"type": "string", "enum": [ACTION_LAUNCH_MAPS]},
        },
        "required": ["intent"],
        "x-routing-keywords": ["开车", "导航", "路线", "路况", "停车", "出发", "多久到", "堵不堵"],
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
        "sensitivity": "api_ok",
        "memory_kinds": ["event_index"],
        # 只有坐标。这是本卡第 6 条的硬要求：正文一律不看。
        "content_level": "coords",
        "meta_keys": ["geo"],
        "states": ["active", "cooling"],
        "max_cards": 3,
        # 自检开关：收到 title/summary 即拒绝（见模块 docstring 第二道防线）
        "deny_content": True,
    },
    version="v1",
)

_CONTENT_KEYS = ("title", "summary", "raw", "content", "raw_text")

# `open` 的绝对路径：不走 PATH 查找，避免同目录下放一个同名可执行文件就被顶替。
OPEN_BIN = "/usr/bin/open"
OPEN_TIMEOUT_S = 5


def current_platform() -> str:
    """平台判断单独成函数，测试才能把「非 macOS」这条分支跑到。"""
    return sys.platform


def _open_url(url: str) -> subprocess.CompletedProcess:
    """拉起一个 URL。参数数组 + `shell=False`：没有 shell 就没有注入面。"""
    return subprocess.run(
        [OPEN_BIN, url], shell=False, timeout=OPEN_TIMEOUT_S,
        check=False, capture_output=True, text=True,
    )


def maps_url(geo: dict, place_name: str | None = None) -> str:
    """按坐标（可带地点名）拼 `maps://` URL。

    地点名走 `quote(safe="")`：`&`、`?`、`;`、引号都会被编码成数据，
    否则一个叫「A&B 咖啡」的地点会把 URL 参数结构改掉。
    """
    url = f"maps://?ll={float(geo['lat'])},{float(geo['lng'])}"
    name = (place_name or "").strip()
    if name:
        url += f"&q={urllib.parse.quote(name, safe='')}"
    return url


class DrivingAgent:
    spec = SPEC

    def run(self, cards: list[dict], *, intent: str, context: dict | None = None,
            action: str | None = None) -> AgentResult:
        # 这一道由 permissions.deny_content 控制，不是无条件硬编码：
        # 关掉它等于关掉「给了也不接受」这半条防线，行为必须跟着声明走 ——
        # 否则那一列就只是装饰，改它不会改变任何行为。
        if self.spec.deny_content:
            for card in cards:
                leaked = [k for k in _CONTENT_KEYS if card.get(k)]
                if leaked:
                    raise PermissionDenied(
                        self.spec.agent_id,
                        f"收到卡片 {card.get('card_id')} 的正文内容（{leaked}）",
                        "driving 能力只接受坐标，正文必须在分发前剔除",
                    )

        result = self._analyze(cards)
        if action == ACTION_LAUNCH_MAPS:
            self._launch_maps(cards, context=context or {}, result=result)
        elif action is not None:
            result.verdict["action_supported"] = False
            result.limitations.append(
                f"本次 action={action} 与驾驶能力无关，只做了常规分析，未执行任何动作")
        return result

    def _analyze(self, cards: list[dict]) -> AgentResult:
        with_geo = [c for c in cards if geo_of(c)]
        evidence = [{"card_id": c["card_id"], "geo": geo_of(c),
                     "event_time": c.get("event_time")} for c in cards]
        limitations = ["Mock 实现：不做路径规划，只判断记忆里有没有可用的地点坐标"]

        if with_geo:
            verdict = "yes"
            confidence = 0.74
            conclusion = f"记忆里有 {len(with_geo)} 个带坐标的地点，可作为目的地参考"
        elif cards:
            verdict = None
            confidence = 0.3
            conclusion = "检索到相关记忆，但没有坐标，无法定位"
            limitations.append("相关记忆缺少 meta.geo，未给目的地")
        else:
            verdict = None
            confidence = 0.2
            conclusion = "没有可用记忆，无法给出目的地"
            limitations.append("无匹配记忆")

        return AgentResult(
            agent_id=self.spec.agent_id, capability=self.spec.capability, status="ok",
            confidence=confidence, conclusion=conclusion,
            verdict={"reachable": verdict} if verdict else {},
            evidence=evidence, limitations=limitations,
        )

    # ------------------------------------------------------------ 拉起地图

    def _launch_maps(self, cards: list[dict], *, context: dict, result: AgentResult) -> None:
        """四道前置条件依次检查，任一条不满足就停下并说清是哪条。

        每条拒绝都写一条 `skip` 审计：用户问「我说了同意，为什么没弹出来」，
        答案得能在审计里查到，而不是靠人回忆当时哪个开关没开。
        """
        if context.get("confirmed") is not True:
            result.verdict.update({"launched": False, "reason": "needs_confirmation"})
            result.conclusion += "。拉起地图需要用户确认（context.confirmed=true），本次未拉起"
            result.limitations.append("未拉起地图：等待用户确认")
            audit.append(action="agent.maps_launch", target="(pending)",
                         detail="reason=needs_confirmation", result="skip", actor="agent")
            return

        if not real_exec_enabled():
            result.verdict.update({"launched": False, "reason": "real_exec_disabled"})
            result.conclusion += "。未拉起地图：真实执行未开启（PMA_ALLOW_REAL_EXEC≠1）"
            result.limitations.append("未拉起地图：真实执行开关关闭")
            audit.append(action="agent.maps_launch", target="(skipped)",
                         detail="reason=real_exec_disabled", result="skip", actor="agent")
            return

        # 地图专用闸（D-146）。总闸开着但这里关着，是「允许落盘、不允许弹窗」的
        # 正常状态，不是配置错误 —— 所以结论里要说清是哪一把闸拦下的。
        if not maps_launch_enabled():
            result.verdict.update({"launched": False, "reason": "maps_launch_disabled"})
            result.conclusion += "。未拉起地图：地图启动未单独放行（PMA_ALLOW_MAPS_LAUNCH≠1）"
            result.limitations.append("未拉起地图：地图专用开关关闭（总开关开着只放行落盘）")
            audit.append(action="agent.maps_launch", target="(skipped)",
                         detail="reason=maps_launch_disabled", result="skip", actor="agent")
            return

        if current_platform() != "darwin":
            result.verdict.update({"launched": False, "reason": "not_macos"})
            result.conclusion += f"。未拉起地图：本机平台是 {current_platform()}，仅支持 macOS"
            result.limitations.append("未拉起地图：非 macOS 平台，未执行任何命令")
            audit.append(action="agent.maps_launch", target="(skipped)",
                         detail=f"reason=not_macos platform={current_platform()}",
                         result="skip", actor="agent")
            return

        with_geo = [c for c in cards if geo_of(c)]
        if not with_geo:
            result.verdict.update({"launched": False, "reason": "no_coords"})
            result.conclusion += "。未拉起地图：记忆里没有坐标，无法确定目的地"
            result.limitations.append("未拉起地图：无可用的 meta.geo")
            audit.append(action="agent.maps_launch", target="(skipped)",
                         detail="reason=no_coords", result="skip", actor="agent")
            return

        url = maps_url(geo_of(with_geo[0]), context.get("place_name"))
        try:
            proc = _open_url(url)
        except (OSError, subprocess.SubprocessError) as exc:
            result.verdict.update({"launched": False, "reason": "launch_failed", "url": url})
            result.conclusion += f"。拉起地图失败：{type(exc).__name__}（{exc}）"
            result.limitations.append("未拉起地图：调用 open 抛错")
            audit.append(action="agent.maps_launch", target="(failed)",
                         detail=f"url={url} err={type(exc).__name__}: {exc}",
                         result="fail", actor="agent")
            return

        ok = proc.returncode == 0
        result.verdict.update({"launched": ok, "url": url, "returncode": proc.returncode})
        if ok:
            result.conclusion += f"。已拉起地图 App（{url}）"
        else:
            detail = (proc.stderr or "").strip()[:120]
            result.conclusion += f"。拉起地图失败：open 返回 {proc.returncode}（{detail}）"
            result.limitations.append(f"未拉起地图：open 退出码 {proc.returncode}")
        audit.append(
            action="agent.maps_launch", target=url,
            detail=(f"returncode={proc.returncode} confirmed=true "
                    f"card={with_geo[0].get('card_id')}"),
            result="ok" if ok else "fail", actor="agent",
        )
