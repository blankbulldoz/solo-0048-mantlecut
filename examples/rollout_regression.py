"""灰度资格回归：从真实 HTTP 入口复走取件过期、撤回、原回执重送与放量顺序。

所有驱动动作都是对真实 HTTP 服务的请求；mantlecut 仅用于启动服务与存储壳。
判定逻辑由本文件内的 Oracle 基于 SQLite 持久事实独立重算，不引用任何被测
业务模块（offers/receipts/rollout/targets/cohorts 均不 import）。

运行：python3 -m examples.rollout_regression [场景名]
"""

import argparse
import base64
import hashlib
import json
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mantlecut.server import Server
from mantlecut.storage import Storage

SLUG = "gr-lab"
NODES = ["node-a", "node-b", "node-c", "node-d", "node-e"]
TAGS = {
    "node-a": {"site": "west", "tier": "edge"},
    "node-b": {"site": "west", "tier": "core"},
    "node-c": {"site": "south", "tier": "edge"},
    "node-d": {"site": "south", "tier": "core"},
    "node-e": {"site": "north", "tier": "edge"},
}
BASE_CONFIG = {
    "poll_ms": 2000, "flush_ms": 8000, "inflight": 64, "burst": 24,
    "upstream": "collector-main", "sampling": 100,
}
TTL_MS = 1000
START_TIME = 1_800_000_000_000


class CheckFailure(AssertionError):
    """语义断言失败，携带定位信息。"""


class MutableClock:
    def __init__(self):
        self.now = START_TIME

    def __call__(self):
        return self.now

    def advance(self, ms):
        self.now += ms


# --------------------------------------------------------------------------- #
# 独立 Oracle：只读 SQLite，按项目规格自行重算
# --------------------------------------------------------------------------- #
class Oracle:
    def __init__(self, path):
        self.path = path

    def _db(self):
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def target(self, node):
        """规格中的“适用目标”：在途发布命中席位则取在途，否则回退稳态。"""
        with self._db() as db:
            active = db.execute(
                "SELECT * FROM releases WHERE stage IN ('trial', 'wide')"
            ).fetchone()
            if active is not None:
                seat = db.execute(
                    "SELECT trial FROM seats WHERE release = ? AND node = ?",
                    (active["id"], node),
                ).fetchone()
                if seat and (seat["trial"] or active["stage"] == "wide"):
                    return active["id"], active["revision"]
            stable = db.execute(
                "SELECT stable_release FROM channels WHERE slug = ?", (SLUG,)
            ).fetchone()["stable_release"]
            if stable is None:
                return None
            row = db.execute(
                "SELECT id, revision FROM releases WHERE id = ?", (stable,)
            ).fetchone()
            return row["id"], row["revision"]

    def gate(self, release_id):
        """独立重算门槛：哪些席位被要求、哪些回执真的计入。"""
        with self._db() as db:
            release = db.execute(
                "SELECT * FROM releases WHERE id = ?", (release_id,)
            ).fetchone()
            seats = db.execute(
                "SELECT s.node, s.rank, s.trial, u.paused FROM seats s "
                "JOIN subscribers u ON u.slug = s.slug AND u.node = s.node "
                "WHERE s.release = ? ORDER BY s.rank", (release_id,),
            ).fetchall()
            result = []
            for seat in seats:
                latest = db.execute(
                    "SELECT state FROM offers WHERE slug = ? AND node = ? AND release = ? "
                    "ORDER BY seq DESC LIMIT 1", (SLUG, seat["node"], release_id),
                ).fetchone()
                applied = db.execute(
                    "SELECT seq FROM offers WHERE slug = ? AND node = ? AND release = ? "
                    "AND state = 'applied' ORDER BY seq DESC LIMIT 1",
                    (SLUG, seat["node"], release_id),
                ).fetchone()
                result.append({
                    "node": seat["node"], "rank": seat["rank"],
                    "trial": bool(seat["trial"]), "paused": bool(seat["paused"]),
                    "latest": latest["state"] if latest else None,
                    "confirmed": applied is not None,
                    "_applied_seq": applied["seq"] if applied else None,
                })
            required = [s for s in result
                        if release["widened_ms"] is not None or s["trial"]]
            blockers = [s["node"] for s in required if not s["confirmed"]]
            for seat in result:
                seat.pop("_applied_seq")
            return {
                "stage": release["stage"], "fraction": release["fraction"],
                "seats": result, "required": len(required),
                "confirmed": len(required) - len(blockers), "blockers": blockers,
            }

    def predict_receipt(self, node, seq, sha, result, reason, now):
        """返回 (期望响应语义, 是否应产生持久变更)。"""
        with self._db() as db:
            offer = db.execute(
                "SELECT * FROM offers WHERE slug = ? AND node = ? AND seq = ?",
                (SLUG, node, seq),
            ).fetchone()
            if offer is None:
                return ("error", 404, "not_found"), False
            if offer["sha256"] != sha:
                return ("error", 409, "digest_mismatch"), False
            existing = db.execute(
                "SELECT result, reason FROM receipts WHERE seq = ?", (seq,)
            ).fetchone()
            if existing is not None:
                if (existing["result"], existing["reason"]) == (result, reason):
                    return ("receipt", seq, result, reason, True), False
                return ("error", 409, "receipt_conflict"), False
            paused = db.execute(
                "SELECT paused FROM subscribers WHERE slug = ? AND node = ?",
                (SLUG, node),
            ).fetchone()["paused"]
            if paused:
                return ("error", 409, "paused_subscriber"), False
            if (offer["state"] == "expired"
                    or (offer["state"] == "open" and offer["expires_ms"] <= now)):
                return ("error", 409, "offer_expired"), False
            target = self.target(node)
            if (offer["state"] != "open" or target is None
                    or target[0] != offer["release"]):
                return ("error", 409, "superseded_offer"), False
            return ("receipt", seq, result, reason, False), True

    def predict_pull(self, node, now):
        """返回 (期望响应语义, 是否应产生持久变更)。

        响应语义只归一化到服务实际会返回的形状：
        offer / idle(paused|no_target|current|rejected)；open 件失效与新发件
        合并为一次请求，是否落库由第二个返回值表达。
        """
        with self._db() as db:
            paused = db.execute(
                "SELECT paused FROM subscribers WHERE slug = ? AND node = ?",
                (SLUG, node),
            ).fetchone()["paused"]
            if paused:
                return ("idle", "paused", None), False
            target = self.target(node)
            pending = db.execute(
                "SELECT * FROM offers WHERE slug = ? AND node = ? AND state = 'open'",
                (SLUG, node),
            ).fetchone()
            if pending is not None:
                if (target and pending["release"] == target[0]
                        and pending["expires_ms"] > now):
                    return ("offer", pending["seq"], pending["release"]), False
                # open 件失效；若还有目标则同事务补发新件，否则仅失效
                if target is None:
                    return ("idle", "no_target", None), True
                return ("offer", None, target[0]), True
            if target is None:
                return ("idle", "no_target", None), False
            latest = db.execute(
                "SELECT seq, release FROM offers WHERE slug = ? AND node = ? "
                "AND state = 'applied' ORDER BY seq DESC LIMIT 1", (SLUG, node),
            ).fetchone()
            if latest and latest["release"] == target[0]:
                uncertain = db.execute(
                    "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND seq > ? "
                    "AND release != ? AND state IN ('expired', 'superseded') LIMIT 1",
                    (SLUG, node, latest["seq"], target[0]),
                ).fetchone()
                if uncertain is None:
                    return ("idle", "current", target[0]), False
            rejected = db.execute(
                "SELECT 1 FROM offers WHERE slug = ? AND node = ? AND release = ? "
                "AND state = 'rejected'", (SLUG, node, target[0]),
            ).fetchone()
            if rejected:
                return ("idle", "rejected", target[0]), False
            return ("offer", None, target[0]), True

    def predict_advance(self, release_id, action):
        gate = self.gate(release_id)
        if action == "withdraw":
            if gate["stage"] in ("trial", "wide"):
                return ("stage", "withdrawn"), True
            return ("error", 409, "release_stage"), False
        if action == "widen" and gate["stage"] == "trial":
            if gate["blockers"]:
                return ("error", 409, "receipts_pending"), False
            return ("stage", "wide"), True
        if action == "settle" and gate["stage"] == "wide":
            if gate["blockers"]:
                return ("error", 409, "receipts_pending"), False
            return ("stage", "stable"), True
        return ("error", 409, "release_stage"), False

    def facts(self):
        """与时间戳、实例内自增序号无关的持久事实快照，用于序列对终态比对。

        不同独立实例的 offers.seq 必然不同，这里按节点与发布聚合，只保留
        状态形状与回执终局；绝对序号不参与“终态是否一致”的判定。
        """
        with self._db() as db:
            offers = {}
            for row in db.execute(
                "SELECT node, release, state, count(*) AS n FROM offers "
                "GROUP BY node, release, state"
            ):
                offers.setdefault(row["node"], []).append(
                    (row["release"], row["state"], row["n"]))
            receipts = [tuple(r) for r in db.execute(
                "SELECT o.node, o.release, a.result, a.reason "
                "FROM receipts a JOIN offers o ON o.seq = a.seq "
                "ORDER BY o.node, o.release, a.result")]
            return {
                "stable": db.execute(
                    "SELECT stable_release FROM channels WHERE slug = ?", (SLUG,)
                ).fetchone()[0],
                "releases": [tuple(r) for r in db.execute(
                    "SELECT id, revision, fraction, stage FROM releases ORDER BY id")],
                "paused": {r[0]: bool(r[1]) for r in db.execute(
                    "SELECT node, paused FROM subscribers ORDER BY node")},
                "seats": [tuple(r) for r in db.execute(
                    "SELECT release, node, rank, trial FROM seats ORDER BY release, rank")],
                "offers": {node: sorted(items) for node, items in sorted(offers.items())},
                "receipts": receipts,
            }

    def offer_row(self, seq):
        with self._db() as db:
            row = db.execute("SELECT * FROM offers WHERE seq = ?", (seq,)).fetchone()
            return dict(row) if row else None

    def receipt_count(self):
        with self._db() as db:
            return db.execute("SELECT count(*) FROM receipts").fetchone()[0]

    def applied_seq_for(self, node, release_id):
        with self._db() as db:
            row = db.execute(
                "SELECT seq FROM offers WHERE slug = ? AND node = ? AND release = ? "
                "AND state = 'applied' ORDER BY seq DESC LIMIT 1",
                (SLUG, node, release_id),
            ).fetchone()
            return row["seq"] if row else None


def page_semantics(page):
    """剥掉时间戳与实例内自增序号后的发布页语义。

    不同独立实例的取件顺序会让 seq 不同；门槛页“看起来一样”只关心
    席位是否已确认（applied_seq 是否为空），不比较绝对序号。
    """
    return {
        "stage": page["stage"], "fraction": page["fraction"],
        "required": page["required"], "confirmed": page["confirmed"],
        "blockers": list(page["blockers"]),
        "seats": [{
            "node": s["node"], "rank": s["rank"], "trial": s["trial"],
            "paused": s["paused"], "latest": s["latest"],
            "confirmed": s["applied_seq"] is not None,
        } for s in page["seats"]],
    }


def response_semantics(body, status):
    if status >= 400:
        return ("error", status, body["error"])
    if body.get("kind") == "offer":
        return ("offer", body["seq"], body["release"])
    if body.get("kind") == "idle":
        return ("idle", body["reason"], body.get("release"))
    if "replayed" in body:
        return ("receipt", body["seq"], body["result"], body["reason"], body["replayed"])
    if "stage" in body:
        # 发布动作响应与发布页都含 stage；动作语义只关心阶段迁移
        return ("stage", body["stage"])
    if "seats" in body:
        return ("page", page_semantics(body))
    return ("json", json.dumps(body, sort_keys=True, ensure_ascii=False))


# --------------------------------------------------------------------------- #
# 真实 HTTP 实验台
# --------------------------------------------------------------------------- #
class Lab:
    def __init__(self, path, clock):
        self.path = path
        self.clock = clock
        self.storage = Storage(path, clock)
        self.server = Server(0, self.storage, ttl_ms=TTL_MS)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
            daemon=True)
        self.oracle = Oracle(path)
        self.keys = {}

    def __enter__(self):
        self.server.__enter__()
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.__exit__(*exc)
        return False

    def http(self, path, data=None, token=None):
        headers = {}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode("utf-8")
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(self.base + path, body, headers)
        try:
            response = urlopen(request, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def control(self, path, data=None):
        return self.http("/api/channels/" + SLUG + path, data)

    def agent(self, node, path, data):
        return self.http(f"/agents/{SLUG}/{node}/{path}", data, token=self.keys[node])

    # --- 带独立判定的高层动作 --------------------------------------------- #
    def pull(self, node):
        expected, mutates = self.oracle.predict_pull(node, self.clock.now)
        before = self.oracle.facts()
        status, body = self.agent(node, "pull", {})
        after = self.oracle.facts()
        sem = response_semantics(body, status)
        actual_mutates = after != before
        if sem[0] != expected[0]:
            raise CheckFailure(f"{node} 取件语义偏差：预言 {expected}，实际 {sem}")
        if sem[0] == "idle" and sem[1] != expected[1]:
            raise CheckFailure(f"{node} idle 原因偏差：预言 {expected}，实际 {sem}")
        if sem[0] == "offer":
            if expected[1] is not None and body["seq"] != expected[1]:
                raise CheckFailure(
                    f"{node} 应重送原领取件 seq={expected[1]}，实际 {body['seq']}")
            if body["release"] != expected[2]:
                raise CheckFailure(
                    f"{node} 领取件 release 偏差：预言 {expected[2]}，实际 {body['release']}")
            self._check_envelope(node, body)
        if actual_mutates != mutates:
            raise CheckFailure(
                f"{node} 取件持久变更判定错误：预言={mutates} 实际={actual_mutates}")
        return status, body

    def receipt(self, node, offer, result="applied", reason=None, *, expect=None):
        seq, sha = offer["seq"], offer["sha256"]
        expected, mutates = self.oracle.predict_receipt(
            node, seq, sha, result, reason, self.clock.now)
        before = self.oracle.facts()
        status, body = self.agent(node, "receipts", {
            "seq": seq, "sha256": sha, "result": result, "reason": reason})
        after = self.oracle.facts()
        sem = response_semantics(body, status)
        actual_mutates = after != before
        if expect is not None and (status != expect[0] or body.get("error") != expect[1]):
            raise CheckFailure(
                f"{node} 回执 seq={seq} 应得 {expect}，实际 {status} {body.get('error')}")
        if sem != expected:
            raise CheckFailure(
                f"{node} 回执 seq={seq} 语义偏差：预言 {expected}，实际 {sem}")
        if actual_mutates != mutates:
            raise CheckFailure(
                f"{node} 回执持久变更判定错误：预言={mutates} 实际={actual_mutates}")
        return status, body

    def advance_release(self, release_id, action, *, expect=None):
        expected, mutates = self.oracle.predict_advance(release_id, action)
        before = self.oracle.facts()
        status, body = self.control(f"/releases/{release_id}/{action}", {})
        after = self.oracle.facts()
        sem = response_semantics(body, status)
        actual_mutates = after != before
        if expect is not None and (status != expect[0] or body.get("error") != expect[1]):
            raise CheckFailure(
                f"发布 {release_id} {action} 应得 {expect}，实际 {status} {body.get('error')}")
        if sem != expected:
            raise CheckFailure(f"发布动作 {action} 语义偏差：预言 {expected}，实际 {sem}")
        if actual_mutates != mutates:
            raise CheckFailure(
                f"发布动作 {action} 持久变更判定错误：预言={mutates} 实际={actual_mutates}")
        if status == 200:
            self.assert_page_matches_oracle(release_id)
        return status, body

    def release_page(self, release_id):
        status, body = self.control(f"/releases/{release_id}")
        if status != 200:
            raise CheckFailure(f"读取发布页 {release_id} 失败：{body}")
        return body

    def assert_page_matches_oracle(self, release_id):
        page = self.release_page(release_id)
        oracle_view = self.oracle.gate(release_id)
        if page_semantics(page) != oracle_view:
            raise CheckFailure(
                f"发布页与独立门槛重算不一致：\n页面={page_semantics(page)}\n"
                f"Oracle={oracle_view}")
        return page

    def _check_envelope(self, node, body):
        raw = base64.b64decode(body["body_b64"], validate=True)
        raw.decode("utf-8")
        if hashlib.sha256(raw).hexdigest() != body["sha256"]:
            raise CheckFailure(f"{node} 制品字节摘要与 sha256 不一致")
        if body["expires_ms"] != self.clock.now + TTL_MS:
            raise CheckFailure(f"{node} 到期窗口异常：{body['expires_ms']}")

    # --- 环境搭建（全部走 HTTP） ------------------------------------------ #
    def provision(self):
        status, body = self.http("/api/channels", {"slug": SLUG, "title": "灰度回归线"})
        if status != 200:
            raise CheckFailure(f"创建配置线失败：{body}")
        for node in NODES:
            status, body = self.control("/subscribers", {
                "node": node, "wire": 2, "tags": TAGS[node]})
            if status != 200:
                raise CheckFailure(f"登记 {node} 失败：{body}")
            self.keys[node] = body["key"]
        r1 = self.seal_new_revision(24)
        self.start_release(r1, 100)
        for node in NODES:
            self.receipt(node, self.pull(node)[1])
        self.advance_release(1, "widen")
        self.advance_release(1, "settle")
        r2 = self.seal_new_revision(20)
        page = self.start_release(r2, 40)
        trial = [s["node"] for s in page["seats"] if s["trial"]]
        if len(trial) != 2:
            raise CheckFailure(f"40% × 5 席位应向上取整为 2 个试发席位，实际 {trial}")
        return r2, trial

    def seal_new_revision(self, burst):
        status, draft = self.control("/revisions", {
            "title": f"回归稿 burst={burst}",
            "base": dict(BASE_CONFIG, burst=burst), "layers": [],
        })
        if status != 200:
            raise CheckFailure(f"创建草稿失败：{draft}")
        status, sealed = self.control(
            f"/revisions/{draft['id']}/seal", {"generation": draft["generation"]})
        if status != 200:
            raise CheckFailure(f"封存失败：{sealed}")
        return sealed["id"]

    def start_release(self, revision, fraction):
        status, body = self.control("/releases", {"revision": revision, "fraction": fraction})
        if status != 200:
            raise CheckFailure(f"启动发布失败：{body}")
        self.assert_page_matches_oracle(body["id"])
        return body

    def pause(self, node, paused):
        status, body = self.control(f"/subscribers/{node}/pause", {"paused": paused})
        if status != 200:
            raise CheckFailure(f"暂停/恢复 {node} 失败：{body}")
        return body


@contextmanager
def fresh_lab():
    with tempfile.TemporaryDirectory(prefix="mantlecut-gr-") as directory:
        clock = MutableClock()
        with Lab(Path(directory) / "state.sqlite3", clock) as lab:
            yield lab


def self_confirm_all(lab, release_id):
    """把发布下所有未确认席位推进到 applied。

    放量只做目标切换：节点若在放量前取过旧稳态 open 件，放量后第一次 pull
    仅把旧件标记失效，需要再 pull 一次才会收到在途新件。这里按真实代理
    循环处理，直到门槛页无 blocker；idle/current 表示该席位已确认。
    """
    for _ in range(6):
        page = lab.release_page(release_id)
        pending = [s["node"] for s in page["seats"] if s["applied_seq"] is None]
        if not pending:
            return
        progressed = False
        for node in pending:
            _, offer = lab.pull(node)
            if offer.get("kind") == "offer":
                lab.receipt(node, offer)
                progressed = True
        if not progressed:
            raise CheckFailure(
                f"发布 {release_id} 补确认无进展，剩余席位 {pending}")
    raise CheckFailure(f"发布 {release_id} 补确认后仍有未完成席位")


# --------------------------------------------------------------------------- #
# 序列对基础设施
# --------------------------------------------------------------------------- #
class Step:
    def __init__(self, label, response, mutated):
        self.label = label
        self.response = response
        self.mutated = mutated


def run_sequence(lab, builders):
    """builders: [(标签, 回调)]；时钟回调返回 None，HTTP 回调返回 (status, body)。"""
    steps = []
    for label, fn in builders:
        before = lab.oracle.facts()
        result = fn()
        after = lab.oracle.facts()
        if result is None:  # 时钟推进
            response = ("clock", lab.clock.now)
        else:
            status, body = result
            response = response_semantics(body, status)
        steps.append(Step(label, response, after != before))
    return steps


def compare_pair(name, steps_a, steps_b, lab_a, lab_b, release_id):
    if len(steps_a) != len(steps_b):
        raise CheckFailure(f"{name}：两条序列步骤数不一致，无法逐步对齐")
    for sa, sb in zip(steps_a, steps_b):
        if sa.label != sb.label:
            raise CheckFailure(f"{name}：步骤标签未对齐：{sa.label} != {sb.label}")
    # 1) 终页必须看起来一样
    page_a = page_semantics(lab_a.release_page(release_id))
    page_b = page_semantics(lab_b.release_page(release_id))
    if page_a != page_b:
        raise CheckFailure(f"{name}：最终发布页语义不一致\nA={page_a}\nB={page_b}")
    # 2) 终态持久事实必须一致（剥离时间戳）
    if lab_a.oracle.facts() != lab_b.oracle.facts():
        raise CheckFailure(f"{name}：最终持久事实不一致，配对不成立")
    # 3) 定位第一处 HTTP 语义偏差（纯时钟推进不是请求，不参与定位）
    first = None
    ledger = []
    for index, (sa, sb) in enumerate(zip(steps_a, steps_b), 1):
        is_http = not sa.response[0] == "clock"
        divergence = is_http and (sa.response != sb.response or sa.mutated != sb.mutated)
        if divergence and first is None:
            first = (index, sa, sb)
        ledger.append((index, sa.label, sa.mutated, sb.mutated, sa.response, sb.response))
    if first is None:
        raise CheckFailure(f"{name}：两条序列未构造出任何 HTTP 语义差异")
    if not any(row[2] != row[3] for row in ledger):
        raise CheckFailure(f"{name}：缺少“是否改写持久事实”不同的请求点")
    index, sa, sb = first
    lines = [
        f"序列对【{name}】终页与终态持久事实一致；第一处请求语义偏差位于第 {index} 步：",
        f"  A 序列「{sa.label}」 改写事实={sa.mutated} 响应={sa.response}",
        f"  B 序列「{sb.label}」 改写事实={sb.mutated} 响应={sb.response}",
        "  持久事实变更账本（* 表示该请求在两侧的落库行为不同）：",
    ]
    for row in ledger:
        is_clock = row[4][0] == "clock"
        mark = " *" if (not is_clock and row[2] != row[3]) else "  "
        lines.append(f" {mark} {row[0]}. {row[1]} | A改写={row[2]} B改写={row[3]}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 三条配对序列
# --------------------------------------------------------------------------- #
def pair_expire_ordering():
    """过期先于重取，还是先于回执：终页相同，offer 落库时机错位。"""
    def sequence(lab, node, first_offer, expire_first):
        builders = [
            ("时钟推进超过 TTL", lambda: lab.clock.advance(TTL_MS + 1)),
        ]
        if expire_first:
            builders += [
                ("关键请求（同一步骤，动作见账本）", lambda: lab.pull(node)),
                ("后续请求", lambda: lab.receipt(
                    node, first_offer, expect=(409, "offer_expired"))),
            ]
        else:
            builders += [
                ("关键请求（同一步骤，动作见账本）", lambda: lab.receipt(
                    node, first_offer, expect=(409, "offer_expired"))),
                ("后续请求", lambda: lab.pull(node)),
            ]
        builders.append(("确认新领取件", lambda: lab.receipt(node, lab.pull(node)[1])))
        return run_sequence(lab, builders)

    with fresh_lab() as lab_a, fresh_lab() as lab_b:
        _, trial_a = lab_a.provision()
        _, trial_b = lab_b.provision()
        node_a, node_b = trial_a[0], trial_b[0]
        offer_a = lab_a.pull(node_a)[1]
        offer_b = lab_b.pull(node_b)[1]
        steps_a = sequence(lab_a, node_a, offer_a, True)
        steps_b = sequence(lab_b, node_b, offer_b, False)
        report = compare_pair("过期顺序", steps_a, steps_b, lab_a, lab_b, 2)
        if lab_a.oracle.receipt_count() != lab_b.oracle.receipt_count():
            raise CheckFailure("过期顺序：两侧回执行数必须一致（失败回执均不落账）")
    return report


def pair_widen_ordering():
    """先放量再取件，还是先取件（idle）再放量：终页相同，放量落账点错位。"""
    def sequence(lab, trial, widen_first):
        x, y = trial
        z = next(n for n in NODES if n not in trial)
        builders = [
            ("试发席位 X 确认", lambda: lab.receipt(x, lab.pull(x)[1])),
            ("试发席位 Y 确认", lambda: lab.receipt(y, lab.pull(y)[1])),
        ]
        if widen_first:
            builders += [
                ("关键请求 1（放量 或 Z 取件，见账本）",
                 lambda: lab.advance_release(2, "widen")),
                ("关键请求 2（Z 取件 或 放量，见账本）", lambda: lab.pull(z)),
            ]
        else:
            builders += [
                ("关键请求 1（放量 或 Z 取件，见账本）", lambda: lab.pull(z)),
                ("关键请求 2（Z 取件 或 放量，见账本）",
                 lambda: lab.advance_release(2, "widen")),
            ]
        for node in NODES:
            if node in (x, y, z):
                continue
            builders.append((f"扩大后席位 {node} 确认",
                             lambda n=node: lab.receipt(n, lab.pull(n)[1])))
        builders.append(("Z 确认在途版本", lambda: lab.receipt(z, lab.pull(z)[1])))
        return run_sequence(lab, builders)

    with fresh_lab() as lab_a, fresh_lab() as lab_b:
        _, trial_a = lab_a.provision()
        _, trial_b = lab_b.provision()
        steps_a = sequence(lab_a, trial_a, True)
        steps_b = sequence(lab_b, trial_b, False)
        report = compare_pair("放量顺序", steps_a, steps_b, lab_a, lab_b, 2)
        for lab in (lab_a, lab_b):
            page = lab.assert_page_matches_oracle(2)
            if page["stage"] != "wide" or page["confirmed"] != 5 or page["blockers"]:
                raise CheckFailure(f"放量顺序终态异常：{page_semantics(page)}")
    return report


def pair_withdraw_ordering():
    """撤回先于回执，还是过期先于回执：同为 409，错误码与事实变更点不同。"""
    def sequence(lab, trial, expire_first):
        x, y = trial
        lab.receipt(x, lab.pull(x)[1])
        y_offer = lab.pull(y)[1]
        if expire_first:
            builders = [
                ("时钟推进（幅度见各序列）", lambda: lab.clock.advance(TTL_MS + 1)),
                ("关键请求 1（撤回 或 旧件回执，见账本）", lambda: lab.receipt(
                    y, y_offer, expect=(409, "offer_expired"))),
                ("关键请求 2（旧件回执 或 撤回，见账本）",
                 lambda: lab.advance_release(2, "withdraw")),
            ]
        else:
            builders = [
                ("时钟推进（幅度见各序列）", lambda: lab.clock.advance(10)),
                ("关键请求 1（撤回 或 旧件回执，见账本）",
                 lambda: lab.advance_release(2, "withdraw")),
                ("关键请求 2（旧件回执 或 撤回，见账本）", lambda: lab.receipt(
                    y, y_offer, expect=(409, "superseded_offer"))),
            ]
        def pull_and_confirm():
            _, offer = lab.pull(y)
            return lab.receipt(y, offer)

        builders.append(("Y 重新领取稳态新件并确认", pull_and_confirm))
        return run_sequence(lab, builders)

    with fresh_lab() as lab_a, fresh_lab() as lab_b:
        _, trial_a = lab_a.provision()
        _, trial_b = lab_b.provision()
        steps_a = sequence(lab_a, trial_a, False)
        steps_b = sequence(lab_b, trial_b, True)
        report = compare_pair("撤回顺序", steps_a, steps_b, lab_a, lab_b, 2)
        for lab, trial in ((lab_a, trial_a), (lab_b, trial_b)):
            page = lab.assert_page_matches_oracle(2)
            if page["stage"] != "withdrawn":
                raise CheckFailure("撤回顺序：终页应为 withdrawn")
            y = trial[1]
            _, pull_body = lab.pull(y)
            if pull_body.get("kind") != "idle" or pull_body.get("reason") != "current":
                raise CheckFailure("撤回顺序：稳态重领并确认后应回到 current")
    return report


# --------------------------------------------------------------------------- #
# 单线语义场景
# --------------------------------------------------------------------------- #
def scenario_replay():
    """原回执重送：幂等不改写、不改门槛；暂停与撤回后仍可重放历史。"""
    with fresh_lab() as lab:
        _, trial = lab.provision()
        x, y = trial
        offer = lab.pull(x)[1]
        first = lab.receipt(x, offer)[1]
        if first["replayed"]:
            raise CheckFailure("首笔回执不应标记 replayed")
        before_facts = lab.oracle.facts()
        replay = lab.receipt(x, offer)[1]
        if not replay["replayed"] or replay["received_ms"] != first["received_ms"]:
            raise CheckFailure("重送应返回原 received_ms 且 replayed=true")
        if lab.oracle.facts() != before_facts:
            raise CheckFailure("幂等重送不得改写任何持久事实")
        lab.receipt(x, offer, "rejected", reason="事后翻案",
                    expect=(409, "receipt_conflict"))
        lab.receipt(x, dict(offer, sha256="0" * 64),
                    expect=(409, "digest_mismatch"))
        # Y 确认后暂停；暂停期间历史回执仍可幂等重送
        y_offer = lab.pull(y)[1]
        lab.receipt(y, y_offer)
        lab.pause(y, True)
        paused_facts = lab.oracle.facts()
        replayed_paused = lab.receipt(y, y_offer)[1]
        if not replayed_paused["replayed"]:
            raise CheckFailure("暂停期间已记录回执应仍可幂等重送")
        if lab.oracle.facts() != paused_facts:
            raise CheckFailure("暂停期重放不得改写持久事实")
        lab.pause(y, False)
        # 撤回后历史回执依旧可重放，但不改变任何门槛事实
        lab.advance_release(2, "withdraw")
        withdrawn_facts = lab.oracle.facts()
        again = lab.receipt(x, offer)[1]
        if not again["replayed"]:
            raise CheckFailure("撤回后原回执重送仍应幂等成功")
        if lab.oracle.facts() != withdrawn_facts:
            raise CheckFailure("撤回后重放历史回执不得改写持久事实")


def scenario_pause_resume():
    """暂停不挪出门槛；恢复后旧件不复活；停用席位的有效签收仍是证据。"""
    with fresh_lab() as lab:
        _, trial = lab.provision()
        x, y = trial
        page = lab.assert_page_matches_oracle(2)
        required_before = page["required"]
        # 另一个试发席位先正常确认，保证后续暂停只影响 y 的门槛贡献
        lab.receipt(x, lab.pull(x)[1])
        offer = lab.pull(y)[1]
        lab.pause(y, True)
        lab.pull(y)
        lab.receipt(y, offer, expect=(409, "paused_subscriber"))
        page = lab.assert_page_matches_oracle(2)
        if y not in page["blockers"] or page["required"] != required_before:
            raise CheckFailure("暂停席位不应自动移出门槛")
        # 暂停期间放量必须被门槛挡住：y 未确认
        lab.advance_release(2, "widen", expect=(409, "receipts_pending"))
        lab.pause(y, False)
        _, reopened = lab.pull(y)
        if reopened.get("seq", 0) <= offer["seq"]:
            raise CheckFailure("恢复后应发放新领取件，旧件不得复活")
        lab.receipt(y, reopened)
        page = lab.assert_page_matches_oracle(2)
        if y in page["blockers"]:
            raise CheckFailure("恢复并确认后该席位应离开 blockers")
        confirmed_before_pause = page["confirmed"]
        # 已确认席位随后暂停，仍保留门槛证据，允许放量
        lab.pause(y, True)
        page = lab.assert_page_matches_oracle(2)
        if page["confirmed"] != confirmed_before_pause:
            raise CheckFailure("停用席位的有效签收仍应作为该轮证据，暂停不得改变 confirmed")
        y_seat = next(s for s in page_semantics(page)["seats"] if s["node"] == y)
        if not y_seat["confirmed"] or not y_seat["paused"]:
            raise CheckFailure("暂停席位的 applied 证据必须保留在该轮门槛内")
        lab.advance_release(2, "widen")
        lab.pause(y, False)
        self_confirm_all(lab, 2)
        lab.advance_release(2, "settle")
        if lab.oracle.facts()["stable"] != 2:
            raise CheckFailure("全席位确认后应切稳到发布 2")


def scenario_gate_matrix():
    """独立判定各类回执是否计入门槛：拒绝、旧目标、试发/全量 required。"""
    with fresh_lab() as lab:
        _, trial = lab.provision()
        x, y = trial
        page = lab.assert_page_matches_oracle(2)
        if set(page["blockers"]) != set(trial) or page["required"] != 2:
            raise CheckFailure(f"试发门槛只应覆盖试发席位：{page_semantics(page)}")
        # 拒绝是终局，不计入 confirmed，并阻挡放量
        rejected_offer = lab.pull(x)[1]
        lab.receipt(x, rejected_offer, "rejected", reason="端侧队列排空")
        idle = lab.pull(x)[1]
        if idle.get("reason") != "rejected":
            raise CheckFailure("当前目标被拒后应返回 idle/rejected")
        lab.advance_release(2, "widen", expect=(409, "receipts_pending"))
        # 撤回后开新一轮 100% 发布：r2 的拒绝/签收都不能替代 r3 目标
        lab.advance_release(2, "withdraw")
        r3 = lab.seal_new_revision(18)
        page3 = lab.start_release(r3, 100)
        release3 = page3["id"]
        if any(s["applied_seq"] is not None for s in page3["seats"]):
            raise CheckFailure("旧目标回执不能计入新发布门槛")
        lab.assert_page_matches_oracle(release3)
        # 100% 试发下全部席位即 required；先满足试发门槛放量，再全量切稳
        self_confirm_all(lab, release3)
        wide_page = lab.assert_page_matches_oracle(release3)
        if (wide_page["required"] != 5 or wide_page["confirmed"] != 5
                or wide_page["blockers"]):
            raise CheckFailure(f"全量门槛计算错误：{page_semantics(wide_page)}")
        lab.advance_release(release3, "widen")
        lab.assert_page_matches_oracle(release3)
        lab.advance_release(release3, "settle")
        if lab.oracle.facts()["stable"] != release3:
            raise CheckFailure(f"切稳后稳态应指向发布 {release3}")


def scenario_old_target():
    """撤回留下的旧目的回执：历史可读可重放，但不能为新目标背书。"""
    with fresh_lab() as lab:
        _, trial = lab.provision()
        x = trial[0]
        offer = lab.pull(x)[1]
        lab.receipt(x, offer)
        lab.advance_release(2, "withdraw")
        if not lab.receipt(x, offer)[1]["replayed"]:
            raise CheckFailure("撤回后历史成功回执应仍可幂等重放")
        r4 = lab.seal_new_revision(16)
        page4 = lab.start_release(r4, 100)
        release_id = page4["id"]
        x_seat = next(s for s in page4["seats"] if s["node"] == x)
        if x_seat["applied_seq"] is not None:
            raise CheckFailure("旧发布的 applied 不得记到新发布账上")
        # 新目标的 open 件在撤回后提交必被拒。y 此前持有的是旧稳态 open 件，
        # 第一次 pull 仅将其失效，再 pull 才取得新发布的新件。
        y = trial[1]
        first = lab.pull(y)[1]
        new_offer = lab.pull(y)[1] if first.get("release") != release_id else first
        if new_offer.get("release") != release_id or new_offer.get("kind") != "offer":
            raise CheckFailure(f"试发席位应领取发布 {release_id} 的制品，实际 {new_offer}")
        lab.advance_release(release_id, "withdraw")
        lab.receipt(y, new_offer, expect=(409, "superseded_offer"))
        lab.assert_page_matches_oracle(release_id)


def scenario_reopen():
    """服务重启后门槛必须完全由持久回执恢复，而非内存状态。"""
    with tempfile.TemporaryDirectory(prefix="mantlecut-gr-") as directory:
        path = Path(directory) / "state.sqlite3"
        clock = MutableClock()
        x = None
        trial_confirmed = None
        confirmed_partial = None
        applied_seq = None
        saved_keys = {}
        with Lab(path, clock) as lab:
            _, trial = lab.provision()
            saved_keys = dict(lab.keys)
            x, y = trial
            # 只确认一个试发席位后重启：部分门槛必须原样恢复，放量仍被挡住
            lab.receipt(x, lab.pull(x)[1])
            if lab.pull(x)[1].get("reason") != "current":
                raise CheckFailure("已确认席位应进入 current")
            page = lab.assert_page_matches_oracle(2)
            confirmed_partial = page["confirmed"]
            applied_seq = lab.oracle.applied_seq_for(x, 2)
            trial_confirmed = trial
        # 第一次重开：核对部分门槛恢复、历史回执可重放、放量仍被阻挡
        with Lab(path, clock) as lab2:
            lab2.keys = saved_keys
            page = lab2.assert_page_matches_oracle(2)
            if page["confirmed"] != confirmed_partial:
                raise CheckFailure("重启后部分门槛未从持久回执恢复")
            if set(page["blockers"]) != {n for n in trial_confirmed if n != x}:
                raise CheckFailure("重启后未确认试发席位仍应在 blockers 内")
            replayed = lab2.receipt(x, lab2.oracle.offer_row(applied_seq))[1]
            if not replayed["replayed"]:
                raise CheckFailure("重启后原回执应仍可幂等重放")
            lab2.advance_release(2, "widen", expect=(409, "receipts_pending"))
            # 在重开的实例上补齐试发门槛，证明状态完全由持久事实驱动
            for node in trial_confirmed:
                seat = next(s for s in page["seats"] if s["node"] == node)
                if seat["applied_seq"] is None:
                    lab2.receipt(node, lab2.pull(node)[1])
            lab2.advance_release(2, "widen")
        # 第二次重开：从 wide 阶段恢复，补齐全量席位并切稳
        with Lab(path, clock) as lab3:
            lab3.keys = saved_keys
            page = lab3.assert_page_matches_oracle(2)
            if page["stage"] != "wide" or page["required"] != 5:
                raise CheckFailure("二次重启后应恢复 wide 阶段与全量 required 集合")
            self_confirm_all(lab3, 2)
            lab3.advance_release(2, "settle")
            if lab3.oracle.facts()["stable"] != 2:
                raise CheckFailure("重启实例应能基于持久事实完成切稳")


def scenario_envelope_integrity():
    """每个 offer 的字节、摘要、发布绑定在真实 HTTP 响应上自洽。"""
    with fresh_lab() as lab:
        _, trial = lab.provision()
        x = trial[0]
        _, body = lab.pull(x)
        raw = base64.b64decode(body["body_b64"], validate=True)
        if hashlib.sha256(raw).hexdigest() != body["sha256"]:
            raise CheckFailure("HTTP 入口下发的 sha256 与制品字节不符")
        if body["release"] != 2 or body["revision"] != 2:
            raise CheckFailure("领取件应绑定在途发布与封存版本")
        again = lab.pull(x)[1]
        if again != body:
            raise CheckFailure("未过期同目标领取件应原样重送")


SCENARIOS = {
    "pair-expire-ordering": pair_expire_ordering,
    "pair-widen-ordering": pair_widen_ordering,
    "pair-withdraw-ordering": pair_withdraw_ordering,
    "replay": scenario_replay,
    "pause-resume": scenario_pause_resume,
    "gate-matrix": scenario_gate_matrix,
    "old-target": scenario_old_target,
    "reopen": scenario_reopen,
    "envelope-integrity": scenario_envelope_integrity,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", choices=sorted(SCENARIOS))
    args = parser.parse_args()
    import mantlecut.server as server_module
    server_module.Handler.log_message = lambda *_: None
    names = [args.scenario] if args.scenario else list(SCENARIOS)
    for name in names:
        result = SCENARIOS[name]()
        print(f"{name}: 通过")
        if result:
            for line in result.splitlines():
                print("  " + line)
    print(f"\n全部 {len(names)} 个灰度回归场景通过（真实 HTTP 入口 + 独立 Oracle 判定）")


if __name__ == "__main__":
    main()
