"""Offline parser and verifier for the real OMP client binding.

The OMP client declares providers and model ids in models.yml and the active
default in config.yml. Verification is exact: only
`astergate-local/anthropic-compat/<model>` for a catalog model with a
non-empty `thinking.efforts` list is accepted. The unsuffixed F variant is
never rewritten to the D variant. No function writes od_verified or relaxes
payment checks.
"""

import json
import re

from receipts import LEVELS, UNLIMITED

PREFIX = "astergate-local/anthropic-compat/"
PROVIDER = "astergate-local"
F_VARIANT = "deepseek-v4.1-flash"


def binding(model):
    """Exact gateway path for a catalog model; anything else returns None."""
    return PREFIX + model if model in UNLIMITED else None


def _scalar(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


def config_roles(text):
    """Parse the small config.yml surface used for binding: modelRoles and
    defaultThinkingLevel. Unknown lines are ignored, never guessed."""
    roles, level = {}, None
    in_roles = False
    for raw in str(text or "").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()
        if indent == 0:
            in_roles = False
            if line.startswith("modelRoles:"):
                in_roles = True
            elif line.startswith("defaultThinkingLevel:"):
                level = _scalar(line.split(":", 1)[1])
            continue
        if in_roles and ":" in line:
            k, v = line.split(":", 1)
            roles[k.strip()] = _scalar(v)
    return roles, level


def models_doc(text):
    """Parse models.yml. The installed OMP client writes JSON-compatible YAML."""
    if isinstance(text, dict):
        return text
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def declared_models(doc):
    """Return {model_id: {binding, efforts}} for exact gateway declarations."""
    if not isinstance(doc, dict):
        return {}
    providers = doc.get("providers")
    if not isinstance(providers, dict):
        return {}
    out = {}
    for provider, body in providers.items():
        if not isinstance(body, dict) or not isinstance(body.get("models"), list):
            continue
        for row in body["models"]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            mid = row["id"]
            name = mid[len("anthropic-compat/"):] if mid.startswith("anthropic-compat/") else None
            if provider != PROVIDER or name not in UNLIMITED:
                continue
            thinking = row.get("thinking")
            efforts = (
                thinking.get("efforts")
                if isinstance(thinking, dict) and isinstance(thinking.get("efforts"), list)
                else []
            )
            clean = tuple(e for e in efforts if isinstance(e, str) and e in LEVELS)
            if not clean:
                continue
            full = PREFIX + name
            if any(v["binding"] == full for v in out.values()):
                continue
            out[name] = {"binding": full, "efforts": clean}
    return out


def load(config_text, models_text):
    """Structured view of one injected OMP client configuration."""
    roles, level = config_roles(config_text)
    doc = models_doc(models_text)
    declared = declared_models(doc)
    default = roles.get("default")
    active = None
    if isinstance(default, str) and default.startswith(PREFIX):
        active = default[len(PREFIX):]
    verified = {
        m: v
        for m, v in declared.items()
        if active is None or m != active or v["binding"] == default
    }
    if active is not None and default != binding(active):
        verified.pop(active, None)
    return {
        "roles": roles,
        "default": default,
        "default_level": level,
        "declared": declared,
        "bindings": {m: v["binding"] for m, v in verified.items()},
        "efforts": {m: list(v["efforts"]) for m, v in verified.items()},
    }


def binding_matches(actual, expected):
    """Exact equality of two verified gateway bindings. Never fuzzy."""
    model, _ = verify_binding(actual)
    return model is not None and actual == expected and verify_binding(expected)[0] == model


def verify_binding(value, view=None):
    """Exact binding check. Returns (model, reason); model None on refusal."""
    if not isinstance(value, str) or not value:
        return None, "客户端绑定未核实"
    model = value[len(PREFIX):] if value.startswith(PREFIX) else None
    if model is None:
        return None, "客户端绑定前缀不符"
    if model == F_VARIANT:
        return None, "无后缀变体不得视同 1214"
    if model not in UNLIMITED:
        return None, "客户端绑定未核实"
    if view is not None and view.get("bindings", {}).get(model) != value:
        return None, "客户端未声明该精确模型"
    return model, None


def verify_effort(model, effort, view):
    """Only efforts declared in the real client model definition count."""
    declared = (view or {}).get("efforts", {}).get(model, [])
    if not effort:
        return None
    if effort not in declared or effort not in LEVELS:
        return "客户端未声明该思考强度"
    return None


PAYMENT_CHECKS = (
    ("funding", lambda v: v == "coding_plan", "非编程额度扣费"),
    ("covered", lambda v: v is True, "模型未覆盖"),
    ("active_wallet_use", lambda v: v is False, "钱包正在使用"),
    ("paid_fallback", lambda v: v is False, "付费回退"),
    ("recharge_usd", lambda v: type(v) in (int, float) and v == 0, "充值余额非零"),
    ("balanceUsd", lambda v: type(v) in (int, float) and v == 0, "账户余额非零"),
)


def payment_risks(row):
    """Return every real charge risk. Empty only for a fully clean proof."""
    if not isinstance(row, dict):
        return ["缺扣费证明"]
    return [
        name
        for name, clean, _ in PAYMENT_CHECKS
        if name not in row or not clean(row[name])
    ]


def validate_entry(model, spec, view):
    """Fail-closed check of one routing model entry against the OMP client."""
    if not isinstance(spec, dict):
        return "路由条目格式无效"
    if spec.get("client") != "omp" or "vela" in (
        spec.get("client"),
        spec.get("slot"),
        *(spec.get("pools") or []),
    ):
        return "客户端或池被代换"
    bindings = spec.get("bindings")
    if not isinstance(bindings, list) or len(bindings) != 1:
        return "必须且只能绑定一个精确模型"
    ok, reason = verify_binding(bindings[0], view)
    if ok is None or ok != model:
        return reason or "绑定与模型映射不符"
    efforts = spec.get("efforts")
    if not isinstance(efforts, list) or not efforts:
        return "客户端未声明该思考强度"
    if any(effort not in view["efforts"].get(model, []) for effort in efforts):
        return "客户端未声明该思考强度"
    return None


def migrate(settings, routing, config_text, models_text, billing=None):
    """Suggest target multi-model bindings from the real OMP client config.

    Never sets od_verified, never rewrites F to D, and never drops risk checks.
    Missing 1214 in the client config is reported as a gap and stays fail-closed.
    """
    view = load(config_text, models_text)
    gaps = []
    risks = payment_risks(billing) if billing is not None else ["缺扣费证明"]
    old = settings.get("models", {}).get("omp") if isinstance(settings, dict) else None
    old_f = isinstance(old, str) and old in (F_VARIANT, PREFIX + F_VARIANT)
    if old_f:
        gaps.append("旧配置使用无后缀 F，不自动改写成 1214")
    new_models = {}
    for model in UNLIMITED:
        declared = view["bindings"].get(model)
        if not declared:
            gaps.append(f"客户端未声明 {PREFIX}{model}")
            continue
        new_models[model] = {
            "client": "omp",
            "bindings": [declared],
            "pools": ["omp"],
            "efforts": list(view["efforts"][model]),
            "scores": dict((routing.get("models", {}).get(model, {}) or {}).get("scores", {})),
        }
    if "deepseek-v4.1-flash-1214" not in new_models:
        gaps.append("客户端缺 1214，保持 fail-closed")
    if risks:
        gaps.append("扣费风险未排除: " + ",".join(risks))
        new_models = {}
    active = view["default"]
    active_model = (
        active[len(PREFIX):]
        if isinstance(active, str) and active.startswith(PREFIX)
        else None
    )
    settings_out = {
        k: v for k, v in (settings or {}).items() if k != "models"
    }
    models_map = dict((settings or {}).get("models", {}))
    if not old_f and active_model and view["bindings"].get(active_model) == active:
        models_map["omp"] = active
    else:
        models_map.pop("omp", None)
    settings_out["models"] = models_map
    routing_out = {
        k: v for k, v in (routing or {}).items() if k != "models"
    }
    routing_out["models"] = {
        **(routing or {}).get("models", {}),
        **new_models,
    }
    return {
        "settings": settings_out,
        "routing": routing_out,
        "gaps": gaps,
        "od_verified": (settings or {}).get("od_verified"),
        "risk_checks_preserved": True,
    }
