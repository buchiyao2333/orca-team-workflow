"""Strict, bounded JSON and frozen schema checks (standard library only).

This is a deliberately small JSON Schema subset validator: the frozen
contracts only use local ``$ref`` into ``$defs``, ``type``, ``properties``,
``required``, ``additionalProperties``, ``items``, ``anyOf``/``oneOf``/``allOf``,
``const``, ``enum``, string length/pattern and numeric range keywords.
"""
import json
import re
from pathlib import Path

from .types import GateError, canonical

ROOT = Path(__file__).resolve().parents[1]


def loads(raw):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise GateError(10, 'duplicate JSON key')
            out[k] = v
        return out
    if len(raw.encode('utf-8')) > 1048576 or raw.startswith('\ufeff'):
        raise GateError(10, 'JSON size or encoding')
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    except (ValueError, TypeError) as exc:
        raise GateError(10, 'invalid JSON') from exc


def _fail(path):
    raise GateError(10, 'schema: ' + '.'.join(str(part) for part in path))


def _type_ok(value, expected):
    if expected == 'object':
        return isinstance(value, dict)
    if expected == 'array':
        return isinstance(value, list)
    if expected == 'string':
        return isinstance(value, str)
    if expected == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == 'boolean':
        return isinstance(value, bool)
    if expected == 'null':
        return value is None
    return False


def _resolve(root, ref):
    if not isinstance(ref, str) or not ref.startswith('#/'):
        _fail(['$ref'])
    node = root
    for part in ref[2:].split('/'):
        part = part.replace('~1', '/').replace('~0', '~')
        if not isinstance(node, dict) or part not in node:
            _fail(['$ref'])
        node = node[part]
    return node


def _check(value, schema, root, path):
    if schema is True:
        return
    if schema is False:
        _fail(path)
    if not isinstance(schema, dict):
        _fail(path)
    if '$ref' in schema:
        _check(value, _resolve(root, schema['$ref']), root, path)
    if 'const' in schema and value != schema['const']:
        _fail(path)
    if 'enum' in schema and value not in schema['enum']:
        _fail(path)
    if 'type' in schema and not _type_ok(value, schema['type']):
        _fail(path)
    if 'allOf' in schema:
        for part in schema['allOf']:
            _check(value, part, root, path)
    if 'anyOf' in schema:
        if not any(_valid(value, part, root, path) for part in schema['anyOf']):
            _fail(path)
    if 'oneOf' in schema:
        if sum(1 for part in schema['oneOf'] if _valid(value, part, root, path)) != 1:
            _fail(path)
    if isinstance(value, str):
        if 'minLength' in schema and len(value) < schema['minLength']:
            _fail(path)
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            _fail(path)
        if 'pattern' in schema and re.search(schema['pattern'], value) is None:
            _fail(path)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 'minimum' in schema and value < schema['minimum']:
            _fail(path)
        if 'maximum' in schema and value > schema['maximum']:
            _fail(path)
    if isinstance(value, list):
        if 'minItems' in schema and len(value) < schema['minItems']:
            _fail(path)
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            _fail(path)
        if schema.get('uniqueItems'):
            seen = set()
            for item in value:
                marker = canonical(item)
                if marker in seen:
                    _fail(path)
                seen.add(marker)
        if 'items' in schema:
            for item in value:
                _check(item, schema['items'], root, path)
    if isinstance(value, dict):
        properties = schema.get('properties') or {}
        for name in schema.get('required') or ():
            if name not in value:
                _fail(path + [name])
        additional = schema.get('additionalProperties', True)
        for key, item in value.items():
            if key in properties:
                _check(item, properties[key], root, path + [key])
            elif additional is False:
                _fail(path + [key])
            elif isinstance(additional, dict):
                _check(item, additional, root, path + [key])


def _valid(value, schema, root, path):
    try:
        _check(value, schema, root, path)
        return True
    except GateError:
        return False


def validate(value, schema, definition):
    spec = loads((ROOT / 'contracts' / schema).read_text(encoding='utf-8'))
    spec = dict(spec, **{'$ref': '#/$defs/' + definition})
    spec.pop('oneOf', None)
    _check(value, spec, spec, [])
    return value
