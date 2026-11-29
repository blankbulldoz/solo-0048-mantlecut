import json

from . import channels, events, revisions, rules, selectors, subscribers, wire
from .documents import canonical
from .errors import Rejected, missing
from .inputs import identifier, integer

MAX_MACHINES = 32
MAX_MEMBERS = 64


def _content_digest(revision):
    return wire.digest(canonical({"base": revision["base"], "layers": revision["layers"]}).encode("utf-8"))


def _machine_spec(db, raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_MACHINES:
        raise Rejected("invalid_machines", "machines 使用 1 至 32 台机器的数组")
    machines = []
    names = set()
    members = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"machine", "capacity", "members"}:
            raise Rejected("invalid_machine", "每台机器应包含 machine、capacity 和 members")
        name = identifier(item["machine"], "机器 ID")
        capacity = integer(item["capacity"], 1, 2**31 - 1, "机器容量")
        if name in names:
            raise Rejected("duplicate_machine", "同一机器 ID 只能出现一次")
        names.add(name)
        if not isinstance(item["members"], list) or not 1 <= len(item["members"]) <= MAX_MEMBERS:
            raise Rejected("invalid_members", "每台机器登记 1 至 64 个成员端")
        pairs = []
        for member in item["members"]:
            if not isinstance(member, dict) or set(member) != {"slug", "node"}:
                raise Rejected("invalid_member", "成员端应包含 slug 和 node")
            pair = (identifier(member["slug"], "配置线 ID"), identifier(member["node"], "订阅端 ID"))
            if pair in members:
                raise Rejected("duplicate_member", "同一成员端只能归属一台机器")
            if not db.execute(
                "SELECT 1 FROM subscribers WHERE slug = ? AND node = ?", pair
            ).fetchone():
                raise Rejected("unknown_member", f"未找到订阅端 {pair[0]}/{pair[1]}")
            members.add(pair)
            pairs.append(pair)
        machines.append({"machine": name, "capacity": capacity, "members": sorted(pairs)})
    return machines


def _target_spec(raw, machines):
    if not isinstance(raw, dict) or not raw:
        raise Rejected("invalid_targets", "targets 使用配置线到目标版本号的映射")
    targets = {}
    for key, value in raw.items():
        targets[identifier(key, "配置线 ID")] = integer(value, 1, 2**63 - 1, "目标版本")
    required = {slug for machine in machines for slug, _ in machine["members"]}
    if set(targets) != required:
        raise Rejected("target_mismatch", "targets 须覆盖全部成员所属配置线且不含多余线路")
    return targets


def _member_budget(db, slug, node, revision_id):
    subscriber = subscribers.get(db, slug, node)
    revision = revisions.get(db, slug, revision_id)
    entry = {
        "slug": slug, "node": node, "wire": subscriber["wire"], "revision": revision["id"],
        "inflight": None, "burst": None, "matched": [], "compatible": False, "error": None,
        "tags": subscriber["tags"],
    }
    try:
        value, matched = rules.resolve(revision["base"], revision["layers"], subscriber["tags"])
    except Rejected as exc:
        entry["error"] = {"code": exc.code, "message": str(exc)}
        return entry
    entry.update(inflight=value["inflight"], burst=value["burst"], matched=matched)
    try:
        wire.encode(value, subscriber["wire"])
    except Rejected as exc:
        entry["error"] = {"code": exc.code, "message": str(exc)}
    else:
        entry["compatible"] = True
    return entry


def _suggestions(members, excess):
    ranked = sorted(
        (member for member in members if member["inflight"] is not None),
        key=lambda member: (-(member["inflight"] - max(1, member["burst"])), member["slug"], member["node"]),
    )
    remaining = excess
    suggestions = []
    for member in ranked:
        floor = max(1, member["burst"])
        room = member["inflight"] - floor
        if room <= 0:
            continue
        take = min(room, remaining)
        suggested = member["inflight"] - take
        suggestions.append({
            "slug": member["slug"], "node": member["node"], "field": "inflight",
            "current": member["inflight"], "suggested": suggested, "reduce_by": take, "floor": floor,
            "when": member["tags"], "patch": {"inflight": suggested},
            "reason": f"本机超出 {excess} 个在途配额；该端下调 {take} 后仍不低于批量上限 {floor}",
        })
        remaining -= take
        if remaining <= 0:
            break
    return suggestions, remaining


def _machine_budget(db, machine, targets):
    members = [_member_budget(db, slug, node, targets[slug]) for slug, node in machine["members"]]
    blocked = any(member["error"] for member in members)
    total = sum(member["inflight"] for member in members if member["inflight"] is not None)
    floors = sum(max(1, member["burst"]) for member in members if member["burst"] is not None)
    capacity = machine["capacity"]
    excess = max(0, total - capacity)
    if blocked:
        suggestions, remaining = [], excess
        note = "存在无法合成或无法下发的成员端，先修复目标草稿再复算预算"
    elif excess:
        suggestions, remaining = _suggestions(members, excess)
        note = None if not remaining else f"即使全部下调到批量下限仍超出 {remaining}，需要拆分机器归属或提高机器容量"
    else:
        suggestions, remaining = [], 0
        note = None
    return {
        "machine": machine["machine"], "capacity": capacity, "members": members,
        "total": total, "headroom": capacity - total, "over": total > capacity,
        "blocked": blocked, "minimum_total": floors,
        "feasible": not blocked and remaining == 0,
        "suggestions": suggestions, "note": note,
    }


def _simulate(db, machines, advice, targets):
    patches = []
    for line in advice:
        for group in line["groups"]:
            patches.append((line["slug"], group["when"], group["patch"]["inflight"]))
            group["peers"] = []
    # 同线上更具体的标签条件后应用，较窄的叠层覆盖较宽的叠层。
    patches.sort(key=lambda item: (item[0], len(item[1]), canonical(item[1])))
    planned = {(member["slug"], member["node"]) for machine in machines for member in machine["members"]}
    conflicts = []
    after = []
    for machine in machines:
        total = 0
        for member in machine["members"]:
            if member["inflight"] is None:
                continue
            value = member["inflight"]
            for slug, when, inflight in patches:
                if slug == member["slug"] and selectors.matches(when, member["tags"]):
                    value = inflight
            if value < member["burst"]:
                conflicts.append({
                    "slug": member["slug"], "node": member["node"],
                    "inflight": value, "burst": member["burst"],
                })
            total += value
        after.append({
            "machine": machine["machine"], "capacity": machine["capacity"], "total": total,
            "headroom": machine["capacity"] - total, "over": total > machine["capacity"],
        })
    # 叠层按标签生效，会同时影响本线未登记在机器名单里的端；逐端复核它们的批量下限。
    for slug in sorted({item[0] for item in patches}):
        revision = revisions.get(db, slug, targets[slug])
        line_patches = [item for item in patches if item[0] == slug]
        for subscriber in subscribers.list_subscribers(db, slug):
            if (slug, subscriber["node"]) in planned:
                continue
            matching = [group for line in advice for group in line["groups"]
                        if line["slug"] == slug and selectors.matches(group["when"], subscriber["tags"])]
            if not matching:
                continue
            for group in matching:
                group["peers"].append(subscriber["node"])
            try:
                value, _ = rules.resolve(revision["base"], revision["layers"], subscriber["tags"])
            except Rejected:
                continue
            final = value["inflight"]
            for _, when, inflight in line_patches:
                if selectors.matches(when, subscriber["tags"]):
                    final = inflight
            if final < value["burst"]:
                conflicts.append({
                    "slug": slug, "node": subscriber["node"],
                    "inflight": final, "burst": value["burst"],
                })
    collapsed = [
        {"slug": line["slug"], "when": group["when"]}
        for line in advice for group in line["groups"] if group["collapsed"]
    ]
    valid = not conflicts and not collapsed
    return {
        "applied": [{"slug": slug, "when": when, "patch": {"inflight": inflight}} for slug, when, inflight in patches],
        "machines": after, "conflicts": conflicts, "collapsed": collapsed, "valid": valid,
        "fits": not any(item["over"] for item in after),
    }


def _advice(budgets):
    groups = {}
    for budget in budgets:
        for item in budget["suggestions"]:
            key = (item["slug"], canonical(item["when"]))
            group = groups.setdefault(key, {
                "slug": item["slug"], "when": item["when"], "patch": None,
                "members": [], "reduction": 0, "collapsed": False,
            })
            group["members"].append({
                "node": item["node"], "current": item["current"], "suggested": item["suggested"],
                "reduce_by": item["reduce_by"],
            })
    result = {}
    for group in groups.values():
        values = {member["suggested"] for member in group["members"]}
        suggested = min(values)
        group["collapsed"] = len(values) > 1
        group["patch"] = {"inflight": suggested}
        group["reduction"] = sum(member["current"] - suggested for member in group["members"])
        group["members"].sort(key=lambda member: member["node"])
        result.setdefault(group["slug"], {"slug": group["slug"], "groups": []})["groups"].append({
            "when": group["when"], "patch": group["patch"], "reduction": group["reduction"],
            "collapsed": group["collapsed"], "members": group["members"],
        })
    for line in result.values():
        line["groups"].sort(key=lambda group: canonical(group["when"]))
        line["reduction"] = sum(group["reduction"] for group in line["groups"])
    return [result[slug] for slug in sorted(result)]


def create(db, now, raw_machines, raw_targets):
    machines = _machine_spec(db, raw_machines)
    targets = _target_spec(raw_targets, machines)
    fingerprints = {}
    for slug in sorted(targets):
        channels.get(db, slug)
        revision = revisions.get(db, slug, targets[slug])
        fingerprints[slug] = {
            "revision": revision["id"], "generation": revision["generation"],
            "signature": revision["signature"], "digest": _content_digest(revision),
        }
    budgets = [_machine_budget(db, machine, targets) for machine in machines]
    advice = _advice(budgets)
    plan = {
        "created_ms": now, "machines": budgets, "targets": fingerprints,
        "advice": advice, "simulation": _simulate(db, budgets, advice, targets),
        "stale": False, "stale_lines": [],
    }
    request = {"machines": machines, "targets": targets}
    plan_id = db.execute(
        "INSERT INTO plans(created_ms, request, result) VALUES (?, ?, ?)",
        (now, canonical(request), canonical(plan)),
    ).lastrowid
    plan["id"] = plan_id
    over = sum(1 for budget in budgets if budget["over"])
    for slug in sorted(targets):
        events.record(db, slug, now, "capacity_planned", plan=plan_id, machines=len(budgets), over=over)
    return plan


def _freshness(db, plan):
    stale = []
    for slug, snapshot in sorted(plan["targets"].items()):
        try:
            revision = revisions.get(db, slug, snapshot["revision"])
        except Rejected as exc:
            if exc.status != 404:
                raise
            stale.append({
                "slug": slug, "revision": snapshot["revision"], "reason": "missing",
                "recorded_generation": snapshot["generation"], "current_generation": None,
            })
            continue
        if revision["generation"] != snapshot["generation"] or _content_digest(revision) != snapshot["digest"]:
            stale.append({
                "slug": slug, "revision": snapshot["revision"], "reason": "edited",
                "recorded_generation": snapshot["generation"], "current_generation": revision["generation"],
            })
    plan["stale"] = bool(stale)
    plan["stale_lines"] = stale
    return plan


def get(db, number):
    row = db.execute("SELECT * FROM plans WHERE id = ?", (number,)).fetchone()
    if row is None:
        raise missing("容量计划")
    plan = json.loads(row["result"])
    plan["id"] = row["id"]
    plan["created_ms"] = row["created_ms"]
    return _freshness(db, plan)


def listing(db, limit=20):
    rows = db.execute("SELECT * FROM plans ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    plans = []
    for row in rows:
        plan = json.loads(row["result"])
        plan["id"] = row["id"]
        plan["created_ms"] = row["created_ms"]
        _freshness(db, plan)
        plans.append({
            "id": plan["id"], "created_ms": plan["created_ms"],
            "machines": [
                {"machine": budget["machine"], "capacity": budget["capacity"],
                 "total": budget["total"], "over": budget["over"]}
                for budget in plan["machines"]
            ],
            "over": sum(1 for budget in plan["machines"] if budget["over"]),
            "stale": plan["stale"], "stale_lines": plan["stale_lines"],
        })
    return {"plans": plans}
