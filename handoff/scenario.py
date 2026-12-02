"""R056 演示场景：在真实 mantlecut HTTP 实例上编排题设四类情形。

生成的材料分两边落盘：
- platform/ : 平台仓库服务导出（领取/回执/撤回/持久事件/制品字节/SQLite 快照）；
- site/     : 现场装机清单、代理侧 JSONL 日志、代理本机保存的制品字节与应用记录；
- addendum/ : 撤回后补证与稳态补发核对（供 LOT-2 补签演示）。

四类必需情形的落点：
1. 稳态与候选包字节相同、摘要相同 —— west/south 四端合成结果跨修订一致，
   以 west-w1 为显式认证样例（platform/packages 与 site/local_packages 双份可比对）；
2. 成功应答丢失后回执重送 —— west-w2 首笔回执经原始套接字发出后不读应答
   （服务端已在事务中提交），随后标准重送得到 replayed=true；
3. 现场写已装但平台只有领件 —— north-n6 有 seq=10 领取件与现场应用记录，
   平台 receipts 无该行，撤回事务将其置为 superseded；
4. 撤回与一笔确认同一毫秒 —— south-s3 的 receipt_recorded 与 release_withdrawn
   的 at_ms 都是 1760000131000，靠 events.id 持久序号裁决确认在先。
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from . import common as C
from .exporting import export_platform, snapshot_database

from mantlecut import channels, revisions, subscribers
from mantlecut.server import Server
from mantlecut.storage import Storage


# ---------------------------------------------------------------------------
# HTTP 小客户端
# ---------------------------------------------------------------------------

class Http:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, path: str, data=None, *, token: str | None = None,
               expect: int | None = 200):
        headers = {}
        body = None
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(self.base_url + path, data=body, headers=headers,
                      method="POST" if body is not None else "GET")
        try:
            response = urlopen(req, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read().decode("utf-8")
            ctype = response.headers.get_content_type()
            parsed = json.loads(raw) if ctype == "application/json" and raw else raw
            if expect is not None and response.status != expect:
                raise RuntimeError(
                    f"{path} 期望 HTTP {expect}，实际 {response.status}：{raw[:400]}")
            return parsed

    def get(self, path: str, *, token=None, expect=200):
        return self.request(path, None, token=token, expect=expect)

    def post(self, path: str, data, *, token=None, expect=200):
        return self.request(path, data, token=token, expect=expect)


def lost_ack_receipt(base_url: str, path: str, token: str, payload: dict) -> None:
    """模拟“成功应答丢失”：发出完整回执请求后立即关闭套接字、不读取响应。

    mantlecut 在写 HTTP 响应之前就已提交回执事务（server._api 的事务上下文
    先退出提交），所以服务端记录真实落账；客户端只看到应答丢失。
    """
    parsed = urlparse(base_url)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sock = socket.create_connection((parsed.hostname, parsed.port), timeout=8)
    try:
        head = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            f"Authorization: Bearer {token}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        sock.sendall(head + body)
    finally:
        sock.close()


def wait_seat_applied(http: Http, release_id: int, node: str, seq: int,
                      deadline_s: float = 10.0) -> dict:
    """轮询控制面发布状态，直到指定席位出现该 seq 的持久 applied 记录。"""
    deadline = time.monotonic() + deadline_s
    last = None
    while time.monotonic() < deadline:
        status = http.get(f"/api/channels/{C.SLUG}/releases/{release_id}")
        seat = next(s for s in status["seats"] if s["node"] == node)
        last = seat
        if seat.get("applied_seq") == seq:
            return status
        time.sleep(0.05)
    raise RuntimeError(f"等待 {node} seq={seq} 持久回执超时，最后席位状态：{last}")


# ---------------------------------------------------------------------------
# 现场代理侧记录器
# ---------------------------------------------------------------------------

class SiteRecorder:
    def __init__(self, pack_dir: Path):
        self.pack_dir = Path(pack_dir)
        self.logs: dict[str, list[dict]] = {n["node"]: [] for n in C.NODES}
        self.baseline_offers: dict[str, dict] = {}

    def log(self, node: str, **record) -> None:
        self.logs[node].append(record)

    def save_artifact(self, offer: dict, *, phase: str, node: str,
                      dest_dir: Path | None = None) -> tuple[Path, bytes, str]:
        """保存代理收到的制品字节；返回(绝对路径, 字节, 相对包根路径)。"""
        raw = base64.b64decode(offer["body_b64"], validate=True)
        if C.sha256_bytes(raw) != offer["sha256"]:
            raise RuntimeError(f"代理侧核验失败：seq={offer['seq']} 摘要不一致")
        if dest_dir is None:
            folder = self.pack_dir / C.P_SITE / C.SITE_LOCAL_PACKAGES / phase
            rel_folder = Path(C.P_SITE) / C.SITE_LOCAL_PACKAGES / phase
        else:
            folder = Path(dest_dir)
            rel_folder = folder.relative_to(self.pack_dir)
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{node}-r{offer['release']}-seq{offer['seq']:04d}.bin"
        path = folder / name
        path.write_bytes(raw)
        return path, raw, str(rel_folder / name)

    def write_apply_record(self, node: str, offer: dict, applied_at_ms: int,
                           local_path: Path) -> Path:
        folder = self.pack_dir / C.P_SITE / C.SITE_AGENT_APPLY
        folder.mkdir(parents=True, exist_ok=True)
        record = {
            "record_kind": "agent-local-apply",
            "node": node,
            "seq": offer["seq"],
            "release": offer["release"],
            "revision": offer["revision"],
            "sha256": offer["sha256"],
            "applied_at_ms": applied_at_ms,
            "local_package": str(Path(C.P_SITE) / C.SITE_LOCAL_PACKAGES /
                                 Path(local_path).parent.name / Path(local_path).name),
            "agent_version": "ridge-agent-demo/1.4.0",
            "result": "applied",
            "note": "演示代理核验字节摘要后写入本机运行配置的应用记录",
        }
        path = folder / f"{node}-r{offer['release']}-seq{offer['seq']:04d}.json"
        C.dump_json(path, record)
        self.log(node, at_ms=applied_at_ms, actor=f"agent:{node}",
                 type="apply_committed", seq=offer["seq"],
                 release=offer["release"], sha256=offer["sha256"],
                 apply_record=str(Path(C.P_SITE) / C.SITE_AGENT_APPLY / path.name))
        return path

    def materialize(self, manifest_items: list[dict], submitted_at_ms: int) -> None:
        log_dir = self.pack_dir / C.P_SITE / C.SITE_LOGS
        log_dir.mkdir(parents=True, exist_ok=True)
        for node, records in self.logs.items():
            C.write_jsonl(log_dir / f"{node}.jsonl", records)
        manifest = {
            "document_kind": "site-installation-manifest",
            "schema": C.SCHEMA_VERSION,
            "round": C.ROUND,
            "site": {"party_id": "SITE", "name": C.PARTIES["site"]["name"],
                     "contact": C.PARTIES["site"]["signer"]},
            "submitted_at_ms": submitted_at_ms,
            "submitted_by": {"name": C.PARTIES["site"]["signer"],
                             "role": C.PARTIES["site"]["role"], "party": "site"},
            "channel_slug": C.SLUG,
            "claim_scope": "R056 候选发布（release=2）冻结席位 6 台的实际装机",
            "note": "本清单由现场站交来；平台侧仅持有仓库服务的领取/回执/撤回记录。"
                    "清单主张与平台记录逐项对账见 reconciliation/recompute_report.json。",
            "items": manifest_items,
        }
        C.dump_json(self.pack_dir / C.P_SITE / C.SITE_MANIFEST, manifest)


# ---------------------------------------------------------------------------
# 场景主体
# ---------------------------------------------------------------------------

@contextmanager
def serve_instance(state_path: Path, clock: C.DemoClock):
    storage = Storage(state_path, clock)
    server = Server(0, storage, ttl_ms=C.TTL_MS)
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                    daemon=True)
    worker.start()
    http = Http(f"http://127.0.0.1:{server.server_port}")
    try:
        yield storage, http, server.server_port
    finally:
        server.shutdown()
        worker.join(timeout=3)
        server.server_close()


def setup_identity_and_stable(storage: Storage, clock: C.DemoClock) -> None:
    """建通道、登记 6 个端（确定性演示密钥）、创建并封存稳态修订 S。"""
    clock.set(C.TIMELINE_MS["setup"])
    with storage.transaction(write=True) as (db, now):
        channels.create(db, now, C.SLUG, C.CHANNEL_TITLE)
        for member in C.NODES:
            subscribers.register(
                db, now, C.SLUG, member["node"], member["tags"], member["wire"],
                demo_key=C.demo_key(member["node"]))
        stable = revisions.create(db, now, C.SLUG, C.STABLE_TITLE,
                                  C.STABLE_BASE, C.STABLE_LAYERS)
        revisions.seal(db, now, C.SLUG, stable["id"], stable["generation"])


def agent_pull(http: Http, recorder: SiteRecorder, node: str, at_ms: int, *,
               phase: str, log_type: str = "pull_response",
               dest_dir: Path | None = None):
    offer = http.post(f"/agents/{C.SLUG}/{node}/pull", {},
                      token=C.demo_key(node))
    if offer.get("kind") == "idle":
        raise RuntimeError(f"{node} 在 {at_ms} 取件返回 idle：{offer}")
    recorder.log(node, at_ms=at_ms, actor=f"agent:{node}", type=log_type,
                 seq=offer["seq"], release=offer["release"],
                 revision=offer["revision"], expires_ms=offer["expires_ms"],
                 sha256=offer["sha256"], wire=C.NODE_BY_ID[node]["wire"])
    path, raw, rel_path = recorder.save_artifact(
        offer, phase=phase, node=node, dest_dir=dest_dir)
    recorder.log(node, at_ms=at_ms, actor=f"agent:{node}",
                 type="artifact_digest_verified", seq=offer["seq"],
                 sha256=offer["sha256"], bytes=len(raw), match=True)
    recorder.log(node, at_ms=at_ms, actor=f"agent:{node}",
                 type="local_package_saved", seq=offer["seq"],
                 path=rel_path, sha256=C.sha256_bytes(raw))
    return offer, path, raw, rel_path


def agent_receipt(http: Http, recorder: SiteRecorder, node: str, offer: dict,
                  at_ms: int, *, attempt: int, outcome: str,
                  response=None, error=None, extra=None) -> dict:
    record = {
        "at_ms": at_ms, "actor": f"agent:{node}", "type": "receipt_attempt",
        "attempt": attempt, "seq": offer["seq"], "sha256": offer["sha256"],
        "result": "applied", "outcome": outcome,
    }
    if error:
        record["error"] = error
    if response is not None:
        record["response"] = response
    if extra:
        record.update(extra)
    recorder.log(node, **record)
    return response


def run(pack_dir: Path, work_dir: Path) -> dict:
    pack_dir, work_dir = Path(pack_dir), Path(work_dir)
    (pack_dir / C.P_PLATFORM).mkdir(parents=True, exist_ok=True)
    (pack_dir / C.P_SITE).mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    state_path = work_dir / "state.sqlite3"
    clock = C.DemoClock(C.TIMELINE_MS["setup"])
    recorder = SiteRecorder(pack_dir)
    anchors: dict = {"timeline_ms": dict(C.TIMELINE_MS), "nodes": C.NODES}

    # 让 Handler 静默访问日志，保持构建输出干净。
    from mantlecut.server import Handler
    Handler.log_message = lambda *_args, **_kw: None

    with serve_instance(state_path, clock) as (storage, http, port):
        setup_identity_and_stable(storage, clock)

        # ---- 基线轮 R1：稳态 100% 领取+回执+扩大+切稳 --------------------
        clock.set(C.TIMELINE_MS["r1_start"])
        r1 = http.post(f"/api/channels/{C.SLUG}/releases",
                       {"revision": 1, "fraction": 100})
        assert r1["id"] == 1 and r1["stage"] == "trial" and len(r1["seats"]) == 6
        for i, member in enumerate(C.NODES):
            node = member["node"]
            pull_ms = C.TIMELINE_MS["base_pull_0"] + i * 4000
            recv_ms = C.TIMELINE_MS["base_receipt_0"] + i * 4000
            offer, path, _raw, _rel = agent_pull(
                http, recorder, node, pull_ms, phase="baseline",
                log_type="baseline_pull_response")
            recorder.baseline_offers[node] = offer
            clock.set(recv_ms)
            resp = http.post(f"/agents/{C.SLUG}/{node}/receipts", {
                "seq": offer["seq"], "sha256": offer["sha256"], "result": "applied"
            }, token=C.demo_key(node))
            assert resp["replayed"] is False and resp["received_ms"] == recv_ms
            agent_receipt(http, recorder, node, offer, recv_ms, attempt=1,
                          outcome="ok", response=resp)
        clock.set(C.TIMELINE_MS["r1_widen"])
        wide = http.post(f"/api/channels/{C.SLUG}/releases/1/widen", {})
        assert wide["stage"] == "wide"
        clock.set(C.TIMELINE_MS["r1_settle"])
        settled = http.post(f"/api/channels/{C.SLUG}/releases/1/settle", {})
        assert settled["stage"] == "stable" and settled["confirmed"] == 6

        # ---- 候选修订 C 封存 + R2 试发（100% 席位冻结） -------------------
        clock.set(C.TIMELINE_MS["candidate_draft"])
        candidate = http.post(f"/api/channels/{C.SLUG}/revisions", {
            "title": C.CANDIDATE_TITLE, "base": C.CANDIDATE_BASE,
            "layers": C.CANDIDATE_LAYERS})
        assert candidate["id"] == 2 and candidate["generation"] == 1
        clock.set(C.TIMELINE_MS["candidate_seal"])
        sealed = http.post(
            f"/api/channels/{C.SLUG}/revisions/2/seal",
            {"generation": candidate["generation"]})
        assert sealed["signature"]
        clock.set(C.TIMELINE_MS["r2_start"])
        r2 = http.post(f"/api/channels/{C.SLUG}/releases",
                       {"revision": 2, "fraction": 100})
        assert r2["id"] == 2 and len(r2["seats"]) == 6 and all(
            s["trial"] for s in r2["seats"])
        anchors["r2_seat_ranks"] = [
            {"node": s["node"], "rank": s["rank"], "trial": s["trial"]}
            for s in sorted(r2["seats"], key=lambda s: s["rank"])]

        # ---- 情形 1+常规：west-w1 候选确认（与稳态字节/摘要相同） ----------
        w1 = C.NODE_BY_ID["west-w1"]
        w1_offer, w1_path, _raw, _rel = agent_pull(
            http, recorder, "west-w1", C.TIMELINE_MS["w1_pull"], phase="r056")
        w1_apply = recorder.write_apply_record(
            "west-w1", w1_offer, C.TIMELINE_MS["w1_receipt"] - 500, w1_path)
        clock.set(C.TIMELINE_MS["w1_receipt"])
        w1_resp = http.post(f"/agents/{C.SLUG}/west-w1/receipts", {
            "seq": w1_offer["seq"], "sha256": w1_offer["sha256"],
            "result": "applied"}, token=C.demo_key("west-w1"))
        assert w1_resp["received_ms"] == C.TIMELINE_MS["w1_receipt"]
        agent_receipt(http, recorder, "west-w1", w1_offer,
                      C.TIMELINE_MS["w1_receipt"], attempt=1, outcome="ok",
                      response=w1_resp)

        # ---- 情形 2：west-w2 成功应答丢失 -> 幂等重送 -----------------------
        w2_offer, w2_path, _raw, _rel = agent_pull(
            http, recorder, "west-w2", C.TIMELINE_MS["w2_pull"], phase="r056")
        recorder.write_apply_record(
            "west-w2", w2_offer, C.TIMELINE_MS["w2_pull"] + 400, w2_path)
        clock.set(C.TIMELINE_MS["w2_receipt_lost_commit"])
        receipt_path = f"/agents/{C.SLUG}/west-w2/receipts"
        receipt_payload = {"seq": w2_offer["seq"], "sha256": w2_offer["sha256"],
                           "result": "applied"}
        lost_ack_receipt(http.base_url, receipt_path, C.demo_key("west-w2"),
                          receipt_payload)
        # 服务端已提交：控制面可观察到持久 applied_seq。
        wait_seat_applied(http, 2, "west-w2", w2_offer["seq"])
        agent_receipt(http, recorder, "west-w2", w2_offer,
                      C.TIMELINE_MS["w2_receipt_lost_commit"], attempt=1,
                      outcome="ack_lost_after_server_commit",
                      extra={"fault_injection": "demo:success-ack-response-discarded",
                             "request_delivered": True, "response_read": False,
                             "server_commit_observed": True})
        clock.set(C.TIMELINE_MS["w2_replay"])
        w2_replay = http.post(f"/agents/{C.SLUG}/west-w2/receipts", receipt_payload,
                              token=C.demo_key("west-w2"))
        assert w2_replay["replayed"] is True, w2_replay
        assert w2_replay["received_ms"] == C.TIMELINE_MS["w2_receipt_lost_commit"]
        agent_receipt(http, recorder, "west-w2", w2_offer,
                      C.TIMELINE_MS["w2_replay"], attempt=2,
                      outcome="ok_idempotent_replay", response=w2_replay,
                      extra={"replay_of_attempt": 1})

        # ---- 常规：north-n5 候选确认（候选包相对稳态有变化） ---------------
        n5_offer, n5_path, _raw, _rel = agent_pull(
            http, recorder, "north-n5", C.TIMELINE_MS["n5_pull"], phase="r056")
        recorder.write_apply_record(
            "north-n5", n5_offer, C.TIMELINE_MS["n5_receipt"] - 500, n5_path)
        clock.set(C.TIMELINE_MS["n5_receipt"])
        n5_resp = http.post(f"/agents/{C.SLUG}/north-n5/receipts", {
            "seq": n5_offer["seq"], "sha256": n5_offer["sha256"],
            "result": "applied"}, token=C.demo_key("north-n5"))
        agent_receipt(http, recorder, "north-n5", n5_offer,
                      C.TIMELINE_MS["n5_receipt"], attempt=1, outcome="ok",
                      response=n5_resp)

        # ---- 情形 3：north-n6 只有领取；现场自称已装、回执投递失败 ---------
        n6_offer, n6_path, _raw, _rel = agent_pull(
            http, recorder, "north-n6", C.TIMELINE_MS["n6_pull"], phase="r056")
        n6_apply_path = recorder.write_apply_record(
            "north-n6", n6_offer, C.TIMELINE_MS["n6_local_apply"], n6_path)
        agent_receipt(http, recorder, "north-n6", n6_offer,
                      C.TIMELINE_MS["n6_send_failed"], attempt=1,
                      outcome="network_unreachable",
                      error="demo:uplink-down: receipt request never reached "
                            "warehouse service",
                      extra={"request_delivered": False,
                             "site_claim": "installed_candidate_r056"})

        # ---- south-s4 候选确认（同样与稳态字节相同，代际 1） --------------
        s4_offer, s4_path, _raw, _rel = agent_pull(
            http, recorder, "south-s4", C.TIMELINE_MS["s4_pull"], phase="r056")
        recorder.write_apply_record(
            "south-s4", s4_offer, C.TIMELINE_MS["s4_receipt"] - 500, s4_path)
        clock.set(C.TIMELINE_MS["s4_receipt"])
        s4_resp = http.post(f"/agents/{C.SLUG}/south-s4/receipts", {
            "seq": s4_offer["seq"], "sha256": s4_offer["sha256"],
            "result": "applied"}, token=C.demo_key("south-s4"))
        agent_receipt(http, recorder, "south-s4", s4_offer,
                      C.TIMELINE_MS["s4_receipt"], attempt=1, outcome="ok",
                      response=s4_resp)

        # ---- 情形 4：south-s3 确认与撤回同一毫秒 --------------------------
        s3_offer, s3_path, _raw, _rel = agent_pull(
            http, recorder, "south-s3", C.TIMELINE_MS["s3_pull"], phase="r056")
        recorder.write_apply_record(
            "south-s3", s3_offer, C.TIMELINE_MS["s3_receipt_tie"] - 300, s3_path)
        clock.set(C.TIMELINE_MS["s3_receipt_tie"])  # 与撤回同一毫秒
        s3_resp = http.post(f"/agents/{C.SLUG}/south-s3/receipts", {
            "seq": s3_offer["seq"], "sha256": s3_offer["sha256"],
            "result": "applied"}, token=C.demo_key("south-s3"))
        assert s3_resp["received_ms"] == C.TIMELINE_MS["withdraw_tie"]
        agent_receipt(http, recorder, "south-s3", s3_offer,
                      C.TIMELINE_MS["s3_receipt_tie"], attempt=1, outcome="ok",
                      response=s3_resp)
        # 关键：不推进时钟，立即撤回 -> 撤回事件 at_ms 与 s3 确认完全相同。
        assert clock.now == C.TIMELINE_MS["withdraw_tie"]
        withdrawn = http.post(f"/api/channels/{C.SLUG}/releases/2/withdraw", {})
        assert withdrawn["stage"] == "withdrawn"
        anchors["withdraw_status"] = {
            "stage": withdrawn["stage"], "confirmed": withdrawn["confirmed"],
            "required": withdrawn["required"], "blockers": withdrawn["blockers"],
            "ended_ms": withdrawn["release"]["ended_ms"]
            if "release" in withdrawn else C.TIMELINE_MS["withdraw_tie"]}

        # ---- 阶段 A 证据导出（撤回切点状态） ------------------------------
        platform_dir = pack_dir / C.P_PLATFORM
        snap_a = platform_dir / C.PLATFORM_SQLITE
        snapshot_database(state_path, snap_a)
        export_a = export_platform(snap_a, platform_dir)
        cutoff_event = next(e for e in export_a["events"]
                            if e["kind"] == "release_withdrawn"
                            and e["detail"].get("release") == 2)
        tie_receipt_event = next(e for e in export_a["events"]
                                 if e["kind"] == "receipt_recorded"
                                 and e["detail"].get("seq") == s3_offer["seq"])
        anchors["cutoff_event_id"] = cutoff_event["id"]
        anchors["tie_receipt_event_id"] = tie_receipt_event["id"]
        anchors["tie_same_at_ms"] = (
            cutoff_event["at_ms"] == tie_receipt_event["at_ms"]
            == C.TIMELINE_MS["withdraw_tie"])
        assert tie_receipt_event["id"] < cutoff_event["id"]

        # ---- 现场装机清单（6 台均主张 R056 候选已装） ---------------------
        r2_offers_by_node = {
            "west-w1": w1_offer, "west-w2": w2_offer, "south-s3": s3_offer,
            "south-s4": s4_offer, "north-n5": n5_offer, "north-n6": n6_offer}
        apply_times = {
            "west-w1": C.TIMELINE_MS["w1_receipt"] - 500,
            "west-w2": C.TIMELINE_MS["w2_pull"] + 400,
            "south-s3": C.TIMELINE_MS["s3_receipt_tie"] - 300,
            "south-s4": C.TIMELINE_MS["s4_receipt"] - 500,
            "north-n5": C.TIMELINE_MS["n5_receipt"] - 500,
            "north-n6": C.TIMELINE_MS["n6_local_apply"],
        }
        manifest_items = []
        for member in C.NODES:
            node = member["node"]
            offer = r2_offers_by_node[node]
            manifest_items.append({
                "machine_id": f"M-{node}",
                "node": node,
                "machine": member["machine"],
                "site": member["site"],
                "tags": member["tags"],
                "wire": member["wire"],
                "claimed_round": C.ROUND,
                "claimed_target": "candidate",
                "claimed_release": 2,
                "claimed_revision": 2,
                "claimed_revision_title": C.CANDIDATE_TITLE,
                "claimed_sha256": offer["sha256"],
                "claimed_offer_seq": offer["seq"],
                "installed_at_ms": apply_times[node],
                "install_method": "agent-apply",
                "agent_version": "ridge-agent-demo/1.4.0",
                "claim": "installed",
                "local_evidence": {
                    "apply_record": f"{C.P_SITE}/{C.SITE_AGENT_APPLY}/"
                                    f"{node}-r2-seq{offer['seq']:04d}.json",
                    "agent_log": f"{C.P_SITE}/{C.SITE_LOGS}/{node}.jsonl",
                    "local_package": f"{C.P_SITE}/{C.SITE_LOCAL_PACKAGES}/r056/"
                                     f"{node}-r2-seq{offer['seq']:04d}.bin",
                },
                "field_note": member["role_cn"],
            })
        recorder.materialize(manifest_items, C.TIMELINE_MS["manifest_submitted"])

        # ---- 阶段 B：站点补证移交 + 撤回后稳态补发核对（LOT-2 素材） ------
        add_dir = pack_dir / C.P_ADDENDUM
        sup_dir = add_dir / "site_supplement_n6"
        sup_dir.mkdir(parents=True, exist_ok=True)
        supplement = {
            "record_kind": "site-evidence-supplement",
            "dispute_id": "D-01",
            "round": C.ROUND,
            "node": "north-n6",
            "submitted_at_ms": C.TIMELINE_MS["supplement_handoff"],
            "submitted_by": C.PARTIES["site"],
            "claim": "现场于 1760000127500 已应用 R056 候选字节"
                     "（seq=10，sha256 与领取件一致），回执因现场上行中断未达平台。",
            "supplied_records": [
                {"kind": "agent-local-apply",
                 "path": f"{C.P_SITE}/{C.SITE_AGENT_APPLY}/north-n6-r2-seq0010.json"},
                {"kind": "agent-log-excerpt",
                 "path": f"{C.P_SITE}/{C.SITE_LOGS}/north-n6.jsonl"},
                {"kind": "local-package-bytes",
                 "path": f"{C.P_SITE}/{C.SITE_LOCAL_PACKAGES}/r056/"
                         "north-n6-r2-seq0010.bin"},
            ],
            "request_to_platform": [
                "核对 seq=10 领取件与撤回事件的持久序号关系；",
                "按撤回流程向北 6 重发当前稳态领取件，供代理核对并应用；",
                "说明旧候选领取件依服务契约不能补录新回执。",
            ],
        }
        C.dump_json(sup_dir / "supplement_record.json", supplement)
        # 把 n6 候选应用记录与失败日志摘录复制进补证目录，使补证包自足。
        shutil.copy2(pack_dir / C.P_SITE / C.SITE_AGENT_APPLY
                     / "north-n6-r2-seq0010.json",
                     sup_dir / "n6_local_apply_seq0010.json")
        n6_records = recorder.logs["north-n6"]
        C.write_jsonl(sup_dir / "n6_agent_log_excerpt.jsonl",
                      [r for r in n6_records
                       if r.get("type") in ("pull_response",
                                            "artifact_digest_verified",
                                            "apply_committed", "receipt_attempt")])

        clock.set(C.TIMELINE_MS["post_n6_pull"])
        add_pkg_dir = sup_dir / "local_packages"
        add_pkg_dir.mkdir(parents=True, exist_ok=True)
        post_offer, _post_path, post_raw, post_rel = agent_pull(
            http, recorder, "north-n6", C.TIMELINE_MS["post_n6_pull"],
            phase="addendum", log_type="post_withdrawal_steady_pull",
            dest_dir=add_pkg_dir)
        # 统一补证目录内的文件名（与 LOT-2 证据引用一致）。
        add_bin = add_pkg_dir / f"north-n6-steady-seq{post_offer['seq']:04d}.bin"
        expected_name = f"north-n6-r1-seq{post_offer['seq']:04d}.bin"
        auto_path = add_pkg_dir / expected_name
        if auto_path != add_bin:
            auto_path.rename(add_bin)
        assert post_offer["release"] == 1, post_offer
        assert post_offer["sha256"] == recorder.baseline_offers["north-n6"]["sha256"]
        post_apply = {
            "record_kind": "agent-local-apply", "node": "north-n6",
            "seq": post_offer["seq"], "release": 1, "revision": 1,
            "sha256": post_offer["sha256"],
            "applied_at_ms": C.TIMELINE_MS["post_n6_receipt"] - 400,
            "local_package": f"{C.P_ADDENDUM}/site_supplement_n6/local_packages/"
                             f"{add_bin.name}",
            "agent_version": "ridge-agent-demo/1.4.0", "result": "applied",
            "note": "撤回后按平台重发的稳态包重新核对并应用",
        }
        C.dump_json(sup_dir / f"n6_steady_apply_seq{post_offer['seq']:04d}.json",
                    post_apply)
        clock.set(C.TIMELINE_MS["post_n6_receipt"])
        post_resp = http.post(f"/agents/{C.SLUG}/north-n6/receipts", {
            "seq": post_offer["seq"], "sha256": post_offer["sha256"],
            "result": "applied"}, token=C.demo_key("north-n6"))
        assert post_resp["replayed"] is False
        assert post_resp["received_ms"] == C.TIMELINE_MS["post_n6_receipt"]
        C.write_jsonl(sup_dir / "n6_addendum_agent_log.jsonl", [
            {"at_ms": C.TIMELINE_MS["post_n6_pull"], "type": "post_withdrawal_pull",
             "seq": post_offer["seq"], "release": 1, "sha256": post_offer["sha256"]},
            {"at_ms": C.TIMELINE_MS["post_n6_receipt"], "type": "receipt_attempt",
             "seq": post_offer["seq"], "outcome": "ok", "response": post_resp},
        ])
        anchors["post_n6_steady_offer_seq"] = post_offer["seq"]
        anchors["post_n6_steady_receipt_ms"] = C.TIMELINE_MS["post_n6_receipt"]

        # 阶段 B 完整导出（补签后的平台状态）。
        snap_b = add_dir / C.PLATFORM_SQLITE.replace(".sqlite3",
                                                    "_post_addendum.sqlite3")
        snapshot_database(state_path, snap_b)
        export_b = export_platform(snap_b, add_dir,
                                   export_name="platform_export_post.json")
        post_cutoff_events = [e["id"] for e in export_b["events"]
                              if e["id"] > anchors["cutoff_event_id"]]
        anchors["post_cutoff_event_ids"] = post_cutoff_events

    build_info = {
        "build_kind": "r056-demo-scenario",
        "schema": C.SCHEMA_VERSION,
        "round": C.ROUND,
        "slug": C.SLUG,
        "channel_title": C.CHANNEL_TITLE,
        "python": sys.version.split()[0],
        "clock": "fixed DemoClock (ms)",
        "ttl_ms": C.TTL_MS,
        "timeline_ms": C.TIMELINE_MS,
        "nodes": C.NODES,
        "stable_revision": {"id": 1, "title": C.STABLE_TITLE,
                            "base": C.STABLE_BASE, "layers": C.STABLE_LAYERS},
        "candidate_revision": {"id": 2, "title": C.CANDIDATE_TITLE,
                               "base": C.CANDIDATE_BASE, "layers": C.CANDIDATE_LAYERS},
        "anchors": anchors,
        "demo_credentials_note": "领取密钥为 r056-demo-key-<node>，仅用于本机回环演示；"
                                "平台导出只含 key_sha256。",
    }
    C.dump_json(pack_dir / C.BUILD_INFO, build_info)
    return build_info
