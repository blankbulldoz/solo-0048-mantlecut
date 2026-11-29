from . import events, rules, selectors, subscribers, wire
from .errors import Rejected, conflict
from .inputs import integer


def _rows(db, revision_id):
    return db.execute(
        "SELECT * FROM preflight_checks WHERE revision = ? ORDER BY node", (revision_id,)
    ).fetchall()


def _store(db, slug, revision_id, node, generation, outcome, error, message, now):
    db.execute("DELETE FROM preflight_checks WHERE revision = ? AND node IS ?", (revision_id, node))
    db.execute(
        """INSERT INTO preflight_checks(slug, revision, node, generation, outcome, error, message, checked_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (slug, revision_id, node, generation, outcome, error, message, now),
    )


def _check_base(revision):
    try:
        rules.resolve(revision["base"], revision["layers"], {})
        return "ok", None, None
    except Rejected as exc:
        return "failed", exc.code, str(exc)


def _check_endpoint(revision, endpoint):
    try:
        wire.compile_for(revision["base"], revision["layers"], endpoint["tags"], endpoint["wire"])
        return "ok", None, None
    except Rejected as exc:
        return "failed", exc.code, str(exc)


def full(db, revision):
    """按当前内容完整重算全部已登记端的兼容结果，不落库。"""
    failures = []
    outcome, error, message = _check_base(revision)
    if outcome == "failed":
        failures.append({"node": None, "error": error, "message": message})
    endpoints = subscribers.list_subscribers(db, revision["slug"])
    for endpoint in endpoints:
        outcome, error, message = _check_endpoint(revision, endpoint)
        if outcome == "failed":
            failures.append({"node": endpoint["node"], "error": error, "message": message})
    return {"checked": len(endpoints), "failures": failures}


def report(db, revision):
    base = None
    checks = []
    for row in _rows(db, revision["id"]):
        item = {"node": row["node"], "outcome": row["outcome"], "checked_ms": row["checked_ms"]}
        if row["outcome"] == "failed":
            item.update(error=row["error"], message=row["message"])
        if row["node"] is None:
            base = item
        else:
            checks.append(item)
    endpoints = subscribers.list_subscribers(db, revision["slug"])
    known = {item["node"] for item in checks}
    pending = [endpoint["node"] for endpoint in endpoints if endpoint["node"] not in known]
    failures = []
    if base is not None and base["outcome"] == "failed":
        failures.append({"node": None, "error": base["error"], "message": base["message"]})
    failures.extend(
        {"node": item["node"], "error": item["error"], "message": item["message"]}
        for item in checks if item["outcome"] == "failed"
    )
    complete = base is not None and not pending
    return {
        "revision": revision["id"], "generation": revision["generation"],
        "total": len(endpoints), "checked": len(checks), "pending": pending,
        "base": base, "checks": checks, "failures": failures,
        "complete": complete, "ready": complete and not failures,
    }


def run(db, now, revision, limit=None):
    if revision["signature"] is not None:
        raise conflict("sealed_revision", "封存版本固定，可以复制为新草稿")
    if limit is not None:
        integer(limit, 1, 2**63 - 1, "预检批量")
    slug, number, generation = revision["slug"], revision["id"], revision["generation"]
    ran = 0
    if not any(row["node"] is None for row in _rows(db, number)):
        outcome, error, message = _check_base(revision)
        _store(db, slug, number, None, generation, outcome, error, message, now)
        ran += 1
    checked = {row["node"] for row in _rows(db, number) if row["node"] is not None}
    pending = [endpoint for endpoint in subscribers.list_subscribers(db, slug) if endpoint["node"] not in checked]
    if limit is not None:
        pending = pending[:limit]
    for endpoint in pending:
        outcome, error, message = _check_endpoint(revision, endpoint)
        _store(db, slug, number, endpoint["node"], generation, outcome, error, message, now)
        ran += 1
    result = report(db, revision)
    events.record(db, slug, now, "preflight_run", revision=number, checked=ran, pending=len(result["pending"]))
    return dict(result, ran=ran)


def invalidate_for_edit(db, slug, revision_id, old_base, old_layers, new_base, new_layers):
    """作废受内容变化影响的检查结果，返回（被作废的端, 基底是否作废）。"""
    existing = {row["node"] for row in _rows(db, revision_id) if row["node"] is not None}
    if old_base != new_base:
        db.execute("DELETE FROM preflight_checks WHERE revision = ?", (revision_id,))
        return sorted(existing), True
    old_by_id = {layer["id"]: layer for layer in old_layers}
    new_by_id = {layer["id"]: layer for layer in new_layers}
    changed = [
        (old_by_id.get(layer_id), new_by_id.get(layer_id))
        for layer_id in old_by_id.keys() | new_by_id.keys()
        if old_by_id.get(layer_id) != new_by_id.get(layer_id)
    ]
    if not changed:
        return [], False
    affected = set()
    for endpoint in subscribers.list_subscribers(db, slug):
        tags = endpoint["tags"]
        if any(
            (old is not None and selectors.matches(old["when"], tags))
            or (new is not None and selectors.matches(new["when"], tags))
            for old, new in changed
        ):
            affected.add(endpoint["node"])
    discarded = sorted(affected & existing)
    for node in discarded:
        db.execute("DELETE FROM preflight_checks WHERE revision = ? AND node = ?", (revision_id, node))
    return discarded, False
