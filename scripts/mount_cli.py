#!/usr/bin/env python3
"""PMA 挂载命令行（pma.mount.v1）。宿主 AI 或本机用户用它对接 PMA。

子命令：
  describe                               打印协议与能力描述（不需要身份）
  identity                               打印已批准的身份块（JSON：card_id/revision/sha256/block/document）
  verify-request --expected-sha256 H     从 stdin 读最终系统输入全文，校验身份块完好且未变
  adapter-status                         从 stdin 读能力声明，返回适配等级
  call                                   从 stdin 读 {operation, payload, exposure}，转发到 PMA 端口
  status                                 探活：服务状态、是否已起名
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pma.mount import MountError, PmaMount  # noqa: E402
from pma.identity import IdentityError  # noqa: E402


def _mount() -> PmaMount:
    return PmaMount()


def cmd_describe(_args) -> int:
    print(json.dumps(_mount().describe(), ensure_ascii=False, indent=2))
    return 0


def cmd_identity(_args) -> int:
    bundle = _mount().identity()
    out = {k: bundle[k] for k in ("card_id", "revision", "sha256", "canonical", "document", "block")}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_verify_request(args) -> int:
    text = sys.stdin.read()
    result = _mount().verify_request(text, args.expected_sha256)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_adapter_status(_args) -> int:
    caps = json.loads(sys.stdin.read() or "{}")
    print(json.dumps(_mount().adapter_status(caps), ensure_ascii=False))
    return 0


def cmd_call(_args) -> int:
    req = json.loads(sys.stdin.read() or "{}")
    operation = req.get("operation")
    payload = req.get("payload")
    exposure = req.get("exposure", "cloud")
    data = _mount().call(operation, payload, exposure=exposure,
                         timeout=float(req.get("timeout", 60)))
    print(json.dumps(data, ensure_ascii=False))
    return 0


def cmd_status(_args) -> int:
    mount = _mount()
    out = {"service_url": mount.base, "named": False, "identity": None, "approval": False}
    try:
        req = urllib.request.Request(mount.base + "/health",
                                     headers={"X-PMA-Exposure": "local"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=3) as resp:
            health = json.load(resp)
        out["health"] = {
            "status": health.get("status"),
            "api_liveness": health.get("api_liveness"),
            "api_schema_version": health.get("api_schema_version"),
            "counts": health.get("counts", {}),
        }
    except Exception as exc:
        out["health"] = {"error": f"{type(exc).__name__}: {exc}"}
    out["approval"] = mount.approval_path.exists()
    if out["approval"]:
        try:
            bundle = mount.identity()
            out["named"] = True
            out["identity"] = {
                "name": bundle["document"]["identity"]["name"],
                "card_id": bundle["card_id"],
                "revision": bundle["revision"],
            }
        except Exception as exc:
            out["identity"] = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PMA mount CLI (pma.mount.v1)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("describe")
    sub.add_parser("identity")
    vr = sub.add_parser("verify-request")
    vr.add_argument("--expected-sha256", required=True)
    sub.add_parser("adapter-status")
    sub.add_parser("call")
    sub.add_parser("status")
    args = ap.parse_args()
    handlers = {
        "describe": cmd_describe,
        "identity": cmd_identity,
        "verify-request": cmd_verify_request,
        "adapter-status": cmd_adapter_status,
        "call": cmd_call,
        "status": cmd_status,
    }
    try:
        return handlers[args.cmd](args)
    except (MountError, IdentityError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
