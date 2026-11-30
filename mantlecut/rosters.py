from . import events, revisions, subscribers, wire
from .documents import canonical
from .errors import Rejected, conflict, missing
from .inputs import identifier, integer, short_text

MAX_MEMBERS = 128


def get(db, slug, number):
    row = db.execute("SELECT * FROM rosters WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("试发名单")
    return dict(row)


def member_rows(db, number):
    return [dict(row) for row in db.execute(
        "SELECT * FROM roster_members WHERE roster = ? ORDER BY position", (number,)
    )]


def _summary(db, slug, where, params):
    return [dict(row) for row in db.execute(
        f"""SELECT r.id, r.revision, r.title, r.generation, r.fingerprint, r.reviewed_ms,
              (SELECT COUNT(*) FROM roster_members m WHERE m.roster = r.id) AS members
            FROM rosters r WHERE r.slug = ? AND {where} ORDER BY r.id DESC""", (slug, *params),
    )]


def list_for_revision(db, slug, revision):
    return _summary(db, slug, "r.revision = ?", (revision,))


def list_rosters(db, slug):
    return _summary(db, slug, "1 = 1", ())


def fingerprint(revision):
    return wire.digest(canonical({"base": revision["base"], "layers": revision["layers"]}).encode("utf-8"))


def _artifact(revision, subscriber):
    _, _, payload = wire.compile_for(
        revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"]
    )
    return wire.digest(payload)


def _selected(nodes):
    if not isinstance(nodes, list) or not nodes:
        raise Rejected("invalid_roster", "试发名单至少选择一个订阅端")
    if len(nodes) > MAX_MEMBERS:
        raise Rejected("invalid_roster", f"试发名单最多 {MAX_MEMBERS} 个订阅端")
    ordered = []
    seen = set()
    for raw in nodes:
        node = identifier(raw, "订阅端 ID")
        if node in seen:
            raise Rejected("duplicate_member", f"试发名单重复选择订阅端 {node}")
        seen.add(node)
        ordered.append(node)
    return ordered


def _review(db, slug, revision, nodes):
    """Resolve the operator's picks into reviewed members, refusing unusable ends."""
    chosen = []
    for node in _selected(nodes):
        subscriber = subscribers.get(db, slug, node)
        if subscriber["paused"]:
            raise conflict("roster_member_paused", f"订阅端 {node} 已暂停，不能加入试发名单")
        try:
            artifact = _artifact(revision, subscriber)
        except Rejected as exc:
            raise conflict(
                "roster_member_incompatible", f"订阅端 {node} 无法使用版本 #{revision['id']}：{exc}"
            ) from exc
        chosen.append((node, subscriber["wire"], artifact))
    return chosen


def _snapshot(db, slug, number, revision, chosen):
    db.execute("DELETE FROM roster_members WHERE roster = ?", (number,))
    db.executemany(
        "INSERT INTO roster_members(roster, slug, node, position, wire, sha256) VALUES (?, ?, ?, ?, ?, ?)",
        ((number, slug, node, position, protocol, artifact)
         for position, (node, protocol, artifact) in enumerate(chosen, 1)),
    )
    db.execute("UPDATE rosters SET fingerprint = ? WHERE id = ?", (fingerprint(revision), number))


def create(db, now, slug, revision_number, title, nodes):
    revision = revisions.get(db, slug, revision_number)
    title = short_text(title, "名单标题", 80) if title not in (None, "") else f"预看名单 · 版本 #{revision['id']}"
    chosen = _review(db, slug, revision, nodes)
    number = db.execute(
        "INSERT INTO rosters(slug, revision, title, fingerprint, reviewed_ms) VALUES (?, ?, ?, ?, ?)",
        (slug, revision["id"], title, fingerprint(revision), now),
    ).lastrowid
    _snapshot(db, slug, number, revision, chosen)
    events.record(db, slug, now, "roster_created", roster=number, revision=revision["id"],
                  nodes=[node for node, _, _ in chosen])
    return inspect(db, slug, number)


def revise(db, now, slug, number, generation, title, nodes):
    """Re-review a saved roster: re-pick ends or add supplements against its version."""
    roster = get(db, slug, number)
    integer(generation, 1, 2**63 - 1, "名单代数")
    if generation != roster["generation"]:
        raise conflict("stale_roster", "名单已有新复核，请重新打开")
    revision = revisions.get(db, slug, roster["revision"])
    title = short_text(title, "名单标题", 80) if title not in (None, "") else roster["title"]
    previous = [row["node"] for row in member_rows(db, number)]
    chosen = _review(db, slug, revision, nodes)
    kept = [node for node, _, _ in chosen]
    db.execute(
        "UPDATE rosters SET generation = generation + 1, title = ?, fingerprint = ?, reviewed_ms = ? WHERE id = ?",
        (title, fingerprint(revision), now, number),
    )
    _snapshot(db, slug, number, revision, chosen)
    events.record(db, slug, now, "roster_revised", roster=number, revision=revision["id"],
                  added=[node for node in kept if node not in previous],
                  removed=[node for node in previous if node not in kept], nodes=kept)
    return inspect(db, slug, number)


def inspect(db, slug, number):
    roster = get(db, slug, number)
    revision = revisions.get(db, slug, roster["revision"])
    signed = revision["signature"]
    drifted = signed is not None and signed != roster["fingerprint"]
    issues = []
    if drifted:
        issues.append({
            "node": None, "code": "revision_changed",
            "message": "预看后稿已变化，请重新预看并复核名单",
        })
    members = []
    for row in member_rows(db, number):
        current = None
        try:
            subscriber = subscribers.get(db, slug, row["node"])
        except Rejected:
            status, detail = "missing", "订阅端已不存在"
        else:
            if subscriber["paused"]:
                status, detail = "paused", "订阅端已暂停"
            else:
                try:
                    current = _artifact(revision, subscriber)
                except Rejected as exc:
                    status, detail = "incompatible", str(exc)
                else:
                    if current == row["sha256"]:
                        status, detail = "ok", None
                    else:
                        status, detail = "changed", "当前制品与预看时不同"
        if drifted:
            status = "stale"
        elif status != "ok":
            issues.append({"node": row["node"], "code": status,
                           "message": f"订阅端 {row['node']}：{detail}"})
        members.append(dict(row, status=status, detail=detail, current_sha256=current))
    sealed = signed is not None
    return dict(roster, members=members, issues=issues, sealed=sealed,
                ready=not issues and sealed, drifted=drifted)


def require_ready(db, slug, number):
    """Validate a saved manual roster before it becomes an actual trial audience."""
    report = inspect(db, slug, number)
    if report["ready"]:
        return report
    if report["issues"]:
        first = report["issues"][0]
        if first["code"] == "revision_changed":
            raise conflict("roster_outdated", "试发名单所依据的稿在预看后已变化，请重新预看并复核名单")
        if first["code"] == "paused":
            raise conflict("roster_member_paused", f"名单中的订阅端 {first['node']} 已暂停，请恢复取件或重新复核名单")
        if first["code"] == "missing":
            raise conflict("roster_member_missing", f"名单中的订阅端 {first['node']} 已不存在，请重新预看并复核名单")
        if first["code"] == "incompatible":
            raise conflict("roster_member_incompatible", f"名单中的订阅端 {first['node']} 已不能表达该稿，请重新预看并复核名单")
        raise conflict("roster_member_changed", f"名单中的订阅端 {first['node']} 当前制品与预看时不同，请重新预看并复核名单")
    raise conflict("roster_unsealed", "试发名单所依据的版本尚未封存，请封存后再试发")
