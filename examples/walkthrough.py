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

    def status(self, release=2):
        return self.request(f"{LINE}/releases/{release}")

    def clear(self, release, area, custodian, decision="cleared", note=None, status=200):
        return self.request(f"{LINE}/releases/{release}/clearances", {
            "area": area, "custodian": custodian, "decision": decision, "note": note,
        }, status=status)

    def handover(self, area, custodian, expected=None, status=200):
        return self.request(LINE + "/areas", {
            "area": area, "custodian": custodian, "expected_custodian": expected,
        }, status=status)

    def move_node(self, node, area, expected=None, status=200):
        return self.request(f"{LINE}/subscribers/{node}/area", {"area": area, "expected_area": expected}, status=status)


def clear_areas(demo, release):
    """以当前持有组为每个仍在等待的区域记录放行，模拟现场组各自就绪。"""
    state = demo.status(release)
    for row in state["areas"]:
        if not row["ok"]:
            demo.clear(release, row["area"], row["custodian"])
    return demo.status(release)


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
    clear_areas(demo, release)
    wide = demo.advance(release, "widen")
    for seat in wide["seats"]:
        if not seat["applied_seq"]:
            node = seat["node"]
            demo.receipt(node, demo.pull(node))
    clear_areas(demo, release)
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
        require(demo.status()["confirmed"] == 3, "发布门槛应从持久回执恢复")


def area_handover(demo):
    """现场组交班：已完成的确认保留，未放行的区域按新持有组重新取证。"""
    state = demo.status()
    west = next(row for row in state["areas"] if row["area"] == "west")
    south = next(row for row in state["areas"] if row["area"] == "south")
    require(west["decision"] == "cleared" and not south["ok"], "演示应留下已放行与待放行各一区")
    # 交班前的决定绑定原持有组。西区已完成确认的端在交班后仍是同一席位与回执。
    before = {seat["node"]: seat["applied_seq"] for seat in state["seats"]}
    handed = demo.handover("west", "group-west-relief", expected="group-west-night")
    require(handed["changed"] and handed["previous"] == "group-west-night", "交班应记下原持有组")
    stale = demo.handover("west", "group-west-rogue", expected="group-west-night", status=409)
    require(stale["error"] == "custody_changed", "旧交班依据不得改写当前权属")
    after = demo.status()
    require({seat["node"]: seat["applied_seq"] for seat in after["seats"]} == before, "交班不改写已完成的确认")
    west_after = next(row for row in after["areas"] if row["area"] == "west")
    require(west_after["decision"] == "cleared" and west_after["decided_by"] == "group-west-night",
            "已放行决定保留原记录组，不因交班重写")
    require(west_after["carried_over"], "交班后仍有效的放行应标注为前组记录")
    denied = demo.clear(2, "west", "group-west-night", status=409)
    require(denied["error"] == "custodian_mismatch", "已交班的组不能再记录放行")
    demo.clear(2, "west", "group-west-relief", note="日班接手复核")
    refreshed = demo.status()
    west_now = next(row for row in refreshed["areas"] if row["area"] == "west")
    require(west_now["decision_id"] > west_after["decision_id"] and west_now["decided_by"] == "group-west-relief",
            "新持有组记录的放行应覆盖本轮该区域")
    history = demo.request(f"{LINE}/areas/west/custody")["history"]
    require([item["custodian"] for item in history] == ["group-west", "group-west-night", "group-west-relief"],
            "权属历史应逐段保留")
    require(history[-1]["ended_ms"] is None and history[-2]["ended_ms"] is not None, "只有当前持有组无交出时间")


def apply_trial(demo, release=2):
    for seat in demo.status(release)["seats"]:
        if seat["trial"] and not seat["applied_seq"]:
            demo.receipt(seat["node"], demo.pull(seat["node"]))


def area_owner_change(demo):
    """代理归属变化：席位区域随发布冻结，新登记端按登记区域归属，不影响本轮已取证。"""
    late = demo.request(LINE + "/subscribers", {
        "node": "late-south", "wire": 2, "tags": {"site": "south"}, "area": "south",
    })
    require(late["area"] == "south", "新登记端应记录区域")
    require(all(seat["node"] != "late-south" for seat in demo.status()["seats"]), "在途期间登记端不进入本轮席位")
    require(demo.pull("late-south", token=late["key"])["release"] == 1, "新登记端先取稳态")
    require(demo.request(LINE + "/areas")["areas"] and
            next(row for row in demo.request(LINE + "/areas")["areas"] if row["area"] == "south")["endpoints"] == 3,
            "区域订阅端数量随登记更新，但席位区域在启动时冻结")
    # 代理归属变化：把已有端移到别区，本轮席位区域不变，下一轮按新归属。
    moved = demo.move_node("fir-remote", "north", expected="west")
    require(moved["changed"] and moved["previous"] == "west" and moved["area"] == "north", "端可调整归属区域")
    stale = demo.move_node("fir-remote", "south", expected="west", status=409)
    require(stale["error"] == "area_changed", "过期归属依据不得改写端区域")
    frozen = demo.status()
    require(next(seat for seat in frozen["seats"] if seat["node"] == "fir-remote")["area"] == "west",
            "本轮席位区域随发布冻结，不受端归属变化影响")
    require(next(row for row in frozen["areas"] if row["area"] == "west") is not None, "西区仍是本轮必选放行区")
    apply_trial(demo)
    require(demo.clear(2, "south", "group-south", "held", note="现场未就绪")["decision"] == "held",
            "现场组可标记未就绪")
    require(demo.advance(2, "widen", 409)["error"] == "areas_pending", "未就绪区域阻挡全局推进")
    require(demo.request(LINE + "/releases/2/clearances")["areas"][0]["decision"] == "held",
            "未放行归属仍指向最新决定")
    demo.clear(2, "south", "group-south", "cleared", note="南区已就绪")
    clear_areas(demo, 2)
    advanced = demo.advance(2, "widen")
    proof = advanced["evidence"][-1]
    require(proof["to_stage"] == "wide" and {used["area"] for used in proof["areas"]} == {"west", "south"},
            "全局推进应披露本阶段实际使用的区域决定")
    require({seat["node"] for seat in proof["seats"]} >= {"agate-west", "fir-remote"},
            "证据应记录本阶段计入的冻结席位")


def area_audit(demo):
    """审计复核：交班、放行与推进证据都可在事件序列中追溯。"""
    demo.handover("south", "group-south-relief", expected="group-south")
    demo.clear(2, "south", "group-south-relief", "cleared", note="接班确认")
    apply_trial(demo)
    clear_areas(demo, 2)
    demo.advance(2, "widen")
    page = demo.request(LINE + "/events")
    kinds = [event["kind"] for event in page["events"]]
    require("area_handover" in kinds and "clearance_recorded" in kinds and "release_wide" in kinds,
            "审计应包含交班、放行和推进")
    handover = next(event for event in page["events"] if event["kind"] == "area_handover")
    require(handover["detail"]["previous"] == "group-south" and handover["detail"]["custodian"] == "group-south-relief",
            "交班事件应记录前后持有组")
    clearance = [event for event in page["events"] if event["kind"] == "clearance_recorded"]
    require(clearance[0]["detail"]["custodian"] == "group-south-relief", "放行事件应记录记录组")
    wide = next(event for event in page["events"] if event["kind"] == "release_wide")
    require(wide["detail"]["evidence"] and wide["detail"]["areas"], "推进事件应指向证据并列出采用的区域决定")
    proof = demo.request(LINE + "/releases/2")["evidence"]
    require(proof[-1]["id"] == wide["detail"]["evidence"], "事件中的证据编号应可在发布视图复核")
    require(all(used["decision_id"] for used in proof[-1]["areas"]), "证据应保留决定编号")


SCENARIOS = {
    "agent-enroll": agent_enroll, "draft-edit": draft_edit, "layered-preview": layered_preview, "seal-check": seal_check,
    "trial-roster": trial_roster, "wire-pull": wire_pull, "pause-resume": pause_resume, "signed-receipt": signed_receipt,
    "widen-settle": widen_and_settle, "withdraw": withdraw, "expire-reject": expire_and_reject,
    "concurrent-receipt": concurrent_receipt, "audit-cursor": audit_cursor, "html-console": html_console, "reopen": reopen,
    "area-handover": area_handover, "area-owner-change": area_owner_change, "area-audit": area_audit,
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
