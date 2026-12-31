#!/usr/bin/env python3
"""PMA 初始版 · 本机 AI 宿主自动配置（WorkBuddy / Codex / DSH）。

把 PMA 的 MCP stdio 入口写进本机宿主的配置文件；写之前先备份，写完回读校验；
重复执行是幂等的（配置已一致时不改文件）。

用法：
    .venv/bin/python scripts/autoconfig.py --client auto        # 探测本机装了的宿主并逐个配置
    .venv/bin/python scripts/autoconfig.py --client workbuddy   # 只配某一个
    .venv/bin/python scripts/autoconfig.py --client all --dry-run   # 只看会改什么，不落盘
    .venv/bin/python scripts/autoconfig.py --print              # 只打印通用 MCP JSON 片段

选项：
    --client    auto | workbuddy | codex | dsh | all   默认 auto
    --dry-run   只打印计划，不写文件
    --print     打印通用 MCP JSON 配置后退出
    --url       PMA 服务地址，默认 http://127.0.0.1:8077
    --exposure  cloud | local，默认 cloud
    --home      覆盖用户主目录（测试用），默认 $HOME

说明：宿主重启后才会重新读取 MCP 配置。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _backup(path: str) -> str | None:
    if not os.path.exists(path):
        return None
    bak = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, bak)
    return bak


def _q(s: str) -> str:
    """YAML 单引号字符串。"""
    return "'" + s.replace("'", "''") + "'"


def build_entry(py: str, script: str, url: str, exposure: str) -> dict:
    return {
        "command": py,
        "args": [script],
        "env": {"PMA_BASE_URL": url, "PMA_EXPOSURE": exposure},
    }


def cfg_workbuddy(home: str, entry: dict, dry: bool) -> tuple[str, str]:
    """~/.workbuddy/mcp.json：JSON，mcpServers.pma。"""
    cfg_dir = os.path.join(home, ".workbuddy")
    path = os.path.join(cfg_dir, "mcp.json")
    if not os.path.isdir(cfg_dir):
        return "skipped", f"未发现 WorkBuddy 配置目录 {cfg_dir}"

    data: dict = {"mcpServers": {}}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:  # 不碰坏已有配置
            return "error", f"{path} 解析失败：{e}"

    servers = data.setdefault("mcpServers", {})
    if servers.get("pma") == entry:
        return "unchanged", path
    if dry:
        return "would-update", path

    servers["pma"] = entry
    bak = _backup(path)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    with open(path, encoding="utf-8") as f:
        back = json.load(f)
    if back.get("mcpServers", {}).get("pma") != entry:
        return "error", f"{path} 回读不一致"
    return "updated", f"{path}（备份 {os.path.basename(bak) if bak else '无'}）"


def _codex_block(entry: dict) -> str:
    env_pairs = ", ".join(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in entry["env"].items())
    args = ", ".join(json.dumps(a, ensure_ascii=False) for a in entry["args"])
    return (
        "[mcp_servers.pma]\n"
        f"command = {json.dumps(entry['command'], ensure_ascii=False)}\n"
        f"args = [{args}]\n"
        f"env = {{ {env_pairs} }}\n"
    )


def cfg_codex(home: str, entry: dict, dry: bool) -> tuple[str, str]:
    """~/.codex/config.toml：TOML，[mcp_servers.pma] 段。"""
    path = os.path.join(home, ".codex", "config.toml")
    if not os.path.exists(path):
        return "skipped", f"未发现 Codex 配置 {path}"

    with open(path, encoding="utf-8") as f:
        text = f.read()
    block = _codex_block(entry)
    lines = text.splitlines()

    start = next((i for i, l in enumerate(lines) if l.strip() == "[mcp_servers.pma]"), None)
    if start is not None:
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j].lstrip().startswith("["):
                end = j
                break
        old = "\n".join(lines[start:end]).strip()
        if old == block.strip():
            return "unchanged", path
        if dry:
            return "would-update", path
        new_lines = lines[:start] + block.rstrip("\n").splitlines() + [""] + lines[end:]
    else:
        if dry:
            return "would-update", path
        new_lines = lines + [""] + block.rstrip("\n").splitlines()

    bak = _backup(path)
    new_text = "\n".join(new_lines).rstrip("\n") + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_text)
    with open(path, encoding="utf-8") as f:
        back = f.read()
    if "[mcp_servers.pma]" not in back or entry["args"][0] not in back:
        return "error", f"{path} 回读不一致"
    return "updated", f"{path}（备份 {os.path.basename(bak) if bak else '无'}）"


def _dsh_snippet(entry: dict) -> str:
    return (
        "- insert:\n"
        "    - id: mcp-pma\n"
        "      name: '@deepseek-ai/dsh-mcp-client'\n"
        "      config:\n"
        "        serverName: pma\n"
        "        transport: stdio\n"
        f"        command: {_q(entry['command'])}\n"
        f"        args: [ {_q(entry['args'][0])} ]\n"
        "        env:\n"
        f"          PMA_BASE_URL: {_q(entry['env']['PMA_BASE_URL'])}\n"
        f"          PMA_EXPOSURE: {_q(entry['env']['PMA_EXPOSURE'])}\n"
        "        toolCallTimeoutMs: 30000\n"
        "        failOnStartupError: false\n"
    )


def cfg_dsh(home: str, entry: dict, dry: bool) -> tuple[str, str]:
    """~/.dsh/profiles/desktop/cordis.patch.yml：YAML 补丁列表，追加一个 insert 项。"""
    path = os.path.join(home, ".dsh", "profiles", "desktop", "cordis.patch.yml")
    if not os.path.exists(path):
        return "skipped", f"未发现 DSH Desktop 配置 {path}"

    with open(path, encoding="utf-8") as f:
        text = f.read()
    if "serverName: pma" in text:
        return "unchanged", path
    if dry:
        return "would-update", path

    snippet = _dsh_snippet(entry)
    new_text = (text if text.endswith("\n") else text + "\n") + snippet
    bak = _backup(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_text)
    with open(path, encoding="utf-8") as f:
        back = f.read()
    if "serverName: pma" not in back:
        return "error", f"{path} 回读不一致"
    return "updated", f"{path}（备份 {os.path.basename(bak) if bak else '无'}，重启 DSH Desktop 生效）"


def detect(home: str) -> list[str]:
    found = []
    if os.path.isdir(os.path.join(home, ".workbuddy")):
        found.append("workbuddy")
    if os.path.exists(os.path.join(home, ".codex", "config.toml")):
        found.append("codex")
    if os.path.exists(os.path.join(home, ".dsh", "profiles", "desktop", "cordis.patch.yml")):
        found.append("dsh")
    return found


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--client", default="auto", choices=["auto", "workbuddy", "codex", "dsh", "all"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--print", dest="print_only", action="store_true")
    ap.add_argument("--url", default=os.environ.get("PMA_BASE_URL", "http://127.0.0.1:8077"))
    ap.add_argument("--exposure", default=os.environ.get("PMA_EXPOSURE", "cloud"), choices=["cloud", "local"])
    ap.add_argument("--home", default=os.path.expanduser("~"))
    args = ap.parse_args()

    py = os.path.join(ROOT, ".venv", "bin", "python")
    if not os.path.exists(py):
        print(f"提示：没找到 {py}，改用当前解释器 {sys.executable}（建议先跑 scripts/install.sh）。", file=sys.stderr)
        py = sys.executable
    script = os.path.join(ROOT, "scripts", "pma_mcp.py")
    if not os.path.exists(script):
        print(f"找不到 {script}", file=sys.stderr)
        return 1
    entry = build_entry(py, script, args.url.rstrip("/"), args.exposure)

    if args.print_only:
        print(json.dumps({"mcpServers": {"pma": entry}}, ensure_ascii=False, indent=2))
        return 0

    if args.client == "auto":
        targets = detect(args.home)
        if not targets:
            print("没有探测到 WorkBuddy / Codex / DSH 的配置，改用 --print 取通用 JSON 片段。")
            return 0
    elif args.client == "all":
        targets = ["workbuddy", "codex", "dsh"]
    else:
        targets = [args.client]

    runners = {"workbuddy": cfg_workbuddy, "codex": cfg_codex, "dsh": cfg_dsh}
    rc = 0
    for name in targets:
        status, detail = runners[name](args.home, entry, args.dry_run)
        print(f"[{name}] {status}: {detail}")
        if status == "error":
            rc = 1
    if not args.dry_run and rc == 0:
        print("完成。重启对应宿主后，用 pma_search 试一次检索即可确认挂载成功。")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
