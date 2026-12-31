"""身份卡机制：PMA 卡片 -> 批准指纹 -> 完整运行时身份块。

身份不写死在本模块里。它存放在 PMA 记忆库里的一张卡上（云端可读，api_ok），
由本机所有者显式批准其指纹（card_id / revision / sha256）后才允许挂载。
没有批准记录、来源截断、版本不符，一律拒绝，不做任何旧版回退。

挂载端（宿主 AI）拿到的是本模块渲染出的完整块：
    <pma-identity card_id="..." revision="..." sha256="...">
    {canonical json}
    </pma-identity>
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import urllib.request
from pathlib import Path

PREFIX = 'PMA_IDENTITY_V1\n'
SCHEMA = 'pma.identity.v1'
MARK_OPEN = '<pma-identity '
MARK_CLOSE = '</pma-identity>'
DEFAULT_APPROVAL = Path(__file__).resolve().parent.parent / 'data' / 'identity-approval.json'
MAX_CHARS = 3500
MAX_BYTES = 12000

# 必须给值的字段（其余字段允许空串，序列化时补默认值）
REQUIRED_TEXT = ('purpose', 'role', 'character')
OPTIONAL_TEXT = (
    'work_mode', 'casual_mode', 'difficult_moments', 'voice', 'memory',
    'learning', 'evolution', 'initiative', 'boundaries', 'continuity',
)


class IdentityError(ValueError):
    pass


def _norm_identity(identity):
    if not isinstance(identity, dict):
        raise IdentityError('identity_header_missing')
    names = identity.get('name')
    if not isinstance(names, dict):
        raise IdentityError('identity_display_names_invalid')
    zh = names.get('zh')
    if not isinstance(zh, str) or not zh.strip():
        raise IdentityError('identity_display_names_invalid')
    en = names.get('en')
    if not isinstance(en, str) or not en.strip():
        en = zh.strip()
    age = identity.get('character_age', 0)
    if type(age) is not int or age < 0:
        raise IdentityError('identity_age_invalid')
    out = {
        'name': {'zh': zh.strip(), 'en': en.strip()},
        'gender': identity.get('gender', '') if isinstance(identity.get('gender', ''), str) else '',
        'character_age': age,
        'style': identity.get('style', '') if isinstance(identity.get('style', ''), str) else '',
    }
    return out


def canonical(document):
    """规范化身份文档并返回紧凑 JSON 字符串；不合法时抛 IdentityError。"""
    if not isinstance(document, dict):
        raise IdentityError('identity_document_invalid')
    if document.get('schema') != SCHEMA:
        raise IdentityError('identity_schema_invalid')
    revision = document.get('revision')
    if type(revision) is not int or revision < 1:
        raise IdentityError('identity_revision_invalid')
    approved_by = document.get('approved_by')
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise IdentityError('identity_approval_author_missing')
    identity = _norm_identity(document.get('identity'))
    doc = {'schema': SCHEMA, 'revision': revision,
           'approved_by': approved_by.strip(), 'identity': identity}
    for key in REQUIRED_TEXT:
        value = document.get(key)
        if not isinstance(value, str) or not value.strip():
            raise IdentityError('identity_empty_field:' + key)
        doc[key] = value.strip()
    for key in OPTIONAL_TEXT:
        value = document.get(key, '')
        if not isinstance(value, str):
            raise IdentityError('identity_field_invalid:' + key)
        doc[key] = value.strip()
    text = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if len(PREFIX + text) > MAX_CHARS or len(text.encode('utf-8')) > MAX_BYTES:
        raise IdentityError('identity_budget_exceeded')
    if MARK_OPEN in text or MARK_CLOSE in text:
        raise IdentityError('identity_reserved_marker')
    return text


def fetch_response(base=None, card_id=None, timeout=5):
    """从运行中的 PMA 服务读身份卡的详情正文（cloud 暴露视角）。"""
    base = (base or os.environ.get('PMA_BASE_URL', 'http://127.0.0.1:8077')).rstrip('/')
    if not card_id:
        raise IdentityError('identity_card_id_missing')
    req = urllib.request.Request(
        base + '/expand',
        data=json.dumps({'card_id': card_id, 'mode': 'detail', 'max_chars': 4000}).encode(),
        headers={'Content-Type': 'application/json', 'X-PMA-Exposure': 'cloud'},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            return json.load(response)
    except Exception as exc:
        raise IdentityError('identity_source_unavailable:' + type(exc).__name__) from exc


def decode_response(response, expected_card_id):
    if not isinstance(response, dict):
        raise IdentityError('identity_source_invalid')
    if response.get('status') != 'ok' or response.get('card_id') != expected_card_id:
        raise IdentityError('identity_source_invalid')
    if response.get('sensitivity') != 'api_ok':
        raise IdentityError('identity_not_cloud_approved')
    if response.get('truncated') is not False:
        raise IdentityError('identity_source_truncated')
    if response.get('origin') != 'stored_detail_card':
        raise IdentityError('identity_explicit_detail_required')
    text = response.get('text', '')
    if not isinstance(text, str) or not text.startswith(PREFIX):
        raise IdentityError('identity_source_not_migrated')
    try:
        doc = json.loads(text[len(PREFIX):])
    except (ValueError, TypeError) as exc:
        raise IdentityError('identity_json_invalid') from exc
    body = canonical(doc)
    return {
        'card_id': expected_card_id,
        'revision': doc['revision'],
        'sha256': hashlib.sha256(body.encode('utf-8')).hexdigest(),
        'canonical': body,
        'document': json.loads(body),
    }


def block_for(bundle):
    return (f'{MARK_OPEN}card_id="{bundle["card_id"]}" revision="{bundle["revision"]}" '
            f'sha256="{bundle["sha256"]}">\n{bundle["canonical"]}\n{MARK_CLOSE}')


def write_json_atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def approve_response(response, path, *, approved_by):
    """所有者批准这一步由显式操作触发；批准清单只存指纹，不存身份正文。"""
    if not isinstance(response, dict) or response.get('status') != 'ok':
        raise IdentityError('identity_source_invalid')
    card_id = response.get('card_id')
    bundle = decode_response(response, card_id)
    if approved_by.strip() != bundle['document']['approved_by']:
        raise IdentityError('identity_approval_author_mismatch')
    manifest = {k: bundle[k] for k in ('card_id', 'revision', 'sha256')}
    manifest['approved_by'] = bundle['document']['approved_by']
    write_json_atomic(path, manifest)
    return manifest


def load_identity(*, fetch=None, approval_path=None, base=None):
    """读取批准清单并校验当前身份卡；任何不一致都抛 IdentityError。"""
    approval_path = Path(approval_path or os.environ.get('PMA_IDENTITY_APPROVAL', DEFAULT_APPROVAL))
    try:
        approved = json.loads(approval_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise IdentityError('identity_approval_unavailable') from exc
    if not isinstance(approved, dict) or not approved.get('card_id'):
        raise IdentityError('identity_approval_invalid')
    if fetch is not None:
        response = fetch()
    else:
        response = fetch_response(base=base, card_id=approved['card_id'])
    bundle = decode_response(response, approved['card_id'])
    if any(approved.get(k) != bundle[k] for k in ('card_id', 'revision', 'sha256')):
        raise IdentityError('identity_unapproved_revision_or_hash')
    if approved.get('approved_by') != bundle['document']['approved_by']:
        raise IdentityError('identity_approval_author_mismatch')
    bundle['block'] = block_for(bundle)
    return bundle


def verify_text(text, bundle):
    """最终系统输入里必须恰好含一份、逐字节相同的身份块。"""
    if not isinstance(text, str):
        raise IdentityError('identity_system_text_invalid')
    if text.count(MARK_OPEN) != 1 or text.count(MARK_CLOSE) != 1:
        raise IdentityError('identity_block_missing_or_duplicate')
    if text.count(bundle['block']) != 1:
        raise IdentityError('identity_block_corrupt_or_wrong_revision')
