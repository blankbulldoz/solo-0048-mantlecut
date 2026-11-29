"""在独立的临时 HTTP 实例复走配置分发。"""

import argparse
import base64
import hashlib
import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from mantlecut.seed import DEFAULT_CONFIG, NODES, SLUG, key, seed
from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

LINE = "/api/channels/" + SLUG
LEGACY = "agate-west"
MODERN = "fir-remote"


class DemoTime:
    now = 1760000000000

    def __call__(self):
        return self.now


class Demo:
    def __init__(self, url, demo_time):
        self.url = url
        self.demo_time = demo_time

    def request(self, path, data=None, *, token=None, status=200):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        body = None
        if isinstance(data, dict):
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif data is not None:
            body = data.encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            response = urlopen(Request(self.url + path, data=body, headers=headers), timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            content = response.read().decode("utf-8")
            allowed = status if isinstance(status, (tuple, list, set)) else (status,)
            if response.status not in allowed:
                raise RuntimeError(f"{path} 应返回 {status}，实际 {response.status} {content[:160]}")
            return json.loads(content) if response.headers.get_content_type() == "application/json" else content

    def draft(self, *, base=None, layers=None, source=None):
        data = {"title": "走查用配置", "source_id": source} if source else {
            "title": "走查用配置", "base": base or DEFAULT_CONFIG, "layers": layers or [],
        }
        return self.request(LINE + "/revisions", data)

    def seal(self, revision, status=200):
        return self.request(f"{LINE}/revisions/{revision['id']}/seal", {"generation": revision["generation"]}, status=status)

    def start(self, revision, fraction=100, status=200):
        return self.request(LINE + "/releases", {"revision": revision, "fraction": fraction}, status=status)

    def advance(self, release, action, status=200):
        return self.request(f"{LINE}/releases/{release}/{action}", {}, status=status)

    def pull(self, node, *, token=None, status=200):
        return self.request(f"/agents/{SLUG}/{node}/pull", {}, token=token or key(node), status=status)

    def receipt(self, node, offer, result="applied", *, reason=None, token=None, status=200):
        return self.request(f"/agents/{SLUG}/{node}/receipts", {
            "seq": offer["seq"], "sha256": offer["sha256"], "result": result, "reason": reason,
        }, token=token or key(node), status=status)

    def status(self, release=2):
        return self.request(f"{LINE}/releases/{release}")


@contextmanager
def serve(path, demo_time, *, initialize=True):
    storage = Storage(path, demo_time)
    if initialize:
        seed(storage)
    with Server(0, storage, ttl_ms=1000) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            yield Demo(f"http://127.0.0.1:{server.server_port}", demo_time)
        finally:
            server.shutdown()
            worker.join(timeout=2)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def payload(offer):
    raw = base64.b64decode(offer["body_b64"], validate=True)
    require(hashlib.sha256(raw).hexdigest() == offer["sha256"], "制品摘要应与收到的 UTF-8 字节一致")
    return json.loads(raw)


def complete(demo, release):
    """无维护场景：试发席位先回执；维护端缺席用授权扩大；恢复后凭真实回执切稳。"""
    board = demo.status(release)
    for seat in board["seats"]:
        if seat["trial"] and not seat["applied_seq"]:
            apply_seat(demo, seat["node"])
    board = demo.status(release)
    for seat in board["seats"]:
        if not seat["trial"] and seat["applied_seq"] is None:
            grant_waiver(demo, release, seat["node"], reason="走查默认维护授权")
    wide = demo.advance(release, "widen")
    for seat in wide["seats"]:
        if not seat["applied_seq"]:
            apply_seat(demo, seat["node"])
    return demo.advance(release, "settle")


def apply_seat(demo, node):
    offer = demo.pull(node)
    if offer.get("kind") != "offer":
        return offer
    return demo.receipt(node, offer)


def grant_waiver(demo, release, node, *, granted_by="值班主管", reason="计划内机房维护", expires_ms=None, status=200, line=LINE):
    body = {"node": node, "granted_by": granted_by, "reason": reason, "expires_ms": expires_ms}
    return demo.request(f"{line}/releases/{release}/waivers", body, status=status)


def revoke_waiver(demo, release, waiver, reason, status=200, line=LINE):
    return demo.request(f"{line}/releases/{release}/waivers/{waiver}/revoke", {"reason": reason}, status=status)


def apply_seat_with(demo, line, node, token):
    offer = demo.request(f"/agents/{line.rsplit('/', 1)[-1]}/{node}/pull", {}, token=token)
    if offer.get("kind") != "offer":
        return offer
    return demo.request(
        f"/agents/{line.rsplit('/', 1)[-1]}/{node}/receipts",
        {"seq": offer["seq"], "sha256": offer["sha256"], "result": "applied", "reason": None},
        token=token,
    )


def agent_enroll(demo):
    registered = demo.request(LINE + "/subscribers", {"node": "late-east", "wire": 2, "tags": {"site": "east"}})
    offer = demo.pull("late-east", token=registered["key"])
    require(offer["release"] == 1, "在途期间登记的端应先取稳态")
    result = demo.request(LINE + "/subscribers", {"node": "legacy-north", "wire": 1, "tags": {"site": "north"}}, status=409)
    require(result["error"] == "subscriber_incompatible", "晚登记端须兼容未来稳态")
    overview = demo.request(LINE)
    require(all("key" not in item and "key_sha256" not in item for item in overview["subscribers"]), "密钥应只在登记时显示")


def draft_edit(demo):
    clone = demo.draft(source=1)
    proposed = dict(clone["base"], burst=30)
    path = f"{LINE}/revisions/{clone['id']}/edit"
    body = {"title": "缩短等待", "base": proposed, "layers": clone["layers"], "generation": clone["generation"]}
    revised = demo.request(path, body)
    stale = demo.request(path, body, status=409)
    require(revised["generation"] == 2 and revised["source_id"] == 1 and stale["error"] == "stale_generation", "代数及来源应持久保留")
    require(demo.request(f"{LINE}/revisions/1")["base"]["burst"] == 24, "复制编辑不得更改来源")


def layered_preview(demo):
    base = dict(DEFAULT_CONFIG, compression="gzip")
    layers = [
        {"id": "edge-clear", "priority": 20, "when": {"tier": "edge"}, "patch": {"compression": None}},
        {"id": "west-window", "priority": 10, "when": {"site": "west"}, "patch": {"flush_ms": 12000}},
        {"id": "west-restore", "priority": 30, "when": {"site": "west"}, "patch": {"compression": "gzip"}},
    ]
    revision = demo.draft(base=base, layers=layers)
    path = f"{LINE}/revisions/{revision['id']}/preview?node="
    old, modern, north = (demo.request(path + node) for node in (LEGACY, MODERN, "reed-aux"))
    require(old["matched"] == ["west-window", "edge-clear", "west-restore"] and not old["compatible"], "后续命中会恢复压缩")
    require(modern["effective"]["flush_ms"] == 12000 and modern["compatible"], "代际 2 应保留有效值")
    require(north["effective"]["compression"] == "off", "没有恢复层时应采用关闭语义")


def seal_check(demo):
    incompatible = demo.draft(base=dict(DEFAULT_CONFIG, poll_ms=1500, flush_ms=6000))
    report = demo.request(f"{LINE}/revisions/{incompatible['id']}/preflight")
    require({f["node"] for f in report["failures"]} == {LEGACY, "moraine-hub"}, "精度拒绝范围应匹配实际旧端")
    require(demo.seal(incompatible, 409)["error"] == "compatibility_blocked", "旧代际不允许近似转换")
    sealed = demo.seal(demo.draft())
    path = f"{LINE}/revisions/{sealed['id']}/edit"
    immutable = demo.request(path, {}, status=409)
    require(bool(sealed["signature"]) and immutable["error"] == "sealed_revision", "封存不可原位修改")


def trial_roster(demo):
    demo.advance(2, "withdraw")
    draft = demo.draft()
    require(demo.start(draft["id"], status=409)["error"] == "draft_not_sealed", "草稿不可直接发布")
    trial = demo.start(demo.seal(draft)["id"], 25)
    require(len(trial["seats"]) == 5 and trial["required"] == 2, "试发席位向上取整")
    require(demo.start(1, status=409)["error"] == "release_in_progress", "同线不得同时发布")
    chosen = [seat["node"] for seat in trial["seats"] if seat["trial"]]
    require(chosen == sorted(NODES, key=lambda node: hashlib.sha256(f"{SLUG}/{trial['id']}/{node}".encode()).digest())[:2], "试发席位应可复算")


def wire_pull(demo):
    demo.advance(2, "withdraw")
    for node, interval in ((LEGACY, "poll_s"), (MODERN, "poll_ms")):
        release = demo.start(1, 100) if node == LEGACY else demo.request(LINE)["active"]
        item = demo.pull(node)
        require(item["release"] == release["id"] and interval in payload(item), "同稿须按协议代际下发")
        require(demo.pull(node) == item, "同目标且未过期的领取件应重送")
    require(demo.pull(LEGACY, token="wrong", status=401)["error"] == "invalid_key", "订阅端凭据应绑定身份")


def pause_resume(demo):
    node = demo.status()["blockers"][0]
    offer = demo.pull(node)
    path = f"{LINE}/subscribers/{node}/pause"
    demo.request(path, {"paused": True})
    require(demo.pull(node)["reason"] == "paused", "暂停端不可取件")
    require(demo.receipt(node, offer, status=409)["error"] == "paused_subscriber", "暂停端不可提交新回执")
    require(node in demo.status()["blockers"], "暂停不重写试发冻结名单")
    demo.request(path, {"paused": False})
    require(demo.pull(node)["seq"] > offer["seq"], "恢复后旧领取件不得复活")


def signed_receipt(demo):
    node = demo.status()["blockers"][0]
    offer = demo.pull(node)
    altered = dict(offer, sha256="0" * 64)
    require(demo.receipt(node, altered, status=409)["error"] == "digest_mismatch", "不匹配的字节摘要不得落账")
    first = demo.receipt(node, offer)
    replay = demo.receipt(node, offer)
    require(not first["replayed"] and replay["replayed"] and replay["received_ms"] == first["received_ms"], "重送不应改写回执")
    require(demo.receipt(node, offer, "rejected", reason="执行拒绝", status=409)["error"] == "receipt_conflict", "重送不得改写终态")


def widen_and_settle(demo):
    require(demo.advance(2, "widen", 409)["error"] == "receipts_pending", "试发未确认应阻挡扩大")
    result = complete(demo, 2)
    require(result["stage"] == "stable" and result["confirmed"] == 5, "全体席位确认后才切稳")
    require(demo.request(LINE)["channel"]["stable_release"] == 2, "新稳态应与发布终态一致")


def withdraw(demo):
    node = demo.status()["blockers"][0]
    in_flight = demo.pull(node)
    require(demo.advance(2, "withdraw")["stage"] == "withdrawn", "发布应结束")
    require(demo.receipt(node, in_flight, status=409)["error"] == "superseded_offer", "撤回后不可确认旧目的")
    restored = demo.pull(node)
    require(restored["release"] == 1 and restored["seq"] > in_flight["seq"], "曾领取过候选的端须重领稳态")
    demo.receipt(node, restored)
    require(demo.pull(node)["reason"] == "current", "稳态确认后不再重复发件")


def expire_and_reject(demo):
    node = demo.status()["blockers"][0]
    first = demo.pull(node)
    demo.demo_time.now = first["expires_ms"]
    require(demo.receipt(node, first, status=409)["error"] == "offer_expired", "到期点即不可提交")
    second = demo.pull(node)
    require(second["seq"] > first["seq"], "到期后需要新领取件")
    demo.receipt(node, second, "rejected", reason="端侧队列正在排空")
    require(demo.pull(node)["reason"] == "rejected", "当前目标的拒绝是终局")
    require(demo.advance(2, "widen", 409)["error"] == "receipts_pending", "拒绝不计入放量门槛")


def concurrent_receipt(demo):
    node = demo.status()["blockers"][0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(demo.pull, (node, node))
        require(first == second, "同端并发领取应得到同一个领取件")
        statuses = list(pool.map(lambda offer: demo.receipt(node, offer)["replayed"], (first, second)))
    require(sorted(statuses) == [False, True], "并发回执只应有一笔真正写入")


def audit_cursor(demo):
    for _ in range(10):
        demo.draft(source=1)
    first = demo.request(LINE + "/events")
    demo.draft(source=1)
    second = demo.request(LINE + f"/events?before={first['next_before']}")
    require(len(first["events"]) == 32 and bool(second["events"]), "审计应使用有界的持久游标")
    require(max(e["id"] for e in second["events"]) < min(e["id"] for e in first["events"]), "追加事件不应漂移旧页")
    entry = demo.request(f"{LINE}/subscribers/{LEGACY}")
    require("subscriber" in entry and "offers" in entry and "target" in entry, "端视图应关联期望目标和历史证据")


def html_console(demo):
    page = demo.request(f"/lines/{SLUG}")
    token = re.search(r'name="_token" value="([a-f0-9]+)"', page)[1]
    form = {"title": "来自网页的草稿", "base": json.dumps(DEFAULT_CONFIG), "layers": "[]", "_token": token}
    route = f"/lines/{SLUG}/revisions"
    demo.request(route, urlencode(dict(form, _token="old")), status=403)
    rendered = demo.request(route, urlencode(form))
    require("来自网页的草稿" in rendered and "协议预检" in rendered and "更新草稿" in rendered, "网页应写入真实草稿并跳转到结果")
    release = demo.request(f"/lines/{SLUG}/releases/2")
    require("冻结席位" in release and "撤回发布" in release, "网页应反映实际发布阶段")


def reopen(path, demo_time):
    with serve(path, demo_time) as demo:
        node = demo.status()["blockers"][0]
        offer = demo.pull(node)
    with serve(path, demo_time, initialize=False) as demo:
        require(demo.pull(node) == offer, "重开后仍应取到原领取件")
        require(demo.receipt(node, offer)["replayed"] is False, "重开后应可完成在途回执")
        require(demo.status()["confirmed"] == 2, "发布门槛应从持久回执恢复")


def maintenance_waiver(demo):
    """同一站点一台关键端、两台维护端：授权过期/撤销可见，扩大留证，切稳只认真回执。"""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    site = "maintainville"
    line = f"/api/channels/{site}"
    key_node, maint_a, maint_b = f"{site}-key", f"{site}-maint-a", f"{site}-maint-b"
    nodes = [key_node, maint_a, maint_b]

    demo.request("/api/channels", {"slug": site, "title": "维护授权演练线"})
    keys = {}
    for node in nodes:
        keys[node] = demo.request(
            f"{line}/subscribers", {"node": node, "wire": 2, "tags": {"site": site}}
        )["key"]

    # 先建立稳态，随后开新一轮 33% 试发：恰好 1 个试发（关键）席位。
    first = demo.request(f"{line}/revisions", {"title": "维护线稳态", "base": DEFAULT_CONFIG, "layers": []})
    demo.request(f"{line}/revisions/{first['id']}/seal", {"generation": first["generation"]})
    stable = demo.request(f"{line}/releases", {"revision": first["id"], "fraction": 100})
    for node in nodes:
        apply_seat_with(demo, line, node, keys[node])
    advance_line(demo, line, stable['id'], 'widen')
    advance_line(demo, line, stable['id'], 'settle')

    second = demo.request(f"{line}/revisions", {"title": "维护线候选", "base": DEFAULT_CONFIG, "layers": []})
    demo.request(f"{line}/revisions/{second['id']}/seal", {"generation": second["generation"]})
    release = demo.request(f"{line}/releases", {"revision": second["id"], "fraction": 33})
    require(release["required"] == 1 and sum(1 for s in release["seats"] if s["trial"]) == 1,
            "33% 试发在三端中应冻结一个关键席位")
    trial_node = next(s["node"] for s in release["seats"] if s["trial"])
    maintained = [node for node in nodes if node != trial_node]
    require(len(maintained) == 2, "演练须保留同站点两台维护端")

    # 关键端没有真实回执时，任何授权都不能放行扩大。
    blocked = advance_line(demo, line, release['id'], 'widen', status=409)
    require(blocked["error"] == "receipts_pending", "关键试发端缺回执时扩大必须被挡")
    apply_seat_with(demo, line, trial_node, keys[trial_node])
    board = demo.request(f"{line}/releases/{release['id']}")
    require(board["blockers"] == [] and sorted(board["widen_pending"]) == sorted(maintained),
            "试发门槛满足后，维护端仍属于扩大待确认集合")

    # 试发席位不能被授权覆盖；维护端缺席才允许登记授权。
    refused = grant_waiver(demo, release["id"], trial_node, status=409, line=line)
    require(refused["error"] == "waiver_trial_seat", "关键端的真实确认不能被授权替代")
    stranger = grant_waiver(demo, release["id"], "not-a-seat", status=409, line=line)
    require(stranger["error"] == "not_a_seat", "授权只能发给本轮冻结席位")

    waiver_a = grant_waiver(demo, release["id"], maintained[0], granted_by="主管·林",
                            reason="A 机房计划内维护", expires_ms=demo.demo_time.now + 10_000, line=line)
    waiver_b = grant_waiver(demo, release["id"], maintained[1], granted_by="主管·林",
                            reason="B 机房计划内维护", line=line)
    listing = {item["node"]: item for item in demo.request(f"{line}/releases/{release['id']}")["seats"]}
    require(set(listing) == set(nodes), "发布状态应只暴露本轮冻结的三个席位")
    waivers = demo.request(f"{line}/releases/{release['id']}").get("widen_evidence")
    require(waivers is None, "扩大前不存在已消费授权证据")

    # 过期的授权必须被识别，且不能放行扩大。
    demo.demo_time.now += 10_000
    expired_page = demo.request(f"/lines/{site}/releases/{release['id']}")
    require("已过期" in expired_page and waiver_a["reason"] in expired_page,
            "接班人应在发布页看出哪条授权已过期")
    expired_gate = advance_line(demo, line, release['id'], 'widen', status=409)
    require(expired_gate["error"] == "waiver_unavailable" and maintained[0] in expired_gate["message"],
            "过期授权不能覆盖缺席席位")

    # 撤销与扩大并发：两者争用同一授权，持久事务必须只留下一种终局。
    fresh_a = grant_waiver(demo, release["id"], maintained[0], granted_by="值班员·周",
                           reason="A 维护延期，重新授权", line=line)
    barrier = threading.Barrier(2)

    def revoke_then_release():
        barrier.wait()
        return revoke_waiver(demo, release["id"], fresh_a["id"], "维护取消，立即回岗",
                             line=line, status=(200, 409))

    def widen_then_release():
        barrier.wait()
        return advance_line(demo, line, release['id'], 'widen', status=(200, 409))

    with ThreadPoolExecutor(max_workers=2) as pool:
        revoke_reply, widen_reply = list(pool.map(lambda fn: fn(), (revoke_then_release, widen_then_release)))
    board = demo.request(f"{line}/releases/{release['id']}")

    if board["stage"] == "trial":
        # 撤销先落库：授权留下撤销终态，扩大必须被挡。
        require(revoke_reply.get("state") == "revoked", "主管撤销应留下撤销终态")
        require(widen_reply["error"] == "waiver_unavailable", "授权已撤销时扩大必须被挡")
        page = demo.request(f"/lines/{site}/releases/{release['id']}")
        require("已撤销" in page and "维护取消，立即回岗" in page, "发布页应展示撤销状态和原因")
        expected_a = grant_waiver(demo, release["id"], maintained[0], granted_by="主管·林",
                                  reason="A 维护窗口确认", line=line)
        wide = advance_line(demo, line, release['id'], 'widen')
        expected_revokes = 1
    else:
        # 扩大先落库：授权已被消费，随后的撤销必须被拒。
        require(widen_reply["stage"] == "wide", "扩大先成功时应进入全量验证")
        require(revoke_reply["error"] == "waiver_not_active", "已消费授权不可再撤销")
        wide = widen_reply
        expected_a = fresh_a
        expected_revokes = 0

    # 扩大原子消费两条授权，并记下用了谁的授权。
    require(wide["stage"] == "wide", "两台维护端均持有效授权时扩大应成功")
    evidence = wide["widen_evidence"]
    by_node = {item["node"]: item for item in evidence}
    require(set(by_node) == set(maintained), "扩大证据应逐台缺席机器列出")
    require(by_node[maintained[0]]["waiver"] == expected_a["id"]
            and by_node[maintained[0]]["granted_by"] == expected_a["granted_by"],
            "扩大证据须说明每个缺席端究竟用了谁的哪条授权")
    require(by_node[maintained[1]]["waiver"] == waiver_b["id"], "未重发的 B 端应消费原授权")
    status = demo.request(f"{line}/releases/{release['id']}")
    require(status["waiver_nodes"] == [] and status["widen_blocked"] == status["blockers"],
            "扩大后授权不再计入有效门槛")
    page = demo.request(f"/lines/{site}/releases/{release['id']}")
    require("已用于扩大" in page and "主管·林" in page and "值班员·周" in page,
            "发布页应同时保留已消费、已撤销与已过期授权的来龙去脉")

    # 授权不能代替切稳：维护端陆续恢复并提交真实回执后才允许切稳。
    settle_blocked = advance_line(demo, line, release['id'], 'settle', status=409)
    require(settle_blocked["error"] == "receipts_pending"
            and set(settle_blocked["message"].split("：", 1)[1].split("、")) == set(maintained),
            "切稳仍要求全部冻结席位的真实应用回执")
    apply_seat_with(demo, line, maintained[0], keys[maintained[0]])
    still = advance_line(demo, line, release['id'], 'settle', status=409)
    require(maintained[1] in still["message"], "只有一台维护端恢复时切稳仍被挡")
    apply_seat_with(demo, line, maintained[1], keys[maintained[1]])
    stable_release = advance_line(demo, line, release['id'], 'settle')
    require(stable_release["stage"] == "stable" and stable_release["confirmed"] == 3,
            "三端真实回执齐备后才能切稳")
    require(demo.request(line)["channel"]["stable_release"] == release["id"], "稳态应指向本轮发布")

    # 扩大看授权证据、切稳看回执证据：审计事件把两类事实分开记录（翻页汇总）。
    kinds = []
    cursor = 2**63 - 1
    while True:
        event_page = demo.request(f"{line}/events?before={cursor}")
        kinds.extend(event["kind"] for event in event_page["events"])
        cursor = event_page["next_before"]
        if cursor is None:
            break
    require(kinds.count("waiver_granted") in (3, 4) and kinds.count("waiver_revoked") == expected_revokes
            and kinds.count("waiver_consumed") == 2, "授权的签发、撤销与消费均须可沿事件号追查")
    require(kinds.count("receipt_recorded") >= 3 and "release_stable" in kinds,
            "切稳证据仍是持久的应用回执而不是授权")


def advance_line(demo, line, release, action, status=200):
    return demo.request(f"{line}/releases/{release}/{action}", {}, status=status)


SCENARIOS = {
    "agent-enroll": agent_enroll, "draft-edit": draft_edit, "layered-preview": layered_preview, "seal-check": seal_check,
    "trial-roster": trial_roster, "wire-pull": wire_pull, "pause-resume": pause_resume, "signed-receipt": signed_receipt,
    "widen-settle": widen_and_settle, "withdraw": withdraw, "expire-reject": expire_and_reject,
    "concurrent-receipt": concurrent_receipt, "audit-cursor": audit_cursor, "html-console": html_console, "reopen": reopen,
    "maintenance-waiver": maintenance_waiver,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", choices=SCENARIOS)
    args = parser.parse_args()
    Handler.log_message = lambda *_: None
    for name in (args.scenario,) if args.scenario else SCENARIOS:
        with tempfile.TemporaryDirectory(prefix="mantlecut-") as directory:
            state = Path(directory) / "state.sqlite3"
            demo_time = DemoTime()
            if name == "reopen":
                reopen(state, demo_time)
            else:
                with serve(state, demo_time) as demo:
                    SCENARIOS[name](demo)
            print(f"{name}: 通过")


if __name__ == "__main__":
    main()
