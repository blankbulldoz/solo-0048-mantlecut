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

    def start(self, revision, fraction=100, status=200, activate_at=None):
        data = {"revision": revision, "fraction": fraction}
        if activate_at is not None:
            data["activate_at"] = activate_at
        return self.request(LINE + "/releases", data, status=status)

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


def scheduled_clock_skew(demo):
    """时钟有偏差的端：权威时间只认服务端，预约期回执一律挂起，到点后才计入灰度。"""
    demo.advance(2, "withdraw")
    sealed = demo.seal(demo.draft())
    activate_at = demo.demo_time.now + 60_000
    release = demo.start(sealed["id"], 25, activate_at=activate_at)
    require(release["stage"] == "scheduled" and release["scheduled"] and release["required"] == 0, "预约发布在激活前不计任何灰度门槛")
    trial_nodes = [seat["node"] for seat in release["seats"] if seat["trial"]]
    node = trial_nodes[0]
    early = demo.pull(node)
    require(early["mode"] == "scheduled" and early["activate_at_ms"] == activate_at, "预约领取件应显式告知激活时刻")
    require(early["server_now_ms"] == demo.demo_time.now and early["expires_ms"] == activate_at + 1000, "响应回传服务端时钟，TTL 自激活时刻起算")
    # 端本地时钟快了 10 分钟：它自以为维护窗已到，但服务端尚未放行。
    require(demo.receipt(node, early, status=409)["error"] == "activation_pending", "激活点前的应用回执必须拒绝且不留终局")
    board = demo.status(release["id"])
    require(node in board["staged_nodes"] and node in board["delivered_nodes"] and node not in board["applied_nodes"],
            "提前拿到包的代理与实际应用的代理必须分别可查")
    require(demo.advance(release["id"], "widen", 409)["error"] == "release_stage", "预约未激活时扩大操作本身不成立，门槛仍全部挂起")
    # 端本地时钟慢了 5 分钟也无妨：服务端时钟已到点，下一次交互惰性激活。
    demo.demo_time.now = activate_at
    applied = demo.receipt(node, early)
    require(not applied["replayed"], "激活当刻同一件即可落账，无需重新领取")
    active = demo.status(release["id"])
    require(active["stage"] == "trial" and active["activated_ms"] == activate_at and node in active["applied_nodes"],
            "激活后应用回执才计入灰度")
    events = demo.request(f"{LINE}/events")["events"]
    require(any(e["kind"] == "release_activated" and e["detail"]["release"] == release["id"] for e in events), "激活应留持久审计事件")


def scheduled_missed_window(demo):
    """错过整段维护窗的端：预约件过期失效并退回稳态，该端不计入本轮灰度，其余端可推进。"""
    demo.advance(2, "withdraw")
    sealed = demo.seal(demo.draft())
    activate_at = demo.demo_time.now + 60_000
    release = demo.start(sealed["id"], 25, activate_at=activate_at)
    trial_nodes = [seat["node"] for seat in release["seats"] if seat["trial"]]
    node = trial_nodes[0]
    early = demo.pull(node)
    require(early["mode"] == "scheduled" and early["expires_ms"] == activate_at + 1000, "维护窗前先把包送到端上，TTL 自激活时刻起算")
    # 该端整个维护窗都离线：跨过激活点和 TTL 之后才回来。
    demo.demo_time.now = early["expires_ms"] + 30_000
    require(demo.receipt(node, early, status=409)["error"] == "offer_expired", "过期预约件不得再提交回执")
    again = demo.pull(node)
    require(again["kind"] == "offer" and again["mode"] == "immediate" and again["seq"] > early["seq"] and again["release"] == 1,
            "错过窗口的端重新取到的是当前稳态 #1，而非已失效的候选")
    demo.receipt(node, again)
    require(demo.pull(node)["reason"] == "current", "稳态应用后进入 current，不再重复发件")
    board = demo.status(release["id"])
    require(node in board["missed_nodes"] and node not in board["applied_nodes"], "漏窗事实落账，该端不持有本轮任何应用证据")
    history = demo.request(f"{LINE}/subscribers/{node}")["offers"]
    require(history[1]["seq"] == early["seq"] and history[1]["state"] == "expired" and history[1]["activate_at_ms"] == activate_at,
            "预约与失效事实保留在端视图，激活时刻可追溯")
    # 其余试发席位正常确认后可以扩大；扩大后漏窗端重新适用本轮版本。
    for seat in board["seats"]:
        if seat["trial"] and not seat["applied_seq"] and not seat["missed"]:
            demo.receipt(seat["node"], demo.pull(seat["node"]))
    widened = demo.advance(release["id"], "widen")
    require(widened["stage"] == "wide", "漏窗端不阻塞其他试发席位的扩大决策")
    catch_up = demo.pull(node)
    require(catch_up["release"] == release["id"] and catch_up["seq"] > again["seq"], "扩大后漏窗端才重新领取候选版本")
    demo.receipt(node, catch_up)
    # 扩大后全部冻结席位（含此前留在稳态的非试发端）都须确认才能切稳。
    for seat in demo.status(release["id"])["seats"]:
        if not seat["applied_seq"]:
            demo.receipt(seat["node"], demo.pull(seat["node"]))
    settled = demo.advance(release["id"], "settle")
    require(settled["stage"] == "stable" and settled["confirmed"] == len(settled["seats"]),
            "全量确认后切稳；漏窗端的灰度计入时点是扩大后的补应用，而非预约激活时刻")


def scheduled_withdraw_before_activation(demo):
    """到点前撤回的一次试发：预约件全部目标失效，该发布永不产生应用、永不计入灰度。"""
    demo.advance(2, "withdraw")
    sealed = demo.seal(demo.draft())
    activate_at = demo.demo_time.now + 90_000
    release = demo.start(sealed["id"], 100, activate_at=activate_at)
    first_node = release["seats"][0]["node"]
    staged = demo.pull(first_node)
    require(staged["mode"] == "scheduled", "撤回前已把预约包送到端上")
    result = demo.advance(release["id"], "withdraw")
    require(result["stage"] == "withdrawn", "预约发布可在激活前撤回")
    require(demo.receipt(first_node, staged, status=409)["error"] == "superseded_offer", "撤回后预约件不可再确认")
    demo.demo_time.now = activate_at + 10_000
    late = demo.pull(first_node)
    require(late["release"] == 1 and late["mode"] == "immediate" and late["seq"] > staged["seq"],
            "到点后端不会应用候选，而是重新领取稳态 #1")
    board = demo.status(release["id"])
    require(board["confirmed"] == 0 and board["applied_nodes"] == [] and board["required"] == 0,
            "被撤回的预约发布没有任何应用证据，也不形成灰度门槛")
    demo.receipt(first_node, late)
    require(demo.pull(first_node)["reason"] == "current", "最终生效的是撤回前的稳态版本")
    # 撤回后可立即用新稿重新预约下一个维护窗。
    next_sealed = demo.seal(demo.draft())
    next_release = demo.start(next_sealed["id"], 50, activate_at=demo.demo_time.now + 120_000)
    require(next_release["stage"] == "scheduled", "撤回释放在途名额后应能重新预约发布")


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


SCENARIOS = {
    "agent-enroll": agent_enroll, "draft-edit": draft_edit, "layered-preview": layered_preview, "seal-check": seal_check,
    "trial-roster": trial_roster, "wire-pull": wire_pull, "pause-resume": pause_resume, "signed-receipt": signed_receipt,
    "widen-settle": widen_and_settle, "withdraw": withdraw, "expire-reject": expire_and_reject,
    "scheduled-clock-skew": scheduled_clock_skew, "scheduled-missed-window": scheduled_missed_window,
    "scheduled-withdraw-early": scheduled_withdraw_before_activation,
    "concurrent-receipt": concurrent_receipt, "audit-cursor": audit_cursor, "html-console": html_console, "reopen": reopen,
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
