#!/usr/bin/env python3
"""R050/39TA30GK「扩大被拒」可复走取证样本。

本模块在当前仓库的演示环境（mantlecut 真实 HTTP 服务 + 持久 SQLite）中，
按固定脚本重建那次值班记录所描述的现场：

* 同一毫秒（2026-11-18 09:30:00.000 UTC）挤着两条本轮试发席位的
  「应用成功」回执、一条扩大门槛的「待确认」409，以及一条属于另一轮
  （上一个稳态发布 #1）和另一个端（R2 启动后才登记的 east-late-01）
  的同毫秒成功回执——后者就是简讯可能混入的确认。
* 拒绝时刻缺失的是冻结席位 ``south-core-01`` 对发布 #2 / 版本 #2 的确认；
  它名下有一件尚未回执、当时仍在有效期内的领取件（应追），该件随后过期，
  调查对象在 09:32 重新领取新件并应用，才补齐发布页现在看到的确认。

子命令（在仓库根目录执行）：

    python3 -m forensics.r050_case build     # 重建样本到 forensics/r050-39ta30gk/ 并自动分析
    python3 -m forensics.r050_case analyze  # 只读分析已有样本，重写 findings.json / conclusions.md
    python3 -m forensics.r050_case verify   # 在临时目录完整重建并断言全部取证结论
    python3 -m forensics.r050_case serve    # 用样本状态启动控制台（默认 127.0.0.1:8796）

也可以直接 ``python3 forensics/r050_case.py <子命令>``。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mantlecut.server import Handler, Server  # noqa: E402
from mantlecut.storage import Storage  # noqa: E402

# ---------------------------------------------------------------------------
# 固定案情常量（确定性：每次 build 的事件号 / 领取序号 / 时间戳一致）
# ---------------------------------------------------------------------------

CASE_ID = "R050/39TA30GK"
SLUG = "r050-expand"
LINE_TITLE = "值班 R050 取证线"
CASE_DIR = ROOT / "forensics" / "r050-39ta30gk"
TTL_MS = 120_000  # 与演示服务默认 45s 同量级；脚本时钟下可精确制造过期边界

T_INC = int(datetime(2026, 11, 18, 9, 30, 0, tzinfo=timezone.utc).timestamp() * 1000)

T_REG = T_INC - 7_200_000          # 07:30 建线、登记原五端
T_V1_DRAFT = T_REG + 60_000        # 07:31 版本 #1 草稿 + 封存
T_R1_START = T_REG + 120_000       # 07:32 发布 #1（100% 试发）
T_R1_ACK_BASE = T_R1_START + 10_000
T_R1_WIDE = T_R1_START + 300_000   # 07:37 扩大
T_R1_SETTLE = T_R1_START + 360_000  # 07:38 切稳（发布 #1 成为稳态）
T_V2 = T_INC - 1_800_000           # 09:00 版本 #2 草稿 + 封存
T_R2_START = T_INC - 1_500_000     # 09:05 发布 #2（60% 试发，冻结三席）
T_LATE = T_INC - 600_000           # 09:20 第六端 east-late-01 晚登记
T_AB_PULL = T_INC - 30_000         # 09:29:30 A/B 领取 R2 制品
T_M_PULL = T_INC - 10_000          # 09:29:50 缺失端 M 领取 R2 制品（旧件）
T_FIX = T_INC + 120_000            # 09:32:00 M 旧件过期、补领新件并回执
T_W_RETRY = T_INC + 125_000        # 09:32:05 重试扩大成功
T_SET_C = T_INC + 185_000         # 09:33:05 非试发席 C 补 R2 回执
T_SET_D = T_INC + 186_000         # 09:33:06 非试发席 D 补 R2 回执
T_STABLE = T_INC + 190_000         # 09:33:10 R2 切稳
T_E2 = T_INC + 250_000             # 09:34:10 晚登记端 E 对新稳态 R2 取件

BASE_CONFIG = {
    "poll_ms": 2000,
    "flush_ms": 8000,
    "inflight": 64,
    "burst": 24,
    "upstream": "collector-main",
    "sampling": 100,
}
LAYERS_V1 = [
    {"id": "west-colder", "priority": 10, "when": {"site": "west"}, "patch": {"sampling": 70}},
]
LAYERS_V2 = LAYERS_V1 + [
    {"id": "south-long-window", "priority": 20, "when": {"site": "south"}, "patch": {"flush_ms": 12000}},
    {"id": "north-batch", "priority": 30, "when": {"site": "north"}, "patch": {"burst": 32}},
]

# 角色只用于脚本编排与诊断叙述；席位本身由 mantlecut.cohorts.freeze 的哈希次序决定，
# 构建时会用同一公式复算并断言，不允许脚本硬塞席位。
ORIGINAL_NODES = [
    {"node": "west-edge-01", "tags": {"site": "west", "tier": "edge"}, "wire": 1,
     "role": "C", "role_note": "R2 非试发席位（rank4，代际1），扩大成功后补确认"},
    {"node": "west-edge-02", "tags": {"site": "west", "tier": "edge"}, "wire": 2,
     "role": "A", "role_note": "R2 试发席位（rank2），同毫秒两条成功之一"},
    {"node": "south-core-01", "tags": {"site": "south", "tier": "core"}, "wire": 2,
     "role": "M", "role_note": "R2 试发席位（rank1），扩大被拒时唯一缺确认的端"},
    {"node": "north-edge-01", "tags": {"site": "north", "tier": "edge"}, "wire": 1,
     "role": "D", "role_note": "R2 非试发席位（rank5，代际1），切稳前补确认"},
    {"node": "north-core-02", "tags": {"site": "north", "tier": "core"}, "wire": 2,
     "role": "B", "role_note": "R2 试发席位（rank3），同毫秒两条成功之一"},
]
LATE_NODE = {
    "node": "east-late-01", "tags": {"site": "east", "tier": "edge"}, "wire": 2,
    "role": "E", "role_note": "R2 启动后才登记，R2 无席位；同毫秒确认的是稳态发布 #1",
}
MISSING_NODE = "south-core-01"
CLUSTER_R2_CONFIRMERS = ["west-edge-02", "north-core-02"]   # A、B
WIDE_GATE_LATE_CONFIRMERS = ["west-edge-01", "north-edge-01"]  # C、D
ALL_NODES = ORIGINAL_NODES + [LATE_NODE]


def utc_ms_text(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.") + f"{value % 1000:03d} UTC"


# ---------------------------------------------------------------------------
# 脚本时钟与带记录的 HTTP 客户端
# ---------------------------------------------------------------------------

class ScriptClock:
    """固定/可控毫秒时钟；Storage 与 HTTP 服务共用同一实例。"""

    def __init__(self, now: int):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def set(self, ms: int) -> int:
        self.now = int(ms)
        return self.now


class Recorder:
    """所有 HTTP 交换逐笔落账，形成复走 transcript（含那次 409）。"""

    def __init__(self, base_url: str, clock: ScriptClock):
        self.base_url = base_url
        self.clock = clock
        self.exchanges: list[dict] = []
        self.snapshots: dict[str, dict] = {}
        self.rejection: dict | None = None

    def call(self, method: str, path: str, body=None, token=None, expect_status: int | None = 200):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        at_ms = self.clock.now
        try:
            with urlopen(request, timeout=10) as response:
                raw = response.read().decode("utf-8")
                status = response.status
                content_type = response.headers.get_content_type()
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            status = exc.code
            content_type = exc.headers.get_content_type() if exc.headers else ""
        try:
            parsed = json.loads(raw) if content_type == "application/json" else raw
        except json.JSONDecodeError:
            parsed = raw
        exchange = {
            "n": len(self.exchanges) + 1,
            "at_ms": at_ms,
            "at_utc": utc_ms_text(at_ms),
            "method": method,
            "path": path,
            "request": body,
            "status": status,
            "response": parsed,
        }
        self.exchanges.append(exchange)
        if expect_status is not None and status != expect_status:
            raise AssertionError(
                f"{method} {path} 期望状态 {expect_status}，实际 {status}：{raw[:400]}"
            )
        return status, parsed

    def agent_pull(self, node: str, key: str) -> dict:
        _, offer = self.call("POST", f"/agents/{SLUG}/{node}/pull", {}, token=key)
        return offer

    def agent_receipt(self, node: str, key: str, offer: dict, result: str = "applied", reason=None) -> dict:
        body = {"seq": offer["seq"], "sha256": offer["sha256"], "result": result}
        if reason is not None:
            body["reason"] = reason
        _, reply = self.call("POST", f"/agents/{SLUG}/{node}/receipts", body, token=key)
        return reply


def compute_trial_roster(fraction: int = 60) -> list[str]:
    """与 mantlecut.cohorts.freeze 完全相同的确定性排序（仅对 R2 启动时已登记的五端）。"""
    endpoints = [spec["node"] for spec in ORIGINAL_NODES]
    ranked = sorted(
        endpoints,
        key=lambda node: (hashlib.sha256(f"{SLUG}/2/{node}".encode()).hexdigest(), node),
    )
    count = (len(ranked) * fraction + 99) // 100
    return ranked[:count]


# ---------------------------------------------------------------------------
# 场景脚本：通过真实 HTTP 服务把案情演一遍
# ---------------------------------------------------------------------------

def script_incident(rec: Recorder, clock: ScriptClock) -> dict[str, str]:
    line = f"/api/channels/{SLUG}"
    keys: dict[str, str] = {}

    # 0. 配置线
    clock.set(T_REG)
    rec.call("POST", "/api/channels", {"slug": SLUG, "title": LINE_TITLE})

    # 1. 登记原五端（密钥只在登记响应里出现一次，样本另行保存供本机复走）
    for spec in ORIGINAL_NODES:
        _, registered = rec.call(
            "POST", line + "/subscribers",
            {"node": spec["node"], "tags": spec["tags"], "wire": spec["wire"]},
        )
        keys[spec["node"]] = registered["key"]

    # 2. 版本 #1 封存
    clock.set(T_V1_DRAFT)
    _, revision_v1 = rec.call("POST", line + "/revisions", {
        "title": "稳态 · 主采集窗口", "base": BASE_CONFIG, "layers": LAYERS_V1,
    })
    assert revision_v1["id"] == 1
    rec.call("POST", f"{line}/revisions/1/seal", {"generation": 1})

    # 3. 发布 #1：100% 试发 → 五席全冻结
    clock.set(T_R1_START)
    _, release_r1 = rec.call("POST", line + "/releases", {"revision": 1, "fraction": 100})
    assert release_r1["id"] == 1 and release_r1["required"] == 5

    # 4. 五端依次领取并应用 R1 制品（pull 与 receipt 同一脚本时钟刻度）
    for index, spec in enumerate(ORIGINAL_NODES):
        clock.set(T_R1_ACK_BASE + index * 2_000)
        offer = rec.agent_pull(spec["node"], keys[spec["node"]])
        assert offer["kind"] == "offer" and offer["release"] == 1
        rec.agent_receipt(spec["node"], keys[spec["node"]], offer)

    # 5. R1 扩大并切稳 → 发布 #1 成为当前稳态
    clock.set(T_R1_WIDE)
    rec.call("POST", f"{line}/releases/1/widen", {})
    clock.set(T_R1_SETTLE)
    rec.call("POST", f"{line}/releases/1/settle", {})

    # 6. 版本 #2 封存（不含 compression，代际 1 两端亦可表达）
    clock.set(T_V2)
    _, revision_v2 = rec.call("POST", line + "/revisions", {
        "title": "R050 取证版 · 南窗延长", "base": BASE_CONFIG, "layers": LAYERS_V2,
    })
    assert revision_v2["id"] == 2
    rec.call("POST", f"{line}/revisions/2/seal", {"generation": 1})

    # 7. 发布 #2：60% 试发，确定性冻结三席
    clock.set(T_R2_START)
    _, release_r2 = rec.call("POST", line + "/releases", {"revision": 2, "fraction": 60})
    assert release_r2["id"] == 2
    trial_nodes = [seat["node"] for seat in release_r2["seats"] if seat["trial"]]
    expected_trial = compute_trial_roster()
    assert sorted(trial_nodes) == sorted(expected_trial), (trial_nodes, expected_trial)
    assert set(trial_nodes) == {MISSING_NODE, "west-edge-02", "north-core-02"}, trial_nodes

    # 8. 第六端在 R2 启动之后登记 → 不进 R2 席位，目标仍是稳态 #1
    clock.set(T_LATE)
    _, late_registered = rec.call(
        "POST", line + "/subscribers",
        {"node": LATE_NODE["node"], "tags": LATE_NODE["tags"], "wire": LATE_NODE["wire"]},
    )
    keys[LATE_NODE["node"]] = late_registered["key"]

    # 9. 簇前领取：A/B 在 09:29:30，M 在 09:29:50（TTL 120s）
    clock.set(T_AB_PULL)
    offer_a = rec.agent_pull("west-edge-02", keys["west-edge-02"])
    offer_b = rec.agent_pull("north-core-02", keys["north-core-02"])
    clock.set(T_M_PULL)
    offer_m1 = rec.agent_pull(MISSING_NODE, keys[MISSING_NODE])
    assert offer_m1["release"] == 2 and offer_m1["expires_ms"] == T_M_PULL + TTL_MS

    # 10. 同一毫秒簇 T_INC：A、B 成功；E 混入（对稳态 #1）；门槛快照；扩大被拒
    clock.set(T_INC)
    rec.agent_receipt("west-edge-02", keys["west-edge-02"], offer_a)
    rec.agent_receipt("north-core-02", keys["north-core-02"], offer_b)
    offer_e1 = rec.agent_pull(LATE_NODE["node"], keys[LATE_NODE["node"]])
    assert offer_e1["kind"] == "offer" and offer_e1["release"] == 1
    rec.agent_receipt(LATE_NODE["node"], keys[LATE_NODE["node"]], offer_e1)

    _, snapshot = rec.call("GET", f"{line}/releases/2")
    rec.snapshots["release-2-at-rejection"] = snapshot
    assert snapshot["blockers"] == [MISSING_NODE], snapshot["blockers"]

    status, rejection = rec.call("POST", f"{line}/releases/2/widen", {}, expect_status=409)
    assert status == 409 and rejection["error"] == "receipts_pending"
    assert MISSING_NODE in rejection["message"]
    rec.rejection = rejection

    # 11. 补齐：09:32 M 再拉取 → 旧件 #m1 已过期被关，签发新件 #m2 → 应用回执
    clock.set(T_FIX)
    offer_m2 = rec.agent_pull(MISSING_NODE, keys[MISSING_NODE])
    assert offer_m2["seq"] != offer_m1["seq"] and offer_m2["release"] == 2
    rec.agent_receipt(MISSING_NODE, keys[MISSING_NODE], offer_m2)

    # 12. 09:32:05 重试扩大 → 试发门槛（3/3）通过，进入 wide；此时全量门槛变为 5 席
    clock.set(T_W_RETRY)
    _, wide = rec.call("POST", f"{line}/releases/2/widen", {})
    assert wide["stage"] == "wide"
    rec.snapshots["release-2-wide"] = wide

    # 13. 扩大后冻结全量中尚未确认的 C/D（两位代际 1 非试发席）补 R2 回执
    clock.set(T_SET_C)
    offer_c = rec.agent_pull("west-edge-01", keys["west-edge-01"])
    assert offer_c["release"] == 2
    rec.agent_receipt("west-edge-01", keys["west-edge-01"], offer_c)
    clock.set(T_SET_D)
    offer_d = rec.agent_pull("north-edge-01", keys["north-edge-01"])
    assert offer_d["release"] == 2
    rec.agent_receipt("north-edge-01", keys["north-edge-01"], offer_d)

    # 14. 09:33:10 切稳 → 发布 #2 成为当前稳态，发布页无阻挡
    clock.set(T_STABLE)
    _, stable = rec.call("POST", f"{line}/releases/2/settle", {})
    assert stable["stage"] == "stable" and stable["blockers"] == []
    rec.snapshots["release-2-stable"] = stable

    # 15. 晚登记端 E 随后对新稳态 #2 取件应用（解释端视图里它的完整轨迹）
    clock.set(T_E2)
    offer_e2 = rec.agent_pull(LATE_NODE["node"], keys[LATE_NODE["node"]])
    assert offer_e2["release"] == 2
    rec.agent_receipt(LATE_NODE["node"], keys[LATE_NODE["node"]], offer_e2)

    return keys


# ---------------------------------------------------------------------------
# 现场留存的值班简讯与三枚碎片（取证样本的“原始现场”）
# ---------------------------------------------------------------------------

BRIEF_MARKDOWN = f"""# 值班简讯（现场留存替身）· 案号 {CASE_ID}

> 本文件是取证样本预置的“值班记录”原件，由 `forensics/r050_case.py build` 生成，
> 内容对应任务描述中的那次「扩大被拒」。它是**合成演示证据**，不是真实生产日志；
> 其中毫秒时间戳与 `duty/scene-fragments.jsonl`、SQLite `events.at_ms` 共用同一脚本时钟，
> 固定为 {utc_ms_text(T_INC)}。

## 简讯原文

```
【值班记录 {CASE_ID}】2026-11-18 09:30:00.000 UTC
值班 R050 配置线扩大发布被拒。同一毫秒内现场只留下三条记录：
  1) 应用成功（代理回执）
  2) 应用成功（代理回执）
  3) 待确认（扩大门槛拦截）
三条全部挤在 09:30:00.000。过后再看发布页，阻挡已经没有，发布继续走完。
简讯没有记录端名、发布号、版本号、领取序号，也没有附上事件号；
仅凭这条简讯，无法判定两条“应用成功”说的是本轮冻结端对新版本的确认，
还是把另一轮发布或另一个端在同一毫秒的确认混了进来。
```

## 取证提示

- 三枚碎片的完整结构化形式见 `duty/scene-fragments.jsonl`（字段刻意留空关联键）。
- 复走分析见 `forensics/R050-DIAGNOSTIC.md` 与 `forensics/r050-39ta30gk/evidence/findings.json`。
- 重建命令：`python3 -m forensics.r050_case verify`（临时目录）或 `build`（重建本目录）。
"""


def write_duty_artifacts(case_dir: Path) -> None:
    duty = case_dir / "duty"
    duty.mkdir(parents=True, exist_ok=True)
    fragments = [
        {
            "fragment_id": "F1",
            "ts_ms": T_INC,
            "ts_utc": utc_ms_text(T_INC),
            "source": "duty-chat-export",
            "kind": "agent_applied",
            "label": "应用成功",
            "node": None, "slug": SLUG, "release": None, "revision": None, "seq": None,
            "note": "简讯碎片不带关联键，需用事件簇与领取/回执记录回查",
        },
        {
            "fragment_id": "F2",
            "ts_ms": T_INC,
            "ts_utc": utc_ms_text(T_INC),
            "source": "duty-chat-export",
            "kind": "agent_applied",
            "label": "应用成功",
            "node": None, "slug": SLUG, "release": None, "revision": None, "seq": None,
            "note": "简讯碎片不带关联键，需用事件簇与领取/回执记录回查",
        },
        {
            "fragment_id": "F3",
            "ts_ms": T_INC,
            "ts_utc": utc_ms_text(T_INC),
            "source": "duty-chat-export",
            "kind": "gate_pending",
            "label": "待确认",
            "node": None, "slug": SLUG, "release": None, "revision": None, "seq": None,
            "note": "扩大门槛返回的待确认拦截；产品不把 409 写入 events，需 transcript/快照佐证",
        },
    ]
    with (duty / "scene-fragments.jsonl").open("w", encoding="utf-8") as handle:
        for fragment in fragments:
            handle.write(json.dumps(fragment, ensure_ascii=False) + "\n")
    (duty / "brief.md").write_text(BRIEF_MARKDOWN, encoding="utf-8")


# ---------------------------------------------------------------------------
# 证据导出
# ---------------------------------------------------------------------------

def dump_state(state_path: Path) -> dict:
    db = sqlite3.connect(state_path)
    db.row_factory = sqlite3.Row
    try:
        tables = ["channels", "revisions", "subscribers", "releases", "seats", "offers", "receipts", "events"]
        export: dict[str, list] = {}
        for table in tables:
            rows = []
            for row in db.execute(f"SELECT * FROM {table} ORDER BY 1"):
                item = dict(row)
                if "key_sha256" in item:
                    item.pop("key_sha256")
                if "payload" in item and isinstance(item["payload"], (bytes, bytearray)):
                    item["payload_b64"] = base64.b64encode(bytes(item["payload"])).decode("ascii")
                    item.pop("payload")
                if "detail" in item and isinstance(item["detail"], str):
                    try:
                        item["detail_json"] = json.loads(item["detail"])
                    except json.JSONDecodeError:
                        pass
                rows.append(item)
            export[table] = rows
        return export
    finally:
        db.close()


def export_evidence(case_dir: Path, rec: Recorder, keys: dict[str, str]) -> None:
    evidence = case_dir / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "transcript.jsonl").write_text(
        "".join(json.dumps(exchange, ensure_ascii=False) + "\n" for exchange in rec.exchanges),
        encoding="utf-8",
    )
    (evidence / "demo-keys.json").write_text(
        json.dumps({
            "case_id": CASE_ID,
            "slug": SLUG,
            "note": "仅为本机取证演示生成的订阅端领取密钥，与 state.sqlite3 中的 key_sha256 对应；勿用于真实环境。",
            "keys": keys,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    snapshot = rec.snapshots.get("release-2-at-rejection")
    if snapshot is not None:
        (evidence / "release-2-at-rejection.json").write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
    state_export = dump_state(case_dir / "state.sqlite3")
    (evidence / "state-export.json").write_text(
        json.dumps(state_export, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    (evidence / "events.json").write_text(
        json.dumps(state_export["events"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 只读分析：从事件 / 端记录 / 发布记录重建结论
# ---------------------------------------------------------------------------

def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def analyze_case(case_dir: Path) -> dict:
    case_dir = Path(case_dir)
    state_path = case_dir / "state.sqlite3"
    db = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row

    def rows(sql: str, params=()):
        return [dict(row) for row in db.execute(sql, params).fetchall()]

    events = []
    for row in rows("SELECT * FROM events WHERE slug = ? ORDER BY id", (SLUG,)):
        row["detail"] = json.loads(row["detail"])
        events.append(row)
    event_by_id = {event["id"]: event for event in events}

    fragments = _read_jsonl(case_dir / "duty" / "scene-fragments.jsonl")
    transcript = _read_jsonl(case_dir / "evidence" / "transcript.jsonl")

    channel = rows("SELECT * FROM channels WHERE slug = ?", (SLUG,))[0]
    release_r2 = rows("SELECT * FROM releases WHERE slug = ? AND id = 2", (SLUG,))[0]
    release_r1 = rows("SELECT * FROM releases WHERE slug = ? AND id = 1", (SLUG,))[0]
    revision_r2 = rows("SELECT * FROM revisions WHERE id = ?", (release_r2["revision"],))[0]
    revision_r1 = rows("SELECT * FROM revisions WHERE id = ?", (release_r1["revision"],))[0]

    seats_r2 = rows(
        """SELECT s.node, s.rank, s.trial, u.paused, u.wire, u.tags
           FROM seats s JOIN subscribers u ON u.slug = s.slug AND u.node = s.node
           WHERE s.release = 2 ORDER BY s.rank""",
    )
    for seat in seats_r2:
        seat["tags"] = json.loads(seat["tags"])

    # T_INC 事件簇（以碎片时间为准，并与库内同毫秒事件核对）
    incident_ms = fragments[0]["ts_ms"] if fragments else T_INC
    cluster_events = [e for e in events if e["at_ms"] == incident_ms]

    cluster_successes = rows(
        """SELECT rc.seq AS receipt_seq, rc.result, rc.received_ms,
                  o.seq AS offer_seq, o.node, o.release, o.sha256,
                  o.issued_ms, o.expires_ms, o.state AS offer_state,
                  r.revision AS revision
           FROM receipts rc JOIN offers o ON o.seq = rc.seq
           JOIN releases r ON r.id = o.release
           WHERE rc.received_ms = ? AND rc.result = 'applied'
           ORDER BY rc.seq""",
        (incident_ms,),
    )

    # 那次 409（transcript 是复走客户端的逐笔记录；产品自身不持久化拒绝事件）
    rejection_exchanges = [
        ex for ex in transcript
        if ex["method"] == "POST" and ex["path"] == f"/api/channels/{SLUG}/releases/2/widen" and ex["status"] == 409
    ]
    rejection_ex = rejection_exchanges[0] if rejection_exchanges else None
    snapshot_path = case_dir / "evidence" / "release-2-at-rejection.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8")) if snapshot_path.exists() else None
    if snapshot is None:
        gets = [
            ex["response"] for ex in transcript
            if ex["method"] == "GET" and ex["path"] == f"/api/channels/{SLUG}/releases/2"
            and ex.get("at_ms") == incident_ms and isinstance(ex["response"], dict) and "blockers" in ex["response"]
        ]
        snapshot = gets[0] if gets else None

    blockers_at_rejection = (snapshot or {}).get("blockers") or (
        [MISSING_NODE] if rejection_ex and MISSING_NODE in rejection_ex["response"].get("message", "") else []
    )
    missing_node = blockers_at_rejection[0] if blockers_at_rejection else MISSING_NODE

    missing_seat = next((s for s in seats_r2 if s["node"] == missing_node), None)

    # 缺失端 M 的全部领取件 / 回执 / 事件
    m_offers = rows(
        """SELECT o.*, r.revision FROM offers o JOIN releases r ON r.id = o.release
           WHERE o.slug = ? AND o.node = ? ORDER BY o.seq""",
        (SLUG, missing_node),
    )
    m_receipts = rows(
        "SELECT * FROM receipts WHERE seq IN (SELECT seq FROM offers WHERE slug = ? AND node = ?) ORDER BY seq",
        (SLUG, missing_node),
    )
    m_events = [e for e in events if e["detail"].get("node") == missing_node]

    # 拒绝时刻名下针对 R2 的旧领取件：issued<=T_INC、无回执、按状态变迁事件推断当时仍 open
    m_r2_offers = [o for o in m_offers if o["release"] == 2]
    m1 = next((o for o in m_r2_offers if o["issued_ms"] <= incident_ms and o["seq"] not in {r["seq"] for r in m_receipts}), None)
    m2 = next((o for o in m_r2_offers if o["state"] == "applied"), None)

    m1_expire_event = next(
        (e for e in m_events if e["kind"] == "offer_expired" and e["detail"].get("seq") == (m1 or {}).get("seq")),
        None,
    )
    m2_receipt = next((r for r in m_receipts if r["seq"] == (m2 or {}).get("seq")), None)
    m2_receipt_event = next(
        (e for e in events if e["kind"] == "receipt_recorded"
         and e["detail"].get("seq") == (m2 or {}).get("seq") and e["detail"].get("result") == "applied"),
        None,
    )
    m2_issue_event = next(
        (e for e in events if e["kind"] == "offer_issued" and e["detail"].get("seq") == (m2 or {}).get("seq")),
        None,
    )
    widen_ok_event = next(
        (e for e in events if e["kind"] == "release_wide" and e["detail"].get("release") == 2),
        None,
    )
    settle_event = next(
        (e for e in events if e["kind"] == "release_stable" and e["detail"].get("release") == 2),
        None,
    )
    widen_retry_ex = next(
        (ex for ex in transcript
         if ex["method"] == "POST" and ex["path"] == f"/api/channels/{SLUG}/releases/2/widen" and ex["status"] == 200),
        None,
    )

    # 混入项：同毫秒成功里不属于 R2 试发席位 / 目标不是发布 #2 的那一笔
    trial_nodes = {s["node"] for s in seats_r2 if s["trial"]}
    mixin_successes = [
        c for c in cluster_successes
        if c["node"] not in trial_nodes or c["release"] != 2
    ]
    resolved_round2_successes = [c for c in cluster_successes if c["node"] in trial_nodes and c["release"] == 2]

    late_register_event = next(
        (e for e in events if e["kind"] == "subscriber_registered" and e["detail"].get("node") == LATE_NODE["node"]),
        None,
    )
    late_seat_r2 = next((s for s in seats_r2 if s["node"] == LATE_NODE["node"]), None)

    open_offers_final = rows("SELECT COUNT(*) AS n FROM offers WHERE slug = ? AND state = 'open'", (SLUG,))[0]["n"]

    # 候选读法（裸碎片无关联键，任意两枚成功回执都与时间戳相容）
    import itertools
    candidate_mappings = []
    for pair in itertools.combinations([c["offer_seq"] for c in cluster_successes], 2):
        candidate_mappings.append({
            "success_offer_seqs": list(pair),
            "timestamp_consistent": True,
            "note": "裸简讯只有时间戳与‘应用成功’字样，任意两枚同毫秒回执都无法在简讯层排除",
        })

    findings = {
        "case_id": CASE_ID,
        "slug": SLUG,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "incident_ms": incident_ms,
        "incident_utc": utc_ms_text(incident_ms),
        "scene_fragments": fragments,
        "cluster": {
            "at_ms": incident_ms,
            "events_in_order": [
                {"id": e["id"], "at_ms": e["at_ms"], "kind": e["kind"], "detail": e["detail"]}
                for e in cluster_events
            ],
            "applied_receipts_at_cluster": cluster_successes,
        },
        "rejection": {
            "transcript_exchange_n": rejection_ex["n"] if rejection_ex else None,
            "transcript_at_utc": rejection_ex.get("at_utc") if rejection_ex else None,
            "http_status": rejection_ex["status"] if rejection_ex else None,
            "error": (rejection_ex["response"] or {}).get("error") if rejection_ex else None,
            "message": (rejection_ex["response"] or {}).get("message") if rejection_ex else None,
            "snapshot_blockers": blockers_at_rejection,
            "release": 2,
            "release_stage_at_attempt": "trial",
        },
        "missing_confirmation": {
            "node": missing_node,
            "seat_rank": missing_seat["rank"] if missing_seat else None,
            "seat_trial": bool(missing_seat["trial"]) if missing_seat else None,
            "wire": missing_seat["wire"] if missing_seat else None,
            "tags": missing_seat["tags"] if missing_seat else None,
            "release": 2,
            "release_fraction": release_r2["fraction"],
            "revision": release_r2["revision"],
            "revision_title": revision_r2["title"],
            "revision_signature": revision_r2["signature"],
            "revision_sealed_ms": revision_r2["sealed_ms"],
        },
        "chase_offer_at_rejection": None,
        "fill_step": None,
        "mix_in": {
            "cluster_successes_resolved_round2": [
                {"node": c["node"], "offer_seq": c["offer_seq"], "receipt_seq": c["receipt_seq"],
                 "release": c["release"], "revision": c["revision"], "sha256": c["sha256"]}
                for c in resolved_round2_successes
            ],
            "cross_evidence": [
                {"node": c["node"], "offer_seq": c["offer_seq"], "receipt_seq": c["receipt_seq"],
                 "release": c["release"], "revision": c["revision"],
                 "revision_title": (revision_r1["title"] if c["release"] == 1 else None),
                 "sha256": c["sha256"]}
                for c in mixin_successes
            ],
            "late_node_registered_ms": late_register_event["at_ms"] if late_register_event else None,
            "late_node_registered_utc": utc_ms_text(late_register_event["at_ms"]) if late_register_event else None,
            "r2_started_ms": release_r2["started_ms"],
            "late_node_has_r2_seat": late_seat_r2 is not None,
        },
        "final_state": {
            "release_1_stage": release_r1["stage"],
            "release_2_stage": release_r2["stage"],
            "channel_stable_release": channel["stable_release"],
            "r2_started_ms": release_r2["started_ms"],
            "r2_started_utc": utc_ms_text(release_r2["started_ms"]),
            "release_2_widened_ms": release_r2["widened_ms"],
            "release_2_ended_ms": release_r2["ended_ms"],
            "open_offers_remaining": open_offers_final,
            "widen_success_event_id": widen_ok_event["id"] if widen_ok_event else None,
            "widen_success_at_utc": utc_ms_text(widen_ok_event["at_ms"]) if widen_ok_event else None,
            "settle_event_id": settle_event["id"] if settle_event else None,
            "settle_at_utc": utc_ms_text(settle_event["at_ms"]) if settle_event else None,
        },
        "candidate_bare_brief_mappings": candidate_mappings,
        "certainty_limits": {
            "directly_evidenced": [
                "events 表按持久事件号 id 给出的全部操作次序与 at_ms 毫秒戳",
                "offers / receipts / seats / releases 的外键绑定（回执绑定领取 seq、领取绑定发布与 SHA-256）",
                "transcript 中那次 POST .../releases/2/widen 的 409 receipts_pending 响应与拒绝前 GET 门槛快照",
            ],
            "reconstructed_inference": [
                "把简讯两枚无关联键的‘应用成功’碎片对应到事件簇中的具体回执：由 R2 试发门槛与席位表唯一收敛到 A/B",
                "M 旧件 m1 在拒绝时刻仍为有效 open 领取件：其状态转 expired 的事件发生在 T_FIX，且 expires_ms 晚于 T_INC",
                "发布页现在的确认由 T_FIX 的补领新件 m2 + applied 回执补齐，而非同毫秒簇里的任何记录",
            ],
            "not_establishable": [
                "真实生产环境中那次 409 的独立服务端留痕：mantlecut.rollout.advance 在门槛失败时先抛错、不写 events，服务也不持久化访问日志；本样本的 409 证据来自复走客户端 transcript",
                "值班简讯的发送来源、导出完整性与时间戳时钟同源性（仓库内无外部日志/签名可核）",
                "M 端当时未提交回执的 agent 侧原因（未调度/网络/人工），服务端只能证明回执未到达",
                "毫秒同值内的真实物理先后；同毫秒次序只能借 events.id 与 offers.seq 推断",
                "本样本为脚本编排的合成重建：它证明该表象可由哪些记录造成并可被还原，不等同于对某条真实历史值班记录的取证结论",
            ],
        },
        "checks": [],
    }

    if m1 is not None:
        findings["chase_offer_at_rejection"] = {
            "seq": m1["seq"], "node": missing_node, "release": 2,
            "revision": m1["revision"], "sha256": m1["sha256"],
            "issued_ms": m1["issued_ms"], "issued_utc": utc_ms_text(m1["issued_ms"]),
            "expires_ms": m1["expires_ms"], "expires_utc": utc_ms_text(m1["expires_ms"]),
            "final_state": m1["state"],
            "open_and_valid_at_incident": m1["issued_ms"] <= incident_ms < m1["expires_ms"],
            "receipt_for_seq_exists": m1["seq"] in {r["seq"] for r in m_receipts},
            "expired_transition_event_id": m1_expire_event["id"] if m1_expire_event else None,
            "expired_transition_at_utc": utc_ms_text(m1_expire_event["at_ms"]) if m1_expire_event else None,
        }
    if m2 is not None:
        findings["fill_step"] = {
            "new_offer_seq": m2["seq"], "new_offer_issued_ms": m2["issued_ms"],
            "new_offer_issued_utc": utc_ms_text(m2["issued_ms"]),
            "new_offer_issued_event_id": m2_issue_event["id"] if m2_issue_event else None,
            "sha256": m2["sha256"], "receipt_seq": m2_receipt["seq"] if m2_receipt else None,
            "receipt_result": m2_receipt["result"] if m2_receipt else None,
            "receipt_received_ms": m2_receipt["received_ms"] if m2_receipt else None,
            "receipt_received_utc": utc_ms_text(m2_receipt["received_ms"]) if m2_receipt else None,
            "receipt_event_id": m2_receipt_event["id"] if m2_receipt_event else None,
            "widen_retry_exchange_n": widen_retry_ex["n"] if widen_retry_ex else None,
            "widen_retry_at_utc": widen_retry_ex.get("at_utc") if widen_retry_ex else None,
        }

    def check(name: str, ok: bool, detail: str) -> None:
        findings["checks"].append({"name": name, "ok": bool(ok), "detail": detail})

    check("scene_fragments_are_three_same_ms",
          len(fragments) == 3 and len({f["ts_ms"] for f in fragments}) == 1
          and sum(1 for f in fragments if f["kind"] == "agent_applied") == 2
          and sum(1 for f in fragments if f["kind"] == "gate_pending") == 1,
          "两枚应用成功 + 一枚待确认，时间戳全部等于事件簇时刻")
    check("same_ms_cluster_has_three_applied_receipts",
          len(cluster_successes) == 3,
          f"T_INC 同毫秒存在 {len(cluster_successes)} 笔 applied 回执（本轮 2 + 跨轮/端 1）")
    check("rejection_409_receipts_pending",
          rejection_ex is not None and rejection_ex["status"] == 409
          and (rejection_ex["response"] or {}).get("error") == "receipts_pending"
          and blockers_at_rejection == [MISSING_NODE],
          f"transcript #{rejection_ex['n'] if rejection_ex else '?'} 记录 409；门槛快照 blockers={blockers_at_rejection}")
    check("missing_is_frozen_trial_seat_for_revision_2",
          missing_seat is not None and missing_seat["trial"] and missing_node == MISSING_NODE
          and release_r2["revision"] == 2,
          f"缺失端 {missing_node} 是发布 #2（版本 #2《{revision_r2['title']}》）rank{missing_seat['rank'] if missing_seat else '?'} 试发席")
    chase = findings["chase_offer_at_rejection"]
    check("chaseable_offer_existed_at_rejection",
          chase is not None and chase["open_and_valid_at_incident"] and not chase["receipt_for_seq_exists"]
          and chase["final_state"] == "expired",
          f"领取件 #{chase['seq'] if chase else '?'} 在拒绝时刻 open 且未过期、无回执，最终于 {chase['expired_transition_at_utc'] if chase else '?'} 转 expired")
    fill = findings["fill_step"]
    check("visible_confirmation_filled_by_reissue_receipt",
          fill is not None and fill["receipt_result"] == "applied" and fill["receipt_event_id"] is not None
          and widen_ok_event is not None and widen_ok_event["id"] > fill["receipt_event_id"],
          f"新件 #{fill['new_offer_seq'] if fill else '?'} 的 applied 回执事件 #{fill['receipt_event_id'] if fill else '?'} 补齐 M 确认，其后事件 #{widen_ok_event['id'] if widen_ok_event else '?'} 扩大成功")
    mix = findings["mix_in"]
    check("cross_round_endpoint_mixin_identified",
          len(mix["cross_evidence"]) == 1 and mix["cross_evidence"][0]["node"] == LATE_NODE["node"]
          and mix["cross_evidence"][0]["release"] == 1 and not mix["late_node_has_r2_seat"]
          and mix["late_node_registered_ms"] > release_r2["started_ms"],
          f"混入回执来自 {LATE_NODE['node']} 对发布 #1/版本 #1；该端 {utc_ms_text(mix['late_node_registered_ms'])} 登记，晚于 R2 启动 {utc_ms_text(release_r2['started_ms'])}，R2 无席位")
    check("final_release_page_has_no_blocker",
          release_r2["stage"] == "stable" and channel["stable_release"] == 2 and open_offers_final == 0
          and snapshot is not None,
          f"发布 #2 终态 {release_r2['stage']}，稳态指针={channel['stable_release']}，残留 open 领取件={open_offers_final}")

    db.close()
    return findings


def render_conclusions(f: dict) -> str:
    m = f["missing_confirmation"]
    chase = f["chase_offer_at_rejection"] or {}
    fill = f["fill_step"] or {}
    mix = f["mix_in"]
    lines = [
        f"# 取证结论单（`analyze` 自动生成）· 案号 {f['case_id']}",
        "",
        f"- 事件簇时刻：`{f['incident_ms']}`（{f['incident_utc']}）",
        f"- 拒绝留痕：transcript 第 {f['rejection']['transcript_exchange_n']} 笔 "
        f"`POST /api/channels/{f['slug']}/releases/2/widen` → HTTP {f['rejection']['http_status']} "
        f"`{f['rejection']['error']}`；拒绝前门槛快照 blockers=`{f['rejection']['snapshot_blockers']}`",
        "",
        "## 问题一：拒绝那次缺的是哪台端对哪个版本的确认",
        "",
        f"- 端：**`{m['node']}`**（发布 #2 冻结席位 rank {m['seat_rank']}，trial={m['seat_trial']}，"
        f"协议代际 {m['wire']}，标签 `{json.dumps(m['tags'], ensure_ascii=False)}`）",
        f"- 版本：**发布 #2 → 修订版本 #{m['revision']}《{m['revision_title']}》**"
        f"（封存摘要 `{str(m['revision_signature'])[:16]}…`，封存于 {utc_ms_text(m['revision_sealed_ms'])}）",
        f"- 同毫秒簇中本轮另外两席 `west-edge-02`、`north-core-02` 已有绑定发布 #2 的 applied 回执，"
        f"故门槛唯一缺口就是 `{m['node']}`。",
        "",
        "## 问题二：有没有应追的领取件",
        "",
        f"- 有：`{m['node']}` 名下领取件 **seq #{chase.get('seq')}**，绑定发布 #2 / 版本 #{m['revision']}，"
        f"摘要 `{str(chase.get('sha256'))[:16]}…`；签发 {chase.get('issued_utc')}，"
        f"到期 {chase.get('expires_utc')}（TTL {TTL_MS}ms）。",
        f"- 拒绝时刻（{f['incident_utc']}）该件 `open_and_valid_at_incident={chase.get('open_and_valid_at_incident')}`，"
        f"且 `receipt_for_seq_exists={chase.get('receipt_for_seq_exists')}`——即件已发出、端未回回执，正是应追未追的领取件。",
        f"- 该旧件最终状态 `{chase.get('final_state')}`：{chase.get('expired_transition_at_utc')} "
        f"的 pull 清理将其置为 expired（事件 #{chase.get('expired_transition_event_id')}），旧 seq 不能再补回执。",
        "",
        "## 问题三：现在看到的确认是哪一步补齐的",
        "",
        f"- {fill.get('new_offer_issued_utc')}：`{m['node']}` 重新 pull，旧件 #{chase.get('seq')} 失效"
        f"（事件 #{chase.get('expired_transition_event_id')} `offer_expired`），"
        f"新领取件 **seq #{fill.get('new_offer_seq')}** 签发（事件 #{fill.get('new_offer_issued_event_id')} `offer_issued`）。",
        f"- {fill.get('receipt_received_utc')}：代理对新件 #{fill.get('new_offer_seq')} 提交 `applied` 回执"
        f"（回执事件 #{fill.get('receipt_event_id')}）——发布页 `applied_seq` 指向的就是这笔。",
        f"- {f['final_state']['widen_success_at_utc']}：重试扩大成功，事件 #{f['final_state']['widen_success_event_id']} "
        f"`release_wide`（试发门槛 3/3）；随后 C/D 补确认，{f['final_state']['settle_at_utc']} 切稳"
        f"（事件 #{f['final_state']['settle_event_id']}），"
        f"发布 #2 终态 `{f['final_state']['release_2_stage']}`，稳态指针 = 发布 #{f['final_state']['channel_stable_release']}。",
        "",
        "## 简讯歧义的拆开",
        "",
        f"- 同毫秒库内共有 **3 笔** applied 回执：本轮 R2 的 "
        + "、".join(f"`{c['node']}`(seq#{c['offer_seq']}→R#{c['release']}/V{c['revision']})"
                   for c in mix["cluster_successes_resolved_round2"])
        + f"；混入的一笔是 **`{mix['cross_evidence'][0]['node']}`(seq#{mix['cross_evidence'][0]['offer_seq']} → "
        f"发布 #{mix['cross_evidence'][0]['release']}/版本 #{mix['cross_evidence'][0]['revision']}《{mix['cross_evidence'][0].get('revision_title')}》)**。",
        f"- `{mix['cross_evidence'][0]['node']}` 在 {mix['late_node_registered_utc']} 才登记，"
        f"晚于 R2 启动 {f['final_state']['r2_started_utc']}，且 R2 席位表无其行"
        f"（`late_node_has_r2_seat={mix['late_node_has_r2_seat']}`）；它在同一毫秒领取并确认的是上一个稳态轮。",
        "- 裸简讯只有时间戳与文案，任意两枚成功回执的组合都与碎片相容（见 `candidate_bare_brief_mappings`）；"
        "只有用席位门槛 + 外键绑定 + 事件号排序回查，才能把“本轮两条”收敛到 A/B，并把 E 判为混入。",
        "",
        "## 自动校验",
        "",
    ]
    for check_item in f["checks"]:
        lines.append(f"- [{'x' if check_item['ok'] else ' '}] `{check_item['name']}`：{check_item['detail']}")
    lines.append("")
    return "\n".join(lines)


def write_findings(case_dir: Path, findings: dict) -> None:
    evidence = case_dir / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "findings.json").write_text(
        json.dumps(findings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    (evidence / "conclusions.md").write_text(render_conclusions(findings), encoding="utf-8")


def analyze_command(case_dir: Path) -> dict:
    findings = analyze_case(case_dir)
    write_findings(case_dir, findings)
    print(render_conclusions(findings))
    failed = [c for c in findings["checks"] if not c["ok"]]
    if failed:
        print(f"\n[analyze] {len(failed)} 项取证校验未通过：", file=sys.stderr)
        for item in failed:
            print(f"  - {item['name']}: {item['detail']}", file=sys.stderr)
        raise SystemExit(1)
    print(f"\n[analyze] 全部 {len(findings['checks'])} 项取证校验通过：{case_dir}")
    return findings


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

def finalize_database(state_path: Path) -> None:
    """检查点并切回 DELETE 日志模式，使 canonical 样本只留下单个 state.sqlite3。

    运行 `serve` 时 Storage 会重新切到 WAL（运行期侧车由 .gitignore 忽略）。
    """
    db = sqlite3.connect(state_path)
    try:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("PRAGMA journal_mode=DELETE")
    finally:
        db.close()
    for suffix in ("-wal", "-shm"):
        sidecar = state_path.with_name(state_path.name + suffix)
        sidecar.unlink(missing_ok=True)


def build_command(case_dir: Path) -> dict:
    case_dir.mkdir(parents=True, exist_ok=True)
    print(f"[build] 重建取证样本到 {case_dir}")
    # 全新状态库：案情脚本假定空库自增序列，重跑必须先删除旧库及 WAL 侧车。
    for name in ("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"):
        (case_dir / name).unlink(missing_ok=True)
    clock = ScriptClock(T_REG)
    storage = Storage(case_dir / "state.sqlite3", clock)
    Handler.log_message = lambda *_args, **_kwargs: None
    server = Server(0, storage, ttl_ms=TTL_MS)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    worker.start()
    recorder = Recorder(f"http://127.0.0.1:{server.server_port}", clock)
    try:
        keys = script_incident(recorder, clock)
    finally:
        server.shutdown()
        worker.join(timeout=2)
        with storage.connection() as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    write_duty_artifacts(case_dir)
    export_evidence(case_dir, recorder, keys)
    print(f"[build] 逐笔 HTTP 交换 {len(recorder.exchanges)} 笔已写入 evidence/transcript.jsonl")
    findings = analyze_command(case_dir)
    finalize_database(case_dir / "state.sqlite3")
    return findings


def verify_command() -> None:
    with tempfile.TemporaryDirectory(prefix="r050-forensic-") as directory:
        case_dir = Path(directory) / "r050-39ta30gk"
        findings = build_command(case_dir)
        assert all(c["ok"] for c in findings["checks"]), "临时重建的取证校验存在失败项"
        # 再对仓库内已提交的样本做一次只读分析（若已构建）
        if CASE_DIR.exists():
            committed = analyze_case(CASE_DIR)
            assert all(c["ok"] for c in committed["checks"]), "仓库内样本分析失败"
            print(f"[verify] 仓库内样本 {CASE_DIR} 同样通过 {len(committed['checks'])} 项校验")
    print("[verify] 复走校验通过：脚本可在全新临时实例确定性重建 R050/39TA30GK 现场，结论可还原。")


def serve_command(port: int) -> None:
    state_path = CASE_DIR / "state.sqlite3"
    if not state_path.exists():
        raise SystemExit(f"未找到 {state_path}，请先运行：python3 -m forensics.r050_case build")
    storage = Storage(state_path)  # 真实墙钟；仅浏览历史记录，不改动案情
    server = Server(port, storage)
    print(f"层签 R050 取证样本控制台：http://127.0.0.1:{server.server_port}")
    print(f"  发布页：http://127.0.0.1:{server.server_port}/lines/{SLUG}/releases/2")
    print(f"  审计：  http://127.0.0.1:{server.server_port}/lines/{SLUG}/events")
    print("  按 Ctrl-C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_build = sub.add_parser("build", help="重建样本（默认 forensics/r050-39ta30gk/）")
    p_build.add_argument("--case-dir", type=Path, default=CASE_DIR)
    p_analyze = sub.add_parser("analyze", help="只读分析样本目录")
    p_analyze.add_argument("--case-dir", type=Path, default=CASE_DIR)
    sub.add_parser("verify", help="临时目录完整重建并断言")
    p_serve = sub.add_parser("serve", help="用样本状态启动控制台")
    p_serve.add_argument("--port", type=int, default=8796)
    args = parser.parse_args(argv)

    if args.command == "build":
        build_command(args.case_dir)
    elif args.command == "analyze":
        analyze_command(args.case_dir)
    elif args.command == "verify":
        verify_command()
    elif args.command == "serve":
        serve_command(args.port)


if __name__ == "__main__":
    main()
