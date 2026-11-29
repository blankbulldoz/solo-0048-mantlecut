"""总部—地域配置线血缘。

地域线绑定一条总部配置线，并独立保存自己的覆盖叠层。从总部的某个封存版
派生草稿时，把总部基底、总部叠层与地域覆盖叠层合成为一份完整配置；地域覆盖
始终排在总部叠层之后，因此同字段以地域覆盖为准。封存后地域版本即与总部后续
升级脱钩，可独立发布、独立领取。
"""

import json

from . import channels, events, revisions, rules, selectors
from .documents import canonical
from .errors import conflict, missing
from .inputs import integer, short_text

PRIORITY_STEP = 10
MAX_COMBINED_LAYERS = 64


def get_channel(db, slug):
    channel = channels.get(db, slug)
    return dict(channel, overrides=json.loads(channel["overrides"]))


def require_regional(db, slug):
    channel = get_channel(db, slug)
    if channel["parent_slug"] is None:
        raise conflict("not_regional_line", "该配置线未绑定总部，不能使用地域覆盖能力")
    return channel


def validate_parent(db, parent_slug, *, child_slug=None):
    parent = channels.get(db, parent_slug)
    if parent["slug"] == child_slug:
        raise conflict("invalid_lineage", "配置线不能以自身作为总部")
    if parent["parent_slug"] is not None:
        raise conflict("nested_lineage", "总部配置线不能再挂靠另一条总部，地域线不支持嵌套")
    return parent


def bind(db, now, slug, parent_slug):
    channel = channels.get(db, slug)
    if channel["parent_slug"] is not None:
        raise conflict("lineage_bound", "地域线已绑定总部，总部关系不可改写")
    validate_parent(db, parent_slug, child_slug=slug)
    db.execute("UPDATE channels SET parent_slug = ? WHERE slug = ?", (parent_slug, slug))
    events.record(db, slug, now, "lineage_bound", parent=parent_slug)
    return get_channel(db, slug)


def set_overrides(db, now, slug, layers):
    channel = require_regional(db, slug)
    normalized = selectors.normalize_layers(layers, rules.contract.fields)
    db.execute("UPDATE channels SET overrides = ? WHERE slug = ?", (canonical(normalized), slug))
    events.record(db, slug, now, "overrides_updated", count=len(normalized))
    return get_channel(db, slug)["overrides"]


def _unique_id(base, used):
    candidate = base
    attempt = 0
    while candidate in used:
        attempt += 1
        tail = f"-r{attempt}"
        candidate = base[: 48 - len(tail)] + tail
    used.add(candidate)
    return candidate


def compose(hq_base, hq_layers, region_layers):
    """把总部与地域叠层合成可独立封存的完整配置。

    总部叠层保持原顺序在前，地域覆盖在后并整体获得更高优先序；叠层 ID 跨两
    组去重，优先序按合成后的次序重新等距分配，保证同字段最后一次赋值来自地域。
    """
    ordered = [*hq_layers, *region_layers]
    if len(ordered) > MAX_COMBINED_LAYERS:
        raise conflict("too_many_layers", f"总部与地域叠层合计不得超过 {MAX_COMBINED_LAYERS} 条")
    used = set()
    merged = []
    for index, layer in enumerate(ordered, start=1):
        merged.append({
            "id": _unique_id(layer["id"], used),
            "priority": index * PRIORITY_STEP,
            "when": layer["when"],
            "patch": layer["patch"],
        })
    return dict(hq_base), merged


def get_upstream(db, parent_slug, upstream_revision):
    integer(upstream_revision, 1, 2**63 - 1, "总部封存版本")
    row = db.execute(
        "SELECT * FROM revisions WHERE slug = ? AND id = ?", (parent_slug, upstream_revision),
    ).fetchone()
    if row is None:
        raise missing("总部封存版本")
    if row["signature"] is None:
        raise conflict("upstream_unsealed", "只能从总部已封存版本派生地域配置")
    return dict(row, base=json.loads(row["base"]), layers=json.loads(row["layers"]))


def fork(db, now, slug, title, upstream_revision):
    channel = require_regional(db, slug)
    title = short_text(title, "版本标题", 80)
    upstream = get_upstream(db, channel["parent_slug"], upstream_revision)
    base, layers = compose(upstream["base"], upstream["layers"], channel["overrides"])
    base, layers = rules.normalize(base, layers)
    number = db.execute(
        """INSERT INTO revisions(slug, title, upstream_revision, base, layers)
           VALUES (?, ?, ?, ?, ?)""",
        (slug, title, upstream_revision, canonical(base), canonical(layers)),
    ).lastrowid
    events.record(
        db, slug, now, "regional_draft_forked",
        revision=number, parent=channel["parent_slug"], upstream=upstream_revision,
        overrides=len(channel["overrides"]),
    )
    return revisions.get(db, slug, number)
