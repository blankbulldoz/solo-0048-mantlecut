from datetime import datetime, timezone

from . import channels, control_api, forms, inspection, migration, revisions, rollout
from .errors import Rejected, missing
from .seed import DEFAULT_CONFIG
from .view import EVENTS, badge, link, page, pretty, render, table, text


def _plan_tables(plan):
    layer_rows = (
        (f'<code>{text(row["id"])}</code>', str(row["priority"]),
         f'<code>{text(pretty(row["when"]))}</code>', badge(row["language"]),
         text("、".join(row["old_hits"]) or "—"), text("、".join(row["new_hits"]) or "—"),
         ("<strong>" + text("、".join(row["hit_changes"])) + "</strong>") if row["hit_changes"] else "—")
        for row in plan["layers"]
    )
    layer_table = table(
        ("叠层", "优先序", "条件", "语言", "旧视图命中端", "新视图命中端", "命中改变"),
        layer_rows, "没有叠层引用换代标签键",
    )
    endpoint_rows = (
        (text(row["node"]), f'v{row["wire"]}', f'<code>{text(pretty(row["tags"]))}</code>',
         text(" → ".join(row["old_language_hits"]) or "仅基底"),
         text(" → ".join(row["new_language_hits"]) or "仅基底"),
         badge("rejected" if row["hit_changed"] else "stable"),
         ("<strong>" + text(f'{row["conflict"]["site"]} ≠ {row["conflict"]["region"]}') + "</strong>") if row["conflict"] else "—")
        for row in plan["endpoints"]
    )
    endpoint_table = table(
        ("订阅端", "协议", "登记标签", "旧语言命中", "新语言命中", "命中变化", "双标签冲突"),
        endpoint_rows,
    )
    if plan["conflicts"]:
        items = "".join(
            f'<li><code>{text(item["node"])}</code>：site=<code>{text(item["site"])}</code> 与 '
            f'region=<code>{text(item["region"])}</code> 不一致，两套规则会给出不同命中</li>'
            for item in plan["conflicts"]
        )
        conflict_box = (
            f'<div class="panel callout" role="alert"><h2>冲突标签</h2><ul>{items}</ul>'
            '<p class="muted">冲突期间命中由端实际携带的标签键与叠层选择器共同决定：旧封存规则读 site，'
            '新规则草稿读 region；工具不替端选择取值。</p></div>'
        )
    else:
        conflict_box = '<p class="muted">当前没有取值不一致的双标签端。</p>'
    return layer_table, endpoint_table, conflict_box


def _migration_index(db, slug, token):
    line = f"/lines/{slug}"
    try:
        plan = migration.current_plan(db, slug, "site", "region")
    except Rejected as exc:
        if exc.code != "no_sealed_revision":
            raise
        empty = '<p class="muted">先封存至少一个配置版本，才能复算标签换代的命中影响面。</p>'
        plan = None
        layer_table = endpoint_table = conflict_box = empty
    else:
        layer_table, endpoint_table, conflict_box = _plan_tables(plan)
    rows = (
        (link(f"{line}/migrations/{item['id']}", f"#{item['id']} {item['title']}"), badge(item["stage"]),
         f'<code>{text(item["old_key"])}→{text(item["new_key"])}</code>', text(_at(item["updated_ms"])))
        for item in migration.list_migrations(db, slug)
    )
    migration_list = table(("换代计划", "阶段", "语言", "最近活动"), rows, "尚无换代计划")
    return page("标签换代", render(
        "migrations", title="标签换代台", slug=text(slug), line=text(line), token=text(token),
        old_key=text(plan["old_key"] if plan else "site"), new_key=text(plan["new_key"] if plan else "region"),
        source_revision=text(plan["source_revision"] if plan else "—"),
        layer_table=layer_table, endpoint_table=endpoint_table, conflict_box=conflict_box,
        migration_list=migration_list,
    ), slug)


def _migration_detail(db, slug, raw, token):
    migration_id = control_api.number(raw)
    detail = migration.detail(db, migration_id)
    item = detail["migration"]
    line = f"/lines/{slug}"
    layer_table, endpoint_table, conflict_box = _plan_tables(detail["live_plan"])
    rule_form = ""
    if item["stage"] in ("planned", "in_progress"):
        rule_form = (
            f'<form method="post" action="{line}/migrations/{migration_id}/batches/rules" class="inline narrow">'
            f'<input type="hidden" name="_token" value="{text(token)}">'
            '<label class="grow">规则草稿标题<input name="title" maxlength="80" required value="region 标签规则换代稿"></label>'
            '<button class="primary">生成规则换代草稿</button></form>'
        )
    actions = ""
    if item["stage"] in ("planned", "in_progress"):
        actions += rule_form
        actions += forms.button(f"{line}/migrations/{migration_id}/complete", "宣告换代完成", token)
        actions += forms.button(f"{line}/migrations/{migration_id}/abort", "中止换代", token, "danger")
    batch_rows = []
    for batch in detail["batches"]:
        evidence = batch["evidence"]
        if batch["scope"] == "endpoints":
            summary = text("、".join(batch["targets"]))
            detail_line = "改写 " + text(str(len(evidence.get("changes", [])))) + " 个端"
        else:
            summary = f'草稿 <code>#{text(evidence.get("draft_revision", "—"))}</code>'
            failures = evidence.get("preflight", {}).get("failures", [])
            detail_line = ("预检阻挡 " + text("、".join(f["node"] or "基底" for f in failures))) if failures else "预检通过"
        revert = forms.button(f"{line}/migration-batches/{batch['id']}/revert", "撤回", token, "danger") \
            if batch["stage"] == "applied" and item["stage"] in ("planned", "in_progress") else "—"
        batch_rows.append((f"#{batch['id']}", badge(batch["scope"]), badge(batch["mode"]), badge(batch["stage"]),
                           summary, detail_line, text(_at(batch["applied_ms"])), revert))
    batch_table = table(("批次", "范围", "模式", "状态", "目标", "证据", "应用时间", "撤回"), batch_rows)
    return page(item["title"], render(
        "migration", migration_id=migration_id, slug=text(slug), line=text(line), title=text(item["title"]),
        stage_badge=badge(item["stage"]), old_key=text(item["old_key"]), new_key=text(item["new_key"]),
        source_revision=text(detail["live_plan"]["source_revision"]), actions=actions, token=text(token),
        layer_table=layer_table, endpoint_table=endpoint_table, conflict_box=conflict_box,
        batch_table=batch_table, open_batch="open" if item["stage"] in ("planned", "in_progress") else "",
    ), slug)


def _at(value):
    if value is None:
        return "—"
    return datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%m-%d %H:%M:%S UTC")


def _channel_index(db, token):
    tiles = "".join(render(
        "line_tile", title=text(line["title"]), slug=text(line["slug"]),
        stability=text(f"发布 #{line['stable_release']}" if line["stable_release"] else "尚无稳态"),
    ) for line in channels.list_channels(db))
    return page("配置线", render("index", tiles=tiles or '<p class="muted">建一条配置线，开始登记代理。</p>', token=text(token)))


def _overview(db, slug, token):
    board = inspection.overview(db, slug)
    path = f"/lines/{slug}"
    active = board["active"]
    steady = board["channel"]["stable_release"]
    if active:
        status = rollout.status(db, slug, active["id"])
        work = render("active", label=badge(active["stage"]), release=link(f'{path}/releases/{active["id"]}', f'发布 #{active["id"]}'),
                      done=status["confirmed"], required=status["required"],
                      meter=status["confirmed"] * 100 // max(status["required"], 1), revision=active["revision"])
    else:
        work = '<p class="muted">当前没有在途发布。</p>'
    table_revisions = table(("版本", "阶段", "来源", "封存时间"), (
        (link(f"{path}/revisions/{r['id']}", f"#{r['id']} {r['title']}"), badge("sealed" if r["signature"] else "draft"),
         text(f"#{r['source_id']}" if r["source_id"] else "—"), text(_at(r["sealed_ms"])))
        for r in board["revisions"]
    ))
    table_nodes = table(("订阅端", "状态", "协议", "标签"), (
        (link(f"{path}/subscribers/{s['node']}", s["node"]), badge("paused" if s["paused"] else "enabled"),
         f"v{s['wire']}", text(" · ".join(f"{key}={value}" for key, value in s["tags"].items()) or "—"))
        for s in board["subscribers"]
    ))
    table_releases = table(("发布", "阶段", "版本", "起始时间"), (
        (link(f"{path}/releases/{r['id']}", f"#{r['id']}"), badge(r["stage"]), f"#{r['revision']}", text(_at(r["started_ms"])))
        for r in board["releases"]
    ))
    editor = render("revision_fields", title="", base=pretty(DEFAULT_CONFIG), layers="[]")
    return page(board["channel"]["title"], render(
        "line", title=text(board["channel"]["title"]), slug=text(slug), path=text(path), token=text(token), active=work,
        stable=link(f"{path}/releases/{steady}", f"发布 #{steady}") if steady else '尚无稳态',
        revisions=table_revisions, nodes=table_nodes, releases=table_releases, editor=editor,
    ), slug)


def _revision(db, now, slug, raw, token, query):
    number = control_api.number(raw)
    data = revisions.get(db, slug, number)
    board = inspection.overview(db, slug)
    line = f"/lines/{slug}"
    path = f"{line}/revisions/{number}"
    generation = data["generation"]
    options = ''.join(f'<option value="{text(s["node"])}"{" selected" if s["node"] == query.get("node") else ""}>{text(s["node"])}</option>'
                      for s in board["subscribers"])
    preview_box = ""
    if query.get("node"):
        try:
            outcome = control_api.read(db, now, ["channels", slug, "revisions", raw, "preview"], query)
        except Rejected as exc:
            if exc.status != 422:
                raise
            preview_box = f'<p class="waiting" role="status">{text(str(exc))}</p>'
        else:
            preview_box = render("preview", node=text(outcome["node"]), effective=pretty(outcome["effective"]),
                                 hits=text(" → ".join(outcome["matched"]) or "仅使用基底"),
                                 message=text(outcome.get("message", "协议可表达")), payload=text(outcome.get("payload", "—")))
    report = revisions.preflight(db, data)
    compatibility = table(("来源", "阻挡原因"), (
        (text(item["node"] or "基底"), text(item["message"])) for item in report["failures"]
    ), "全部已登记端可用")
    if data["signature"]:
        editor = render("sealed", base=pretty(data["base"]), layers=pretty(data["layers"]), signature=text(data["signature"]))
        actions = render("sealed_actions", line=text(line), token=text(token), revision=number, fork=text(f"{data['title'][:75]} · 副本"))
    else:
        fields = render("revision_fields", title=text(data["title"]), base=pretty(data["base"]), layers=pretty(data["layers"]))
        editor = render("edit", path=path, fields=fields, generation=generation, token=text(token))
        actions = forms.button(f"{path}/seal", "封存版本", token, "primary", generation=generation)
    return page(data["title"], render(
        "revision", title=text(data["title"]), revision=number, state=badge("sealed" if data["signature"] else "draft"),
        generation=generation, editor=editor, actions=actions, options=options,
        preview_form=render("preview_form", path=path, options=options) if options else '<p class="muted">登记订阅端后可试算。</p>',
        preview=preview_box, compatibility=compatibility, checked=report["checked"],
    ), slug)


def _release(db, slug, raw, token):
    number = control_api.number(raw)
    data = rollout.status(db, slug, number)
    path = f"/lines/{slug}/releases/{number}"
    roster = table(("席位", "订阅端", "试发", "领取情况", "应用回执"), (
        (str(seat["rank"]), link(f"/lines/{slug}/subscribers/{seat['node']}", seat["node"]),
         "是" if seat["trial"] else "—", badge("paused" if seat["paused"] else seat["latest"] or "unissued"),
         f"#{seat['applied_seq']}" if seat["applied_seq"] else "—") for seat in data["seats"]
    ))
    actions = ""
    if data["stage"] in {"trial", "wide"}:
        action, label = ("widen", "扩大到冻结全量") if data["stage"] == "trial" else ("settle", "切为稳态")
        if not data["blockers"]:
            actions += forms.button(f"{path}/{action}", label, token, "primary")
        actions += forms.button(f"{path}/withdraw", "撤回发布", token, "danger")
        waiting = "、".join(data["blockers"]) or "本阶段已满足应用门槛"
    else:
        waiting = "本轮已结束，席位保留供复核。"
    return page(f"发布 #{number}", render(
        "release", revision=link(f"/lines/{slug}/revisions/{data['revision']}", f"版本 #{data['revision']}"),
        release=number, badge=badge(data["stage"]), done=data["confirmed"], needed=data["required"], fraction=data["fraction"],
        waiting=text(waiting), seats=roster, actions=actions,
    ), slug)


def _node(db, now, slug, node, token):
    status = inspection.subscriber_state(db, now, slug, node)
    subscriber = status["subscriber"]
    target = status["target"]
    entries = table(("领取件", "发布／版本", "状态", "摘要", "签收时间", "原因"), (
        (f"#{offer['seq']}", f"#{offer['release']} / #{offer['revision']}", badge(offer["state"]),
         f'<code title="{text(offer["sha256"])}">{text(offer["sha256"][:12])}</code>', text(_at(offer["received_ms"])),
         text(offer["reason"] or "—")) for offer in status["offers"]
    ))
    paused = subscriber["paused"]
    action = forms.button(f"/lines/{slug}/subscribers/{node}/pause", "恢复取件" if paused else "暂停取件", token,
                          paused="false" if paused else "true")
    return page(node, render("subscriber", node=text(node), state=badge("paused" if paused else "enabled"),
                wire=subscriber["wire"], tags=pretty(subscriber["tags"]),
                target=link(f"/lines/{slug}/releases/{target['id']}", f"发布 #{target['id']}") if target else "暂无适用发布",
                offers=entries, action=action), slug)


def _events(db, slug, query):
    result = inspection.audit_page(db, slug, control_api.number(query["before"]) if "before" in query else control_api.MAX_NUMBER)
    rows = table(("事件号", "时间", "操作", "事实"), (
        (str(e["id"]), text(_at(e["at_ms"])), text(EVENTS.get(e["kind"], e["kind"])), f'<pre class="event">{pretty(e["detail"])}</pre>')
        for e in result["events"]
    ))
    more = link(f"/lines/{slug}/events?before={result['next_before']}", "较早事件", "button") if result["next_before"] else ""
    return page("审计记录", render("events", events=rows, more=more), slug)


def read(db, now, path, query, token):
    match path:
        case []:
            return _channel_index(db, token)
        case ["lines", slug]:
            return _overview(db, slug, token)
        case ["lines", slug, "revisions", number]:
            return _revision(db, now, slug, number, token, query)
        case ["lines", slug, "releases", number]:
            return _release(db, slug, number, token)
        case ["lines", slug, "subscribers", node]:
            return _node(db, now, slug, node, token)
        case ["lines", slug, "events"]:
            return _events(db, slug, query)
        case ["lines", slug, "migrations"]:
            return _migration_index(db, slug, token)
        case ["lines", slug, "migrations", number]:
            return _migration_detail(db, slug, number, token)
        case _:
            raise missing("页面")


def form_result(path, result):
    match path:
        case ["channels"]:
            return f"/lines/{result['slug']}", None
        case ["channels", slug, "subscribers"]:
            back = f"/lines/{slug}/subscribers/{result['node']}"
            return back, page("领取密钥", render("key", key=text(result["key"]), back=text(back)), slug)
        case ["channels", slug, "subscribers", node, "pause"]:
            return f"/lines/{slug}/subscribers/{node}", None
        case ["channels", slug, ("revisions" | "releases") as section, *_]:
            return f"/lines/{slug}/{section}/{result['id']}", None
        case ["channels", slug, "migrations"]:
            return f"/lines/{slug}/migrations/{result['id']}", None
        case ["channels", slug, "migration-batches", *_]:
            return f"/lines/{slug}/migrations", None
        case ["channels", slug, "migrations", *_]:
            return f"/lines/{slug}/migrations", None
        case _:
            raise missing("页面")
