import json
from datetime import datetime, timezone

from . import capacity, control_api
from .documents import canonical
from .errors import missing
from .view import badge, link, page, pretty, render, table, text

SAMPLE_MACHINES = [
    {"machine": "edge-a", "capacity": 200, "members": [
        {"slug": "carbon-ridge", "node": "agate-west"}, {"slug": "base-echo", "node": "echo-a"}]},
    {"machine": "edge-b", "capacity": 120, "members": [{"slug": "base-echo", "node": "echo-b"}]},
]
SAMPLE_TARGETS = {"carbon-ridge": 2, "base-echo": 1}


def _at(value):
    return datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%m-%d %H:%M:%S UTC")


def _machine_bar(machine):
    used = machine["total"] * 100 // max(machine["capacity"], 1)
    css = "capacity-machine over" if machine["over"] else "capacity-machine"
    note = f'<p class="waiting">{text(machine["note"])}</p>' if machine["note"] else ""
    return render(
        "capacity_machine", css=css, machine=text(machine["machine"]), capacity=machine["capacity"],
        total=machine["total"], headroom=machine["headroom"], bar=min(used, 100),
        label=f'{machine["machine"]} 配额占用', note=note,
    )


def _member_rows(machine):
    for member in machine["members"]:
        if member["error"]:
            share = f'<span class="muted">无法合成：{text(member["error"]["message"])}</span>'
        else:
            share = f'{member["inflight"]} / 批量 {member["burst"]}'
        yield (
            text(member["node"]), link(f"/lines/{member['slug']}", member["slug"]),
            f"v{member['wire']}", text(f"#{member['revision']}"), share,
            text(" → ".join(member["matched"]) or "仅使用基底"),
        )


def _advice_rows(plan):
    conflicts = {(item["slug"], item["node"]): item for item in plan["simulation"]["conflicts"]}
    rows = []
    for line in plan["advice"]:
        for group in line["groups"]:
            members = "、".join(f'{m["node"]}（{m["current"]}→{m["suggested"]}）' for m in group["members"])
            if group.get("peers"):
                members += f'；同标签另影响 {"、".join(group["peers"])}'
            notes = []
            if group["collapsed"]:
                notes.append("该组端上实际在途值不同，统一取组内最小值；若需精确对齐，请拆分为更细的标签叠层。")
            for member in group["members"]:
                hit = conflicts.get((line["slug"], member["node"]))
                if hit:
                    notes.append(f'应用到 {member["node"]} 后 inflight={hit["inflight"]} 低于批量上限 {hit["burst"]}。')
            rows.append((
                link(f"/lines/{line['slug']}", line["slug"]),
                text(canonical(group["when"])),
                text(canonical(group["patch"])),
                text(members),
                text(f'−{group["reduction"]}'),
                "".join(f'<p class="waiting">{text(note)}</p>' for note in notes) or "—",
            ))
    return table(("配置线", "标签条件 when", "叠层 patch", "受影响成员端", "本机减少", "备注"),
                 rows, "当前目标草稿下无需下调在途配额")


def _simulation(plan):
    result = plan["simulation"]
    rows = (
        (text(item["machine"]), str(item["capacity"]), str(item["total"]),
         text(f'{item["headroom"]:+d}'), '<span class="badge rejected">超配额</span>' if item["over"]
         else '<span class="badge stable">在容量内</span>')
        for item in result["machines"]
    )
    if result["fits"] and result["valid"]:
        note = '<p class="fresh-note">应用上述叠层后，各机器在途总和均回到容量内，且每端不低于自身批量上限。</p>'
    elif result["fits"]:
        note = '<p class="waiting">应用后总和不超额，但有建议因组内取值或批量下限需进一步拆分标签，见备注。</p>'
    else:
        note = '<p class="waiting">按建议应用后仍有机器超出容量，需要拆分机器归属或提高容量。</p>'
    return note + table(("机器", "容量", "应用后合计", "余量", "结论"), rows, "没有机器")


def _stale_items(plan):
    items = []
    for item in plan["stale_lines"]:
        if item["reason"] == "missing":
            change = "目标版本已不存在"
        else:
            change = f'目标草稿已被编辑（记录代数 {item["recorded_generation"]}，当前 {item["current_generation"]}）'
        items.append(
            f'<li>{link("/lines/" + item["slug"], item["slug"])} 的版本 #{item["revision"]} {text(change)}</li>'
        )
    return "".join(items)


def _stale_box(plan):
    if not plan["stale"]:
        return '<p class="fresh-note">目标草稿自计划生成后未变化，数字仍可直接复算。</p>'
    return render("capacity_stale", items=_stale_items(plan))


def _plan_view(plan, token):
    parts = []
    for machine in plan["machines"]:
        extra = f' · 超 {machine["total"] - machine["capacity"]}' if machine["over"] else ""
        heading = f'{text(machine["machine"])} · 容量 {machine["capacity"]}{text(extra)}'
        state = '<span class="badge rejected">超配额</span>' if machine["over"] else '<span class="badge stable">在容量内</span>'
        parts.append(
            f'<section class="panel"><div class="section-head"><h2>{heading}</h2>{state}</div>'
            + table(("端", "配置线", "协议", "目标版本", "在途 / 批量", "命中叠层"),
                    list(_member_rows(machine)), "未登记成员端")
            + "</section>"
        )
    targets = table(("配置线", "目标版本", "编辑代数", "封存", "内容摘要"), (
        (link(f"/lines/{slug}", slug), f'#{snap["revision"]}', str(snap["generation"]),
         badge("sealed" if snap["signature"] else "draft"), f'<code>{text(snap["digest"][:16])}</code>')
        for slug, snap in sorted(plan["targets"].items())
    ))
    return page("容量计划", render(
        "capacity_plan", plan_id=plan["id"], created=text(_at(plan["created_ms"])),
        stale=_stale_box(plan),
        machines="".join(_machine_bar(machine) for machine in plan["machines"]),
        budgets="".join(parts), targets=targets, advice=_advice_rows(plan),
        simulation=_simulation(plan), token=text(token),
    ))


def _index(db, token):
    entries = []
    for item in capacity.listing(db)["plans"]:
        mark = "已过时" if item["stale"] else ("超配额" if item["over"] else "在容量内")
        occupied = "；".join(f'{m["machine"]} {m["total"]}/{m["capacity"]}' for m in item["machines"])
        entries.append((
            link(f"/capacity/plans/{item['id']}", f"计划 #{item['id']}"), text(_at(item["created_ms"])),
            text(mark), text(occupied),
        ))
    history = table(("计划", "生成时间", "状态", "机器占用"), entries, "还没有容量计划")
    return page("容量规划", render(
        "capacity", history=history, token=text(token), path="/capacity/plans",
        machines=pretty(json.dumps(SAMPLE_MACHINES, ensure_ascii=False, indent=2)),
        targets=pretty(json.dumps(SAMPLE_TARGETS, ensure_ascii=False, indent=2)),
    ))


def read(db, path, query, token):
    match path:
        case ["capacity"]:
            return _index(db, token)
        case ["capacity", "plans", number]:
            return _plan_view(capacity.get(db, control_api.number(number)), token)
        case _:
            raise missing("页面")


def form_result(result):
    return f"/capacity/plans/{result['id']}"
