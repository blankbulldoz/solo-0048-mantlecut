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
            if response.status != status:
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

    def batch(self, node, items, *, token=None, status=200):
        return self.request(f"/agents/{SLUG}/{node}/receipts/batch", {"items": items},
                            token=token or key(node), status=status)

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
    trial = demo.status(release)
    for seat in trial["seats"]:
        if seat["trial"] and not seat["applied_seq"]:
            node = seat["node"]
            demo.receipt(node, demo.pull(node))
    wide = demo.advance(release, "widen")
    for seat in wide["seats"]:
        if not seat["applied_seq"]:
            node = seat["node"]
            demo.receipt(node, demo.pull(node))
    return demo.advance(release, "settle")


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


def _audit_events(demo):
    events = []
    before = None
    while True:
        page = demo.request(LINE + "/events" + (f"?before={before}" if before else ""))
        events.extend(page["events"])
        if page["next_before"] is None:
            return events
        before = page["next_before"]


def _receipt_events(events, seq):
    return [event for event in events
            if event["kind"] == "receipt_recorded" and event["detail"].get("seq") == seq]


def batch_receipts(demo):
    node = demo.status()["blockers"][0]
    # 先制造一笔跨期的旧领取件，再取当前有效的新件
    stale = demo.pull(node)
    demo.demo_time.now = stale["expires_ms"]
    fresh = demo.pull(node)
    require(fresh["seq"] > stale["seq"], "过期后应换发新领取件")
    demo.demo_time.now = fresh["expires_ms"] - 1

    mixed = [
        dict(seq=stale["seq"], sha256=stale["sha256"], result="applied", reason=None),  # 过期：必须重取
        dict(seq=fresh["seq"], sha256=fresh["sha256"], result="applied", reason=None),  # 首次成功
        dict(seq=fresh["seq"], sha256=fresh["sha256"], result="applied", reason=None),  # 批内重送
        dict(seq=9_000_001, sha256="0" * 64, result="applied", reason=None),            # 不存在的序号：重取
        dict(seq=9_000_002, sha256="0" * 64, result="applied", reason=None),            # 不暴露他端领取件
    ]
    reply = demo.batch(node, mixed)
    statuses = {item["index"]: (item["status"], item.get("error"), item.get("action")) for item in reply["results"]}
    require(reply["summary"] == {"recorded": 1, "replayed": 1, "refused": 0, "repull": 3}, "混合批次应逐件给出可解释分类")
    require(statuses[0][:2] == ("repull", "offer_expired") and statuses[0][2] == "repull", "过期件应指引重新领取")
    require(statuses[1] == ("recorded", None, None) and reply["results"][1]["replayed"] is False, "有效件应首次成功")
    require(statuses[2] == ("replayed", None, None) and reply["results"][2]["replayed"] is True, "批内重复件只重送不入账")
    require(all(mark[:2] == ("repull", "not_found") and mark[2] == "repull" for mark in (statuses[3], statuses[4])),
            "非本人的领取件不应暴露，统一按需重新同步处理")

    # 摘要/形状问题属于修正后可按原序号重提的拒绝
    malformed = [
        dict(seq=fresh["seq"], sha256="not-a-digest", result="applied", reason=None),
        dict(seq=fresh["seq"], sha256=fresh["sha256"], result="applied", reason="不应带原因"),
        dict(seq=1.5, sha256=fresh["sha256"], result="applied", reason=None),
    ]
    reply = demo.batch(node, malformed)
    require(reply["summary"] == {"recorded": 0, "replayed": 0, "refused": 3, "repull": 0}, "形状错误不得影响已落账结果")
    require(all(item["action"] == "revise" for item in reply["results"]), "形状错误应给出 revise 指引")

    # 不同终态的重送不能覆盖既有结果
    conflict_reply = demo.batch(node, [dict(seq=fresh["seq"], sha256=fresh["sha256"], result="rejected", reason="改主意")])
    require(conflict_reply["results"][0]["status"] == "repull"
            and conflict_reply["results"][0]["error"] == "receipt_conflict", "终态冲突应要求重新同步而非覆盖")

    # 断网恢复：整批原样重发，看到的全部是重送，确认边界不漂移
    replayed_reply = demo.batch(node, mixed)
    require(replayed_reply["summary"] == {"recorded": 0, "replayed": 2, "refused": 0, "repull": 3},
            "断线重发不应再多记任何一笔")
    recorded_before = {event["id"] for event in _receipt_events(_audit_events(demo), fresh["seq"])}
    require(len(recorded_before) == 1, "首次成功只应留下一条审计事件")

    # 撤回在途发布后领取新目标，再并发重发同一批次，只有一个请求能真正写入
    demo.advance(2, "withdraw")
    next_offer = demo.pull(node)
    require(next_offer["release"] == 1 and next_offer["seq"] > fresh["seq"], "撤回后应重新领取稳态件")
    payload = dict(seq=next_offer["seq"], sha256=next_offer["sha256"], result="applied", reason=None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        raced = list(pool.map(lambda _: demo.batch(node, [payload]), range(2)))
    totals = sorted((answer["summary"]["recorded"], answer["summary"]["replayed"]) for answer in raced)
    require(totals == [(0, 1), (1, 0)], "并发批量重试只能有一笔真正写入")
    again = demo.batch(node, [payload])
    require(again["summary"] == {"recorded": 0, "replayed": 1, "refused": 0, "repull": 0}, "再次重送应全部命中幂等")
    require(len(_receipt_events(_audit_events(demo), next_offer["seq"])) == 1, "同一业务结果在审计序列中只应有一条记录")

    # 暂停期间：已落账回执仍可幂等重送，未提交的新件只能拿到重取指引
    demo.request(f"{LINE}/subscribers/{node}/pause", {"paused": True})
    paused_reply = demo.batch(node, [
        dict(seq=fresh["seq"], sha256=fresh["sha256"], result="applied", reason=None),
        payload,
    ])
    require(paused_reply["summary"] == {"recorded": 0, "replayed": 2, "refused": 0, "repull": 0},
            "暂停端的历史回执应可安全重送")
    demo.request(f"{LINE}/subscribers/{node}/pause", {"paused": False})

    # 暂停会把在途领取件置为目标已变，恢复后旧件仍须重取，新件才能首次成功
    late = demo.request(LINE + "/subscribers", {"node": "late-edge", "wire": 2, "tags": {"site": "north"}})
    waiting = demo.pull("late-edge", token=late["key"])
    demo.request(f"{LINE}/subscribers/late-edge/pause", {"paused": True})
    blocked = demo.batch("late-edge", [dict(seq=waiting["seq"], sha256=waiting["sha256"], result="applied", reason=None)],
                         token=late["key"])
    require(blocked["results"][0]["status"] == "repull" and blocked["results"][0]["error"] == "paused_subscriber",
            "暂停端不能借批量入口提交新回执")
    demo.request(f"{LINE}/subscribers/late-edge/pause", {"paused": False})
    stale_edge = demo.batch("late-edge", [dict(seq=waiting["seq"], sha256=waiting["sha256"], result="applied", reason=None)],
                            token=late["key"])
    require(stale_edge["results"][0]["error"] == "superseded_offer", "暂停失效的旧件恢复后仍须重新领取")
    renewed = demo.pull("late-edge", token=late["key"])
    require(renewed["seq"] > waiting["seq"], "恢复后应换发新领取件")
    renewed_reply = demo.batch("late-edge", [dict(seq=renewed["seq"], sha256=renewed["sha256"], result="applied", reason=None)],
                               token=late["key"])
    require(renewed_reply["summary"]["recorded"] == 1, "新领取件应在批次中首次成功")

    # 批次形状在入口整体拒绝
    require(demo.batch(node, [], status=400)["error"] == "invalid_batch", "空批次应被拒绝")
    require(demo.batch(node, "not-a-list", status=400)["error"] == "invalid_batch", "非数组批次应被拒绝")
    require(demo.batch(node, [{} for _ in range(65)], status=400)["error"] == "batch_too_large", "超量批次应被拒绝")
    require(demo.batch(node, [1, "x"], status=400)["error"] == "invalid_batch_entry", "非对象条目应被拒绝")
    require(demo.batch(node, mixed, token="wrong", status=401)["error"] == "invalid_key", "批量入口沿用端凭据")

    # 放量：门槛只由首次入账的回执推动，重送不重复计数
    draft = demo.draft()
    release = demo.start(demo.seal(draft)["id"], 100)
    extra_keys = {"late-edge": late["key"]}
    for seat in release["seats"]:
        seat_node = seat["node"]
        token = extra_keys.get(seat_node)
        if not seat["applied_seq"]:
            offer = demo.pull(seat_node, token=token)
            item = dict(seq=offer["seq"], sha256=offer["sha256"], result="applied", reason=None)
            first = demo.batch(seat_node, [item], token=token)
            duplicate = demo.batch(seat_node, [item], token=token)
            require(first["summary"]["recorded"] == 1 and duplicate["summary"]["replayed"] == 1, "席位确认只计一次")
    widened = demo.advance(release["id"], "widen")
    require(widened["confirmed"] == widened["required"], "放量门槛应与逐件确认边界一致")
    for seat in widened["seats"]:
        seat_node = seat["node"]
        token = extra_keys.get(seat_node)
        if not seat["applied_seq"]:
            offer = demo.pull(seat_node, token=token)
            demo.batch(seat_node, [dict(seq=offer["seq"], sha256=offer["sha256"], result="applied", reason=None)], token=token)
    settled = demo.advance(release["id"], "settle")
    require(settled["stage"] == "stable" and settled["confirmed"] == len(settled["seats"]), "全量确认后才能切稳")
    require(len(_receipt_events(_audit_events(demo), fresh["seq"])) == 1, "整段重送没有多记任何审计事件")


SCENARIOS = {
    "agent-enroll": agent_enroll, "draft-edit": draft_edit, "layered-preview": layered_preview, "seal-check": seal_check,
    "trial-roster": trial_roster, "wire-pull": wire_pull, "pause-resume": pause_resume, "signed-receipt": signed_receipt,
    "widen-settle": widen_and_settle, "withdraw": withdraw, "expire-reject": expire_and_reject,
    "concurrent-receipt": concurrent_receipt, "audit-cursor": audit_cursor, "html-console": html_console, "reopen": reopen,
    "batch-receipts": batch_receipts,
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
