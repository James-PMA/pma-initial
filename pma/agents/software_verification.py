"""Canonical member mapping only. Not a persona, generic factory, or keyword route."""
from .base import AgentSpec
EXECUTOR = 'software-engineering-team/code-reviewer'
CAPABILITY = 'cap:code-reviewer-packet'
SPEC = AgentSpec(agent_id=EXECUTOR, capability=CAPABILITY,
    input_schema={'type': 'object', 'required': ['verification_manifest_id'],
                  'properties': {'verification_manifest_id': {'type': 'string'}},
                  'additionalProperties': False},
    output_schema={'type': 'object', 'required': ['receipt']},
    sla={'timeout_ms': 130000},
    permissions={'routing_keywords': [], 'memory_kinds': [], 'meta_keys': [],
                 'tools': [], 'packet_only': True, 'content_level': 'coords'},
    version='1', state='disabled')


def require_mapping(conn):
    row = conn.execute('SELECT * FROM capability_registry WHERE agent_id=?', (EXECUTOR,)).fetchone()
    expected = SPEC.as_row()
    if row is None or row['state'] != 'active' or any(
            row[k] != expected[k] for k in ('capability', 'input_schema', 'output_schema',
                                           'sla_json', 'permissions_json', 'version')):
        raise ValueError('reviewer_exact_mapping_required')


def activate_mapping(conn):
    """Explicit operator activation only; startup and no-match paths never call this."""
    from datetime import datetime, timezone
    row = conn.execute('SELECT * FROM capability_registry WHERE agent_id=?', (EXECUTOR,)).fetchone()
    values = SPEC.as_row()
    if row is not None:
        if any(row[k] != values[k] for k in ('capability', 'input_schema', 'output_schema',
                                            'sla_json', 'permissions_json', 'version')):
            raise ValueError('reviewer_mapping_conflict')
        conn.execute("UPDATE capability_registry SET state='active' WHERE agent_id=?", (EXECUTOR,))
    else:
        now = datetime.now(timezone.utc).isoformat()
        keys = ['agent_id', 'capability', 'input_schema', 'output_schema', 'sla_json',
                'permissions_json', 'version']
        conn.execute('INSERT INTO capability_registry (' + ','.join(keys) +
                     ',state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                     [values[k] for k in keys] + ['active', now, now])
    conn.commit()
