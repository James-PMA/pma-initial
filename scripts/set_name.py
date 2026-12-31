#!/usr/bin/env python3
"""给它起名字：把身份写进 PMA 记忆库（身份卡），并生成本机批准指纹。

用法：
    python3 scripts/set_name.py --name "小满" [--name-en "Xiaoman"] [--owner "你的名字"]
    python3 scripts/set_name.py --name "小满" --identity-file my_identity.json
    python3 scripts/set_name.py --name "新名字" --force     # 改名：生成新版本并重新批准

做的事：
  1. 向运行中的 PMA 服务写一张身份卡（api_ok，云端挂载可读，详情正文为
     PMA_IDENTITY_V1 + 规范 JSON）；
  2. 回读该卡，校验后把指纹（card_id / revision / sha256）写进
     data/identity-approval.json；
  3. 如未配置，生成 data/pma-mount.json（挂载配置文件）。
"""
from __future__ import annotations

import argparse
import datetime
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pma import identity as ident  # noqa: E402

BASE = os.environ.get("PMA_BASE_URL", f"http://127.0.0.1:{os.environ.get('PMA_PORT', '8077')}").rstrip("/")
DATA = ROOT / "data"
APPROVAL = DATA / "identity-approval.json"
MOUNT_CONFIG = DATA / "pma-mount.json"

DEFAULT_FIELDS = {
    "purpose": "长期陪伴主人：记住重要的事、理解主人的处境，把有意义的事做成。",
    "role": "主人的搭档与助手；记忆归 PMA，模型可替换。",
    "character": "由主人后续细化。",
    "work_mode": "专注、准确、结论先行。",
    "casual_mode": "自然、轻松、有温度。",
    "difficult_moments": "先听懂和关照，再判断是否需要建议。",
    "voice": "文字默认；语音能力按需配置。",
    "memory": "记忆只认本机 PMA；未核实的事如实说明。",
    "learning": "按主人的目标与自身能力缺口选题，学到的有效经验留下。",
    "evolution": "允许改正自己的错误；不编造证据，不假称验证。",
    "initiative": "少打扰；只在异议、担心、提问三类情形主动开口。",
    "boundaries": "不替主人做决定；隐私与授权按约定守住。",
    "continuity": "性格与关系从连续相处里长出来，保持一致。",
}


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(method, path, payload=None, *, token=None, exposure="cloud", timeout=10):
    headers = {"Content-Type": "application/json", "X-PMA-Exposure": exposure}
    if token:
        headers["X-PMA-Token"] = token
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"raw": body[:500]}


def _token():
    path = Path(os.environ.get("PMA_TOKEN_FILE", DATA / "pma.token"))
    if not path.exists():
        raise SystemExit(f"找不到写入凭据 {path}：请先启动 PMA 服务（bash scripts/start_pma.sh）。")
    return path.read_text(encoding="utf-8").strip()


def _health():
    try:
        code, body = _http("GET", "/health", exposure="local")
    except Exception as exc:
        raise SystemExit(f"PMA 服务连不上（{BASE}）：{exc}\n请先启动：bash scripts/start_pma.sh")
    if code != 200:
        raise SystemExit(f"PMA 服务状态异常：HTTP {code} {body}")
    return body


def _current_doc():
    """已有批准记录时，尝试读回现有身份文档（用于 --force 时保留旧设定并升版本）。"""
    if not APPROVAL.exists():
        return None
    try:
        approved = json.loads(APPROVAL.read_text(encoding="utf-8"))
        code, resp = _http("POST", "/expand", {"card_id": approved["card_id"], "mode": "detail", "max_chars": 4000})
        if code != 200 or resp.get("status") != "ok":
            return None
        bundle = ident.decode_response(resp, approved["card_id"])
        return bundle["document"]
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description="给 PMA 里的这位 AI 起名字（写入身份卡并批准）")
    ap.add_argument("--name", help="它的名字（中文显示名）")
    ap.add_argument("--name-en", dest="name_en", help="英文名（可省略，默认同中文名）")
    ap.add_argument("--owner", help="主人称呼（写进 approved_by，默认当前系统用户名）")
    ap.add_argument("--identity-file", help="完整身份 JSON 文件（可选，覆盖默认模板字段）")
    ap.add_argument("--force", action="store_true", help="已经起过名字时改名/改设定（版本号 +1）")
    args = ap.parse_args()

    name = (args.name or "").strip()
    if not name:
        if sys.stdin.isatty():
            name = input("给它起个名字：").strip()
        if not name:
            raise SystemExit("缺少 --name。用法：python3 scripts/set_name.py --name \"名字\"")
    owner = (args.owner or os.environ.get("PMA_OWNER") or "").strip()
    if not owner:
        try:
            owner = getpass.getuser() or "主人"
        except Exception:
            owner = "主人"

    health = _health()
    if health.get("status") not in ("ok", "degraded"):
        raise SystemExit(f"PMA 服务状态异常：{health}")

    old = _current_doc()
    if APPROVAL.exists() and old is not None and not args.force:
        old_name = old.get("identity", {}).get("name", {}).get("zh", "")
        raise SystemExit(
            f"已经起过名字了：{old_name}（卡 {json.loads(APPROVAL.read_text())['card_id']}，"
            f"版本 {old.get('revision')}）。要改名或改设定请加 --force。")

    if args.identity_file:
        doc = json.loads(Path(args.identity_file).read_text(encoding="utf-8"))
        doc.setdefault("identity", {}).setdefault("name", {})["zh"] = name
        if args.name_en:
            doc["identity"]["name"]["en"] = args.name_en
        doc["approved_by"] = owner
        doc["revision"] = (old.get("revision", 0) + 1) if old else doc.get("revision", 1)
        doc["schema"] = ident.SCHEMA
    else:
        fields = dict(DEFAULT_FIELDS)
        if old:
            for key in list(DEFAULT_FIELDS):
                if isinstance(old.get(key), str) and old[key].strip():
                    fields[key] = old[key]
        identity = {
            "name": {"zh": name, "en": args.name_en or name},
            "gender": (old or {}).get("identity", {}).get("gender", ""),
            "character_age": (old or {}).get("identity", {}).get("character_age", 0),
            "style": (old or {}).get("identity", {}).get("style", ""),
        }
        doc = {
            "schema": ident.SCHEMA,
            "revision": ((old.get("revision", 0) + 1) if old else 1),
            "approved_by": owner,
            "identity": identity,
            **fields,
        }

    canonical = ident.canonical(doc)
    detail_text = ident.PREFIX + canonical
    raw_text = f"身份设定 · {name}（由 {owner} 设定）\n{canonical}"
    title = f"身份卡 · {name}"
    summary = f"{name} 的身份设定（挂载用；所有者 {owner} 批准）"
    token = _token()
    prev_card = None
    if APPROVAL.exists():
        try:
            prev_card = json.loads(APPROVAL.read_text(encoding="utf-8")).get("card_id")
        except ValueError:
            prev_card = None

    if old is not None and args.force and prev_card:
        # 改名/改设定：就地更新同一张身份卡（版本号已 +1），旧版本进 meta.revisions
        code, resp = _http("POST", "/cards/update", {
            "card_id": prev_card,
            "fields": {"title": title, "summary": summary, "detail": detail_text, "raw": raw_text},
        }, token=token)
        if code not in (200, 201):
            raise SystemExit(f"更新身份卡失败：HTTP {code} {json.dumps(resp, ensure_ascii=False)[:600]}")
        card_id = prev_card
    else:
        payload = {
            "sensitivity": "api_ok",
            "source": "identity_setup",
            "raw": raw_text,
            "event": {
                "title": title,
                "summary": summary,
                "detail": detail_text,
                "event_type": "reference",
                "state": "active",
                "importance": 1.0,
                "confidence": 1.0,
                "event_time": datetime.datetime.now(
                    datetime.timezone.utc).astimezone().isoformat(timespec="seconds"),
            },
        }
        code, resp = _http("POST", "/cards", payload, token=token)
        if code not in (200, 201):
            raise SystemExit(f"写身份卡失败：HTTP {code} {json.dumps(resp, ensure_ascii=False)[:600]}")
        card_id = resp.get("card_id")
        if not card_id:
            raise SystemExit(f"写身份卡没有返回 card_id：{resp}")

    code, expand = _http("POST", "/expand", {"card_id": card_id, "mode": "detail", "max_chars": 4000})
    if code != 200:
        raise SystemExit(f"回读身份卡失败：HTTP {code} {expand}")
    manifest = ident.approve_response(expand, APPROVAL, approved_by=owner)

    if not MOUNT_CONFIG.exists():
        ident.write_json_atomic(MOUNT_CONFIG, {
            "protocol": "pma.mount.v1",
            "service_url": BASE,
            "approval": "data/identity-approval.json",
            "session_state": "data/identity-sessions",
            "token_env": "PMA_TOKEN",
            "token_file": "data/pma.token",
        })

    bundle = ident.load_identity(approval_path=APPROVAL, base=BASE)
    print(json.dumps({
        "status": "ok",
        "name": bundle["document"]["identity"]["name"],
        "card_id": bundle["card_id"],
        "revision": bundle["revision"],
        "sha256": bundle["sha256"],
        "approval": str(APPROVAL),
    }, ensure_ascii=False, indent=2))
    print("\n名字已生效。挂载端可用：python3 scripts/mount_cli.py identity 取回身份块。")


if __name__ == "__main__":
    main()
