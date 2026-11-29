"""标签语言换代的批次编排。

一次换代（migration）把配置线的标签语言从旧键（``site``）切到新键
（``region``）。旧代理仍登记 ``site``，同一端可能短期携带两个取值不同的
标签，因此换代不做一次性全量改写，而是拆成可复查、可撤回的批次：

* 端批次（scope=endpoints）分批改变订阅端登记：
  - ``adopt``：为只登记旧键的端补上新键（取值沿用旧值），双标签并存；
  - ``retire``：在确认端已改报新键后，移除端上残留的旧键。
* 规则批次（scope=rules, mode=translate）：从最新封存版复制草稿，把叠层
  选择器里的旧键整体改写为新键，走既有的草稿/预检/封存/发布流程。

封存版本永不在原位修改——规则换代产生的是带血缘的新草稿，因此旧规则封存
版在换代撤回后仍可继续决定命中。每个批次都保存改写前后的证据快照。
"""

import json

from . import channels, events, migration_plan, revisions, subscribers
from .documents import canonical
from .errors import Rejected, conflict, missing
from .inputs import identifier, short_text


def _load_json(row, *names):
    result = dict(row)
    for name in names:
        result[name] = json.loads(row[name])
    return result


def get_migration(db, migration_id):
    row = db.execute("SELECT * FROM migrations WHERE id = ?", (migration_id,)).fetchone()
    if row is None:
        raise missing("换代计划")
    return _load_json(row, "plan")


def list_migrations(db, slug):
    channels.get(db, slug)
    rows = db.execute(
        "SELECT id, title, old_key, new_key, stage, created_ms, updated_ms FROM migrations WHERE slug = ? ORDER BY id DESC",
        (slug,),
    )
    return [dict(row) for row in rows]


def list_batches(db, migration_id):
    rows = db.execute("SELECT * FROM migration_batches WHERE migration = ? ORDER BY id", (migration_id,))
    return [_load_json(row, "targets", "evidence") for row in rows]


def latest_sealed_revision(db, slug):
    row = db.execute(
        "SELECT * FROM revisions WHERE slug = ? AND signature IS NOT NULL ORDER BY id DESC LIMIT 1",
        (slug,),
    ).fetchone()
    if row is None:
        raise conflict("no_sealed_revision", "该配置线还没有可复制的封存版本")
    return dict(row, base=json.loads(row["base"]), layers=json.loads(row["layers"]))


def create(db, now, slug, title, old_key, new_key):
    channels.get(db, slug)
    title = short_text(title, "换代标题", 80)
    old_key = identifier(old_key, "旧标签键")
    new_key = identifier(new_key, "新标签键")
    if old_key == new_key:
        raise Rejected("same_language", "新旧标签键必须不同")
    plan = current_plan(db, slug, old_key, new_key)
    cursor = db.execute(
        """INSERT INTO migrations(slug, title, old_key, new_key, stage, plan, created_ms, updated_ms)
           VALUES (?, ?, ?, ?, 'planned', ?, ?, ?)""",
        (slug, title, old_key, new_key, canonical(plan), now, now),
    )
    migration_id = cursor.lastrowid
    events.record(db, slug, now, "migration_created", migration=migration_id,
                  old_key=old_key, new_key=new_key,
                  changed_endpoints=plan["changed_endpoints"], changed_layers=plan["changed_layers"])
    return get_migration(db, migration_id)


def current_plan(db, slug, old_key, new_key):
    """基于最新封存规则与当前登记端实时复算影响面。"""
    sealed = latest_sealed_revision(db, slug)
    endpoints = subscribers.list_subscribers(db, slug)
    plan = migration_plan.analyze(sealed["layers"], endpoints)
    plan["source_revision"] = sealed["id"]
    plan["old_key"], plan["new_key"] = old_key, new_key
    return plan


def _set_stage(db, migration_id, stage, now):
    db.execute("UPDATE migrations SET stage = ?, updated_ms = ? WHERE id = ?", (stage, now, migration_id))


def _touch(db, migration_id, now):
    db.execute("UPDATE migrations SET updated_ms = ? WHERE id = ?", (now, migration_id))


def _open_migration(db, migration_id):
    migration = get_migration(db, migration_id)
    if migration["stage"] in ("completed", "aborted"):
        raise conflict("migration_closed", "换代已结束，不能再操作批次")
    return migration


def _targets(value):
    if not isinstance(value, list) or not value or len(value) > 256:
        raise Rejected("invalid_targets", "批次目标须为非空数组，最多 256 项")
    if any(not isinstance(item, str) for item in value):
        raise Rejected("invalid_targets", "批次目标须为订阅端 ID 字符串")
    if len(set(value)) != len(value):
        raise Rejected("duplicate_targets", "批次目标不得重复")
    return value


def _record_batch(db, now, migration, scope, mode, targets, evidence):
    cursor = db.execute(
        """INSERT INTO migration_batches(migration, slug, scope, mode, stage, targets, evidence, created_ms, applied_ms)
           VALUES (?, ?, ?, ?, 'applied', ?, ?, ?, ?)""",
        (migration["id"], migration["slug"], scope, mode, canonical(targets), canonical(evidence), now, now),
    )
    return cursor.lastrowid


def apply_endpoint_batch(db, now, migration_id, mode, targets):
    migration = _open_migration(db, migration_id)
    targets = _targets(targets)
    if mode not in ("adopt", "retire"):
        raise Rejected("invalid_mode", "端批次模式使用 adopt 或 retire")
    old_key, new_key = migration["old_key"], migration["new_key"]
    changes = []
    for node in targets:
        endpoint = subscribers.get(db, migration["slug"], node)
        tags = endpoint["tags"]
        before = dict(tags)
        if mode == "adopt":
            if new_key in tags:
                raise conflict("tag_already_present", f"{node} 已登记 {new_key}，请改用 retire 批次或先撤回")
            if old_key not in tags:
                raise conflict("old_tag_missing", f"{node} 没有旧标签 {old_key}，无法沿用取值")
            tags[new_key] = tags[old_key]
        else:
            if old_key in tags and new_key in tags:
                tags.pop(old_key)
            elif old_key not in tags:
                raise conflict("old_tag_missing", f"{node} 已无旧标签 {old_key}，无需 retire")
            else:
                raise conflict("new_tag_missing",
                               f"{node} 尚未补登 {new_key}；在双标签确认一致前不能移除 {old_key}")
        subscribers.retag(db, now, migration["slug"], node, tags)
        changes.append({"node": node, "before": before, "after": dict(tags)})
    evidence = {
        "scope": "endpoints", "mode": mode, "old_key": old_key, "new_key": new_key,
        "plan_after": current_plan(db, migration["slug"], old_key, new_key), "changes": changes,
    }
    batch_id = _record_batch(db, now, migration, "endpoints", mode, targets, evidence)
    _set_stage(db, migration_id, "in_progress", now)
    events.record(db, migration["slug"], now, "migration_batch_applied",
                  migration=migration_id, batch=batch_id, scope="endpoints", mode=mode, targets=targets)
    return get_batch(db, batch_id)


def apply_rules_batch(db, now, migration_id, title):
    migration = _open_migration(db, migration_id)
    old_key, new_key = migration["old_key"], migration["new_key"]
    source = latest_sealed_revision(db, migration["slug"])
    translated = migration_plan.translate_layers(source["layers"])
    draft = revisions.create(db, now, migration["slug"], title, source["base"], translated)
    db.execute("UPDATE revisions SET source_id = ? WHERE id = ?", (source["id"], draft["id"]))
    draft = revisions.get(db, migration["slug"], draft["id"])
    report = revisions.preflight(db, draft)
    evidence = {
        "scope": "rules", "mode": "translate", "old_key": old_key, "new_key": new_key,
        "source_revision": source["id"], "draft_revision": draft["id"],
        "before_layers": source["layers"], "after_layers": translated,
        "preflight": report,
        "plan_after": current_plan(db, migration["slug"], old_key, new_key),
    }
    batch_id = _record_batch(db, now, migration, "rules", "translate", [draft["id"]], evidence)
    _set_stage(db, migration_id, "in_progress", now)
    events.record(db, migration["slug"], now, "migration_batch_applied",
                  migration=migration_id, batch=batch_id, scope="rules", mode="translate",
                  source_revision=source["id"], draft_revision=draft["id"],
                  failures=[item["node"] for item in report["failures"]])
    return get_batch(db, batch_id)


def get_batch(db, batch_id):
    row = db.execute("SELECT * FROM migration_batches WHERE id = ?", (batch_id,)).fetchone()
    if row is None:
        raise missing("换代批次")
    return _load_json(row, "targets", "evidence")


def revert_batch(db, now, batch_id):
    batch = get_batch(db, batch_id)
    if batch["stage"] == "reverted":
        raise conflict("batch_reverted", "该批次已撤回")
    migration = get_migration(db, batch["migration"])
    if migration["stage"] in ("completed", "aborted"):
        raise conflict("migration_closed", "换代已结束，批次不能再撤回")
    reverted_changes = []
    if batch["scope"] == "endpoints":
        # 同一端的端批次必须按逆序撤回，否则会跳过后续批次的状态约束。
        later = [
            row["id"] for row in db.execute(
                """SELECT id, targets FROM migration_batches
                   WHERE migration = ? AND scope = 'endpoints' AND stage = 'applied' AND id > ?""",
                (batch["migration"], batch_id),
            )
            if set(json.loads(row["targets"])) & set(batch["targets"])
        ]
        if later:
            raise conflict("batch_order", "这些端还有更晚的批次 " + "、".join(map(str, later)) + "，请先撤回它")
        for change in reversed(batch["evidence"]["changes"]):
            endpoint = subscribers.get(db, migration["slug"], change["node"])
            subscribers.retag(db, now, migration["slug"], change["node"], dict(change["before"]))
            reverted_changes.append({"node": change["node"], "before": dict(endpoint["tags"]),
                                     "after": dict(change["before"])})
    evidence = dict(batch["evidence"], revert_changes=reverted_changes,
                    plan_after_revert=current_plan(db, migration["slug"], migration["old_key"], migration["new_key"]))
    db.execute(
        "UPDATE migration_batches SET stage = 'reverted', evidence = ?, reverted_ms = ? WHERE id = ?",
        (canonical(evidence), now, batch_id),
    )
    _touch(db, batch["migration"], now)
    events.record(db, migration["slug"], now, "migration_batch_reverted",
                  migration=batch["migration"], batch=batch_id, scope=batch["scope"],
                  mode=batch["mode"], targets=batch["targets"])
    return get_batch(db, batch_id)


def complete(db, now, migration_id):
    migration = _open_migration(db, migration_id)
    active = [batch for batch in list_batches(db, migration_id) if batch["stage"] == "applied"]
    if not active:
        raise conflict("no_batch_applied", "没有已应用批次，不能宣告换代完成")
    plan = current_plan(db, migration["slug"], migration["old_key"], migration["new_key"])
    remaining_endpoints = [
        row["node"] for row in plan["endpoints"] if migration["old_key"] in row["tags"]
    ]
    remaining_rules = [row["id"] for row in plan["layers"] if row["language"] == migration["old_key"]]
    if remaining_endpoints or remaining_rules:
        raise conflict(
            "migration_incomplete",
            "仍有旧标签残留：端 " + "、".join(remaining_endpoints[:10]) +
            "；叠层 " + "、".join(remaining_rules[:10]),
        )
    _set_stage(db, migration_id, "completed", now)
    events.record(db, migration["slug"], now, "migration_completed", migration=migration_id, batches=len(active))
    return get_migration(db, migration_id)


def abort(db, now, migration_id):
    migration = get_migration(db, migration_id)
    if migration["stage"] in ("completed", "aborted"):
        raise conflict("migration_closed", "换代已结束")
    if any(batch["stage"] == "applied" for batch in list_batches(db, migration_id)):
        raise conflict("batches_active", "仍有已应用批次，请先逐个撤回再中止换代")
    _set_stage(db, migration_id, "aborted", now)
    events.record(db, migration["slug"], now, "migration_aborted", migration=migration_id)
    return get_migration(db, migration_id)


def detail(db, migration_id):
    migration = get_migration(db, migration_id)
    live = current_plan(db, migration["slug"], migration["old_key"], migration["new_key"])
    return {"migration": migration, "batches": list_batches(db, migration_id), "live_plan": live}
