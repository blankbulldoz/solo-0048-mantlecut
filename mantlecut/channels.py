from . import events, lineage
from .errors import conflict, missing
from .inputs import identifier, short_text


def get(db, slug):
    row = db.execute("SELECT * FROM channels WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        raise missing("配置线")
    return dict(row)


def list_channels(db):
    return [dict(row) for row in db.execute("SELECT * FROM channels ORDER BY slug")]


def create(db, now, slug, title, parent_slug=None):
    identifier(slug, "配置线 ID")
    title = short_text(title, "配置线名称", 60)
    if parent_slug is not None and parent_slug != "":
        lineage.validate_parent(db, parent_slug, child_slug=slug)
    else:
        parent_slug = None
    cursor = db.execute(
        "INSERT OR IGNORE INTO channels(slug, title, parent_slug) VALUES (?, ?, ?)",
        (slug, title, parent_slug),
    )
    if cursor.rowcount != 1:
        raise conflict("duplicate_channel", "配置线 ID 已存在")
    if parent_slug:
        events.record(db, slug, now, "channel_created", parent=parent_slug)
        events.record(db, slug, now, "lineage_bound", parent=parent_slug)
    else:
        events.record(db, slug, now, "channel_created")
    return get(db, slug)
