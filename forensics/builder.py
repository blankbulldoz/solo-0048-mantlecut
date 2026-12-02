"""搭建 r051 取证样本：用真实 mantlecut 模块在临时/指定 SQLite 上复演案情。

构建内容（全部经过真实持久化与状态机）：

- 一条配置线 + 三个订阅端（两个代际 1 旧端、一个代际 2 新端）；
- R1：封存版 v1 → 100% 试发 → 三端领取并 applied → 扩大 → 切稳；
- R2：封存版 v2（增量叠层只命中现代端）→ 100% 试发 → 旧端再次领取，
  合成字节与 R1 完全相同、摘要相同、seq 不同；
- 候选 C：独占旧柜叠层（compression=gzip）草稿，预览 incompatible、
  预检失败、封存被 compatibility_blocked 拒绝；
- 候选 C'：追加回退层的修复稿，预览/预检/封存全部通过。

产出：``evidence-bundle.json``（可脱离状态库诊断）、制品字节文件、
候选评估、``checks.json`` 与综合 ``diagnosis-report.json``。
"""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path
from typing import Any

from mantlecut import (
    channels,
    offers,
    receipts,
    revisions,
    rollout,
    subscribers,
)
from mantlecut.errors import Rejected
from mantlecut.storage import Storage

from . import case, engine


class FixedClock:
    def __init__(self, now_ms: int):
        self.now = now_ms

    def __call__(self) -> int:
        return self.now

    def advance(self, ms: int = case.STEP_MS) -> int:
        self.now += ms
        return self.now


def _json_write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def _export_bundle(db, brief: dict, truth: dict, candidate_records: list[dict]) -> dict:
    channel = dict(db.execute("SELECT * FROM channels WHERE slug = ?", (case.SLUG,)).fetchone())
    nodes = []
    for row in db.execute("SELECT * FROM subscribers WHERE slug = ? ORDER BY node", (case.SLUG,)):
        item = dict(row)
        item["tags"] = json.loads(item["tags"])
        item["paused"] = bool(item["paused"])
        nodes.append({k: v for k, v in item.items() if k != "key_sha256"})

    revisions_rows = []
    for row in db.execute("SELECT * FROM revisions WHERE slug = ? ORDER BY id", (case.SLUG,)):
        item = dict(row)
        item["base"] = json.loads(item["base"])
        item["layers"] = json.loads(item["layers"])
        revisions_rows.append(item)

    releases = [dict(r) for r in db.execute(
        "SELECT * FROM releases WHERE slug = ? ORDER BY id", (case.SLUG,))]
    seats = [dict(r) for r in db.execute(
        "SELECT * FROM seats WHERE slug = ? ORDER BY release, rank", (case.SLUG,))]

    offers_rows = []
    for row in db.execute("SELECT * FROM offers WHERE slug = ? ORDER BY seq", (case.SLUG,)):
        item = dict(row)
        item["payload_b64"] = base64.b64encode(item.pop("payload")).decode("ascii")
        offers_rows.append(item)

    receipts_rows = [dict(r) for r in db.execute(
        "SELECT * FROM receipts ORDER BY seq", ())]
    events_rows = [dict(r, detail=json.loads(r["detail"])) for r in db.execute(
        "SELECT * FROM events WHERE slug = ? ORDER BY id", (case.SLUG,))]

    return {
        "schema": "mantlecut-forensics-bundle/1",
        "case_id": case.CASE_ID,
        "brief": brief,
        "channel": channel,
        "nodes": nodes,
        "revisions": revisions_rows,
        "releases": releases,
        "seats": seats,
        "offers": offers_rows,
        "receipts": receipts_rows,
        "events": events_rows,
        "candidates": candidate_records,
        "sample_ground_truth": truth,
    }


def _write_artifacts(out_dir: Path, bundle: dict) -> list[dict]:
    artifacts = out_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    written = []
    node = case.TARGET_NODE
    for entry in engine.round_catalog(bundle, node):
        syn = entry["synthesis"]
        if not syn.get("compatible"):
            continue
        payload = base64.b64decode(engine.evaluate_for_node(
            next(r for r in bundle["revisions"] if r["id"] == entry["revision_id"])["base"],
            next(r for r in bundle["revisions"] if r["id"] == entry["revision_id"])["layers"],
            case.TARGET_TAGS, case.TARGET_PROTOCOL,
        )["payload_b64"])
        bin_path = artifacts / f"{node}-round{entry['release_id']}.bin"
        bin_path.write_bytes(payload)
        pretty_path = artifacts / f"{node}-round{entry['release_id']}.pretty.json"
        pretty_path.write_text(
            json.dumps(json.loads(payload.decode("utf-8")), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        written.append({
            "release_id": entry["release_id"],
            "revision_id": entry["revision_id"],
            "bin": str(bin_path.relative_to(out_dir)),
            "sha256": syn["sha256"],
            "bytes": len(payload),
        })
    candidate_analysis = {c["key"]: c for c in engine._candidate_analysis(bundle, node)}
    for candidate in bundle["candidates"]:
        target = candidate_analysis.get(candidate["key"])
        if target is None:
            continue
        path = artifacts / f"candidate-{candidate['key']}-{node}.json"
        _json_write(path, target)
    return written


def build_case(*, out_dir: Path | str, state_path: Path | str, brief: dict,
               wipe_state: bool = True) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = Path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if wipe_state:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(state_path) + suffix)
            if p.exists():
                p.unlink()

    clock = FixedClock(case.CLOCK_START_MS)
    storage = Storage(state_path, clock)

    # ---- 配置线与订阅端 -------------------------------------------------
    with storage.transaction(write=True) as (db, now):
        channels.create(db, now, case.SLUG, case.LINE_TITLE)

    with storage.transaction(write=True) as (db, now):
        for node, tags, protocol, demo_key in case.NODES:
            subscribers.register(
                db, now, case.SLUG, node, tags, protocol, demo_key=demo_key
            )

    # ---- 第一轮：v1 封存 → R1 试发 100% → 全部签收 → 扩大 → 切稳 --------
    clock.advance()
    with storage.transaction(write=True) as (db, now):
        v1 = revisions.create(
            db, now, case.SLUG, "第一轮 · 全线采样 95",
            case.BASE_CONFIG, case.ROUND1_LAYERS,
        )
        v1 = revisions.seal(db, now, case.SLUG, v1["id"], v1["generation"])
        r1 = rollout.start(db, now, case.SLUG, v1["id"], 100)
        r1_id = r1["id"]
        r1_target_seq = None
        for node, _tags, _proto, _key in case.NODES:
            subscriber = subscribers.get(db, case.SLUG, node)
            offer = offers.pull(db, now, subscriber, case.OFFER_TTL_MS)
            receipts.accept(
                db, now, subscriber, offer["seq"], offer["sha256"], "applied", None
            )
            if node == case.TARGET_NODE:
                r1_target_seq = offer["seq"]
        rollout.advance(db, now, case.SLUG, r1_id, "widen")
        rollout.advance(db, now, case.SLUG, r1_id, "settle")

    # ---- 第二轮：v2 增量只命中现代端 → R2 试发 → 旧端同字节再次领取 ------
    clock.advance()
    with storage.transaction(write=True) as (db, now):
        v2 = revisions.create(
            db, now, case.SLUG, "第二轮 · 现代端采样新值 88",
            case.BASE_CONFIG, case.ROUND2_LAYERS,
        )
        v2 = revisions.seal(db, now, case.SLUG, v2["id"], v2["generation"])
        r2 = rollout.start(db, now, case.SLUG, v2["id"], 100)
        r2_id = r2["id"]
        subscriber = subscribers.get(db, case.SLUG, case.TARGET_NODE)
        offer_r2 = offers.pull(db, now, subscriber, case.OFFER_TTL_MS)
        assert offer_r2["sha256"] == brief["receipt_summary"]["sha256"], \
            "第二轮旧端制品摘要必须与简讯一致"
        receipts.accept(
            db, now, subscriber, offer_r2["seq"], offer_r2["sha256"], "applied", None
        )
        r2_target_seq = offer_r2["seq"]

    # ---- 候选 C：独占叠层，预览不兼容、封存被拒 --------------------------
    clock.advance()
    candidate_records = []
    with storage.transaction(write=True) as (db, now):
        c_blocked = revisions.create(
            db, now, case.SLUG, case.CANDIDATE_BLOCKED_TITLE,
            case.BASE_CONFIG, case.CANDIDATE_BLOCKED_LAYERS,
        )
        preflight = revisions.preflight(db, c_blocked)
        seal_attempt = {"ok": False}
        try:
            revisions.seal(db, now, case.SLUG, c_blocked["id"], c_blocked["generation"])
            seal_attempt = {"ok": True}  # 理论上不可达
        except Rejected as exc:
            seal_attempt = {
                "ok": False, "code": exc.code, "error": exc.code,
                "message": str(exc), "status": exc.status,
            }
        candidate_records.append({
            "key": "candidate-blocked",
            "title": case.CANDIDATE_BLOCKED_TITLE,
            "revision_id": c_blocked["id"],
            "base": case.BASE_CONFIG,
            "layers": case.CANDIDATE_BLOCKED_LAYERS,
            "preflight": preflight,
            "seal_attempt": seal_attempt,
        })

    # ---- 候选 C'：回退层修复，可编码、可封存 -----------------------------
    clock.advance()
    with storage.transaction(write=True) as (db, now):
        c_fixed = revisions.create(
            db, now, case.SLUG, case.CANDIDATE_REPAIRED_TITLE,
            case.BASE_CONFIG, case.CANDIDATE_REPAIRED_LAYERS,
        )
        seal_result = {"ok": False}
        try:
            sealed = revisions.seal(db, now, case.SLUG, c_fixed["id"], c_fixed["generation"])
            seal_result = {"ok": True, "signature": sealed["signature"], "sealed_ms": sealed["sealed_ms"]}
        except Rejected as exc:
            seal_result = {"ok": False, "code": exc.code, "message": str(exc)}
        candidate_records.append({
            "key": "candidate-repaired",
            "title": case.CANDIDATE_REPAIRED_TITLE,
            "revision_id": c_fixed["id"],
            "base": case.BASE_CONFIG,
            "layers": case.CANDIDATE_REPAIRED_LAYERS,
            "seal_result": seal_result,
        })

    # ---- 导出证据包 ------------------------------------------------------
    truth = {
        "brief_digest": brief["receipt_summary"]["sha256"],
        "target_node": case.TARGET_NODE,
        "collision_release_ids": [r1_id, r2_id],
        "collision_revision_ids": [v1["id"], v2["id"]],
        "degraded_summary_origin": {
            "seq": r2_target_seq, "release_id": r2_id, "revision_id": v2["id"],
            "note": "样本设定：遗失 seq 的那张回单来自 R2 旧端领取件；R1 也有同摘要回执 seq=%d" % r1_target_seq,
        },
        "round1_target_seq": r1_target_seq,
        "round2_target_seq": r2_target_seq,
        "blocked_candidate_revision_id": candidate_records[0]["revision_id"],
        "repaired_candidate_revision_id": candidate_records[1]["revision_id"],
    }
    with storage.transaction(write=False) as (db, _now):
        bundle = _export_bundle(db, brief, truth, candidate_records)

    artifact_files = _write_artifacts(out_dir, bundle)
    bundle["artifact_files"] = artifact_files

    _json_write(out_dir / "evidence-bundle.json", bundle)

    levels = engine.diagnose_levels(brief, bundle)
    checks = engine.self_checks(bundle, brief)
    report_doc = {
        "case_id": case.CASE_ID,
        "generated_by": "forensics.builder",
        "clock_start_ms": case.CLOCK_START_MS,
        "brief": brief,
        "checks": checks,
        "diagnosis": levels,
    }
    _json_write(out_dir / "diagnosis-report.json", report_doc)
    _json_write(out_dir / "checks.json", checks)
    _json_write(out_dir / "build-info.json", {
        "case_id": case.CASE_ID,
        "state_path": str(state_path),
        "out_dir": str(out_dir),
        "checks_all_passed": all(c["ok"] for c in checks),
        "artifact_files": artifact_files,
        "truth": truth,
    })
    return {"bundle": bundle, "report": report_doc, "checks": checks, "out_dir": out_dir}


def candidate_records_from_db(db) -> list[dict]:
    """对一个已构建的样本库重建候选记录（供 ``diagnose --state`` 使用）。"""
    specs = [
        ("candidate-blocked", case.CANDIDATE_BLOCKED_TITLE, case.CANDIDATE_BLOCKED_LAYERS),
        ("candidate-repaired", case.CANDIDATE_REPAIRED_TITLE, case.CANDIDATE_REPAIRED_LAYERS),
    ]
    records = []
    for key, title, _layers in specs:
        row = db.execute(
            "SELECT * FROM revisions WHERE slug = ? AND title = ? ORDER BY id DESC LIMIT 1",
            (case.SLUG, title),
        ).fetchone()
        if row is None:
            continue
        revision = dict(row)
        revision["base"] = json.loads(revision["base"])
        revision["layers"] = json.loads(revision["layers"])
        preflight = revisions.preflight(db, revision)
        record = {
            "key": key,
            "title": title,
            "revision_id": revision["id"],
            "base": revision["base"],
            "layers": revision["layers"],
            "preflight": preflight,
        }
        if key == "candidate-blocked":
            record["seal_attempt"] = {
                "ok": False,
                "code": "compatibility_blocked",
                "error": "compatibility_blocked",
                "message": "；".join(
                    f"{f['node'] or '基底'}：{f['message']}" for f in preflight["failures"]
                ) or "存在预检失败",
            }
        else:
            record["seal_result"] = {
                "ok": bool(revision["signature"]),
                "signature": revision["signature"],
                "sealed_ms": revision["sealed_ms"],
            }
        records.append(record)
    return records


def load_bundle_from_state(state_path: Path | str, brief: dict) -> dict:
    """从已存在的样本 SQLite 状态库导出诊断包（不重建、不写入业务数据）。"""
    storage = Storage(Path(state_path))
    with storage.transaction(write=False) as (db, _now):
        candidates = candidate_records_from_db(db)
        return _export_bundle(db, brief, {"source": "live-state", "state_path": str(state_path)}, candidates)
