"""灰度误判复查交接包的复放入口。

在仓库根目录执行：

    python3 -m handoff.replay                    复跑全部样本并核对随包交接记录（默认）
    python3 -m handoff.replay --sample original  只复跑指定样本，交接记录打印到标准输出
    python3 -m handoff.replay --serve            复跑原案后保留服务现场，供人工核对（Ctrl-C 结束）
    python3 -m handoff.replay --write            重新生成 record/ 下的交接记录（仅打包时使用）

每次复跑都在临时目录重建全新的 SQLite 状态并启动真实 HTTP 服务，复跑结束即清理。
领取密钥随复跑临时生成，只留在进程内存，不写入交接记录；包内不含原库文件。
"""

import argparse
import base64
import hashlib
import json
import sys
import tempfile
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mantlecut.documents import canonical
from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

ROOT = Path(__file__).resolve().parent
RECORD_DIR = ROOT / "record"
SCENARIO = json.loads((ROOT / "scenario.json").read_text(encoding="utf-8"))
RECORD_FORMAT = "mantlecut-handoff-record/1"
SAMPLES = tuple(SCENARIO["samples"])
SENSITIVE_FIELDS = {"key", "key_sha256", "authorization", "body_b64"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(value):
    return sha256_text(canonical(value))


class Clock:
    """固定时钟：复跑时间全部停在演示时刻，保证交接记录逐字节可复现。"""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


def normalize_offer(response):
    """领取响应入记录前：制品 Base64 解码为 JSON，摘要现场复核。"""
    raw = base64.b64decode(response["body_b64"], validate=True)
    payload = json.loads(raw)
    require(canonical(payload).encode("utf-8") == raw, "领取制品应为规范 JSON 字节")
    require(hashlib.sha256(raw).hexdigest() == response["sha256"], "领取摘要应与制品字节一致")
    return {
        "kind": "offer", "seq": response["seq"], "revision": response["revision"],
        "release": response["release"], "expires_ms": response["expires_ms"],
        "sha256": response["sha256"], "payload": payload,
    }


def clean_preview(response):
    """预览响应入记录前：协议字节解码为 JSON，摘要现场复核。"""
    payload = json.loads(response["payload"])
    require(sha256_json(payload) == response["sha256"], "预览摘要应与规范字节一致")
    return {
        "node": response["node"], "wire": response["wire"], "revision": response["revision"],
        "matched": response["matched"], "effective": response["effective"],
        "compatible": response["compatible"], "sha256": response["sha256"], "payload": payload,
    }


def clean_response(response):
    """响应入记录前脱敏：丢弃登记返回的领取密钥，制品与预览解码复核。"""
    if isinstance(response, dict):
        response = {k: v for k, v in response.items() if k != "key"}
        if response.get("kind") == "offer":
            return normalize_offer(response)
        if "body_b64" in response and "effective" in response:
            return clean_preview(response)
    return response


class Client:
    """面向临时实例的 HTTP 客户端，逐步把操作写进交接记录的操作流水。"""

    def __init__(self, port, transcript):
        self.url = f"http://127.0.0.1:{port}"
        self.transcript = transcript

    def call(self, step, method, path, data=None, *, key=None, actor="ops", expect=(200,)):
        headers = {}
        body = None
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.url + path, data=body, headers=headers, method=method)
        try:
            response = urlopen(request, timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            result = json.loads(response.read().decode("utf-8"))
            status = response.status
        require(status in expect, f"{step}：{method} {path} 返回 {status}，期望 {expect}：{result}")
        entry = {
            "seq": len(self.transcript) + 1, "step": step, "actor": actor,
            "method": method, "path": path, "status": status, "response": clean_response(result),
        }
        if data is not None:
            entry["request"] = data
        self.transcript.append(entry)
        return result


def timeline(client, sample):
    """按角色时间线复演案情。端的行为只依赖角色，不依赖具体端名。"""
    slug = SCENARIO["slug"]
    line = f"/api/channels/{slug}"
    roles = SCENARIO["roles"]
    names = sample["names"]
    role_of = {node: role for role, node in names.items()}
    keys = {}

    client.call("建配置线", "POST", "/api/channels", {"slug": slug, "title": SCENARIO["channel_title"]})
    for role in ("A1", "A2", "B2"):
        reply = client.call(
            f"登记订阅端 {names[role]}（代际 {roles[role]['wire']}）", "POST", line + "/subscribers",
            {"node": names[role], "wire": roles[role]["wire"], "tags": roles[role]["tags"]},
        )
        keys[role] = reply["key"]
    rev1 = client.call(
        "建基线草稿", "POST", line + "/revisions",
        {"title": SCENARIO["titles"]["baseline"], "base": SCENARIO["base_config"], "layers": []},
    )
    client.call("封存基线", "POST", f"{line}/revisions/{rev1['id']}/seal", {"generation": rev1["generation"]})
    rel1 = client.call("启动基线发布", "POST", line + "/releases", {"revision": rev1["id"], "fraction": 100})
    for role in ("A1", "A2", "B2"):
        node = names[role]
        offer = client.call(f"{node} 领取基线", "POST", f"/agents/{slug}/{node}/pull", {}, key=keys[role], actor=node)
        client.call(
            f"{node} 签收基线", "POST", f"/agents/{slug}/{node}/receipts",
            {"seq": offer["seq"], "sha256": offer["sha256"], "result": "applied"}, key=keys[role], actor=node,
        )
    client.call("扩大基线", "POST", f"{line}/releases/{rel1['id']}/widen", {})
    client.call("基线切稳", "POST", f"{line}/releases/{rel1['id']}/settle", {})

    node_b1 = names["B1"]
    reply = client.call(
        f"登记订阅端 {node_b1}（切稳后登记，留在稳态）", "POST", line + "/subscribers",
        {"node": node_b1, "wire": roles["B1"]["wire"], "tags": roles["B1"]["tags"]},
    )
    keys["B1"] = reply["key"]
    offer = client.call(f"{node_b1} 领取稳态", "POST", f"/agents/{slug}/{node_b1}/pull", {}, key=keys["B1"], actor=node_b1)
    client.call(
        f"{node_b1} 拒绝稳态（站外同因拒绝）", "POST", f"/agents/{slug}/{node_b1}/receipts",
        {"seq": offer["seq"], "sha256": offer["sha256"], "result": "rejected", "reason": SCENARIO["reject_cause"]},
        key=keys["B1"], actor=node_b1,
    )
    client.call(f"{node_b1} 再次领取（拒绝为终局）", "POST", f"/agents/{slug}/{node_b1}/pull", {}, key=keys["B1"], actor=node_b1)

    rev2 = client.call(
        "建试发草稿", "POST", line + "/revisions",
        {"title": SCENARIO["titles"]["trial"], "base": SCENARIO["base_config"], "layers": [SCENARIO["trial_layer"]]},
    )
    client.call("封存试发版", "POST", f"{line}/revisions/{rev2['id']}/seal", {"generation": rev2["generation"]})
    rel2 = client.call("启动试发", "POST", line + "/releases", {"revision": rev2["id"], "fraction": sample["fraction"]})

    previews = {}
    for role in ("A1", "A2"):
        node = names[role]
        raw = client.call(f"预览试发版 {node}（代际 {roles[role]['wire']}）", "GET", f"{line}/revisions/{rev2['id']}/preview?node={node}")
        previews[role] = clean_preview(raw)

    for seat in rel2["seats"]:
        if not seat["trial"]:
            continue
        node = seat["node"]
        role = role_of[node]
        offer = client.call(f"{node} 领取试发版（试发席位）", "POST", f"/agents/{slug}/{node}/pull", {}, key=keys[role], actor=node)
        if role in ("A1", "A2"):
            client.call(
                f"{node} 拒绝试发版", "POST", f"/agents/{slug}/{node}/receipts",
                {"seq": offer["seq"], "sha256": offer["sha256"], "result": "rejected", "reason": SCENARIO["reject_cause"]},
                key=keys[role], actor=node,
            )
        else:
            client.call(
                f"{node} 签收试发版", "POST", f"/agents/{slug}/{node}/receipts",
                {"seq": offer["seq"], "sha256": offer["sha256"], "result": "applied"}, key=keys[role], actor=node,
            )

    for seat in rel2["seats"]:
        node = seat["node"]
        role = role_of[node]
        if not seat["trial"] and role in ("A1", "A2"):
            client.call(f"{node} 领取（非试发席位，仍在稳态）", "POST", f"/agents/{slug}/{node}/pull", {}, key=keys[role], actor=node)

    gate = client.call("尝试扩大试发", "POST", f"{line}/releases/{rel2['id']}/widen", {}, expect=(200, 409))
    gate_blocked = "error" in gate
    if gate_blocked:
        require(gate["error"] == "receipts_pending", "扩大应只被待确认回执阻挡")
    require(gate_blocked == (sample["expect"]["gate_status"] == 409), "扩大结果应与样本期望一致")
    status2 = client.call("读取试发状态", "GET", f"{line}/releases/{rel2['id']}")
    return {
        "keys": keys, "rev1": rev1, "rel1": rel1, "rev2": rev2, "rel2": rel2,
        "previews": previews, "gate": gate, "gate_blocked": gate_blocked, "status2": status2,
    }


def dump_state(storage):
    """复跑结束后转储重建库的业务表。密钥列不读出，制品解码并复核摘要。"""
    with storage.transaction() as (db, _):
        offers = [dict(row) for row in db.execute(
            "SELECT seq, node, release, sha256, payload, issued_ms, expires_ms, state FROM offers ORDER BY seq")]
        receipts = [dict(row) for row in db.execute("SELECT seq, sha256, result, reason, received_ms FROM receipts ORDER BY seq")]
        seats = [dict(row) for row in db.execute("SELECT release, node, rank, trial FROM seats ORDER BY release, rank")]
        releases = [dict(row) for row in db.execute(
            "SELECT id, revision, fraction, stage, started_ms, widened_ms, ended_ms FROM releases ORDER BY id")]
        revisions = [dict(row) for row in db.execute(
            "SELECT id, title, generation, source_id, base, layers, signature, sealed_ms FROM revisions ORDER BY id")]
        subscribers = [dict(row) for row in db.execute("SELECT node, tags, wire, paused FROM subscribers ORDER BY node")]
        events = [dict(row) for row in db.execute("SELECT id, at_ms, kind, detail FROM events ORDER BY id")]
    for offer in offers:
        payload = json.loads(offer.pop("payload"))
        require(offer["sha256"] == sha256_json(payload), "库内制品摘要应与规范字节一致")
        offer["payload"] = payload
    node_of = {offer["seq"]: offer["node"] for offer in offers}
    for receipt in receipts:
        receipt["node"] = node_of[receipt["seq"]]
    for seat in seats:
        seat["trial"] = bool(seat["trial"])
    for revision in revisions:
        revision["base"] = json.loads(revision["base"])
        revision["layers"] = json.loads(revision["layers"])
    for subscriber in subscribers:
        subscriber["tags"] = json.loads(subscriber["tags"])
        subscriber["paused"] = bool(subscriber["paused"])
    for event in events:
        event["detail"] = json.loads(event["detail"])
    return {
        "offers": offers, "receipts": receipts, "seats": seats, "releases": releases,
        "revisions": revisions, "subscribers": subscribers, "events": events,
    }


def seat_table(slug, release, nodes, fraction):
    """按服务端同一公式复算席位：sha256('{slug}/{发布 id}/{端名}') 升序，向上取整。"""
    ranked = sorted(nodes, key=lambda node: (sha256_text(f"{slug}/{release}/{node}"), node))
    count = (len(ranked) * fraction + 99) // 100
    return [
        {
            "rank": rank, "node": node, "trial": rank <= count,
            "digest_input": f"{slug}/{release}/{node}", "sha256": sha256_text(f"{slug}/{release}/{node}"),
        }
        for rank, node in enumerate(ranked, 1)
    ]


def build_record(sample_id, sample, outcome, transcript, storage):
    slug = SCENARIO["slug"]
    state = dump_state(storage)
    rel1, rel2 = outcome["rel1"], outcome["rel2"]
    table = seat_table(slug, rel2["id"], list(sample["names"].values()), sample["fraction"])
    frozen = [seat for seat in state["seats"] if seat["release"] == rel2["id"]]
    require(
        [(seat["node"], seat["rank"], seat["trial"]) for seat in frozen]
        == [(row["node"], row["rank"], row["trial"]) for row in table],
        "席位表应与服务端冻结结果一致",
    )
    reason_of = {receipt["seq"]: receipt["reason"] for receipt in state["receipts"]}

    def rejection_view(offer):
        return {"node": offer["node"], "seq": offer["seq"], "release": offer["release"], "reason": reason_of[offer["seq"]]}

    rejected = [offer for offer in state["offers"] if offer["state"] == "rejected"]
    blocking = [offer for offer in rejected if offer["release"] == rel2["id"]]
    steady = [offer for offer in rejected if offer["release"] == rel1["id"]]
    blockers = outcome["status2"]["blockers"]
    for offer in blocking:
        require(offer["node"] in blockers, "试发拒绝的端应在扩大阻挡名单内")
    for offer in steady:
        require(offer["node"] not in blockers, "稳态拒绝的端不应在扩大阻挡名单内")
    require(len(steady) == 1, "每个样本应恰好有一笔稳态同因拒绝")
    if blocking:
        seated = "、".join(f"{offer['node']}（领取件 #{offer['seq']}）" for offer in blocking)
        conclusion = (
            f"发布 #{rel2['id']} 的扩大被{seated}的拒绝挡住：拒绝是本轮目标的终局，不计入确认。"
            f"{steady[0]['node']} 的同因拒绝（领取件 #{steady[0]['seq']}）针对稳态发布 #{rel1['id']}，不在本轮门槛内。"
        )
    else:
        conclusion = (
            f"发布 #{rel2['id']} 的试发席位没有站点 a 的端，未发生试发拒绝，扩大放行。"
            f"{steady[0]['node']} 的同因拒绝（领取件 #{steady[0]['seq']}）仍只见于稳态发布 #{rel1['id']}。"
        )
    return {
        "format": RECORD_FORMAT,
        "case": SCENARIO["case"],
        "sample": sample_id,
        "sample_note": sample["note"],
        "anonymization": SCENARIO["anonymization"],
        "slug": slug,
        "fraction": sample["fraction"],
        "names": sample["names"],
        "roles": SCENARIO["roles"],
        "reject_cause": SCENARIO["reject_cause"],
        "expect": sample["expect"],
        "seat_rule": "试发席位 = 全部启用端按 sha256('{slug}/{发布 id}/{端名}') 升序排列，取前 ⌈端数 × 试发百分比⌉ 名，发布启动时冻结",
        "seat_table": table,
        "clock_note": "复跑时钟固定在演示时刻，记录内所有时间戳确定，逐字节可复现",
        "subscribers": state["subscribers"],
        "revisions": state["revisions"],
        "releases": state["releases"],
        "seats": state["seats"],
        "offers": state["offers"],
        "receipts": state["receipts"],
        "previews": outcome["previews"],
        "gate": outcome["gate"],
        "release_status": outcome["status2"],
        "events": state["events"],
        "transcript": transcript,
        "verdict": {
            "gate_open": not outcome["gate_blocked"],
            "blocking_rejections": [rejection_view(offer) for offer in blocking],
            "steady_state_rejections": [rejection_view(offer) for offer in steady],
            "conclusion": conclusion,
        },
    }


def walk_strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield ("key", key)
            yield from walk_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk_strings(item)
    elif isinstance(value, str):
        yield ("value", value)


def verify_record(record):
    """对交接记录做内部一致性核对，返回 (编号, 是否通过, 说明) 列表。"""
    checks = []

    def check(cid, ok, message):
        checks.append((cid, bool(ok), message))

    slug = record["slug"]
    names = record["names"]
    rel1, rel2 = record["releases"]
    layer_id = record["revisions"][1]["layers"][0]["id"]
    wire_of = {s["node"]: s["wire"] for s in record["subscribers"]}
    role_of = {node: role for role, node in names.items()}

    recomputed = seat_table(slug, rel2["id"], list(names.values()), record["fraction"])
    check("C1", recomputed == record["seat_table"]
          and [(s["node"], s["rank"], s["trial"]) for s in record["seats"] if s["release"] == rel2["id"]]
          == [(r["node"], r["rank"], r["trial"]) for r in recomputed],
          "席位表可按 seat_rule 独立复算，且与服务端冻结席位一致")

    offers_ok = all(offer["sha256"] == sha256_json(offer["payload"]) for offer in record["offers"])
    previews_ok = all(p["sha256"] == sha256_json(p["payload"]) for p in record["previews"].values())
    check("C2", offers_ok and previews_ok, "全部下发制品与预览制品的 sha256 均可由规范 JSON 字节复算")

    def encoding_ok(node, payload):
        if wire_of[node] == 1:
            return {"poll_s", "flush_s"} <= payload.keys() and not {"poll_ms", "flush_ms", "compression"} & payload.keys()
        return {"poll_ms", "flush_ms"} <= payload.keys()

    check("C3", all(encoding_ok(o["node"], o["payload"]) for o in record["offers"])
          and all(encoding_ok(p["node"], p["payload"]) for p in record["previews"].values()),
          "下发制品符合代际编码：代际 1 为整数秒且无压缩字段，代际 2 保留毫秒")

    preview_a1, preview_a2 = record["previews"]["A1"], record["previews"]["A2"]
    check("C4", preview_a1["matched"] == [layer_id] and preview_a2["matched"] == [layer_id]
          and preview_a1["effective"] == preview_a2["effective"]
          and preview_a1["compatible"] and preview_a2["compatible"],
          "站点 a 两代端命中同一叠层，有效值相同，仅协议编码不同")

    blockers = record["release_status"]["blockers"]
    rejected = [o for o in record["offers"] if o["state"] == "rejected"]
    blocking = [o for o in rejected if o["release"] == rel2["id"]]
    steady = [o for o in rejected if o["release"] == rel1["id"]]
    gate = record["gate"]
    if "error" in gate:
        gate_ok = (gate["error"] == "receipts_pending" and not record["verdict"]["gate_open"]
                   and rel2["stage"] == "trial" and blocking)
    else:
        gate_ok = (gate.get("stage") == "wide" and record["verdict"]["gate_open"]
                   and rel2["stage"] == "wide" and not blocking)
    check("C5", gate_ok
          and all(o["node"] in blockers for o in blocking)
          and all(o["node"] not in blockers for o in steady)
          and record["verdict"]["blocking_rejections"] == [
              {"node": o["node"], "seq": o["seq"], "release": o["release"], "reason": record["reject_cause"]} for o in blocking],
          "阻挡链闭合：挡扩大的是试发目标的拒绝，稳态同因拒绝不在门槛内")

    offer_by_seq = {o["seq"]: o for o in record["offers"]}
    receipt_events = [e for e in record["events"] if e["kind"] == "receipt_recorded"]
    check("C6", all(
        r["seq"] in offer_by_seq and offer_by_seq[r["seq"]]["sha256"] == r["sha256"]
        and (r["result"] != "rejected" or r["reason"] == record["reject_cause"])
        and any(e["detail"].get("seq") == r["seq"] and e["detail"].get("result") == r["result"] for e in receipt_events)
        for r in record["receipts"]),
        "每笔回执可 join 到领取件与审计事件，拒绝原因与场景声明一致")

    ids = [e["id"] for e in record["events"]]
    check("C7", ids == list(range(1, len(ids) + 1))
          and record["events"][0]["kind"] == "channel_created"
          and len({e["at_ms"] for e in record["events"]}) == 1,
          "审计事件序号连续、时钟固定，操作链完整可追")

    check("C8", not any(kind == "key" and text.lower() in SENSITIVE_FIELDS or
                        kind == "value" and "Bearer " in text
                        for kind, text in walk_strings(record)),
          "记录不含领取密钥、密钥摘要或授权头（密钥随复跑临时生成，不落记录）")

    gate_entry = next(e for e in record["transcript"] if e["step"] == "尝试扩大试发")
    check("C9", gate_entry["status"] == record["expect"]["gate_status"]
          and record["release_status"]["id"] == rel2["id"],
          "扩大门槛结果与场景声明的期望一致")

    site_a = {names["A1"], names["A2"]}
    trial_seats = {r["node"] for r in record["seat_table"] if r["trial"]}
    offered_rel2 = {o["node"] for o in record["offers"] if o["release"] == rel2["id"]}
    seated_site_a = site_a & trial_seats
    check("C10", (offered_rel2 & site_a) == seated_site_a
          and all(p["sha256"] == next(o["sha256"] for o in record["offers"]
                                      if o["release"] == rel2["id"] and o["node"] == names[role])
                  for role, p in record["previews"].items() if names[role] in seated_site_a),
          "站点 a 只有试发席位端实际收到试发制品，且与预览字节一致；非席位端仍在稳态")
    return checks


def serialize(record):
    return json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def execute(sample_id, on_ready=None):
    """复跑一个样本并生成交接记录；on_ready 在服务关闭前回调（供 --serve 使用）。"""
    sample = SCENARIO["samples"][sample_id]
    transcript = []
    with tempfile.TemporaryDirectory(prefix="mantlecut-handoff-") as directory:
        storage = Storage(Path(directory) / "state.sqlite3", Clock(SCENARIO["clock_start_ms"]))
        with Server(0, storage, ttl_ms=SCENARIO["offer_ttl_ms"]) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                client = Client(server.server_port, transcript)
                outcome = timeline(client, sample)
                if on_ready is not None:
                    on_ready(server.server_port, outcome["keys"])
            finally:
                server.shutdown()
                worker.join(timeout=2)
        return build_record(sample_id, sample, outcome, transcript, storage)


def check_all():
    ok = True
    for sample_id in SAMPLES:
        record = execute(sample_id)
        shipped = RECORD_DIR / f"{sample_id}.record.json"
        same = shipped.exists() and shipped.read_text(encoding="utf-8") == serialize(record)
        ok &= same
        print(f"样本 {sample_id}：复跑记录与随包交接记录{'逐字节一致' if same else '不一致！'}")
        for cid, passed, message in verify_record(record):
            ok &= passed
            print(f"  {cid} {'通过' if passed else '未通过'}：{message}")
    print("全部样本核对通过。" if ok else "核对未通过，请检查上方条目。")
    return ok


def write_records():
    RECORD_DIR.mkdir(exist_ok=True)
    for sample_id in SAMPLES:
        path = RECORD_DIR / f"{sample_id}.record.json"
        path.write_text(serialize(execute(sample_id)), encoding="utf-8")
        print(f"已生成 {path.relative_to(ROOT.parent)}")


def serve_original():
    def ready(port, keys):
        slug = SCENARIO["slug"]
        names = SCENARIO["samples"]["original"]["names"]
        print(f"原案复跑完成，服务保留在 http://127.0.0.1:{port}（时钟固定在演示时刻，Ctrl-C 结束）")
        print("本次复跑临时生成的领取密钥（仅此进程有效，不写入任何文件）：")
        for role, node in names.items():
            print(f"  {node}: {keys[role]}")
        print("人工核对示例：")
        print(f"  curl http://127.0.0.1:{port}/api/channels/{slug}/releases/2")
        print(f"  curl -X POST -H 'Authorization: Bearer {keys['A2']}' http://127.0.0.1:{port}/agents/{slug}/{names['A2']}/pull")
        threading.Event().wait()

    try:
        execute("original", on_ready=ready)
    except KeyboardInterrupt:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sample", choices=SAMPLES, help="只复跑指定样本，交接记录打印到标准输出")
    parser.add_argument("--check", action="store_true", help="复跑全部样本并核对随包交接记录（默认行为）")
    parser.add_argument("--write", action="store_true", help="重新生成 record/ 下的交接记录（仅打包时使用）")
    parser.add_argument("--serve", action="store_true", help="复跑原案后保留服务现场，供人工核对")
    args = parser.parse_args(argv)
    Handler.log_message = lambda *_: None
    if args.serve:
        serve_original()
    elif args.sample:
        print(serialize(execute(args.sample)), end="")
    elif args.write:
        write_records()
    else:
        return 0 if check_all() else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
