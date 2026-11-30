"""撤回后关单规则演练：在独立临时实例复走同一条事故记录。

场景（与 docs/withdrawal-closure.md 手册一一对应）：
  1. 种子实例的发布 #2 先撤回；由稳态版本复制出候选稿，封存后启动发布 #3（80% 试发）。
  2. 两台端 agate-west（值班表只记「回执请求超时」）与 fir-remote（随后暂停且联系不上）
     都在试发席位内，并且都领取了发布 #3 的候选制品，均未提交候选回执。
  3. 主管撤回发布 #3，页面重新指向稳态发布 #1。
  4. agate-west 重新领取稳态件并提交 applied，得到撤回后的新稳态证据。
  5. fir-remote 也领到了稳态重发件，但随即被暂停，回执被 paused_subscriber 拒绝；
     暂停前的所有领取件均为「目标已变」，没有任何撤回后的稳态回执。
  6. 现场补来一条代理本地落盘记录（平台外证据），脚本演示哪些结论可以变、哪些仍需等待。
  7. 最后恢复 fir-remote，演示把「等待新稳态证据」变成正式关单所需的完整动作。

运行：python3 -m examples.closure_drill
脚本只调用仓库现有 HTTP 接口，状态库位于临时目录，结束即删，不触碰默认实例。
"""

import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mantlecut.seed import SLUG, key, seed
from mantlecut.server import Server
from mantlecut.storage import Storage

LINE = "/api/channels/" + SLUG
A = "agate-west"   # 值班表仅记录「回执请求超时」的端
B = "fir-remote"   # 暂停且联系不上的端
STABLE_RELEASE = 1
TRIAL_FRACTION = 80


class DemoTime:
    """可拨动的毫秒时钟，保证领取到期、事件时间在演练中确定。"""

    now = 1760000000000

    def __call__(self):
        return self.now


class Client:
    def __init__(self, url):
        self.url = url

    def call(self, path, data=None, *, token=None, status=200):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        body = json.dumps(data).encode("utf-8") if data is not None else None
        try:
            response = urlopen(Request(self.url + path, data=body, headers=headers), timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            content = response.read().decode("utf-8")
            payload = json.loads(content)
            if response.status != status:
                raise RuntimeError(f"{path} 应返回 {status}，实际 {response.status}：{content[:200]}")
            return payload

    def pull(self, node):
        return self.call(f"/agents/{SLUG}/{node}/pull", {}, token=key(node))

    def receipt(self, node, offer, result="applied", reason=None, status=200):
        return self.call(
            f"/agents/{SLUG}/{node}/receipts",
            {"seq": offer["seq"], "sha256": offer["sha256"], "result": result, "reason": reason},
            token=key(node), status=status,
        )

    def node(self, node):
        return self.call(f"{LINE}/subscribers/{node}")

    def release(self, number):
        return self.call(f"{LINE}/releases/{number}")


@contextmanager
def serve(path, demo_time):
    storage = Storage(path, demo_time)
    seed(storage)
    with Server(0, storage) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            yield Client(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            worker.join(timeout=2)


def heading(title):
    print("\n" + "=" * 72 + f"\n{title}\n" + "=" * 72)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)
    print(f"  ✓ {message}")


def latest_offer(view, seq):
    return next(item for item in view["offers"] if item["seq"] == seq)


def build_incident(client):
    """阶段一：构造撤回事故，返回两端持有的候选领取件。"""
    heading("阶段一 · 构造同一条事故记录")
    prior = client.release(2)
    require(prior["stage"] == "trial", "种子发布 #2 处于试发中，先撤回它")
    client.call(f"{LINE}/releases/2/withdraw", {})
    require(client.release(2)["stage"] == "withdrawn", "发布 #2 已撤回，配置线腾出在途名额")

    draft = client.call(f"{LINE}/revisions", {"title": "撤回关单演练候选", "source_id": 1})
    sealed = client.call(
        f"{LINE}/revisions/{draft['id']}/seal", {"generation": draft["generation"]},
    )
    release = client.call(f"{LINE}/releases", {"revision": sealed["id"], "fraction": TRIAL_FRACTION})
    trial = sorted(seat["node"] for seat in release["seats"] if seat["trial"])
    require(release["id"] == 3 and release["stage"] == "trial", "候选发布 #3 已启动试发")
    require({A, B}.issubset(set(trial)), f"两端都在冻结试发席位：{', '.join(trial)}")

    offer_a = client.pull(A)
    offer_b = client.pull(B)
    require(offer_a["kind"] == "offer" and offer_a["release"] == 3, f"{A} 领取候选发布 #3 制品（seq {offer_a['seq']}）")
    require(offer_b["kind"] == "offer" and offer_b["release"] == 3, f"{B} 领取候选发布 #3 制品（seq {offer_b['seq']}）")
    return offer_a, offer_b


def withdraw_and_collect(client, offer_a, offer_b):
    """阶段二：撤回发布，分别固化两端的恢复证据形态。"""
    heading("阶段二 · 撤回发布 #3，页面重新指向稳态")
    withdrawn = client.call(f"{LINE}/releases/3/withdraw", {})
    require(withdrawn["stage"] == "withdrawn", "发布 #3 终止，stage=withdrawn")
    overview = client.call(LINE)
    require(overview["active"] is None, "配置线已无在途发布")
    require(overview["channel"]["stable_release"] == STABLE_RELEASE, "页面与接口重新指向稳态发布 #1")

    late = client.receipt(A, offer_a, status=409)
    require(late["error"] == "superseded_offer", "撤回后补交候选件回执被拒：superseded_offer")

    # A：值班表只写了「回执请求超时」，以平台记录为准重走稳态确认。
    restored_a = client.pull(A)
    require(
        restored_a["release"] == STABLE_RELEASE and restored_a["seq"] > offer_a["seq"],
        f"{A} 曾领取失效候选，平台重新下发稳态件（seq {restored_a['seq']}，发布 #1）",
    )
    ack_a = client.receipt(A, restored_a)
    require(not ack_a["replayed"], f"{A} 对新稳态件提交 applied，形成撤回后的新证据（seq {ack_a['seq']}）")
    idle_a = client.pull(A)
    require(idle_a == {"kind": "idle", "reason": "current", "release": STABLE_RELEASE},
            f"{A} 再次取件返回 current，稳态已确认且无需重复发件")

    # B：同样有候选领件，撤回后也领到了稳态重发件，但随后暂停、联系不上。
    restored_b = client.pull(B)
    require(
        restored_b["release"] == STABLE_RELEASE and restored_b["seq"] > offer_b["seq"],
        f"{B} 撤回后同样收到稳态重发件（seq {restored_b['seq']}），但尚未回执",
    )
    client.call(f"{LINE}/subscribers/{B}/pause", {"paused": True})
    paused_pull = client.pull(B)
    require(paused_pull == {"kind": "idle", "reason": "paused"}, f"{B} 暂停后取件被挡：reason=paused")
    blocked = client.receipt(B, restored_b, status=409)
    require(blocked["error"] == "paused_subscriber", f"{B} 暂停期间无法提交新回执：paused_subscriber")

    historical = latest_offer(client.node(B), 2)
    replay = client.receipt(B, {"seq": 2, "sha256": historical["sha256"]})
    require(replay["replayed"], "暂停前端上历史稳态回执可幂等重送，但 received_ms 不变、不产生新证据")
    return restored_b


def closure_evidence(client):
    """阶段三：按手册逐项核对关单证据，给出两种主管授权下的关单级别。"""
    heading("阶段三 · 关单核查（该查谁、关到哪一级）")
    release = client.release(3)
    print("\n发布 #3 终态席位（撤回后只读保留）：")
    for seat in release["seats"]:
        print(f"  rank {seat['rank']}  {seat['node']:<12} trial={seat['trial']!s:<5} "
              f"paused={seat['paused']!s:<5} 最新领取={seat['latest'] or 'unissued':<11} 应用回执={seat['applied_seq']}")
    require(release["stage"] == "withdrawn", "发布级：发布 #3 已撤回，不再有扩大/切稳门槛，发布本身可归档关闭")

    view_a, view_b = client.node(A), client.node(B)
    applied_a = [o for o in view_a["offers"] if o["release"] == STABLE_RELEASE and o["state"] == "applied"]
    applied_b = [o for o in view_b["offers"] if o["release"] == STABLE_RELEASE and o["state"] == "applied"]
    post_incident_a = max(o["seq"] for o in applied_a)
    post_incident_b = max(o["seq"] for o in applied_b)
    candidate_seq_a = max(o["seq"] for o in view_a["offers"] if o["release"] == 3)
    candidate_seq_b = max(o["seq"] for o in view_b["offers"] if o["release"] == 3)
    require(post_incident_a > candidate_seq_a,
            f"端级 {A}：存在晚于候选件（seq {candidate_seq_a}）的稳态 applied（seq {post_incident_a}），证实恢复，可关")
    require(post_incident_b < candidate_seq_b,
            f"端级 {B}：最新稳态 applied（seq {post_incident_b}）早于候选件（seq {candidate_seq_b}），属撤回前旧证据，不可关")
    require(view_b["subscriber"]["paused"] and view_b["target"] is None,
            f"端级 {B}：paused=true 且无适用目标，恢复取件前无法产生任何新证据")

    print("\n关单结论：")
    print("  授权一（全站一起关）：发布 #3 可整体归档；须在记录中保留 B 的未证实风险与跟进项。")
    print("  授权二（已证实部分先关）：A 端级关闭并移交现场；B 仅挂起，等恢复后的新稳态证据。")
    return view_a, view_b


def field_note(client, evidence_dir, restored_b, view_a, view_b):
    """阶段四：现场补来代理本地落盘记录（平台外证据），演示结论边界。"""
    heading("阶段四 · 现场补来代理落盘记录（平台外证据）")
    stable_digest = restored_b["sha256"]
    note_path = evidence_dir / "fir-remote-agent-note.json"
    note = {
        "node": B,
        "collected_by": "现场运维（带外采集，未经过层签回执接口）",
        "observed_ms": 1760000900000,
        "running_release": STABLE_RELEASE,
        "running_sha256": stable_digest,
        "agent_state": "agent_alive_config_on_disk",
        "note": "现场到店时代理进程存活，磁盘配置摘要与稳态制品一致，但代理仍处于暂停取件状态。",
    }
    note_path.write_text(json.dumps(note, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  现场落盘记录已写入（演练中由脚本模拟带外证据）：{note_path}")

    # 平台侧状态在收到带外记录后不发生任何变化：没有任何 API 能替代理写入回执。
    view_b_after = client.node(B)
    require(view_b_after["subscriber"]["paused"], "带外记录不会改写订阅端暂停状态")
    fresh_applied = [o for o in view_b_after["offers"]
                     if o["release"] == STABLE_RELEASE and o["state"] == "applied" and o["seq"] > restored_b["seq"]]
    require(not fresh_applied, "带外记录不会在 offers/receipts 中生成 applied，平台证据链不变")

    # 可以变化的结论：用平台持有的稳态摘要核对落盘记录，能证实「本地磁盘与稳态字节一致」。
    platform_stable = latest_offer(view_b, restored_b["seq"])
    matched = platform_stable["sha256"] == note["running_sha256"]
    require(matched, "可变化：摘要比对一致，支持「B 本地磁盘已是稳态字节」的事实判断与风险降级")
    print("  → 可变化：故障定性可从「可能仍在运行已撤回候选」降级为「本地配置已回稳、仅缺平台回执」；")
    print("    B 可从全站关单的风险保留项，转为带验收条件的现场移交项。")
    print("  → 不变化：端级「已证实恢复」仍不成立——暂停状态下没有晚于候选件的平台 applied 回执；")
    print("    下一轮发布的席位门槛、切稳证据也仍须等新的稳态回执，落盘记录不能替代。")
    return note_path


def recover_b(client):
    """阶段五：现场处理后恢复 B，演示把等待项变成正式关单证据。"""
    heading("阶段五 · 恢复联系后补齐新稳态证据（正式关单动作）")
    client.call(f"{LINE}/subscribers/{B}/pause", {"paused": False})
    require(not client.node(B)["subscriber"]["paused"], f"{B} 已恢复取件")

    fresh = client.pull(B)
    require(fresh["kind"] == "offer" and fresh["release"] == STABLE_RELEASE,
            f"暂停期间的旧稳态件已作废，恢复后领取新稳态件（seq {fresh['seq']}）")
    ack = client.receipt(B, fresh)
    require(not ack["replayed"], f"{B} 对新稳态件提交 applied（seq {ack['seq']}），这才是撤回后的新稳态证据")
    idle = client.pull(B)
    require(idle["reason"] == "current", f"{B} 取件返回 current，端级恢复证实完毕，允许关闭")

    view_b = client.node(B)
    candidate_top = max(o["seq"] for o in view_b["offers"] if o["release"] == 3)
    stable_top = max(o["seq"] for o in view_b["offers"]
                     if o["release"] == STABLE_RELEASE and o["state"] == "applied")
    require(stable_top > candidate_top, "关单条件复核：最新稳态 applied 晚于候选领取件，证据链闭合")


def audit_trail(client):
    """阶段六：沿持久事件号复核整条事故链。"""
    heading("阶段六 · 审计事件复核（持久事件号，新到旧）")
    page = client.call(f"{LINE}/events")
    kinds = [event["kind"] for event in page["events"]]
    for expected in ("subscriber_paused", "receipt_recorded", "offer_issued",
                     "release_withdrawn", "offer_issued", "offer_issued", "release_started"):
        require(expected in kinds, f"审计流包含事件 {expected}")
    withdrawn_events = [e for e in page["events"] if e["kind"] == "release_withdrawn"]
    require(len(withdrawn_events) == 2, "两次撤回（发布 #2、发布 #3）均留有 release_withdrawn 事件")
    print("  提示：网页端在「审计记录」页按事件号翻页；端页按 seq 展示领取件状态与签收时间。")


def main():
    with tempfile.TemporaryDirectory(prefix="mantlecut-closure-") as directory:
        state = Path(directory) / "state.sqlite3"
        evidence = Path(directory) / "field-evidence"
        evidence.mkdir()
        demo_time = DemoTime()
        with serve(state, demo_time) as client:
            offer_a, offer_b = build_incident(client)
            restored_b = withdraw_and_collect(client, offer_a, offer_b)
            view_a, view_b = closure_evidence(client)
            field_note(client, evidence, restored_b, view_a, view_b)
            recover_b(client)
            audit_trail(client)
        heading("演练完成")
        print("  全部断言通过。关单规则与判断口径见 docs/withdrawal-closure.md。")


if __name__ == "__main__":
    main()
