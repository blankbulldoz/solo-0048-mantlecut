"""叠层来源、同名规则对照和跨实例导入后的归属。"""

import json

from . import wire
from .documents import canonical
from .errors import Rejected
from .inputs import identifier, integer, short_text

FIELDS = ("when", "priority", "patch")


def _origin(value, label, *, require_identity=True):
    if not isinstance(value, dict) or set(value) - {"instance", "channel", "revision", "layer"}:
        raise Rejected("invalid_origin", f"{label}含未知字段")
    if require_identity and not {"channel", "revision", "layer"} <= set(value):
        raise Rejected("invalid_origin", f"{label}应包含 channel、revision、layer")
    result = {}
    if "instance" in value:
        result["instance"] = short_text(value["instance"], f"{label}实例", 80)
    if "channel" in value:
        result["channel"] = identifier(value["channel"], f"{label}配置线")
    if "revision" in value:
        result["revision"] = integer(value["revision"], 1, 2**63 - 1, f"{label}版本")
    if "layer" in value:
        result["layer"] = identifier(value["layer"], f"{label}叠层")
    return result


def validate(value, label="叠层来源"):
    return _origin(value, label)


def stored(db, revision):
    rows = db.execute("SELECT * FROM layer_origins WHERE revision = ?", (revision,)).fetchall()
    result = {}
    for row in rows:
        origin = {"channel": row["origin_channel"], "revision": row["origin_revision"], "layer": row["origin_layer"]}
        if row["origin_instance"] is not None:
            origin["instance"] = row["origin_instance"]
        result[row["layer"]] = origin
    return result


def record(db, revision, origins):
    db.executemany(
        "INSERT INTO layer_origins(revision, layer, origin_instance, origin_channel, origin_revision, origin_layer)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        ((revision, layer, origin.get("instance"), origin["channel"], origin["revision"], origin["layer"])
         for layer, origin in origins.items()),
    )


def describe(db, slug, number, revision, instance=None):
    known = stored(db, number)
    result = {}
    for layer in revision["layers"]:
        origin = known.get(layer["id"])
        if origin is None:
            origin = {"channel": slug, "revision": number, "layer": layer["id"]}
            if instance is not None:
                origin["instance"] = instance
        result[layer["id"]] = origin
    return result


def _differs(candidate, local):
    return [field for field in FIELDS if canonical(candidate[field]) != canonical(local[field])]


def _entry(row, layer, known, instance=None):
    origin = known.get(layer["id"]) or {"channel": row["slug"], "revision": row["id"], "layer": layer["id"]}
    if instance is not None and "instance" not in origin:
        origin = dict(origin, instance=instance)
    return {"revision": row["id"], "title": row["title"], "sealed": row["signature"] is not None,
            "when": layer["when"], "priority": layer["priority"], "patch": layer["patch"], "origin": origin}


def _sources(db, slug, wanted):
    groups = {name: [] for name in wanted}
    rows = db.execute("SELECT slug, id, title, layers, signature FROM revisions WHERE slug = ? ORDER BY id", (slug,)).fetchall()
    for row in rows:
        known = stored(db, row["id"])
        for layer in json.loads(row["layers"]):
            if layer["id"] in groups:
                groups[layer["id"]].append(_entry(row, layer, known))
    return groups


def view(db, slug, number, layer=None):
    from . import revisions

    revision = revisions.get(db, slug, number)
    groups = _sources(db, slug, {item["id"] for item in revision["layers"]} if layer is None else {layer})
    layers = [{
        "id": item["id"], "priority": item["priority"], "when": item["when"], "patch": item["patch"],
        "origin": revision["origins"].get(item["id"]) or {"channel": slug, "revision": number, "layer": item["id"]},
        "same_name": groups.get(item["id"], []),
    } for item in revision["layers"]]
    return {"revision": number, "layers": layers}


def line_view(db, slug, layer=None):
    rows = db.execute("SELECT id, layers FROM revisions WHERE slug = ?", (slug,)).fetchall()
    names = {item["id"] for row in rows for item in json.loads(row["layers"])}
    if layer is not None:
        names &= {layer}
    groups = _sources(db, slug, names)
    layers = [{"id": name, "sources": sources} for name, sources in sorted(groups.items()) if sources]
    conflicts = [item for item in layers if len({canonical(source["when"]) for source in item["sources"]}) > 1]
    return {"layers": layers, "conflicts": conflicts}


def fingerprint(revision):
    return wire.digest(canonical({"base": revision["base"], "layers": revision["layers"]}).encode("utf-8"))


def collisions(db, slug, layers, origins, instance=None, exclude=None):
    wanted = {layer["id"] for layer in layers}
    if not wanted:
        return []
    sql = "SELECT id, title, layers, signature FROM revisions WHERE slug = ?"
    params = [slug]
    if exclude is not None:
        sql += " AND id != ?"
        params.append(exclude)
    found = {}
    for row in db.execute(sql, params).fetchall():
        known = stored(db, row["id"])
        for layer in json.loads(row["layers"]):
            if layer["id"] not in wanted:
                continue
            origin = known.get(layer["id"]) or {"channel": slug, "revision": row["id"], "layer": layer["id"]}
            if instance is not None and "instance" not in origin:
                origin = dict(origin, instance=instance)
            found.setdefault(layer["id"], []).append(_entry(row, layer, {layer["id"]: origin}))
    report = []
    for layer in layers:
        local = found.get(layer["id"])
        if not local:
            continue
        imported = origins.get(layer["id"]) or {"channel": slug, "layer": layer["id"]}
        report.append({
            "layer": layer["id"],
            "imported": {"when": layer["when"], "priority": layer["priority"], "patch": layer["patch"], "origin": imported},
            "local": [dict(entry, differs_in=_differs(layer, entry)) for entry in local],
        })
    return report


