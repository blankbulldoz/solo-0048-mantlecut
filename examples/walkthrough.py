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
    # 旧代数但改的是另一个字段：应自动合流而不是要求重抄
    merged = demo.request(path, {
        "title": "缩短等待", "base": dict(clone["base"], inflight=128),
        "layers": clone["layers"], "generation": clone["generation"],
    })
    require(merged["base"]["burst"] == 30 and merged["base"]["inflight"] == 128, "并行的不同字段改动应自动合流")


def parallel_auto_merge(demo):
    revision = demo.draft(base=DEFAULT_CONFIG, layers=[])
    path = f"{LINE}/revisions/{revision['id']}/edit"
    shared_generation = revision["generation"]
    # 运维 A 先提交：调大在途上限
    first = demo.request(path, {
        "title": "合流草稿", "base": dict(DEFAULT_CONFIG, inflight=128), "layers": [], "generation": shared_generation,
    })
    require(first["generation"] == shared_generation + 1, "首位提交应产生新一代")
    # 运维 B 仍基于旧代数，改的是另一个字段：批量上限
    merged = demo.request(path, {
        "title": "合流草稿", "base": dict(DEFAULT_CONFIG, burst=16), "layers": [], "generation": shared_generation,
    })
    require(merged["generation"] == shared_generation + 2, "可合流编辑应直接保存为新代数")
    require(merged["base"]["inflight"] == 128 and merged["base"]["burst"] == 16, "两位运维的字段改动都应保留")
    require(demo.request(f"{LINE}/revisions/{revision['id']}")["base"]["burst"] == 16, "合流结果应持久化")


def parallel_conflict(demo):
    # 两个叠层只在 west 站点共同命中，各自合法，合流后窗口不再是采集间隔的整数倍。
    # 基底 poll=2000、flush=8000：poll 改 4000 时 8000=2×4000 仍合法；
    # flush 改 10000 时 10000=5×2000 仍合法；合流后 10000 不是 4000 的整数倍。
    poll_layer = {
        "id": "west-poll", "priority": 10, "when": {"site": "west"}, "patch": {"poll_ms": 4000},
    }
    flush_layer = {
        "id": "west-flush", "priority": 20, "when": {"site": "west"}, "patch": {"flush_ms": 10000},
    }
    # 先单独证明 flush 改动本身合法
    witness = demo.draft(base=DEFAULT_CONFIG, layers=[flush_layer])
    alone_b = demo.request(f"{LINE}/revisions/{witness['id']}/preview?node={LEGACY}")
    require(alone_b["compatible"] and alone_b["effective"]["flush_ms"] == 10000
            and alone_b["effective"]["poll_ms"] == 2000, "单个窗口叠层应保持合法")
    revision = demo.draft(base=DEFAULT_CONFIG, layers=[])
    path = f"{LINE}/revisions/{revision['id']}/edit"
    shared_generation = revision["generation"]
    # 运维 A 先提交采集间隔叠层
    demo.request(path, {
        "title": "窗口冲突草稿", "base": DEFAULT_CONFIG, "layers": [poll_layer], "generation": shared_generation,
    })
    alone_a = demo.request(f"{LINE}/revisions/{revision['id']}/preview?node={LEGACY}")
    require(alone_a["compatible"] and alone_a["effective"]["poll_ms"] == 4000
            and alone_a["effective"]["flush_ms"] == 8000, "单个采集间隔叠层应保持合法")
    # 运维 B 基于同一旧代数提交窗口叠层，合流后违反窗口约束
    blocked = demo.request(path, {
        "title": "窗口冲突草稿", "base": DEFAULT_CONFIG, "layers": [flush_layer], "generation": shared_generation,
    }, status=409)
    require(blocked["error"] == "edit_conflict", "合流违反窗口约束时应返回合流冲突而不是覆盖")
    details = blocked["details"]
    require(details["outcome"] == "conflict" and details["base_generation"] == shared_generation, "冲突响应应携带合流报告")
    semantic = [item for item in details["conflicts"] if item["kind"] == "semantic"]
    require(semantic and semantic[0]["incoming"]["error"] == "unaligned_window", "应标明违反批量窗口整数倍约束")
    require(details["introduced"][0]["node"] == LEGACY, f"应指出共同命中的站点端 {LEGACY}")
    # 被挡下的改动必须保留，不需要重抄
    pending = demo.request(f"{LINE}/revisions/{revision['id']}/pending")["pending"]
    require(len(pending) == 1 and pending[0]["layers"] == [flush_layer], "后提交的改动应原样保留为待处理编辑")
    pending_id = pending[0]["id"]
    # 当前草稿仍只是运维 A 的合法版本，没有被冲突提交覆盖
    current = demo.request(f"{LINE}/revisions/{revision['id']}")
    require(current["layers"] == [poll_layer], "冲突提交不得覆盖已保存草稿")
    # 人工处理：把窗口改成 12000（4000 的整数倍），按当前代数提交解决冲突
    fixed_layers = [poll_layer, dict(flush_layer, patch={"flush_ms": 12000})]
    resolved = demo.request(path, {
        "title": "窗口冲突草稿", "base": DEFAULT_CONFIG, "layers": fixed_layers,
        "generation": current["generation"], "pending_id": pending_id,
    })
    require(resolved["base"]["poll_ms"] == 2000, "基底不应被叠层改动影响")
    fixed_preview = demo.request(f"{LINE}/revisions/{revision['id']}/preview?node={LEGACY}")
    require(fixed_preview["effective"] == {**DEFAULT_CONFIG, "poll_ms": 4000, "flush_ms": 12000, "compression": "off"},
            "人工解决后两个叠层应共同生效且满足窗口约束")
    require(demo.request(f"{LINE}/revisions/{revision['id']}/pending/{pending_id}")["state"] == "applied",
            "已处理的待处理编辑应标记为已应用")
    # 结构冲突同样保留：同字段不同赋值
    clash_generation = resolved["generation"]
    demo.request(path, {
        "title": "窗口冲突草稿", "base": dict(DEFAULT_CONFIG, sampling=80), "layers": fixed_layers,
        "generation": clash_generation,
    })
    structural = demo.request(path, {
        "title": "窗口冲突草稿", "base": dict(DEFAULT_CONFIG, sampling=50), "layers": fixed_layers,
        "generation": clash_generation,
    }, status=409)
    require(structural["details"]["conflicts"][0]["kind"] == "field", "同一字段的不同赋值应标记为结构冲突")
    second_pending = structural["details"]["pending_id"]
    discarded = demo.request(f"{LINE}/revisions/{revision['id']}/pending/{second_pending}/discard", {})
    require(discarded["state"] == "discarded", "待处理编辑应可丢弃")
    require(not demo.request(f"{LINE}/revisions/{revision['id']}/pending")["pending"], "丢弃后列表应清空")


def merge_html_console(demo):
    revision = demo.draft(base=DEFAULT_CONFIG, layers=[])
    page_url = f"/lines/{SLUG}/revisions/{revision['id']}"
    opened = demo.request(page_url)
    token = re.search(r'name="_token" value="([a-f0-9]+)"', opened)[1]
    edit_url = f"{page_url}/edit"
    form = {"title": "网页合流", "base": json.dumps(dict(DEFAULT_CONFIG, inflight=128)),
            "layers": "[]", "generation": revision["generation"], "_token": token}
    demo.request(edit_url, urlencode(form))
    stale_form = dict(form, base=json.dumps(dict(DEFAULT_CONFIG, burst=16)))
    response = demo.request(edit_url, urlencode(stale_form))
    require("并行编辑自动合流" in response or "编辑代数" in response, "可合流表单提交后应回到版本页")
    current = demo.request(f"{LINE}/revisions/{revision['id']}")
    require(current["base"]["inflight"] == 128 and current["base"]["burst"] == 16, "网页表单合流应持久化")
    # 触发一次结构冲突，确认网页重定向到带待处理编辑的版本页
    clash_generation = current["generation"]
    demo.request(edit_url, urlencode(dict(form, title="网页合流",
                                          base=json.dumps(dict(DEFAULT_CONFIG, inflight=128, burst=16, sampling=80)),
                                          generation=clash_generation)))
    conflict_response = demo.request(edit_url, urlencode(dict(
        form, title="网页合流",
        base=json.dumps(dict(DEFAULT_CONFIG, inflight=128, burst=16, sampling=50)),
        generation=clash_generation,
    )))
    require("待处理编辑" in conflict_response and "合流冲突" in conflict_response, "网页应展示待处理编辑与冲突说明")
    pending_match = re.search(r'name="pending_id" value="(\d+)"', conflict_response)
    require(bool(pending_match), "冲突编辑应已载入编辑器并附带待处理编号")


def sealed_draft_keeps_guard(demo):
    sealed = demo.seal(demo.draft())
    path = f"{LINE}/revisions/{sealed['id']}/edit"
    # 即使携带过时代数，封存版仍然不可改
    blocked = demo.request(path, {"generation": 1, "title": "篡改",
                                  "base": sealed["base"], "layers": sealed["layers"]}, status=409)
    require(blocked["error"] == "sealed_revision", "封存草稿必须继续拒绝任何写入")
    page = demo.request(f"/lines/{SLUG}/revisions/{sealed['id']}")
    require("待处理编辑" not in page and "复制草稿" in page, "封存页不提供编辑入口")
    # 草稿上真实保留的待处理编辑，在草稿封存后也不能再借该流程改写
    draft = demo.draft(base=DEFAULT_CONFIG, layers=[])
    edit_path = f"{LINE}/revisions/{draft['id']}/edit"
    demo.request(edit_path, {"title": "封存前冲突", "base": dict(DEFAULT_CONFIG, sampling=80),
                             "layers": [], "generation": draft["generation"]})
    clash = demo.request(edit_path, {"title": "封存前冲突", "base": dict(DEFAULT_CONFIG, sampling=50),
                                     "layers": [], "generation": draft["generation"]}, status=409)
    pending_id = clash["details"]["pending_id"]
    current = demo.request(f"{LINE}/revisions/{draft['id']}")
    sealed_draft = demo.seal(current)
    sealed_block = demo.request(edit_path, {
        "generation": current["generation"], "pending_id": pending_id, "title": "封存前冲突",
        "base": dict(DEFAULT_CONFIG, sampling=50), "layers": [],
    }, status=409)
    require(sealed_block["error"] == "sealed_revision", "封存后待处理编辑流程也必须被拒绝")
    untouched = demo.request(f"{LINE}/revisions/{draft['id']}/pending/{pending_id}")
    require(untouched["state"] == "open", "被拒绝的处理不得改变待处理编辑状态")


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


SCENARIOS = {
    "agent-enroll": agent_enroll, "draft-edit": draft_edit,
    "parallel-auto-merge": parallel_auto_merge, "parallel-conflict": parallel_conflict,
    "merge-html-console": merge_html_console, "sealed-draft-guard": sealed_draft_keeps_guard,
    "layered-preview": layered_preview, "seal-check": seal_check,
    "trial-roster": trial_roster, "wire-pull": wire_pull, "pause-resume": pause_resume, "signed-receipt": signed_receipt,
    "widen-settle": widen_and_settle, "withdraw": withdraw, "expire-reject": expire_and_reject,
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
