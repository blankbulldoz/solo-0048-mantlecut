import json

from . import events, revisions, rules, subscribers, targets, wire
from .documents import canonical
from .errors import Rejected, conflict, missing
from .inputs import integer, short_text

MAX_TTL_MS = 24 * 60 * 60 * 1000


def _record(row, now):
    return dict(row, patch=json.loads(row["patch"]), active=row["revoked_ms"] is None and row["expires_ms"] > now)


def get_owned(db, slug, node, number):
    row = db.execute("SELECT * FROM overrides WHERE slug = ? AND node = ? AND id = ?", (slug, node, number)).fetchone()
    if row is None:
        raise missing("单端覆盖")
    return row


def active_for(db, slug, node, now):
    row = db.execute(
        """SELECT * FROM overrides WHERE slug = ? AND node = ? AND revoked_ms IS NULL AND expires_ms > ?
           ORDER BY id DESC LIMIT 1""",
        (slug, node, now),
    ).fetchone()
    return dict(row, patch=json.loads(row["patch"])) if row else None


def list_for_node(db, now, slug, node):
    rows = db.execute("SELECT * FROM overrides WHERE slug = ? AND node = ? ORDER BY id DESC LIMIT 20", (slug, node))
    return [_record(row, now) for row in rows]


def compose(revision, subscriber, patch):
    value, _ = rules.resolve(revision["base"], revision["layers"], subscriber["tags"])
    return wire.encode(rules.apply_patch(value, patch), subscriber["wire"])


def create(db, now, slug, node, patch, ttl_ms, reason):
    subscriber = subscribers.get(db, slug, node)
    patch = rules.normalize_patch(patch)
    ttl_ms = integer(ttl_ms, 1000, MAX_TTL_MS, "覆盖时长")
    reason = short_text(reason, "覆盖原因", 120)
    if active_for(db, slug, node, now):
        raise conflict("override_in_progress", "该订阅端已有生效中的单端覆盖")
    target = targets.for_node(db, slug, node)
    if target is not None:
        revision = revisions.get(db, slug, target["revision"])
        try:
            compose(revision, subscriber, patch)
        except Rejected as exc:
            raise conflict("override_incompatible", f"覆盖无法适用于当前目标：{exc}") from exc
    number = db.execute(
        "INSERT INTO overrides(slug, node, patch, reason, created_ms, expires_ms) VALUES (?, ?, ?, ?, ?, ?)",
        (slug, node, canonical(patch), reason, now, now + ttl_ms),
    ).lastrowid
    db.execute("UPDATE offers SET state = 'superseded' WHERE slug = ? AND node = ? AND state = 'open'", (slug, node))
    events.record(db, slug, now, "override_created", node=node, override=number, patch=patch, reason=reason,
                  expires_ms=now + ttl_ms)
    return _record(get_owned(db, slug, node, number), now)


def revoke(db, now, slug, node, number):
    row = get_owned(db, slug, node, number)
    if row["revoked_ms"] is not None or row["expires_ms"] <= now:
        raise conflict("override_ended", "该单端覆盖已结束")
    db.execute("UPDATE overrides SET revoked_ms = ? WHERE id = ?", (now, number))
    db.execute(
        "UPDATE offers SET state = 'superseded' WHERE slug = ? AND node = ? AND override = ? AND state = 'open'",
        (slug, node, number),
    )
    events.record(db, slug, now, "override_revoked", node=node, override=number)
    return _record(get_owned(db, slug, node, number), now)
