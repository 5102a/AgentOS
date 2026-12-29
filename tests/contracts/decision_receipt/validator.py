"""Offline Draft 2020-12 subset validator and decision-receipt/v1 verifier.

Standard library only: no network, no clock, no third-party packages.
Run the suite with `python3 -B -m unittest discover -s tests`.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
COMMON = ROOT / "docs" / "contracts" / "common" / "correlation-v1.schema.json"
RECEIPT_DIR = ROOT / "docs" / "contracts" / "decision-receipt" / "v1"
RECEIPT_SCHEMA = RECEIPT_DIR / "decision-receipt.v1.schema.json"

SUPPORTED_VERSIONS = ("agentos.correlation/v1",)
SUPPORTED_CONTRACTS = ("decision-receipt/v1",)
SAFE_TEXT = "#/$defs/safe_text"


class Error:
    __slots__ = ("path", "keyword", "message")

    def __init__(self, path, keyword, message):
        self.path = path
        self.keyword = keyword
        self.message = message

    def __repr__(self):
        return f"{'/'.join(map(str, self.path)) or '<root>'}: {self.keyword}: {self.message}"


def _type_ok(value, name):
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    raise ValueError(f"unsupported type {name}")


def _pointer(fragment, doc):
    node = doc
    for part in fragment.lstrip("#/").split("/"):
        if part:
            node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


class Validator:
    """Subset of Draft 2020-12 used by the AgentOS contract schemas."""

    def __init__(self, schema, sources=None):
        self.schema = schema
        self.sources = sources or {}

    def errors(self, instance):
        out = []
        self._validate(instance, self.schema, self.schema, (), out)
        return out

    def _resolve(self, ref, doc):
        base, _, fragment = ref.partition("#")
        if base:
            doc = self.sources.get(base)
            if doc is None:
                raise KeyError(f"unresolvable $ref {ref}")
        return _pointer(fragment, doc) if fragment else doc

    def _validate(self, value, schema, doc, path, out):
        if schema is True:
            return
        if schema is False:
            out.append(Error(path, "false", "schema rejects every value"))
            return
        if "$ref" in schema:
            target = self._resolve(schema["$ref"], doc)
            self._validate(value, target, self._doc_for(schema["$ref"], doc), path, out)
        for keyword in ("allOf",):
            for sub in schema.get(keyword, ()):
                self._validate(value, sub, doc, path, out)
        if "anyOf" in schema and not any(self._matches(value, sub, doc) for sub in schema["anyOf"]):
            out.append(Error(path, "anyOf", "no branch matched"))
        if "oneOf" in schema:
            hits = sum(1 for sub in schema["oneOf"] if self._matches(value, sub, doc))
            if hits != 1:
                out.append(Error(path, "oneOf", f"{hits} branches matched"))
        if "not" in schema and self._matches(value, schema["not"], doc):
            out.append(Error(path, "not", "negated schema matched"))
        if "if" in schema:
            branch = "then" if self._matches(value, schema["if"], doc) else "else"
            if branch in schema:
                self._validate(value, schema[branch], doc, path, out)
        if "type" in schema:
            names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            if not any(_type_ok(value, n) for n in names):
                out.append(Error(path, "type", f"expected {'|'.join(names)}"))
                return
        if "const" in schema and value != schema["const"]:
            out.append(Error(path, "const", f"expected {schema['const']!r}"))
        if "enum" in schema and value not in schema["enum"]:
            out.append(Error(path, "enum", "value outside enum"))
        if isinstance(value, str):
            self._string(value, schema, path, out)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                out.append(Error(path, "minimum", f"< {schema['minimum']}"))
            if "maximum" in schema and value > schema["maximum"]:
                out.append(Error(path, "maximum", f"> {schema['maximum']}"))
        if isinstance(value, list):
            self._array(value, schema, doc, path, out)
        if isinstance(value, dict):
            self._object(value, schema, doc, path, out)

    def _doc_for(self, ref, doc):
        base = ref.partition("#")[0]
        return self.sources[base] if base else doc

    def _string(self, value, schema, path, out):
        if "minLength" in schema and len(value) < schema["minLength"]:
            out.append(Error(path, "minLength", "too short"))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            out.append(Error(path, "maxLength", "too long"))
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            out.append(Error(path, "pattern", f"does not match {schema['pattern']}"))

    def _array(self, value, schema, doc, path, out):
        if "minItems" in schema and len(value) < schema["minItems"]:
            out.append(Error(path, "minItems", "too few items"))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append(Error(path, "maxItems", "too many items"))
        if schema.get("uniqueItems") and len({json.dumps(i, sort_keys=True) for i in value}) != len(value):
            out.append(Error(path, "uniqueItems", "duplicate items"))
        if "items" in schema:
            for index, item in enumerate(value):
                self._validate(item, schema["items"], doc, path + (index,), out)

    def _object(self, value, schema, doc, path, out):
        for name in schema.get("required", ()):
            if name not in value:
                out.append(Error(path, "required", f"missing {name}"))
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in props:
                    out.append(Error(path + (name,), "additionalProperties", "undeclared field"))
        for name, sub in props.items():
            if name in value:
                self._validate(value[name], sub, doc, path + (name,), out)

    def _matches(self, value, schema, doc):
        probe = []
        self._validate(value, schema, doc, (), probe)
        return not probe


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def receipt_validator():
    common = load_json(COMMON)
    return Validator(load_json(RECEIPT_SCHEMA), {common["$id"]: common})


RFC3339 = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})$"
)


def _parse_time(text):
    """Return an aware UTC datetime, or None when the value is not a legal RFC 3339 instant.

    Strict on format (upper-case T, no spaces, explicit Z or +-HH:MM) and fail-closed on
    calendar or range errors, including OverflowError from extreme offsets.
    """
    if not isinstance(text, str) or RFC3339.match(text) is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def canonical_digest(receipt):
    body = {k: v for k, v in receipt.items() if k != "digest"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    import hashlib

    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _strings(value, path=()):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _strings(item, path + (index,))
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from _strings(item, path + (name,))


def privacy_violations(receipt, common=None):
    """Report string values that break the safe_text anti-leak patterns."""
    common = common or load_json(COMMON)
    patterns = [sub["not"]["pattern"] for sub in common["$defs"]["safe_text"]["allOf"]]
    return [path for path, text in _strings(receipt) if any(re.search(p, text) for p in patterns)]


def classify(errors, receipt=None):
    """Map structural errors onto the contract error codes."""
    if not errors:
        return None
    if any(e.keyword == "additionalProperties" for e in errors):
        return "unknown_field"
    if receipt is not None and privacy_violations(receipt):
        return "privacy_leak"
    return "schema"


def verify(receipt, context, validator=None):
    """Return "accept" or the first contract error code for one receipt."""
    if not isinstance(receipt, dict):
        return "schema"
    if receipt.get("schema_version") not in SUPPORTED_VERSIONS:
        return "unknown_version"
    if receipt.get("contract") not in SUPPORTED_CONTRACTS:
        return "unknown_version"
    validator = validator or receipt_validator()
    errors = validator.errors(receipt)
    structural = classify(errors, receipt)
    if structural:
        return structural

    correlation = receipt["correlation"]
    if (
        correlation["project_id"] != context["project_id"]
        or correlation["run_id"] != context["run_id"]
        or correlation["task_id"] != context["task_id"]
    ):
        return "cross_task"

    issued_at = _parse_time(receipt["issued_at"])
    expires_at = _parse_time(receipt["expires_at"])
    revoked_at = _parse_time(receipt["revoked_at"]) if receipt["revoked_at"] is not None else None
    now = _parse_time(context.get("now"))
    if issued_at is None or expires_at is None or now is None:
        return "schema"
    if receipt["revoked_at"] is not None and revoked_at is None:
        return "schema"

    sequence = correlation["sequence"]
    last_sequence = context.get("last_sequence")
    if last_sequence is not None:
        if not isinstance(last_sequence, int) or isinstance(last_sequence, bool) or last_sequence < 0:
            return "schema"
    if expires_at <= issued_at or issued_at > now:
        return "out_of_order"
    if last_sequence is not None and sequence != last_sequence + 1:
        return "out_of_order"
    if receipt["receipt_id"] in context["seen_receipt_ids"]:
        return "replay"
    if now >= expires_at:
        return "expired"
    if receipt["status"] == "revoked" or receipt["revoked_at"] is not None:
        return "revoked"

    parent_id = correlation["parent_receipt_id"]
    if parent_id == receipt["receipt_id"]:
        return "broken_chain"
    if sequence == 1:
        if parent_id is not None or correlation["parent_digest"] is not None:
            return "broken_chain"
    else:
        last_receipt_id = context.get("last_receipt_id")
        if last_receipt_id is not None and parent_id != last_receipt_id:
            return "broken_chain"
        known = context["parents"].get(parent_id)
        if known is None or known != correlation["parent_digest"]:
            return "broken_chain"

    provenance = receipt["provenance"]
    broker_id = provenance["broker_id"]
    broker_digest = provenance["broker_digest"]
    if provenance["tier"] == "broker":
        if broker_id is None or context["trusted_brokers"].get(broker_id) != broker_digest:
            return "broker_spoof"
    elif broker_id is not None or broker_digest is not None:
        return "broker_spoof"

    decision = receipt["decision"]
    if decision["execution_allowed"] and decision["recommendation"]["status"] != "recommended":
        return "execution_not_permitted"
    if canonical_digest(receipt) != receipt["digest"]:
        return "digest_mismatch"
    return "accept"
