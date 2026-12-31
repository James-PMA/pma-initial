"""PMA 挂载层（pma.mount.v1）：与宿主、模型无关的配置与资源端口。

宿主适配器负责翻译自己的生命周期和工具调用；它不定义身份、不拥有记忆，
也不根据模型名决定人格。身份、记忆、批准记录都归 PMA 所有。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROTOCOL = 'pma.mount.v1'
DEFAULT_HOME = Path(__file__).resolve().parent.parent
OPERATIONS = {
    'delegate.run': ('/delegate', 'POST'),
    'digest.read': ('/digest', 'GET'),
    'memory.search': ('/search', 'POST'),
    'memory.expand': ('/expand', 'POST'),
    'memory.list': ('/cards', 'GET'),
    'memory.create': ('/cards', 'POST'),
    'memory.update': ('/cards/update', 'POST'),
    'feedback.apply': ('/feedback', 'POST'),
    'task.create': ('/tasks', 'POST'),
    'task.update': ('/tasks/update', 'POST'),
    'plan.assemble': ('/assemble', 'POST'),
    'task.list': ('/tasks', 'GET'),
    'insight.list': ('/insights', 'GET'),
}


class MountError(ValueError):
    pass


class PmaMount:
    def __init__(self, config_path=None):
        self.home = Path(os.environ.get('PMA_HOME', DEFAULT_HOME)).expanduser().resolve()
        default_config = self.home / 'data' / 'pma-mount.json'
        config_path = config_path or os.environ.get('PMA_MOUNT_CONFIG', default_config)
        path = Path(config_path).expanduser()
        if path.exists():
            self.config = json.loads(path.read_text(encoding='utf-8'))
            if self.config.get('protocol') != PROTOCOL:
                raise MountError('mount_protocol_unsupported')
        elif os.environ.get('PMA_MOUNT_CONFIG') or config_path != default_config:
            raise MountError('mount_configuration_missing')
        else:
            self.config = {'protocol': PROTOCOL}
        self.base = str(self.config.get('service_url', os.environ.get(
            'PMA_BASE_URL', 'http://127.0.0.1:8077'))).rstrip('/')
        parsed = urllib.parse.urlparse(self.base)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname \
                or parsed.username or parsed.password:
            raise MountError('mount_service_url_invalid')
        if parsed.hostname not in ('127.0.0.1', 'localhost', '::1') and parsed.scheme != 'https':
            raise MountError('mount_remote_requires_https')
        self.approval_path = self.path('approval', 'data/identity-approval.json')

    def path(self, key, default):
        value = Path(self.config.get(key, default)).expanduser()
        return value if value.is_absolute() else self.home / value

    def describe(self):
        return {
            'protocol': PROTOCOL,
            'service_url': self.base,
            'identity_port': 'identity.load',
            'verification_port': 'identity.verify',
            'memory_ports': sorted(OPERATIONS),
            'required_adapter_declarations': [
                'session_start', 'after_compaction', 'user_turn', 'final_request_verifier'],
            'personality_owned_by': 'PMA',
            'memory_owned_by': 'PMA',
            'model_owned_by': 'host',
            'embedding_index': 'PMA-managed, replaceable derived data',
            'approval_manifest_contains': 'fingerprints_only',
        }

    def adapter_status(self, capabilities):
        required = ['session_start', 'after_compaction', 'user_turn', 'final_request_verifier']
        if any(type(capabilities.get(key)) is not bool for key in required):
            raise MountError('mount_adapter_capabilities_incomplete')
        if not all(capabilities[key] for key in required[:3]):
            raise MountError('mount_required_lifecycle_missing')
        return {
            'protocol': PROTOCOL,
            'level': 'request_verified' if capabilities['final_request_verifier'] else 'turn_hooks_only',
            'final_request_guarantee': capabilities['final_request_verifier'],
        }

    def call(self, operation, payload=None, *, exposure='cloud', timeout=5):
        if operation not in OPERATIONS:
            raise MountError('mount_operation_not_supported')
        if exposure not in ('cloud', 'local'):
            raise MountError('mount_exposure_invalid')
        path, method = OPERATIONS[operation]
        data = None
        url = self.base + path
        if method == 'GET':
            if isinstance(payload, dict) and payload:
                query = urllib.parse.urlencode(
                    {k: v for k, v in payload.items() if v is not None}, doseq=True)
                if query:
                    url += '?' + query
        else:
            data = json.dumps(payload or {}).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'X-PMA-Exposure': exposure}
        # 只放运行时引用，凭据值绝不写进挂载描述文件。
        env_name = self.config.get('token_env', 'PMA_TOKEN')
        token = os.environ.get(env_name)
        if not token and self.config.get('token_file'):
            token = self.path('token_file', 'data/pma.token').read_text(encoding='utf-8').strip()
        if token:
            headers['X-PMA-Token'] = token
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        host = urllib.parse.urlparse(self.base).hostname
        if host in ('127.0.0.1', 'localhost', '::1'):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            opener = urllib.request.build_opener()
        try:
            with opener.open(req, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            body = exc.read(65536).decode('utf-8', 'replace')
            try:
                detail = json.loads(body)
            except ValueError:
                detail = {'raw': body[:1000]}
            raise MountError(f'mount_http_error:{exc.code}:{json.dumps(detail, ensure_ascii=False)[:1500]}') from None

    def identity(self):
        from .identity import load_identity
        approved = json.loads(self.approval_path.read_text(encoding='utf-8'))
        card_id = approved['card_id']
        return load_identity(
            fetch=lambda: self.call('memory.expand',
                                    {'card_id': card_id, 'mode': 'detail', 'max_chars': 4000}),
            approval_path=self.approval_path,
        )

    def verify_request(self, system_text, expected_sha256):
        from .identity import IdentityError, verify_text
        bundle = self.identity()
        if bundle['sha256'] != expected_sha256:
            raise IdentityError('identity_changed_before_dispatch')
        verify_text(system_text, bundle)
        return dict(verified=True, **{key: bundle[key] for key in ('card_id', 'revision', 'sha256')})
