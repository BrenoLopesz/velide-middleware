"""Opt-in diagnostic timings. Never log SQL, arguments, tokens or request bodies."""
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
from itertools import count


_ids = count(1)
_logger = logging.getLogger(__name__)
_trace = ContextVar("sync_trace", default={})


def correlation(scope, internal):
    """Stable across restarts; the same sale on a different connection is distinct."""
    return dict(connection=sha256(scope.encode()).hexdigest()[:12],
                ref=sha256(f"{scope}|{internal}".encode()).hexdigest()[:16])


@contextmanager
def trace_scope(fields):
    """Attach worker IDs to nested SQLite/ERP events; never leak into the next pool task."""
    token = _trace.set(fields or {})
    try:
        yield
    finally:
        _trace.reset(token)


def timing(stage, since=None, **fields):
    now = time.monotonic()
    fields = {**_trace.get(), **fields}
    if since is not None:
        fields["ms"] = round((now - since) * 1000, 2)
    _logger.info("sync utc=%s stage=%s %s", datetime.now(timezone.utc).isoformat(), stage,
                 " ".join(f"{k}={v}" for k, v in fields.items() if v is not None),
                 extra={"diagnostic_only": True})
    return now


def ticket():
    return next(_ids)


def trace_http(client, row):
    """HTTP Core reports header handoff, not remote receipt or wire-level delivery."""
    start = time.monotonic()
    fields = dict(sale=row["internal_id"], attempt=row["attempts"], operation=row["operation"],
                  profile="native" if len(row["scope"].split("|")) == 4 else "legacy")

    async def trace(event, info):
        if event.endswith(("send_request_headers.started", "send_request_body.complete",
                           "receive_response_headers.complete", "receive_response_body.complete", ".failed")):
            timing("http." + event, start, **fields)

    client.sync_trace = trace
    timing("http.ready", **fields)


def http_options(client):
    trace = getattr(client, "sync_trace", None)
    return {"extensions": {"trace": trace}} if trace else {}
