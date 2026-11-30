"""现场排查单与复核分派。

排查单绑定配置线内的一个订阅端，记录每一次分派的接手席位和证据。
初判与复核都只是把复核结论接到实际分派上，不改动发布门槛：发布页仍以
应用回执作为唯一阻挡依据。
"""

from . import channels, events, subscribers
from .errors import Rejected, conflict, missing
from .inputs import identifier, short_text

SITE = "site"
CONFIG = "config"
ASSIGNEES = (SITE, CONFIG)
ASSIGNEE_LABELS = {SITE: "站点值班员", CONFIG: "配置负责人"}
OPEN = "open"
CLOSED = "closed"
EVIDENCE_LIMIT = 280
ACTOR_LIMIT = 80


def _assignee(value):
    if value not in ASSIGNEES:
        raise Rejected("invalid_assignee", "接手席位使用 site 或 config")
    return value


def _actor(value):
    return short_text(value, "复核人", ACTOR_LIMIT)


def get_case(db, slug, number):
    row = db.execute("SELECT * FROM triage_cases WHERE slug = ? AND id = ?", (slug, number)).fetchone()
    if row is None:
        raise missing("排查单")
    return dict(row)


def open_case_for(db, slug, node):
    """返回该端当前打开的排查单，没有则 None。"""
    row = db.execute(
        "SELECT * FROM triage_cases WHERE slug = ? AND node = ? AND stage = 'open' ORDER BY id DESC LIMIT 1",
        (slug, node),
    ).fetchone()
    return dict(row) if row else None


def assignments(db, case_id):
    rows = db.execute(
        "SELECT * FROM triage_assignments WHERE case_id = ? ORDER BY seq",
        (case_id,),
    ).fetchall()
    return [dict(row, assignee_label=ASSIGNEE_LABELS[row["assignee"]]) for row in rows]


def list_cases(db, slug):
    channels.get(db, slug)
    rows = db.execute(
        "SELECT * FROM triage_cases WHERE slug = ? ORDER BY CASE stage WHEN 'open' THEN 0 ELSE 1 END, id DESC",
        (slug,),
    ).fetchall()
    cases = []
    for row in rows:
        case = dict(row)
        history = assignments(db, case["id"])
        case["assignments"] = history
        case["current"] = history[-1] if history else None
        cases.append(case)
    return cases


def open_case(db, now, slug, node, actor, evidence):
    channels.get(db, slug)
    identifier(node, "订阅端 ID")
    subscribers.get(db, slug, node)
    actor = _actor(actor)
    evidence = short_text(evidence, "初判依据", EVIDENCE_LIMIT)
    if open_case_for(db, slug, node) is not None:
        raise conflict("case_open", "该订阅端已有打开的排查单，请在原单上复核")
    number = db.execute(
        "INSERT INTO triage_cases(slug, node, stage, opened_ms) VALUES (?, ?, 'open', ?)",
        (slug, node, now),
    ).lastrowid
    db.execute(
        "INSERT INTO triage_assignments(case_id, seq, actor, assignee, evidence, at_ms) VALUES (?, 1, ?, ?, ?, ?)",
        (number, actor, SITE, evidence, now),
    )
    events.record(db, slug, now, "triage_opened", case=number, node=node, actor=actor, evidence=evidence, assignee=SITE)
    return get(db, slug, number)


def review(db, now, slug, number, actor, assignee, evidence):
    case = get_case(db, slug, number)
    if case["stage"] != OPEN:
        raise conflict("case_closed", "排查单已关闭，不能继续分派")
    actor = _actor(actor)
    assignee = _assignee(assignee)
    evidence = short_text(evidence, "复核证据", EVIDENCE_LIMIT)
    history = assignments(db, case["id"])
    seq = len(history) + 1
    db.execute(
        "INSERT INTO triage_assignments(case_id, seq, actor, assignee, evidence, at_ms) VALUES (?, ?, ?, ?, ?, ?)",
        (case["id"], seq, actor, assignee, evidence, now),
    )
    events.record(
        db, slug, now, "triage_reviewed",
        case=case["id"], node=case["node"], actor=actor, evidence=evidence,
        assignee=assignee, previous=history[-1]["assignee"],
    )
    return get(db, slug, number)


def close(db, now, slug, number, evidence):
    case = get_case(db, slug, number)
    if case["stage"] != OPEN:
        raise conflict("case_closed", "排查单已关闭")
    evidence = short_text(evidence, "关闭说明", EVIDENCE_LIMIT)
    db.execute(
        "UPDATE triage_cases SET stage = 'closed', closed_ms = ? WHERE id = ?",
        (now, case["id"]),
    )
    events.record(db, slug, now, "triage_closed", case=case["id"], node=case["node"], evidence=evidence)
    return get(db, slug, number)


def get(db, slug, number):
    case = get_case(db, slug, number)
    history = assignments(db, case["id"])
    return dict(case, assignments=history, current=history[-1] if history else None)


def current_by_node(db, slug):
    """按订阅端汇总当前打开排查单的接手席位，供发布页等聚合视图使用。"""
    result = {}
    for case in list_cases(db, slug):
        if case["stage"] == OPEN:
            result[case["node"]] = case
    return result
