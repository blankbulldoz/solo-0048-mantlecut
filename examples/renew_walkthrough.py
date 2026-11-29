"""领取件续期（renew）场景复走。

在临时的真实 HTTP 实例上验证：
- 续期只对同一件生效一次，硬截止始终从首次发件起算；
- 很早请求与临近过期才请求两种时点各自的可用窗口；
- 续期应答丢失后的并发重送只产生一次延期；
- 硬截止两侧（前一毫秒／当点）的签收；
- 续期和撤回交错时旧件仍可用或已失效的边界。
"""

import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mantlecut.seed import SLUG, key, seed
from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

TTL_MS = 1000
LINE = "/api/channels/" + SLUG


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
        body = json.dumps(data).encode("utf-8") if data is not None else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = urlopen(Request(self.url + path, data=body, headers=headers), timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            content = response.read().decode("utf-8")
            if response.status != status:
                raise RuntimeError(f"{path} 应返回 {status}，实际 {response.status} {content[:200]}")
            return json.loads(content)

    def pull(self, node):
        return self.request(f"/agents/{SLUG}/{node}/pull", {}, token=key(node))

    def renew(self, node, seq, *, status=200):
        return self.request(f"/agents/{SLUG}/{node}/renew", {"seq": seq}, token=key(node), status=status)

    def receipt(self, node, offer, *, status=200):
        return self.request(
            f"/agents/{SLUG}/{node}/receipts",
            {"seq": offer["seq"], "sha256": offer["sha256"], "result": "applied"},
            token=key(node), status=status,
        )

    def control(self, path, data, *, status=200):
        return self.request(LINE + path, data, status=status)

    def state(self, node):
        return self.request(f"{LINE}/subscribers/{node}")


@contextmanager
def serve(path, demo_time):
    storage = Storage(path, demo_time)
    seed(storage)
    with Server(0, storage, ttl_ms=TTL_MS) as server:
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


def fresh_release(demo):
    """撤回种子在途发布后另起一轮 100% 试发，返回全部未确认的冻结席位。"""
    demo.control("/releases/2/withdraw", {})
    release = demo.control("/releases", {"revision": 1, "fraction": 100})
    return release["id"], [seat["node"] for seat in release["seats"] if seat["trial"]]


def open_offer(demo, node):
    """领到一件针对在途发布的开放领取件。"""
    offer = demo.pull(node)
    if offer.get("kind") != "offer":
        raise RuntimeError(f"{node} 未能领到在途领取件：{offer}")
    return offer


def hard_deadline_and_two_request_timings(demo):
    """两种请求时点：很早发现慢 vs 临近过期才开口。"""
    _, nodes = fresh_release(demo)
    early_node, late_node = nodes[0], nodes[1]

    # 时点一：发出后 100ms 就发现链路慢，立刻续期。
    early = open_offer(demo, early_node)
    issued = demo.demo_time.now
    require(early["expires_ms"] == issued + TTL_MS and early["hard_deadline_ms"] == issued + TTL_MS,
            "首发件的到期点与硬截止应同为 issued + TTL")
    require(early["renewals"] == 0, "新领取件尚未续期")

    demo.demo_time.now = issued + 100
    early_renewed = demo.renew(early_node, early["seq"])
    # now+TTL = issued+1100 超过硬上限 issued+1000，续期被硬上限截断——到期点不动。
    require(early_renewed["expires_ms"] == issued + TTL_MS == early_renewed["hard_deadline_ms"],
            "很早请求时续期窗口受硬上限截断，只能用到首次发件 + TTL")
    require(early_renewed["renewals"] == 1 and early_renewed["replayed"] is False, "首次续期应落账")

    # 续过一次后再来的续期请求走幂等回放通道，不会第二次延期。
    demo.demo_time.now = issued + 200
    replay = demo.renew(early_node, early["seq"])
    require(replay["replayed"] is True and replay["expires_ms"] == issued + TTL_MS,
            "同一件只能续一次，重复请求回放已持久化的续期结果")
    demo.receipt(early_node, early_renewed)

    # 时点二：另一个端一直撑到距原到期只剩 50ms 才开口。
    late = open_offer(demo, late_node)
    late_issued = demo.demo_time.now  # 全局时钟已前进，硬截止 = late_issued + TTL
    demo.demo_time.now = late_issued + 950
    late_renewed = demo.renew(late_node, late["seq"])
    # now+TTL = late_issued+1950 晚于硬截止 late_issued+1000，截到硬截止，只多出 50ms。
    require(late_renewed["expires_ms"] == late_issued + TTL_MS == late_renewed["hard_deadline_ms"],
            "临近过期才请求时，硬截止仍从首次发件起算")
    require(late_renewed["expires_ms"] - demo.demo_time.now == 50, "晚请求的剩余窗口应只有 50ms")
    demo.receipt(late_node, late_renewed)


def concurrent_renew_retry(demo):
    """续期应答丢失：并发重送同一续期请求，只允许一次延期。"""
    _, nodes = fresh_release(demo)
    node, other = nodes[0], nodes[1]
    offer = open_offer(demo, node)
    issued = demo.demo_time.now

    def send_renew(_):
        return demo.renew(node, offer["seq"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(send_renew, range(4)))
    flags = sorted(reply["replayed"] for reply in replies)
    require(flags == [False, True, True, True], "并发重送只有一笔真正续期，其余为幂等回放")
    require(len({reply["expires_ms"] for reply in replies}) == 1, "所有应答看到同一个到期点")
    stored = next(item for item in demo.state(node)["offers"] if item["seq"] == offer["seq"])
    require(stored["renewals"] == 1 and stored["expires_ms"] == issued + TTL_MS,
            "持久层只记录一次续期，硬截止不变")
    open_rows = [item for item in demo.state(node)["offers"] if item["state"] == "open"]
    require(len(open_rows) == 1 and open_rows[0]["seq"] == offer["seq"], "续期不产生新领取件，仍是同一件开放件")

    # 件已被正常应用（终态）后再来的续期不能复活它。
    finished = open_offer(demo, other)
    demo.receipt(other, finished)
    require(demo.renew(other, finished["seq"], status=409)["error"] == "offer_not_open",
            "已应用的领取件不能续期")


def receipts_around_hard_deadline(demo):
    """硬截止前一毫秒可签收，当点即被拒。"""
    _, nodes = fresh_release(demo)
    node, late_node = nodes[0], nodes[1]
    offer = open_offer(demo, node)
    issued = demo.demo_time.now
    demo.demo_time.now = issued + 500
    renewed = demo.renew(node, offer["seq"])
    hard = renewed["hard_deadline_ms"]
    require(renewed["expires_ms"] == hard, "续期后到期点等于硬截止")

    demo.demo_time.now = hard - 1
    accepted = demo.receipt(node, renewed)
    require(accepted["replayed"] is False and accepted["received_ms"] == hard - 1,
            "硬截止前一毫秒的签收应落账")

    # 另一件：撑到硬截止当点才签收，必须被拒，续期也救不回来。
    late_offer = open_offer(demo, late_node)
    late_issued = demo.demo_time.now
    demo.demo_time.now = late_issued + TTL_MS  # 到期当点
    require(demo.renew(late_node, late_offer["seq"], status=409)["error"] == "offer_expired",
            "到期当点无法续期")
    require(demo.receipt(late_node, late_offer, status=409)["error"] == "offer_expired",
            "硬截止当点的签收必须拒绝")
    replacement = demo.pull(late_node)
    require(replacement["seq"] > late_offer["seq"] and replacement["renewals"] == 0,
            "过期后重新领取应换发新件，续期计数归零")


def renew_then_withdraw(demo):
    """先续期后撤回：续期延长的窗口在撤回后立即失效。"""
    release_id, nodes = fresh_release(demo)
    node = nodes[0]
    offer = open_offer(demo, node)
    issued = demo.demo_time.now
    demo.demo_time.now = issued + 200
    renewed = demo.renew(node, offer["seq"])
    require(renewed["renewals"] == 1, "撤回前置应已完成续期")
    demo.demo_time.now = issued + 400
    demo.control(f"/releases/{release_id}/withdraw", {})
    # 件本身还没到硬截止，但目标已变，新回执必须拒绝。
    require(demo.receipt(node, renewed, status=409)["error"] == "superseded_offer",
            "撤回后续过期的旧件也不能再签收")
    require(demo.renew(node, offer["seq"], status=409)["error"] == "offer_not_open",
            "撤回已终结开放件，不得再为旧目标续期")
    restored = demo.pull(node)
    require(restored["release"] == 1 and restored["seq"] > offer["seq"],
            "撤回后应重领上一个稳态的新件")
    demo.receipt(node, restored)


def withdraw_then_renew_window(demo):
    """先撤回（未续期）后，旧件即使在原 TTL 窗口内也立即失效。"""
    release_id, nodes = fresh_release(demo)
    node = nodes[0]
    offer = open_offer(demo, node)
    issued = demo.demo_time.now
    demo.demo_time.now = issued + 100  # 远未过期
    demo.control(f"/releases/{release_id}/withdraw", {})
    require(demo.renew(node, offer["seq"], status=409)["error"] == "offer_not_open",
            "撤回会终结开放件，续期无法让它复活")
    require(demo.receipt(node, offer, status=409)["error"] == "superseded_offer",
            "即使旧件尚未到原到期点，撤回后签收也应拒绝")


def paused_and_unknown(demo):
    """暂停端不可续期；暂停会终结开放件；凭据绑定端身份。"""
    release_id, nodes = fresh_release(demo)
    node = nodes[0]
    offer = open_offer(demo, node)
    demo.control(f"/subscribers/{node}/pause", {"paused": True})
    require(demo.renew(node, offer["seq"], status=409)["error"] == "paused_subscriber",
            "暂停端不能续期")
    demo.control(f"/subscribers/{node}/pause", {"paused": False})
    require(demo.renew(node, offer["seq"], status=409)["error"] == "offer_not_open",
            "暂停已终结旧件，恢复后不能为其续期")
    fresh = open_offer(demo, node)
    require(fresh["seq"] > offer["seq"] and demo.renew(node, fresh["seq"])["renewals"] == 1,
            "恢复后应领取新件并可正常续期")

    require(demo.request(f"/agents/{SLUG}/no-such-node/renew", {"seq": fresh["seq"]},
                         token="whatever", status=401)["error"] == "invalid_key",
            "续期凭据仍绑定端身份")


SCENARIOS = [
    hard_deadline_and_two_request_timings,
    concurrent_renew_retry,
    receipts_around_hard_deadline,
    renew_then_withdraw,
    withdraw_then_renew_window,
    paused_and_unknown,
]


def main():
    Handler.log_message = lambda *_: None
    for scenario in SCENARIOS:
        with tempfile.TemporaryDirectory(prefix="mantlecut-renew-") as directory:
            state = Path(directory) / "state.sqlite3"
            demo_time = DemoTime()
            with serve(state, demo_time) as demo:
                scenario(demo)
        print(f"{scenario.__name__}: 通过")


if __name__ == "__main__":
    main()
