"""区域负责人对将被发布版本在本辖区影响的批准。

批准绑定的是"该区域当前会收到的制品"，而不是版本号。摘要覆盖区域内
所有受影响端的节点、协议代际和有效字节。因此：

- 改稿后未受影响区域的旧批准仍可沿用，受影响区域需要补签；
- 新登记端只要会收到不同字节，就改变所属区域的摘要，旧批准即失效；
- 启动试发只要求试发席位所在区域有效；扩大要求冻结名单涉及区域有效；
  切稳后晚登记端也会改取新稳态，所以按当前全部登记端核对。
"""

from . import channels, events, revisions, rules, subscribers, wire
from .documents import canonical
from .errors import Rejected, conflict
from .inputs import identifier, short_text

SCOPE_KEYS = ("site", "node")


def _scope(scope):
    if not isinstance(scope, dict) or set(scope) != {"key", "value"}:
        raise Rejected("invalid_scope", "批准范围需包含 key 与 value")
    key = scope["key"]
    if key not in SCOPE_KEYS:
        raise Rejected("invalid_scope", "批准范围使用 site 或 node")
    value = identifier(scope["value"], "区域值" if key == "site" else "订阅端 ID")
    return {"key": key, "value": value}


def label(scope):
    return f"{scope['key']}={scope['value']}"


def region(endpoint):
    site = endpoint["tags"].get("site")
    return {"key": "site", "value": site} if site is not None else {"key": "node", "value": endpoint["node"]}


def _digest(slug, scope, members):
    body = {"channel": slug, "scope": scope, "members": members}
    return wire.digest(canonical(body).encode("utf-8"))


def _key(scope):
    return scope["key"], canonical(scope["value"])


def _stable_revision(db, slug):
    stable = channels.get(db, slug)["stable_release"]
    if stable is None:
        return None, None
    row = db.execute("SELECT revision FROM releases WHERE id = ?", (stable,)).fetchone()
    return stable, row["revision"] if row else None


def _compile(revision, endpoint):
    value, _ = rules.resolve(revision["base"], revision["layers"], endpoint["tags"])
    return value, wire.encode(value, endpoint["wire"])


def impact(db, slug, revision_number):
    """逐端比较版本与当前稳态，并按区域聚合受影响端的制品摘要。"""
    channels.get(db, slug)
    candidate = revisions.get(db, slug, revision_number)
    stable, baseline_number = _stable_revision(db, slug)
    baseline = revisions.get(db, slug, baseline_number) if baseline_number is not None else None
    endpoints, regions = [], {}
    for subscriber in subscribers.list_subscribers(db, slug):
        endpoint = {
            "node": subscriber["node"], "wire": subscriber["wire"], "tags": subscriber["tags"],
            "region": region(subscriber), "baseline_digest": None, "digest": None,
            "affected": True, "changed": [], "error": None,
        }
        try:
            value, payload = _compile(candidate, subscriber)
            endpoint["digest"] = wire.digest(payload)
        except Rejected as exc:
            endpoint.update(error=exc.code, message=str(exc))
        else:
            if baseline is not None:
                try:
                    previous, previous_payload = _compile(baseline, subscriber)
                    endpoint["baseline_digest"] = wire.digest(previous_payload)
                    endpoint["affected"] = previous_payload != payload
                    endpoint["changed"] = sorted(
                        field for field in set(previous) | set(value) if previous.get(field) != value.get(field)
                    )
                except Rejected:
                    endpoint["changed"] = sorted(value)
            else:
                endpoint["changed"] = sorted(value)
        endpoints.append(endpoint)
        if not endpoint["affected"]:
            continue
        bucket = regions.setdefault(_key(endpoint["region"]), {"scope": endpoint["region"], "members": []})
        bucket["members"].append([endpoint["node"], subscriber["wire"], endpoint["digest"]])
    scopes = []
    for bucket in regions.values():
        members = sorted(bucket["members"])
        scope = bucket["scope"]
        changed = sorted({endpoint["node"] for endpoint in endpoints
                          if endpoint["affected"] and endpoint["region"] == scope})
        scopes.append(dict(
            scope, label=label(scope), nodes=[member[0] for member in members], count=len(members),
            changed=changed, digest=_digest(slug, scope, members),
        ))
    scopes.sort(key=lambda item: (item["key"], item["value"]))
    return {
        "revision": revision_number, "sealed": candidate["signature"] is not None,
        "baseline_release": stable, "baseline_revision": baseline_number,
        "endpoints": endpoints, "scopes": scopes,
    }


def _history(db, slug, scope):
    rows = db.execute(
        """SELECT * FROM approvals WHERE slug = ? AND scope_key = ? AND scope_value = ?
           ORDER BY batch DESC""", (slug, scope["key"], canonical(scope["value"])),
    ).fetchall()
    return [dict(row) for row in rows]


def _state(rows, digest):
    usable = next((row for row in rows if row["digest"] == digest), None)
    latest = rows[0] if rows else None
    return "valid" if usable else ("stale" if latest else "unsigned"), usable, latest


def status(db, slug, revision_number):
    current = impact(db, slug, revision_number)
    for scope in current["scopes"]:
        rows = _history(db, slug, scope)
        state, usable, latest = _state(rows, scope["digest"])
        scope.update(status=state, usable=usable, latest=latest)
        scope["approval"] = usable or latest
        scope["history"] = [
            dict(row, scope_label=scope["label"], usable=row["digest"] == scope["digest"],
                 superseded=row["digest"] != scope["digest"])
            for row in rows
        ]
    current["gaps"] = [
        {"scope": {"key": scope["key"], "value": scope["value"]}, "label": scope["label"],
         "nodes": scope["nodes"], "status": scope["status"]}
        for scope in current["scopes"] if scope["status"] != "valid"
    ]
    current["ready"] = not current["gaps"]
    return current


def review(db, slug, revision_number, nodes):
    """返回给定端集合所涉及区域的批准状态和缺口。未受影响的端无需批准。"""
    current = status(db, slug, revision_number)
    if nodes is not None:
        wanted = set(nodes)
        current["scopes"] = [scope for scope in current["scopes"] if wanted.intersection(scope["nodes"])]
        current["gaps"] = [gap for gap in current["gaps"] if wanted.intersection(gap["nodes"])]
        current["ready"] = not current["gaps"]
    return current


def require_ready(db, slug, revision_number, nodes):
    current = review(db, slug, revision_number, nodes)
    if current["gaps"]:
        detail = "、".join(
            f"{gap['label']}（{'待补签' if gap['status'] == 'stale' else '未批准'}）" for gap in current["gaps"]
        )
        raise conflict("approvals_pending", "受影响区域尚未批准：" + detail)
    return current


def record(db, now, slug, revision_number, scope, approver):
    revision = revisions.get(db, slug, revision_number)
    if revision["signature"] is None:
        raise conflict("draft_not_sealed", "请先封存版本，再登记区域批准")
    scope = _scope(scope)
    approver = short_text(approver, "批准人", 60)
    current = impact(db, slug, revision_number)
    entry = next((item for item in current["scopes"] if _key(item) == _key(scope)), None)
    if entry is None:
        raise conflict("scope_unaffected", "该区域在本版本中没有受影响的订阅端，无需批准")
    batch = db.execute(
        """SELECT COALESCE(MAX(batch), 0) + 1 FROM approvals
           WHERE slug = ? AND scope_key = ? AND scope_value = ?""",
        (slug, scope["key"], canonical(scope["value"])),
    ).fetchone()[0]
    number = db.execute(
        """INSERT INTO approvals(slug, revision, scope_key, scope_value, digest, approver, batch, at_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (slug, revision_number, scope["key"], canonical(scope["value"]), entry["digest"], approver, batch, now),
    ).lastrowid
    events.record(db, slug, now, "approval_recorded", revision=revision_number, scope=scope,
                  digest=entry["digest"], approver=approver, batch=batch)
    return {
        "id": number, "revision": revision_number, "scope": scope, "label": entry["label"],
        "digest": entry["digest"], "approver": approver, "batch": batch, "at_ms": now,
        "nodes": entry["nodes"], "status": "valid",
    }
