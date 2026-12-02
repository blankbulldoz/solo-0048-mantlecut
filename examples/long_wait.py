"""长轮询等待方式的端到端核验。

对应任务要求的现场：同一机房（相同 ``site`` 标签）有两个正在等待的代理——
一个是发布启动时冻结、但不在首批试发席位内的端，扩大（widen）时进入候选，
等待应被及时唤醒并拿到扩大目标件；另一个是发布启动后才登记的端，没有冻结
席位，扩大后仍只能取稳态，必须继续等待，直到本轮切稳（settle）才拿到新稳态。
随后把撤回（withdraw）放在已领扩大件并应用的端“重新开始等待”的交界，核对
等待被及时结束、补发的是上一稳态的正确字节，且等待期间控制面读写正常。

运行（在项目根目录）：

    python3 -m examples.long_wait

脚本在临时 SQLite 状态上启动真实 HTTP 服务，使用真实线程和真实时钟，
全部断言通过时退出码为 0。
"""

import base64
import hashlib
import json
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mantlecut.server import Server
from mantlecut.storage import Storage

SLUG_W = "lw-widen-room"
SLUG_S = "lw-settle-room"
DC = "room-7"

BASE = {
    "poll_ms": 2000, "flush_ms": 8000, "inflight": 64, "burst": 24,
    "upstream": "collector-main", "sampling": 100,
}
CANDIDATE_BASE = dict(BASE, burst=30, sampling=80)
CANDIDATE_LAYERS = [
    {"id": "room-shape", "priority": 10, "when": {"site": DC},
     "patch": {"flush_ms": 12000}},
]

PASS = 0


def check(condition, message):
    global PASS
    if not condition:
        raise AssertionError(message)
    PASS += 1
    print(f"  ✓ {message}")


def http(url, path, data=None, *, token=None, timeout=30, headers=None, query=""):
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    body = None
    if isinstance(data, dict):
        body = json.dumps(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(data, (bytes, str)):
        body = data if isinstance(data, bytes) else data.encode("utf-8")
    request = Request(url + path + query, data=body, headers=hdrs,
                      method="POST" if body is not None else "GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, (json.loads(raw) if raw else None)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def artifact(offer):
    raw = base64.b64decode(offer["body_b64"], validate=True)
    check(hashlib.sha256(raw).hexdigest() == offer["sha256"], "制品 Base64 解码后摘要与响应一致")
    return json.loads(raw)


class Harness:
    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="mantlecut-longwait-")
        self.tmp = self._tmp.name
        self.storage = Storage(Path(self.tmp) / "state.sqlite3")
        self.server = Server(0, self.storage, ttl_ms=120_000)
        self.worker = threading.Thread(target=self.server.serve_forever,
                                      kwargs={"poll_interval": 0.02}, daemon=True)
        self.worker.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.pool = ThreadPoolExecutor(max_workers=8)

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=3)
        self._tmp.cleanup()

    def api(self, slug, path="", data=None, *, timeout=30):
        return http(self.url, f"/api/channels/{slug}{path}", {} if data is None else data,
                    timeout=timeout)

    def get_api(self, slug, path="", *, timeout=30):
        return http(self.url, f"/api/channels/{slug}{path}", None, timeout=timeout)

    def agent(self, slug, node, action, data=None, *, token=None, timeout=30, query="", headers=None):
        return http(self.url, f"/agents/{slug}/{node}/{action}", {} if data is None else data,
                    token=token, timeout=timeout, query=query, headers=headers)

    def make_line(self, slug, title="长轮询核验线"):
        status, body = http(self.url, "/api/channels", {"slug": slug, "title": title})
        check(status == 200, f"创建配置线 {slug}")

    def stable_line(self, slug):
        """建线、封存稳态 R1，并在空名册上走完扩大/切稳，使 stable_release=R1。"""
        _, revision = self.api(slug, "/revisions", {"title": "稳态 v1", "base": BASE, "layers": []})
        status, sealed = self.api(slug, f"/revisions/{revision['id']}/seal",
                                  {"generation": revision["generation"]})
        check(status == 200 and sealed["signature"], "稳态版本封存")
        _, release = self.api(slug, "/releases", {"revision": revision["id"], "fraction": 100})
        self.api(slug, f"/releases/{release['id']}/widen", {})
        status, settled = self.api(slug, f"/releases/{release['id']}/settle", {})
        check(status == 200 and settled["stage"] == "stable", "空名册初始化稳态并切稳")
        _, overview = self.get_api(slug)
        check(overview["channel"]["stable_release"] == release["id"], "稳态引用指向 R1")
        return release["id"]

    def register(self, slug, node, *, site=DC, wire=2):
        status, body = self.api(slug, "/subscribers",
                                {"node": node, "wire": wire, "tags": {"site": site, "room": "rack-1"}})
        check(status == 200 and body["key"], f"登记端 {node} 并取得领取密钥")
        return body["key"]

    def start_candidate(self, slug, revision_id):
        status, release = self.api(slug, "/releases", {"revision": revision_id, "fraction": 50})
        check(status == 200 and release["stage"] == "trial", "启动 50% 试发并冻结席位")
        trial = [seat["node"] for seat in release["seats"] if seat["trial"]]
        check(len(release["seats"]) == 2 and len(trial) == 1,
              f"两个启用端冻结为两席、向上取整一个试发席（实际席位 {len(release['seats'])}）")
        return release

    def bring_current(self, slug, node, key, release_id):
        status, offer = self.agent(slug, node, "pull", token=key)
        check(status == 200 and offer.get("kind") == "offer" and offer["release"] == release_id,
              f"{node} 立即领取目标 {release_id} 的制品")
        status, receipt = self.agent(slug, node, "receipts", {
            "seq": offer["seq"], "sha256": offer["sha256"], "result": "applied"}, token=key)
        check(status == 200 and not receipt.get("replayed"), f"{node} 应用回执落账")
        return offer

    def wait(self, slug, node, key, wait_ms, *, transport="body"):
        """在线程里发起一次等待拉取，返回 future，结果含结束时刻。"""
        def call():
            started = time.monotonic()
            if transport == "body":
                status, reply = self.agent(slug, node, "pull", {"wait_ms": wait_ms},
                                          token=key, timeout=wait_ms / 1000 + 15)
            elif transport == "query":
                status, reply = self.agent(slug, node, "pull", {}, token=key,
                                           timeout=wait_ms / 1000 + 15, query=f"?wait_ms={wait_ms}")
            else:
                status, reply = self.agent(slug, node, "pull", {}, token=key,
                                           timeout=wait_ms / 1000 + 15,
                                           headers={"X-Wait-Ms": str(wait_ms)})
            return {"node": node, "started": started, "ended": time.monotonic(),
                    "status": status, "reply": reply}
        return self.pool.submit(call)


def timeline_widen_withdraw(h: Harness):
    print("\n[时间线一] 扩大唤醒候选端 + 后登记端继续等稳态 + 撤回落在重新等待交界")
    h.make_line(SLUG_W)
    stable_id = h.stable_line(SLUG_W)

    key_a = h.register(SLUG_W, "room-a")
    key_t = h.register(SLUG_W, "room-t")

    _, revision = h.api(SLUG_W, "/revisions",
                        {"title": "机房形变试发", "base": CANDIDATE_BASE, "layers": CANDIDATE_LAYERS})
    h.api(SLUG_W, f"/revisions/{revision['id']}/seal", {"generation": revision["generation"]})
    release = h.start_candidate(SLUG_W, revision["id"])
    release_id = release["id"]
    trial_node = next(seat["node"] for seat in release["seats"] if seat["trial"])
    candidate_node = "room-t" if trial_node == "room-a" else "room-a"
    keys = {"room-a": key_a, "room-t": key_t}
    key_candidate, key_trial = keys[candidate_node], keys[trial_node]
    print(f"  试发席（门槛端）={trial_node}；扩大时进候选的冻结非试发端={candidate_node}")

    # 试发席先确认，扩大门槛才放行。
    h.bring_current(SLUG_W, trial_node, key_trial, release_id)

    # 候选端扩大前目标是稳态 R1：领取并应用，进入 current 空闲，随后才能“正在等”。
    stable_offer = h.bring_current(SLUG_W, candidate_node, key_candidate, stable_id)
    stable_sha = stable_offer["sha256"]
    status, idle = h.agent(SLUG_W, candidate_node, "pull", token=key_candidate)
    check(status == 200 and idle == {"kind": "idle", "reason": "current", "release": stable_id},
          "候选端稳态签收后普通拉取立即返回 current")

    # 发布启动后才登记的同机房端：无席位，目标仍是稳态。
    key_late = h.register(SLUG_W, "room-late")
    status, roster = h.get_api(SLUG_W, f"/releases/{release_id}")
    check(all(seat["node"] != "room-late" for seat in roster["seats"]), "后登记端不进入本轮冻结席位")
    h.bring_current(SLUG_W, "room-late", key_late, stable_id)
    status, idle_late = h.agent(SLUG_W, "room-late", "pull", token=key_late)
    check(idle_late.get("reason") == "current", "后登记端也处于稳态 current，可进入等待")

    # 旧客户端不带等待参数：必须立即返回。
    t0 = time.monotonic()
    status, legacy = h.agent(SLUG_W, candidate_node, "pull", token=key_candidate, timeout=5)
    legacy_ms = (time.monotonic() - t0) * 1000
    check(status == 200 and legacy.get("reason") == "current" and legacy_ms < 2000,
          f"旧客户端立即拉取（{legacy_ms:.1f} ms 返回，仍是 current 空闲）")

    # 非法等待参数应被拒绝，而不是退化成挂起。
    status, bad = h.agent(SLUG_W, candidate_node, "pull", {"wait_ms": 5}, token=key_candidate)
    check(status == 400 and bad["error"] == "invalid_wait", "越界等待时长返回 400")

    # 两个同机房端同时挂起等待：A 用 JSON 体，B 用查询参数。
    fut_a = h.wait(SLUG_W, candidate_node, key_candidate, 12_000, transport="body")
    fut_b = h.wait(SLUG_W, "room-late", key_late, 7_000, transport="query")
    time.sleep(1.0)  # 确保两个请求都已进入服务端等待

    # 等待期间控制面正常操作：后台持续轮询读 + 写草稿 + 暂停/恢复门槛端。
    poll_ok = 0
    stages_seen = set()
    poll_stop = threading.Event()

    def control_poll():
        nonlocal poll_ok
        while not poll_stop.is_set():
            try:
                st, body = h.get_api(SLUG_W, f"/releases/{release_id}")
                if st == 200:
                    poll_ok += 1
                    stages_seen.add(body["stage"])
            except Exception:
                pass
            time.sleep(0.05)

    poller = threading.Thread(target=control_poll, daemon=True)
    poller.start()
    try:
        st, events = h.get_api(SLUG_W, "/events")
        check(st == 200 and len(events["events"]) > 0, "等待期间审计事件可查")
        st, _ = h.api(SLUG_W, "/revisions", {"title": "等待期间草稿", "base": BASE, "layers": []})
        check(st == 200, "等待期间控制面可创建草稿")
        st, _ = h.api(SLUG_W, f"/subscribers/{trial_node}/pause", {"paused": True})
        check(st == 200, "等待期间可暂停订阅端")
        st, _ = h.api(SLUG_W, f"/subscribers/{trial_node}/pause", {"paused": False})
        check(st == 200, "等待期间可恢复订阅端")

        # 扩大：候选端 A 应被及时唤醒并拿到 R2；后登记端 B 不应拿到 R2。
        event_t0 = time.monotonic()
        st, wide = h.api(SLUG_W, f"/releases/{release_id}/widen", {})
        check(st == 200 and wide["stage"] == "wide", "试发席位全部确认后扩大成功")

        res_a = fut_a.result(timeout=12)
        reaction_a = res_a["ended"] - event_t0
        check(res_a["status"] == 200 and res_a["reply"].get("kind") == "offer"
              and res_a["reply"]["release"] == release_id,
              f"扩大时进候选的等待端及时领到扩大件（扩大请求发出到收件约 {reaction_a * 1000:.0f} ms）")
        check(reaction_a < 1.0, f"等待在目标变化后及时结束（{reaction_a * 1000:.0f} ms < 1000 ms）")
        offer_a = res_a["reply"]
        value_a = artifact(offer_a)
        check(value_a["burst"] == 30 and value_a["sampling"] == 80 and value_a["flush_ms"] == 12000,
              "交付的是按该机房标签合成的扩大目标字节（burst=30/sampling=80/flush=12000）")

        time.sleep(0.8)
        check(not fut_b.done(), "扩大后后登记端仍在等待，未被唤醒发候选件")
        check(poll_ok > 10, f"等待期间控制面轮询持续成功（{poll_ok} 次 200）")
        check({"trial", "wide"} <= stages_seen, f"轮询观察到阶段切换 {sorted(stages_seen)}")

        # A 应用扩大件，然后立刻发起新一轮等待——撤回就放在这个“重新开始等待”的交界。
        st, _ = h.agent(SLUG_W, candidate_node, "receipts", {
            "seq": offer_a["seq"], "sha256": offer_a["sha256"], "result": "applied"},
            token=key_candidate)
        check(st == 200, "候选端应用扩大件并回执")
        fut_a2 = h.wait(SLUG_W, candidate_node, key_candidate, 12_000, transport="body")
        time.sleep(0.6)  # 新等待已挂起

        withdraw_t0 = time.monotonic()
        st, withdrawn = h.api(SLUG_W, f"/releases/{release_id}/withdraw", {})
        check(st == 200 and withdrawn["stage"] == "withdrawn", "在 A 重新等待的交界撤回发布")
        res_a2 = fut_a2.result(timeout=12)
        reaction_a2 = res_a2["ended"] - withdraw_t0
        check(res_a2["status"] == 200 and res_a2["reply"].get("kind") == "offer"
              and res_a2["reply"]["release"] == stable_id,
              "撤回唤醒重新等待的端并补领上一稳态 R1（没有漏掉变化）")
        check(reaction_a2 < 1.0, f"撤回后等待及时结束（{reaction_a2 * 1000:.0f} ms < 1000 ms）")
        offer_a2 = res_a2["reply"]
        check(offer_a2["sha256"] == stable_sha,
              "撤回补发的稳态字节与此前稳态领取件摘要完全一致（没有给错件）")
        value_a2 = artifact(offer_a2)
        check(value_a2["burst"] == 24 and value_a2["flush_ms"] == 8000 and value_a2["sampling"] == 100,
              "补发件内容确为撤回前稳态，而非已撤回的候选配置")

        # B 的目标在撤回前后都是稳态 R1 且它已 current：唤醒后重新挂起，时限到返回空闲，
        # 全过程不得出现 R2 件。
        res_b = fut_b.result(timeout=9)
        reply_b = res_b["reply"]
        check(res_b["status"] == 200 and reply_b.get("kind") == "idle"
              and reply_b.get("release") == stable_id,
              f"后登记端等待时限内始终只面对稳态（最终 {reply_b.get('reason')}）")
        check(reply_b.get("release") != release_id, "后登记端全程没有收到扩大/撤回候选件")
    finally:
        poll_stop.set()
        poller.join(timeout=2)


def timeline_settle_late(h: Harness):
    print("\n[时间线二] 后登记端穿过扩大继续等稳态，切稳时及时拿到新稳态")
    h.make_line(SLUG_S)
    stable_id = h.stable_line(SLUG_S)

    # 发布启动前只有两个启用端，构成两席（一个试发、一个非试发冻结席）。
    key_a = h.register(SLUG_S, "settle-a")
    key_t = h.register(SLUG_S, "settle-t")
    keys = {"settle-a": key_a, "settle-t": key_t}

    _, revision = h.api(SLUG_S, "/revisions",
                        {"title": "切稳候选", "base": CANDIDATE_BASE, "layers": CANDIDATE_LAYERS})
    h.api(SLUG_S, f"/revisions/{revision['id']}/seal", {"generation": revision["generation"]})
    release = h.start_candidate(SLUG_S, revision["id"])
    release_id = release["id"]
    trial_node = next(seat["node"] for seat in release["seats"] if seat["trial"])
    non_trial = next(seat["node"] for seat in release["seats"] if not seat["trial"])
    key_trial, key_non_trial = keys[trial_node], keys[non_trial]

    h.bring_current(SLUG_S, trial_node, key_trial, release_id)
    h.bring_current(SLUG_S, non_trial, key_non_trial, stable_id)
    h.agent(SLUG_S, non_trial, "pull", token=key_non_trial)  # 再次拉取确认 current

    # 发布启动后登记的端：不进席位，先把稳态签收，再以请求头形态发起等待。
    key_late = h.register(SLUG_S, "settle-late")
    status, roster = h.get_api(SLUG_S, f"/releases/{release_id}")
    check(all(seat["node"] != "settle-late" for seat in roster["seats"]), "后登记端不在冻结席位")
    h.bring_current(SLUG_S, "settle-late", key_late, stable_id)

    fut_b = h.wait(SLUG_S, "settle-late", key_late, 12_000, transport="header")
    time.sleep(1.0)

    st, wide = h.api(SLUG_S, f"/releases/{release_id}/widen", {})
    check(st == 200 and wide["stage"] == "wide", "扩大成功（试发席已确认）")
    time.sleep(1.0)
    check(not fut_b.done(), "扩大不改变后登记端的目标，等待继续")

    # 切稳门槛要求全部冻结席位确认：非试发冻结端在 wide 下领取并应用 R2。
    status, wide_offer = h.agent(SLUG_S, non_trial, "pull", token=key_non_trial)
    check(status == 200 and wide_offer.get("release") == release_id, "冻结非试发端扩大后可领候选件")
    st, _ = h.agent(SLUG_S, non_trial, "receipts", {
        "seq": wide_offer["seq"], "sha256": wide_offer["sha256"], "result": "applied"},
        token=key_non_trial)
    check(st == 200, "全部冻结席位确认")

    settle_t0 = time.monotonic()
    st, settled = h.api(SLUG_S, f"/releases/{release_id}/settle", {})
    check(st == 200 and settled["stage"] == "stable" and settled["confirmed"] == 2,
          "全体冻结席位确认后切稳")

    res_b = fut_b.result(timeout=12)
    reaction = res_b["ended"] - settle_t0
    check(res_b["status"] == 200 and res_b["reply"].get("kind") == "offer"
          and res_b["reply"]["release"] == release_id,
          f"后登记端的等待在切稳时及时结束并领到新稳态（切稳请求发出到收件约 {reaction * 1000:.0f} ms）")
    check(reaction < 1.0, f"切稳唤醒及时（{reaction * 1000:.0f} ms < 1000 ms）")
    value = artifact(res_b["reply"])
    check(value["burst"] == 30 and value["flush_ms"] == 12000,
          "后登记端拿到的是切稳版本按其标签合成的正确制品")


def run_checks():
    """启动临时实例并跑完两条核验时间线；断言失败会抛出 AssertionError。"""
    h = Harness()
    try:
        timeline_widen_withdraw(h)
        timeline_settle_late(h)
    finally:
        h.close()
    print(f"\n全部长轮询核验通过（{PASS} 项断言）。")


def main():
    run_checks()


if __name__ == "__main__":
    main()
