"""R056 轮次的固定脚本参数与确定性助手。

所有时间戳都是演示时钟上的固定毫秒值；所有 ID 都来自全新实例的自增序列，
因此干净重建应得到逐字节一致的证据包。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

# ---- 轮次与通道 -------------------------------------------------------------
SCHEMA_VERSION = "r056-handoff/1"
ROUND = "R056"
SLUG = "r056-ridge"
CHANNEL_TITLE = "脊线采集 · R056 本轮装机验收轮（演示实例）"

# 演示时钟基准（与 mantlecut 自带演示同代的固定毫秒），时间线均为绝对毫秒。
CLOCK_BASE_MS = 1760000000000

TTL_MS = 600_000  # 领取件有效期 10 分钟，覆盖整条脚本时间线

# 固定时间线。注意 s3_receipt_tie 与 withdraw_tie 严格同一毫秒 —— 这是题设要求的
# “撤回与其中一笔确认同一毫秒”，同毫秒内的先后由持久事件序号裁决。
TIMELINE_MS = {
    "setup": 1760000000000,
    "r1_start": 1760000010000,
    "base_pull_0": 1760000011000,   # 第 i 台基线领取 = base_pull_0 + i*4000
    "base_receipt_0": 1760000012000,  # 第 i 台基线回执 = base_receipt_0 + i*4000
    "r1_widen": 1760000030000,
    "r1_settle": 1760000031000,
    "candidate_draft": 1760000040000,
    "candidate_seal": 1760000041000,
    "r2_start": 1760000120000,
    "w1_pull": 1760000121000,
    "w1_receipt": 1760000122000,
    "w2_pull": 1760000123000,
    "w2_receipt_lost_commit": 1760000124000,  # 首笔回执已提交，成功应答在传输中丢失
    "w2_replay": 1760000124500,                # 代理重送，得到 replayed
    "n5_pull": 1760000125000,
    "n5_receipt": 1760000126000,
    "n6_pull": 1760000127000,                  # 只有领取，没有平台回执
    "n6_local_apply": 1760000127500,            # 现场代理自称已应用
    "n6_send_failed": 1760000128000,           # 回执投递失败（未到达平台）
    "s4_pull": 1760000128000,
    "s4_receipt": 1760000129000,
    "s3_pull": 1760000130000,
    "s3_receipt_tie": 1760000131000,            # 与撤回同毫秒的那笔确认
    "withdraw_tie": 1760000131000,             # 撤回：同一毫秒
    "manifest_submitted": 1760000140000,       # 现场交来装机清单
    "supplement_handoff": 1760000150000,        # 站点补交 n6 代理侧证据
    "post_n6_pull": 1760000200000,             # 撤回后平台重发稳态领取件
    "post_n6_receipt": 1760000201000,
    "acceptance_sign": 1760000210000,          # LOT-1 首轮签署
    "addendum_sign": 1760000220000,            # LOT-2 补签
}

# ---- 机器阵容 ---------------------------------------------------------------
# role 决定脚本中的故事分工；node 同时是 mantlecut 订阅端 ID 与现场机器标识。
NODES = [
    {
        "node": "west-w1", "machine": "西区采集机 W1", "site": "脊线现场站",
        "tags": {"site": "west", "tier": "edge"}, "wire": 2,
        "role": "package_identity_confirmed",
        "role_cn": "稳态/候选字节与摘要完全相同的已确认项",
    },
    {
        "node": "west-w2", "machine": "西区采集机 W2", "site": "脊线现场站",
        "tags": {"site": "west", "tier": "edge"}, "wire": 1,
        "role": "lost_ack_replay_confirmed",
        "role_cn": "成功应答丢失后幂等重送的已确认项",
    },
    {
        "node": "south-s3", "machine": "南区采集机 S3", "site": "脊线现场站",
        "tags": {"site": "south", "tier": "core"}, "wire": 2,
        "role": "same_ms_tie_confirmed",
        "role_cn": "与撤回同一毫秒、靠持久事件序判定在先的已确认项",
    },
    {
        "node": "south-s4", "machine": "南区采集机 S4", "site": "脊线现场站",
        "tags": {"site": "south", "tier": "core"}, "wire": 1,
        "role": "package_identity_confirmed",
        "role_cn": "稳态/候选字节与摘要完全相同的已确认项（代际 1）",
    },
    {
        "node": "north-n5", "machine": "北区采集机 N5", "site": "脊线现场站",
        "tags": {"site": "north", "tier": "edge"}, "wire": 2,
        "role": "changed_candidate_confirmed",
        "role_cn": "候选包相对稳态有真实字段变化的已确认项",
    },
    {
        "node": "north-n6", "machine": "北区采集机 N6", "site": "脊线现场站",
        "tags": {"site": "north", "tier": "edge"}, "wire": 2,
        "role": "claim_installed_pickup_only_dispute",
        "role_cn": "现场清单写已装、平台只有领取记录的争议项",
    },
]
NODE_BY_ID = {n["node"]: n for n in NODES}

# ---- 配置版本 ---------------------------------------------------------------
# 稳态 S（修订 1 / 发布 1，本轮之前已全体确认并切稳）。
STABLE_BASE = {
    "poll_ms": 2000,
    "flush_ms": 8000,
    "inflight": 64,
    "burst": 24,
    "upstream": "collector-main",
    "sampling": 100,
}
STABLE_LAYERS = [
    {"id": "west-sampling", "priority": 10, "when": {"site": "west"},
     "patch": {"sampling": 70}},
]
STABLE_TITLE = "稳态 · 脊线主采集窗口（R055 基线）"

# 候选 C（修订 2 / 发布 2，R056 在途试发，随后撤回）。
# 只给 north 标签叠新层；west/south 端合成结果与稳态逐字节相同。
CANDIDATE_BASE = dict(STABLE_BASE)
CANDIDATE_LAYERS = STABLE_LAYERS + [
    {"id": "north-window-r056", "priority": 20, "when": {"site": "north"},
     "patch": {"flush_ms": 12000, "burst": 32}},
]
CANDIDATE_TITLE = "R056 候选 · 北区批量窗口"

# 演示用领取密钥（仅回环演示实例；与 mantlecut 自带演示凭据同性质）。
def demo_key(node: str) -> str:
    return f"r056-demo-key-{node}"


# ---- 签署主体（演示） -------------------------------------------------------
PARTIES = {
    "site": {
        "party_id": "SITE",
        "name": "脊线现场站（站点方）",
        "signer": "周岭",
        "role": "现场验收代表",
        "demo_sign_key": "r056-demo-sign-site-key-2026",
    },
    "platform": {
        "party_id": "PLATFORM",
        "name": "层签仓库服务（平台方）",
        "signer": "沈仓",
        "role": "仓库服务值班负责人",
        "demo_sign_key": "r056-demo-sign-platform-key-2026",
    },
}

# ---- 包内相对路径 -----------------------------------------------------------
PACK_DIRNAME = "handoff_pack"
WORK_DIRNAME = "handoff_work"

P_PLATFORM = "platform"
P_SITE = "site"
P_RECON = "reconciliation"
P_ACCEPT = "acceptance"
P_ADDENDUM = "addendum"
P_TOOLING = "tooling"

PLATFORM_EXPORT = "warehouse_export.json"
PLATFORM_EVENTS = "events.jsonl"
PLATFORM_PACKAGES = "packages"
PLATFORM_SQLITE = "warehouse_state.sqlite3"

SITE_MANIFEST = "installation_manifest.json"
SITE_LOGS = "agent_logs"
SITE_LOCAL_PACKAGES = "local_packages"
SITE_AGENT_APPLY = "agent_apply"

RECON_REPORT = "recompute_report.json"
RECON_REPORT_MD = "recompute_report.md"
ATTESTATION_TMPL = "attestation_{party}.json"

LEDGER = "signing_ledger.json"
LEDGER_MD = "签署台账.md"
FORM_LOT1_MD = "验收单_R056_首轮已证实份额.md"
FORM_LOT1_JSON = "验收单_R056_首轮已证实份额.json"
FORM_LOT2_MD = "验收单_R056_补签附录_LOT-2.md"
FORM_LOT2_JSON = "验收单_R056_补签附录_LOT-2.json"
DISPUTE_RESOLUTION = "dispute_resolution.json"
MANIFEST_NAME = "MANIFEST.json"
BUILD_INFO = "build_info.json"


# ---- 确定性助手 -------------------------------------------------------------
def canonical(obj) -> str:
    """与 mantlecut.documents.canonical 相同的确定性 JSON 编码。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def dump_json(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True,
                               allow_nan=False) + "\n", encoding="utf-8")


def load_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_jsonl(path: Path, rows) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(canonical(row) + "\n")


class DemoClock:
    """固定毫秒时钟；脚本通过 set/advance 编排同一毫秒竞态。"""

    def __init__(self, now_ms: int = CLOCK_BASE_MS):
        self.now = now_ms

    def __call__(self) -> int:
        return self.now

    def set(self, ms: int) -> int:
        self.now = int(ms)
        return self.now

    def advance(self, delta_ms: int) -> int:
        self.now += int(delta_ms)
        return self.now
