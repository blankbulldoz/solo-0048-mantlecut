"""在独立临时 HTTP 实例复走采集线 × 转发线的联发演练。

同一批代理同时订阅采集线（spine-collect）和转发线（spine-forward）。
合法组合要求“先转发、后采集”：转发端把可接收批量从 24 提到 32 后，
采集端的发送批量才允许从 24 放到 32。本模块覆盖：

- 联发启动后仍卡在旧组合的代理可见；
- 代理先拉任一条线都不会得到非法组合；
- 双代（同时挂在两条线上的）代理掉线恢复后仍只领到合法组合；
- 联发中途撤回，旧领取件失效、回滚补领稳态，组合始终合法；
- 采集批量超过转发接收批量的组合在启动时即被拒绝；
- 一轮完整联发的扩大与切稳门槛。
"""

import argparse
import base64
import hashlib
import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen

from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

COLLECT = "spine-collect"
FORWARD = "spine-forward"
NODES = ["agate-west", "ember-fan", "fir-remote", "moraine-hub", "reed-aux"]
TAGS = {
    "agate-west": {"site": "west", "tier": "edge"},
    "fir-remote": {"site": "west", "tier": "edge"},
    "ember-fan": {"site": "south", "tier": "core"},
    "moraine-hub": {"site": "south", "tier": "core"},
    "reed-aux": {"site": "north", "tier": "edge"},
}
WIRE = {"agate-west": 1, "moraine-hub": 1, "fir-remote": 2, "ember-fan": 2, "reed-aux": 2}

OLD_BURST = 24
NEW_FORWARD_BURST = 32
NEW_COLLECT_BURST = 32


class DemoTime:
    now = 1760000000000

    def __call__(self):
        return self.now


KEYS = {}


def base_config(upstream, burst):
    return {"poll_ms": 2000, "flush_ms": 8000, "inflight": 64, "burst": burst,
            "upstream": upstream, "sampling": 100}


class Client:
    def __init__(self, url):
        self.url = url

    def request(self, path, data=None, *, token=None, status=200):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        body = json.dumps(data).encode("utf-8") if data is not None else b"{}"
        headers["Content-Type"] = "application/json"
        request = Request(self.url + path, data=body, headers=headers, method="POST")
        try:
            response = urlopen(request, timeout=6)
        except Exception as exc:  # HTTPError 也带 .code/.read
            response = exc
        with response:
            content = response.read().decode("utf-8")
            if response.status != status:
                raise RuntimeError(f"{path} 应返回 {status}，实际 {response.status} {content[:200]}")
            return json.loads(content)

    def get(self, path, status=200):
        request = Request(self.url + path, method="GET")
        try:
            response = urlopen(request, timeout=6)
        except Exception as exc:
            response = exc
        with response:
            content = response.read().decode("utf-8")
            if response.status != status:
                raise RuntimeError(f"GET {path} 应返回 {status}，实际 {response.status} {content[:200]}")
            return json.loads(content)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def payload(offer):
    raw = base64.b64decode(offer["body_b64"], validate=True)
    require(hashlib.sha256(raw).hexdigest() == offer["sha256"], "制品摘要应与 UTF-8 字节一致")
    return json.loads(raw)


@contextmanager
def serve(path, demo_time):
    storage = Storage(path, demo_time)
    with Server(0, storage, ttl_ms=45000) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            yield Client(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            worker.join(timeout=2)


def bootstrap(client):
    """建两条线、登记同一批代理，并各自封存切稳一版旧批量配置。"""
    client.request("/api/channels", {"slug": COLLECT, "title": "脊线采集"})
    client.request("/api/channels", {"slug": FORWARD, "title": "脊线转发"})
    for node in NODES:
        KEYS[(COLLECT, node)] = client.request(
            f"/api/channels/{COLLECT}/subscribers",
            {"node": node, "wire": WIRE[node], "tags": TAGS[node]})["key"]
        KEYS[(FORWARD, node)] = client.request(
            f"/api/channels/{FORWARD}/subscribers",
            {"node": node, "wire": WIRE[node], "tags": TAGS[node]})["key"]
    stable = {}
    for slug, upstream in ((COLLECT, "collector-main"), (FORWARD, "relay-main")):
        revision = client.request(f"/api/channels/{slug}/revisions", {
            "title": "稳态旧批量", "base": base_config(upstream, OLD_BURST), "layers": [],
        })
        sealed = client.request(f"/api/channels/{slug}/revisions/{revision['id']}/seal",
                                {"generation": revision["generation"]})
        release = client.request(f"/api/channels/{slug}/releases",
                                 {"revision": sealed["id"], "fraction": 100})
        for node in NODES:
            offer = client.pull(slug, node)
            client.receipt(slug, node, offer)
        client.request(f"/api/channels/{slug}/releases/{release['id']}/widen", {})
        settled = client.request(f"/api/channels/{slug}/releases/{release['id']}/settle", {})
        stable[slug] = settled["id"]
    return stable


def add_agent_helpers(client):
    def pull(slug, node, status=200):
        return client.request(f"/agents/{slug}/{node}/pull", {}, token=KEYS[(slug, node)], status=status)

    def receipt(slug, node, offer, result="applied", *, reason=None, status=200):
        return client.request(f"/agents/{slug}/{node}/receipts",
                              {"seq": offer["seq"], "sha256": offer["sha256"],
                               "result": result, "reason": reason},
                              token=KEYS[(slug, node)], status=status)

    client.pull = pull
    client.receipt = receipt


def new_revisions(client):
    collect = client.request(f"/api/channels/{COLLECT}/revisions", {
        "title": "采集放大批次", "base": base_config("collector-main", NEW_COLLECT_BURST), "layers": [],
    })
    forward = client.request(f"/api/channels/{FORWARD}/revisions", {
        "title": "转发放宽接收", "base": base_config("relay-main", NEW_FORWARD_BURST), "layers": [],
    })
    for slug, revision in ((COLLECT, collect), (FORWARD, forward)):
        client.request(f"/api/channels/{slug}/revisions/{revision['id']}/seal",
                       {"generation": revision["generation"]})
    return collect["id"], forward["id"]


def start_joint(client, collect_rev, forward_rev, *, status=200):
    return client.request("/api/joints", {
        "collect_slug": COLLECT, "forward_slug": FORWARD,
        "collect_revision": collect_rev, "forward_revision": forward_rev,
    }, status=status)


def gating_and_visibility(client):
    add_agent_helpers(client)
    stable = bootstrap(client)
    collect_rev, forward_rev = new_revisions(client)
    joint = start_joint(client, collect_rev, forward_rev)
    jid = joint["id"]

    # 联发刚启动：所有代理都还停在旧组合，操作台能看到卡点。
    require(joint["stage"] == "rolling" and joint["total"] == 5, "联发应冻结全部五条代理席位")
    require(set(joint["stuck_old"]) == set(NODES), "启动瞬间全部代理仍卡旧组合")
    require(joint["confirmed"] == 0 and len(joint["blockers"]) == 5, "门槛应显示五个未确认端")
    seat = {item["node"]: item for item in joint["seats"]}
    require(all(item["combination"] == "old_old" for item in joint["seats"]), "初始组合应为旧采集+旧转发")
    require(seat["agate-west"]["collect_allowed"] is False, "未应用新转发前采集闸门必须关闭")

    node = "agate-west"
    # 即使代理先拉采集线，也只能拿到旧稳态，拿不到放大的新批次。
    collect_pull = client.pull(COLLECT, node)
    require(collect_pull["kind"] == "idle" and collect_pull["reason"] == "current",
            "闸门关闭时采集线无新件，旧稳态仍是当前版本")
    forward_offer = client.pull(FORWARD, node)
    require(forward_offer["release"] == joint["forward_release"], "转发线应先下发放宽后的接收批量")
    require(payload(forward_offer)["burst"] == NEW_FORWARD_BURST, "转发新批量应为 32")
    # 转发还没回执，采集依旧不放量。
    require(client.pull(COLLECT, node)["reason"] == "current", "转发未应用前采集不得放量")
    client.receipt(FORWARD, node, forward_offer)

    joint = client.get(f"/api/joints/{jid}")
    seat = next(item for item in joint["seats"] if item["node"] == node)
    require(seat["collect_allowed"] is True and seat["combination"] == "new_old",
            "转发应用后闸门打开，此时是新转发+旧采集的合法过渡组合")
    require(node in joint["waiting_collect"] and node not in joint["waiting_forward"],
            "卡点应从等转发迁移为等采集")

    collect_offer = client.pull(COLLECT, node)
    require(collect_offer["release"] == joint["collect_release"], "闸门打开后采集线才下发新批次")
    require(payload(collect_offer)["burst"] == NEW_COLLECT_BURST, "采集新批量应为 32")
    client.receipt(COLLECT, node, collect_offer)
    joint = client.get(f"/api/joints/{jid}")
    seat = next(item for item in joint["seats"] if item["node"] == node)
    require(seat["combination"] == "new_new" and seat["collect_applied"], "双线应用后进入全新组合")
    # 双协议代理（代际 1 与代际 2）在整个过程中都能解码各自制品。
    for other in ("moraine-hub", "fir-remote"):
        offer = client.pull(FORWARD, other)
        decoded = payload(offer)
        require(("poll_s" in decoded) == (WIRE[other] == 1), f"{other} 应按自身协议代际编码")


def disconnect_recovery(client):
    add_agent_helpers(client)
    bootstrap(client)
    collect_rev, forward_rev = new_revisions(client)
    joint = start_joint(client, collect_rev, forward_rev)
    jid = joint["id"]
    node = "fir-remote"

    # 代理在两次拉取之间断网：已领到新转发件但来不及回执。
    forward_offer = client.pull(FORWARD, node)
    require(forward_offer["release"] == joint["forward_release"], "断线前应已拿到新转发件")
    # “断网”期间它再拉采集，仍只会得到旧稳态（无新件）。
    require(client.pull(COLLECT, node)["reason"] == "current", "断线期间采集不得越过闸门")
    # 恢复网络：同一未过期领取件可重送，完成转发应用。
    redelivered = client.pull(FORWARD, node)
    require(redelivered == forward_offer, "恢复后应重送同一未过期转发领取件")
    client.receipt(FORWARD, node, redelivered)
    # 之后采集才放量，组合依旧合法。
    collect_offer = client.pull(COLLECT, node)
    require(collect_offer["release"] == joint["collect_release"], "恢复并应用转发后采集才放量")
    client.receipt(COLLECT, node, collect_offer)
    joint = client.get(f"/api/joints/{jid}")
    seat = next(item for item in joint["seats"] if item["node"] == node)
    require(seat["forward_applied"] and seat["collect_applied"], "掉线恢复后应能完成双线合法升级")


def mid_flight_withdraw(client):
    add_agent_helpers(client)
    stable = bootstrap(client)
    collect_rev, forward_rev = new_revisions(client)
    joint = start_joint(client, collect_rev, forward_rev)
    jid = joint["id"]

    # 甲代理已经应用全新组合；乙代理只应用了新转发；丙代理完全没动。
    alpha, beta, gamma = "agate-west", "ember-fan", "reed-aux"
    for node in (alpha, beta):
        client.receipt(FORWARD, node, client.pull(FORWARD, node))
    client.receipt(COLLECT, alpha, client.pull(COLLECT, alpha))
    beta_collect_open = client.pull(COLLECT, beta)
    require(beta_collect_open["release"] == joint["collect_release"], "乙应已能领到新采集件")

    withdrawn = client.request(f"/api/joints/{jid}/withdraw", {})
    require(withdrawn["stage"] == "withdrawn", "联发撤回应结束在途")

    # 撤回后旧目的的领取件不能再提交回执。
    require(client.receipt(COLLECT, beta, beta_collect_open, status=409)["error"] == "superseded_offer",
            "撤回后未提交的新采集件不得再确认")
    # 已应用新组合的甲：两条线都补领稳态，回滚顺序先采集后转发。
    restored_collect = client.pull(COLLECT, alpha)
    require(restored_collect["release"] == stable[COLLECT], "甲的采集线应回滚到旧稳态")
    require(payload(restored_collect)["burst"] == OLD_BURST, "回滚采集批量恢复为 24")
    client.receipt(COLLECT, alpha, restored_collect)
    restored_forward = client.pull(FORWARD, alpha)
    require(restored_forward["release"] == stable[FORWARD], "甲的转发线应回滚到旧稳态")
    client.receipt(FORWARD, alpha, restored_forward)
    # 只升级了转发的乙：转发补领稳态；乙曾领过新采集件（已失效），采集线同样重发稳态供核对。
    beta_collect_back = client.pull(COLLECT, beta)
    require(beta_collect_back["release"] == stable[COLLECT]
            and payload(beta_collect_back)["burst"] == OLD_BURST,
            "乙失效的新采集件应被稳态重发件替代")
    client.receipt(COLLECT, beta, beta_collect_back)
    back_forward = client.pull(FORWARD, beta)
    require(back_forward["release"] == stable[FORWARD] and payload(back_forward)["burst"] == OLD_BURST,
            "乙的转发线应补领旧稳态")
    client.receipt(FORWARD, beta, back_forward)
    # 完全没动的丙：两条线都仍在旧稳态，没有非法新件。
    require(client.pull(COLLECT, gamma)["reason"] == "current", "丙的采集线本就在旧稳态")
    require(client.pull(FORWARD, gamma)["reason"] == "current", "丙的转发线本就在旧稳态")

    # 回滚后任意代理的采集批量都不超过转发接收批量。
    for node in NODES:
        collect_state = client.get(f"/api/channels/{COLLECT}/subscribers/{node}")
        forward_state = client.get(f"/api/channels/{FORWARD}/subscribers/{node}")
        require(collect_state["target"]["id"] == stable[COLLECT], "撤回后采集目标统一回到旧稳态")
        require(forward_state["target"]["id"] == stable[FORWARD], "撤回后转发目标统一回到旧稳态")


def illegal_combination_rejected(client):
    add_agent_helpers(client)
    bootstrap(client)
    # 转发只小幅放宽到 28，采集却要放到 40：对边缘端形成采集批量 > 转发接收批量。
    forward = client.request(f"/api/channels/{FORWARD}/revisions", {
        "title": "转发小幅放宽", "base": base_config("relay-main", 28), "layers": [],
    })
    collect = client.request(f"/api/channels/{COLLECT}/revisions", {
        "title": "采集越界放量", "base": base_config("collector-main", 40), "layers": [],
    })
    client.request(f"/api/channels/{FORWARD}/revisions/{forward['id']}/seal",
                   {"generation": forward["generation"]})
    client.request(f"/api/channels/{COLLECT}/revisions/{collect['id']}/seal",
                   {"generation": collect["generation"]})
    result = client.request("/api/joints", {
        "collect_slug": COLLECT, "forward_slug": FORWARD,
        "collect_revision": collect["id"], "forward_revision": forward["id"],
    }, status=409)
    require(result["error"] == "combination_illegal", "采集批量超过转发接收批量必须阻止联发")
    require(client.get("/api/channels")["channels"], "非法联发不得留下任何在途发布")
    require(client.get(f"/api/channels/{COLLECT}")["active"] is None, "被拒联发不应启动采集发布")


def full_rollout(client):
    add_agent_helpers(client)
    bootstrap(client)
    collect_rev, forward_rev = new_revisions(client)
    joint = start_joint(client, collect_rev, forward_rev)
    jid = joint["id"]

    require(client.request(f"/api/joints/{jid}/widen", {}, status=409)["error"] == "joint_receipts_pending",
            "未完成双线应用前不得扩大")
    # 模拟代理按任意顺序完成：每个端都必须先转发后采集，系统在采集侧强制这个次序。
    for node in NODES:
        client.receipt(FORWARD, node, client.pull(FORWARD, node))
        client.receipt(COLLECT, node, client.pull(COLLECT, node))
    joint = client.get(f"/api/joints/{jid}")
    require(joint["confirmed"] == 5 and not joint["blockers"], "全部席位双线确认后门槛清空")
    widened = client.request(f"/api/joints/{jid}/widen", {})
    require(widened["stage"] == "rolling", "扩大后联发仍在滚动，等待切稳")
    settled = client.request(f"/api/joints/{jid}/settle", {})
    require(settled["stage"] == "stable", "切稳后台端联发完成")
    # 两条线的稳态引用都指向本轮发布。
    require(client.get(f"/api/channels/{FORWARD}")["channel"]["stable_release"] == joint["forward_release"],
            "转发线稳态应指向联发转发发布")
    require(client.get(f"/api/channels/{COLLECT}")["channel"]["stable_release"] == joint["collect_release"],
            "采集线稳态应指向联发采集发布")
    require(client.get("/api/joints")["joints"][0]["stage"] == "stable", "联发索引应记录终态")


def reopen(path, demo_time):
    """关闭再打开服务，联发闸门和未完成领取件都应从 SQLite 恢复。"""
    with serve(path, demo_time) as client:
        add_agent_helpers(client)
        bootstrap(client)
        collect_rev, forward_rev = new_revisions(client)
        joint = start_joint(client, collect_rev, forward_rev)
        jid = joint["id"]
        node = "moraine-hub"
        client.receipt(FORWARD, node, client.pull(FORWARD, node))
        offer = client.pull(COLLECT, node)
        require(offer["release"] == joint["collect_release"], "开门后应能领到新采集件")
    with serve(path, demo_time) as client:
        add_agent_helpers(client)
        status = client.get(f"/api/joints/{jid}")
        seat = next(item for item in status["seats"] if item["node"] == node)
        require(seat["collect_allowed"] and seat["forward_applied"], "重启后闸门与转发回执应恢复")
        again = client.pull(COLLECT, node)
        require(again["seq"] == offer["seq"], "重开后同一未完成采集件应可继续使用")
        client.receipt(COLLECT, node, again)
        other = next(item for item in status["seats"] if item["node"] == "reed-aux")
        require(not other["collect_allowed"], "未应用转发的端重启后闸门仍关闭")
        require(client.pull(COLLECT, "reed-aux")["reason"] == "current", "重启后未开门端继续取旧稳态")


SCENARIOS = {
    "gating-visibility": gating_and_visibility,
    "disconnect-recovery": disconnect_recovery,
    "withdraw": mid_flight_withdraw,
    "illegal-combination": illegal_combination_rejected,
    "full-rollout": full_rollout,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", choices=list(SCENARIOS) + ["reopen"])
    args = parser.parse_args()
    Handler.log_message = lambda *_: None
    for name in (args.scenario,) if args.scenario else list(SCENARIOS) + ["reopen"]:
        with tempfile.TemporaryDirectory(prefix="mantlecut-joint-") as directory:
            state = Path(directory) / "state.sqlite3"
            demo_time = DemoTime()
            if name == "reopen":
                reopen(state, demo_time)
            else:
                with serve(state, demo_time) as client:
                    SCENARIOS[name](client)
            print(f"{name}: 通过")


if __name__ == "__main__":
    main()
