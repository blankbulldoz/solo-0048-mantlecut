import json

from .documents import canonical


def record(db, slug, at_ms, kind, **detail):
    db.execute("INSERT INTO events(slug, at_ms, kind, detail) VALUES (?, ?, ?, ?)", (slug, at_ms, kind, canonical(detail)))


def horizon(db, slug):
    return db.execute("SELECT COALESCE(MAX(id), 0) FROM events WHERE slug = ?", (slug,)).fetchone()[0]


def list_events(db, slug, before, as_of, limit=32):
    rows = db.execute(
        "SELECT * FROM events WHERE slug = ? AND id < ? AND id <= ? ORDER BY id DESC LIMIT ?",
        (slug, before, as_of, limit + 1),
    ).fetchall()
    selected = rows[:limit]
    result = [dict(row, detail=json.loads(row["detail"])) for row in selected]
    return {"events": result, "next_before": selected[-1]["id"] if len(rows) > limit else None}


def activity(db, slug, as_of, kinds):
    marks = ", ".join("?" for _ in kinds)
    rows = db.execute(
        f"SELECT * FROM events WHERE slug = ? AND id <= ? AND kind IN ({marks}) ORDER BY id",
        (slug, as_of, *kinds),
    ).fetchall()
    return [dict(row, detail=json.loads(row["detail"])) for row in rows]
