import json

from . import channels, events, merge, rules, subscribers, wire
from .documents import canonical
from .errors import CommittedConflict, Rejected, conflict, missing
from .inputs import integer, short_text


def get(db, slug, number):
    row = db.execute("SELECT * FROM revisions WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("版本")
    return dict(row, base=json.loads(row["base"]), layers=json.loads(row["layers"]))


def list_revisions(db, slug):
    return [dict(row) for row in db.execute(
        "SELECT id, title, generation, source_id, signature, sealed_ms FROM revisions WHERE slug = ? ORDER BY id DESC",
        (slug,),
    )]


def _save_snapshot(db, revision):
    db.execute(
        """INSERT OR REPLACE INTO revision_snapshots(slug, revision, generation, title, base, layers)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (revision["slug"], revision["id"], revision["generation"],
         revision["title"], canonical(revision["base"]), canonical(revision["layers"])),
    )


def _snapshot(db, slug, number, generation):
    row = db.execute(
        "SELECT * FROM revision_snapshots WHERE slug = ? AND revision = ? AND generation = ?",
        (slug, number, generation),
    ).fetchone()
    if row is None:
        raise conflict("stale_generation", "草稿已有新编辑，且缺少该代数的合并基线，请重新打开")
    return dict(row, base=json.loads(row["base"]), layers=json.loads(row["layers"]))


def create(db, now, slug, title, base, layers, source_id=None):
    channels.get(db, slug)
    title = short_text(title, "版本标题", 80)
    if source_id is not None:
        integer(source_id, 1, 2**63 - 1, "来源版本")
        source = get(db, slug, source_id)
        if source["signature"] is None:
            raise conflict("unsealed_source", "只能由封存版复制草稿")
        if base is not None or layers is not None:
            raise Rejected("ambiguous_source", "复制草稿时只提供标题和来源版本")
        base, layers = source["base"], source["layers"]
    base, layers = rules.normalize(base, layers)
    number = db.execute(
        "INSERT INTO revisions(slug, title, base, layers, source_id) VALUES (?, ?, ?, ?, ?)",
        (slug, title, canonical(base), canonical(layers), source_id),
    ).lastrowid
    revision = get(db, slug, number)
    _save_snapshot(db, revision)
    events.record(db, slug, now, "draft_created", revision=number, source=source_id)
    return revision


def _require_writable(db, slug, number):
    revision = get(db, slug, number)
    if revision["signature"] is not None:
        raise conflict("sealed_revision", "封存版本固定，可以复制为新草稿")
    return revision


def update(db, now, slug, number, generation, title, base, layers):
    revision = _require_writable(db, slug, number)
    integer(generation, 1, 2**63 - 1, "草稿代数")
    if generation > revision["generation"]:
        raise conflict("stale_generation", "草稿代数超前，请重新打开")
    title = short_text(title, "版本标题", 80)
    base, layers = rules.normalize(base, layers)
    incoming = {"title": title, "base": base, "layers": layers}
    if generation == revision["generation"]:
        return _commit(db, now, revision, incoming, "draft_edited")
    base_snapshot = _snapshot(db, slug, number, generation)
    if incoming == {"title": revision["title"], "base": revision["base"], "layers": revision["layers"]}:
        raise conflict("stale_generation", "草稿已有新编辑，提交内容与当前草稿一致，无需重复保存")
    merged, report = merge.three_way(db, revision, base_snapshot, revision, incoming, preflight)
    if report["outcome"] == "merged":
        return _commit(db, now, revision, merged, "draft_merged", merged_from=generation)
    pending_id = _store_pending(db, now, revision, generation, incoming, report, merged)
    events.record(db, slug, now, "edit_conflict", revision=number, pending=pending_id,
                  base_generation=generation, conflicts=len(report["conflicts"]))
    raise CommittedConflict(conflict("edit_conflict", "合流存在需要人工处理的冲突，改动已保留为待处理编辑", {
        "pending_id": pending_id, "revision": number, **report,
        "pending": _pending_payload(db, slug, number, pending_id),
    }))


def _commit(db, now, revision, incoming, kind, **detail):
    number = revision["id"]
    slug = revision["slug"]
    db.execute(
        "UPDATE revisions SET generation = generation + 1, title = ?, base = ?, layers = ? WHERE id = ?",
        (incoming["title"], canonical(incoming["base"]), canonical(incoming["layers"]), number),
    )
    updated = get(db, slug, number)
    _save_snapshot(db, updated)
    events.record(db, slug, now, kind, revision=number, generation=updated["generation"], **detail)
    return updated


def _store_pending(db, now, revision, generation, incoming, report, merged):
    cursor = db.execute(
        """INSERT INTO pending_edits(slug, revision, base_generation, title, base, layers, conflicts,
                                    merged_base, merged_layers, created_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (revision["slug"], revision["id"], generation, incoming["title"], canonical(incoming["base"]),
         canonical(incoming["layers"]), canonical(report["conflicts"]),
         canonical(merged["base"]), canonical(merged["layers"]), now),
    )
    return cursor.lastrowid


def _pending_payload(db, slug, number, pending_id):
    row = db.execute(
        "SELECT * FROM pending_edits WHERE slug = ? AND revision = ? AND id = ?", (slug, number, pending_id),
    ).fetchone()
    if row is None:
        raise missing("待处理编辑")
    return _pending_row(row)


def _pending_row(row):
    return {
        "id": row["id"], "revision": row["revision"], "base_generation": row["base_generation"],
        "title": row["title"],
        "base": json.loads(row["base"]), "layers": json.loads(row["layers"]),
        "conflicts": json.loads(row["conflicts"]),
        "merged_base": json.loads(row["merged_base"]) if row["merged_base"] is not None else None,
        "merged_layers": json.loads(row["merged_layers"]) if row["merged_layers"] is not None else None,
        "created_ms": row["created_ms"],
        "state": "applied" if row["applied_ms"] is not None else
        ("discarded" if row["discarded_ms"] is not None else "open"),
    }


def list_pending(db, slug, number):
    rows = db.execute(
        """SELECT * FROM pending_edits WHERE slug = ? AND revision = ? AND applied_ms IS NULL AND discarded_ms IS NULL
           ORDER BY id DESC""",
        (slug, number),
    ).fetchall()
    return [_pending_row(row) for row in rows]


def get_pending(db, slug, number, pending_id):
    return _pending_payload(db, slug, number, pending_id)


def discard_pending(db, now, slug, number, pending_id):
    item = get_pending(db, slug, number, pending_id)
    if item["state"] != "open":
        raise conflict("pending_closed", "该待处理编辑已结束")
    db.execute("UPDATE pending_edits SET discarded_ms = ? WHERE id = ?", (now, pending_id))
    events.record(db, slug, now, "pending_discarded", revision=number, pending=pending_id)
    return _pending_payload(db, slug, number, pending_id)


def apply_pending(db, now, slug, number, pending_id, generation, title, base, layers):
    item = get_pending(db, slug, number, pending_id)
    if item["state"] != "open":
        raise conflict("pending_closed", "该待处理编辑已结束")
    revision = _require_writable(db, slug, number)
    integer(generation, 1, 2**63 - 1, "草稿代数")
    if generation != revision["generation"]:
        raise conflict("stale_generation", "草稿已有新编辑，请重新打开待处理编辑")
    title = short_text(title, "版本标题", 80)
    base, layers = rules.normalize(base, layers)
    committed = _commit(db, now, revision, {"title": title, "base": base, "layers": layers},
                        "draft_edited", resolved_pending=pending_id)
    db.execute("UPDATE pending_edits SET applied_ms = ? WHERE id = ?", (now, pending_id))
    return committed


def preflight(db, revision):
    failures = []
    try:
        rules.resolve(revision["base"], revision["layers"], {})
    except Rejected as exc:
        failures.append({"node": None, "error": exc.code, "message": str(exc)})
    endpoints = subscribers.list_subscribers(db, revision["slug"])
    for endpoint in endpoints:
        try:
            wire.compile_for(revision["base"], revision["layers"], endpoint["tags"], endpoint["wire"])
        except Rejected as exc:
            failures.append({"node": endpoint["node"], "error": exc.code, "message": str(exc)})
    return {"checked": len(endpoints), "failures": failures}


def seal(db, now, slug, number, generation):
    revision = _require_writable(db, slug, number)
    integer(generation, 1, 2**63 - 1, "草稿代数")
    if generation != revision["generation"]:
        raise conflict("stale_generation", "草稿已有新编辑，请重新打开")
    report = preflight(db, revision)
    if report["failures"]:
        first = report["failures"][0]
        raise conflict("compatibility_blocked", f"{first['node'] or '基底'}无法封存：{first['message']}")
    fingerprint = wire.digest(canonical({"base": revision["base"], "layers": revision["layers"]}).encode("utf-8"))
    db.execute("UPDATE revisions SET signature = ?, sealed_ms = ? WHERE id = ?", (fingerprint, now, number))
    events.record(db, slug, now, "revision_sealed", revision=number, signature=fingerprint, checked=report["checked"])
    return get(db, slug, number)


def preview(db, slug, number, node):
    revision = get(db, slug, number)
    subscriber = subscribers.get(db, slug, node)
    value, matches = rules.resolve(revision["base"], revision["layers"], subscriber["tags"])
    result = {"revision": number, "node": node, "wire": subscriber["wire"], "effective": value, "matched": matches}
    try:
        payload = wire.encode(value, subscriber["wire"])
    except Rejected as exc:
        return dict(result, compatible=False, error=exc.code, message=str(exc))
    return dict(result, compatible=True, payload=payload.decode("utf-8"), **wire.pack(payload))
