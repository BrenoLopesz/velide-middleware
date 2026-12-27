"""Immutable business payload comparison uses instants, not clock spellings."""
import json
from datetime import datetime, timezone

import pytz


def canonical_payload(payload, source_timezone=None, allow_naive=False):
    result = dict(payload)
    if result.get("createdAt") is not None:
        value = result["createdAt"]
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            if not source_timezone:
                if allow_naive:
                    result["createdAt"] = instant.isoformat()
                    return result
                raise ValueError("A bound source timezone is required for a naive original receipt")
            instant = pytz.timezone(source_timezone).localize(instant, is_dst=None)
        result["createdAt"] = instant.astimezone(timezone.utc).isoformat()
    return result


def comparable_payload(payload, source_timezone=None, allow_naive=False):
    return {key: value for key, value in canonical_payload(payload, source_timezone, allow_naive).items() if value is not None}


def presale_seen(payload):
    context = payload.get("source_context")
    return isinstance(context, dict) and context.get("presale_observed") is True


def retained_presale(payload, progress=None, context=None):
    """Backfill only explicit facts, never qualify or rewrite a pre-upgrade receipt."""
    for raw in (payload, progress, context):
        if not raw:
            continue
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and (presale_seen(value) or value.get("presale_observed") is True):
            return True
    return False


def qualified_farmax(value, internal):
    context = value.get("source_context")
    if not isinstance(context, dict) or context.get("sale_id") != internal:
        return False
    keys = context.get("item_keys")
    return (bool(keys) and isinstance(keys, list)
            and all(isinstance(key, list) and len(key) == 2
                    and all(isinstance(part, str) and part for part in key) for key in keys)
            and len(set(map(tuple, keys))) == len(keys)
            and all(context.get(key) for key in ("branch_id", "customer_id", "sale_date", "sale_time", "delivery_date"))
            and isinstance(context.get("presale_observed", False), bool))


def receipt_changes(before, after, internal, episode=None, observed_episode=None, *, farmax=False):
    """A missing optional log is not evidence of a different sale."""
    left, right = dict(before), dict(after)
    changes = []
    if farmax:
        if "CONFLICT" in (episode, observed_episode) or (episode and observed_episode and episode != observed_episode):
            changes.append("episode")
        elif qualified_farmax(left, internal) and qualified_farmax(right, internal):
            for value in (left, right):
                context = dict(value["source_context"])
                context.pop("presale_observed", None)
                value["source_context"] = context

    # Keep nested nulls and distinguish JSON booleans from numbers.
    def differences(a, b, prefix=""):
        for key in sorted(a.keys() | b.keys()):
            if key in a and key in b:
                if isinstance(a[key], dict) and isinstance(b[key], dict):
                    yield from differences(a[key], b[key], prefix + key + ".")
                    continue
                if json.dumps(a[key], sort_keys=True) == json.dumps(b[key], sort_keys=True):
                    continue
            yield prefix + key
    return changes + list(differences(left, right))
