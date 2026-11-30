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

    def migrate(self, *, batch_size=1, title="代际 2 分批升级", status=200):
        return self.request(LINE + "/migrations", {"title": title, "batch_size": batch_size}, status=status)

    def migration(self, number):
        return self.request(f"{LINE}/migrations/{number}")

    def step(self, migration, action, *, batch=None, status=200):
        data = {} if batch is None else {"batch": batch}
        return self.request(f"{LINE}/migrations/{migration}/{action}", data, status=status)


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


def _settle_seed(demo):
    """结束示例在途发布，并确认稳态仍按代际 1 下发；返回各遗留端的基线领取件。"""
    require(demo.advance(2, "withdraw")["stage"] == "withdrawn", "先结束示例在途发布")
    baselines = {}
    for node in (LEGACY, "moraine-hub"):
        item = demo.pull(node)
        if item["kind"] == "offer":
            require(item["wire"] == 1 and "poll_s" in payload(item), "迁移须从代际 1 的稳态领取开始")
            baselines[node] = item
        else:
            require(item["reason"] == "current", "遗留端应已确认当前稳态")
            entry = demo.request(f"{LINE}/subscribers/{node}")
            baselines[node] = entry["offers"][0]
    return baselines


def _batch_of(created, node):
    return next(batch for batch in created["batches"] if any(item["node"] == node for item in batch["members"]))


def migration_batches(demo):
    baseline = _settle_seed(demo)
    created = demo.migrate(batch_size=1)
    require(created["base_release"] == 1 and created["progress"]["total"] == 2, "迁移应覆盖稳态上的代际 1 端并按批切分")
    require([len(batch["members"]) for batch in created["batches"]] == [1, 1], "每批端数应决定冻结批次")
    ordered = [batch["members"][0]["node"] for batch in created["batches"]]
    require(set(ordered) == {LEGACY, "moraine-hub"}, "批次只应包含代际 1 端且顺序确定")
    require(created["direct_rollback"]["allowed"], "尚未发放新协议时可整体退回")
    require(demo.migrate(status=409)["error"] == "migration_in_progress", "同线只能有一项进行中的迁移")
    require(demo.step(created["id"], "verify", batch=1, status=409)["error"] == "batch_not_upgraded", "未升级的批次不能核验")
    stale = demo.pull(ordered[0])
    demo.step(created["id"], "upgrade", batch=1)
    require(demo.request(f"{LINE}/subscribers/{ordered[0]}")["subscriber"]["wire"] == 2, "升级批次应改写端协议")
    if stale["kind"] == "offer":
        require(demo.receipt(ordered[0], stale, status=409)["error"] == "offer_protocol_stale", "切换前的旧领取件不能提交新回执")
    checked = demo.migration(created["id"])
    require(checked["batches"][0]["members"][0]["baseline"]["seq"] == baseline[ordered[0]]["seq"], "旧代理解应作为可追溯基线保留")
    require(demo.step(created["id"], "verify", batch=1, status=409)["error"] == "applications_pending", "须先取得代际 2 应用回执")
    modern = demo.pull(ordered[0])
    require(modern["kind"] == "offer" and "poll_ms" in payload(modern), "升级端应领取代际 2 制品")
    if stale["kind"] == "offer":
        require(modern["seq"] > stale["seq"], "升级后应换发新的领取序号")
    demo.receipt(ordered[0], modern)
    require(demo.step(created["id"], "upgrade", batch=2, status=409)["error"] == "batch_order", "前一批未核验不得推进")
    demo.step(created["id"], "verify", batch=1)
    require(demo.step(created["id"], "complete", status=409)["error"] == "batches_pending", "未核验批次阻止收尾")
    report = demo.migration(created["id"])
    require(report["progress"] == {"total": 2, "upgraded": 1, "verified": 1, "rolled_back": 0}, "进度应如实记录")


def migration_rollback(demo):
    baseline = _settle_seed(demo)
    created = demo.migrate(batch_size=1)
    node = created["batches"][0]["members"][0]["node"]
    demo.step(created["id"], "upgrade", batch=1)
    pending = demo.pull(node)
    require(pending["kind"] == "offer" and "poll_ms" in payload(pending), "升级后领取件应为代际 2 制品")
    require(demo.step(created["id"], "verify", batch=1, status=409)["error"] == "applications_pending", "未应用不得核验")
    resolved = demo.step(created["id"], "rollback", batch=1)
    require(resolved["direct_rollback"]["allowed"], "尚未留下代际 2 证据时仍可退回")
    require(demo.request(f"{LINE}/subscribers/{node}")["subscriber"]["wire"] == 1, "退回应恢复代际 1 身份")
    restored = demo.pull(node)
    require(restored["kind"] == "offer" and "poll_s" in payload(restored), "退回后应重新下发整秒制品")
    require(demo.receipt(node, pending, status=409)["error"] == "offer_protocol_stale", "退回后不得用代际 2 领取件签收")
    if baseline[node].get("kind") == "offer":
        require(demo.receipt(node, baseline[node], status=409)["error"] == "superseded_offer", "退回后旧的迁移前领取件也不再有效")
    require(demo.step(created["id"], "upgrade", batch=1, status=409)["error"] == "batch_rolled_back", "已退回批次不能原位再升级")
    require(resolved["batches"][0]["members"][0]["rolled_back_ms"] is not None, "退回时刻应落账")


def _pull(demo, node, extra=None):
    return demo.pull(node, token=extra["key"] if extra and node == "dune-legacy" else None)


def _receipt(demo, node, offer, extra=None, **kwargs):
    return demo.receipt(node, offer, token=extra["key"] if extra and node == "dune-legacy" else None, **kwargs)


def migration_boundary(demo):
    _settle_seed(demo)
    extra = demo.request(LINE + "/subscribers", {"node": "dune-legacy", "wire": 1, "tags": {"site": "east"}})
    created = demo.migrate(batch_size=1)
    require(created["progress"]["total"] == 3, "新登记的代际 1 端也应纳入批次")
    legacy_batch = _batch_of(created, LEGACY)["number"]
    precision = demo.draft(base=dict(DEFAULT_CONFIG, poll_ms=1500, flush_ms=6000))
    report = demo.request(f"{LINE}/revisions/{precision['id']}/preflight")
    require({item["node"] for item in report["failures"]} == {LEGACY, "moraine-hub", "dune-legacy"}, "毫秒配置只挡住代际 1 端")
    require(demo.seal(precision, 409)["error"] == "compatibility_blocked", "遗留代际 1 端阻止封存新配置")
    for batch in created["batches"]:
        if batch["number"] < legacy_batch and batch["upgraded_ms"] is None:
            demo.step(created["id"], "upgrade", batch=batch["number"])
            for member in batch["members"]:
                _receipt(demo, member["node"], _pull(demo, member["node"], extra), extra)
            demo.step(created["id"], "verify", batch=batch["number"])
    demo.step(created["id"], "upgrade", batch=legacy_batch)
    node = next(item["node"] for item in _batch_of(created, LEGACY)["members"] if item["node"] == LEGACY)
    still_aligned = _pull(demo, node, extra)
    require(still_aligned["kind"] == "offer" and "poll_ms" in payload(still_aligned), "升级端已改领毫秒制品")
    _receipt(demo, node, still_aligned, extra)
    require(demo.migration(created["id"])["direct_rollback"]["allowed"], "整秒配置下代际 2 制品仍可被代际 1 表达")
    demo.step(created["id"], "verify", batch=legacy_batch)
    for name in ("moraine-hub", "dune-legacy"):
        batch = _batch_of(demo.migration(created["id"]), name)
        if batch["upgraded_ms"] is None:
            demo.step(created["id"], "upgrade", batch=batch["number"])
            for member in batch["members"]:
                _receipt(demo, member["node"], _pull(demo, member["node"], extra), extra)
        if _batch_of(demo.migration(created["id"]), name)["verified_ms"] is None:
            demo.step(created["id"], "verify", batch=batch["number"])
    sealed = demo.seal(precision)
    release = demo.start(sealed["id"], 100)
    for seat in release["seats"]:
        offer = _pull(demo, seat["node"], extra)
        decoded = payload(offer)
        require(decoded["poll_ms"] == 1500 and decoded["compression"] == "off", "代际 2 能应用毫秒制品")
        _receipt(demo, seat["node"], offer, extra)
    report = demo.migration(created["id"])
    require(not report["direct_rollback"]["allowed"], "一旦应用毫秒制品，该端越过直接退回线")
    require(
        {item["node"] for item in report["direct_rollback"]["blockers"]} == {LEGACY, "moraine-hub", "dune-legacy"},
        "边界阻断应指向所有已应用毫秒制品的遗留端",
    )
    require(all(item["code"] == "v2_only_evidence" for item in report["direct_rollback"]["blockers"]), "阻断原因应可追溯")
    require(demo.step(created["id"], "rollback", status=409)["error"] == "rollback_blocked", "整体退回也应被边界阻断")
    require(demo.step(created["id"], "rollback", batch=legacy_batch, status=409)["error"] == "rollback_blocked", "单批退回同受边界约束")
    require(demo.step(created["id"], "complete")["state"] == "completed", "全部批次核验后可完成迁移")
    require(demo.step(created["id"], "rollback", batch=legacy_batch, status=409)["error"] == "rollback_blocked", "完成迁移不改变证据边界")


def migration_console(demo):
    _settle_seed(demo)
    created = demo.migrate(batch_size=1)
    require(created["state"] == "open", "迁移应可直接从控制台启动")
    index = demo.request(f"/lines/{SLUG}")
    require("代际迁移" in index and f"/lines/{SLUG}/migrations/{created['id']}" in index, "配置线页应列出迁移入口")
    token = re.search(r'name="_token" value="([a-f0-9]+)"', index)[1]
    page = demo.request(f"/lines/{SLUG}/migrations/{created['id']}")
    require("分批进度" in page and "升级批次 1" in page and "退回" in page, "迁移页应显示批次事实和可执行操作")
    route = f"/lines/{SLUG}/migrations/{created['id']}/upgrade"
    require(demo.request(route, urlencode({"batch": "1", "_token": "old"}), status=403), "错误令牌应被拒绝")
    rendered = demo.request(route, urlencode({"batch": "1", "_token": token}))
    require("核验批次 1" in rendered and "退回批次 1" in rendered, "网页操作后应返回迁移页并展示下一步")


SCENARIOS = {
    "agent-enroll": agent_enroll, "draft-edit": draft_edit, "layered-preview": layered_preview, "seal-check": seal_check,
    "trial-roster": trial_roster, "wire-pull": wire_pull, "pause-resume": pause_resume, "signed-receipt": signed_receipt,
    "widen-settle": widen_and_settle, "withdraw": withdraw, "expire-reject": expire_and_reject,
    "concurrent-receipt": concurrent_receipt, "audit-cursor": audit_cursor, "html-console": html_console, "reopen": reopen,
    "migration-batches": migration_batches, "migration-rollback": migration_rollback,
    "migration-boundary": migration_boundary, "migration-console": migration_console,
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
