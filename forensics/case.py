"""r051「旧端回单」取证样本的固定案情常量。

所有时间、身份、配置与叠层都是确定性的：任何时候重建样本，
同一旧端 ``old-relay-07`` 在两轮发布下合成出的 UTF-8 字节都相同，
而独占叠层候选在该端必然无法通过代际 1 编码。

诊断引擎只依赖 ``mantlecut`` 的真实合成/编码管线复算，
不直接信任这里的结论；本模块的常量只负责搭建样本与核对答案。
"""

from __future__ import annotations

from mantlecut import wire

CASE_ID = "r051-run-fxuxvaxz"
SLUG = "r051-legacy-receipt"
LINE_TITLE = "旧端回单·两轮同字节取证样本"

# 固定演示时钟（毫秒），重建结果与运行时刻无关。
CLOCK_START_MS = 1_764_600_000_000
STEP_MS = 120_000
OFFER_TTL_MS = 3_600_000  # 样本内领取件有效期 1 小时，避免时钟推进造成过期

TARGET_NODE = "old-relay-07"

# (node, tags, wire_protocol, demo_key)
# old-relay-07 是“旧代理”：代际 1（整数秒、只能关闭压缩），
# 且持有其他端没有的标签组合 cabinet=old-relay。
NODES = [
    (
        "old-relay-07",
        {"site": "ridge", "fleet": "legacy", "cabinet": "old-relay"},
        1,
        "forensic-demo-old-relay-07",
    ),
    (
        "old-relay-11",
        {"site": "ridge", "fleet": "legacy", "cabinet": "rack-b"},
        1,
        "forensic-demo-old-relay-11",
    ),
    (
        "new-relay-09",
        {"site": "ridge", "fleet": "modern", "cabinet": "new-relay"},
        2,
        "forensic-demo-new-relay-09",
    ),
]
TARGET_TAGS = dict(NODES[0][1])
TARGET_PROTOCOL = NODES[0][2]

# 基底配置本身对代际 1 合法：2s 间隔、8s 窗口（整数倍）、批量不超过在途。
BASE_CONFIG = {
    "poll_ms": 2000,
    "flush_ms": 8000,
    "inflight": 64,
    "burst": 24,
    "upstream": "collector-ridge",
    "sampling": 100,
}

# 第一轮（R1 / 封存版 v1）的唯一叠层：对全线生效，采样 100 -> 95。
LAYER_RIDGE_SAMPLE = {
    "id": "ridge-sample",
    "priority": 10,
    "when": {"site": "ridge"},
    "patch": {"sampling": 95},
}
ROUND1_LAYERS = [LAYER_RIDGE_SAMPLE]

# 第二轮（R2 / 封存版 v2）新增的叠层只命中现代端 new-relay-09；
# 旧端 old-relay-07 的标签不含 fleet=modern，因此其有效配置与 R1 完全一致。
LAYER_MODERN_NEW = {
    "id": "modern-sample-new",
    "priority": 30,
    "when": {"fleet": "modern"},
    "patch": {"sampling": 88},
}
ROUND2_LAYERS = [LAYER_RIDGE_SAMPLE, LAYER_MODERN_NEW]

# 候选稿 C（从未封存）：两层叠层组合。
#   combo-ridge-window 对全线把窗口改为 12s；
#   legacy-cabinet-compress 的选择器同时要求 fleet=legacy 与
#   cabinet=old-relay —— 全样本只有 old-relay-07 同时满足，
#   并把 compression 置为 gzip，代际 1 无法表达 -> 候选无法下发。
LAYER_COMBO_WINDOW = {
    "id": "combo-ridge-window",
    "priority": 10,
    "when": {"site": "ridge"},
    "patch": {"flush_ms": 12000},
}
LAYER_CABINET_GZIP = {
    "id": "legacy-cabinet-compress",
    "priority": 20,
    "when": {"fleet": "legacy", "cabinet": "old-relay"},
    "patch": {"compression": "gzip"},
}
CANDIDATE_BLOCKED_LAYERS = [LAYER_COMBO_WINDOW, LAYER_CABINET_GZIP]

# 修复候选 C'：追加更高优先序的同选择器层，把压缩显式关回 off，
# 旧端即可正常编码（证明诊断工具既能判“不能生成”，也能判“能生成”）。
LAYER_CABINET_SAFE = {
    "id": "legacy-cabinet-safe",
    "priority": 90,
    "when": {"fleet": "legacy", "cabinet": "old-relay"},
    "patch": {"compression": "off"},
}
CANDIDATE_REPAIRED_LAYERS = [
    LAYER_COMBO_WINDOW,
    LAYER_CABINET_GZIP,
    LAYER_CABINET_SAFE,
]

CANDIDATE_BLOCKED_TITLE = "候选·旧柜叠层压缩（预览新值）"
CANDIDATE_REPAIRED_TITLE = "候选·旧柜叠层修复（压缩关回）"

DUTY_NOTE = "预览里看到了新值"

BRIEF_QUESTION = "旧代理回单只剩一个包摘要：应找改稿人，还是继续查取件？"


def collision_artifact():
    """两轮发布对目标旧端的确定制品（两轮应返回同一字节）。"""
    value1, matched1, payload1 = wire.compile_for(
        BASE_CONFIG, ROUND1_LAYERS, TARGET_TAGS, TARGET_PROTOCOL
    )
    value2, matched2, payload2 = wire.compile_for(
        BASE_CONFIG, ROUND2_LAYERS, TARGET_TAGS, TARGET_PROTOCOL
    )
    return {
        "value_round1": value1,
        "matched_round1": matched1,
        "payload_round1": payload1,
        "value_round2": value2,
        "matched_round2": matched2,
        "payload_round2": payload2,
        "sha256": wire.digest(payload1),
        "byte_identical": payload1 == payload2,
    }


def brief_payload(sha256: str) -> dict:
    """构造“同样的简讯”机器版：只有摘要、值班记录和案情坐标。

    刻意不含 seq / release / revision —— 这些正是回单遗失的绑定信息。
    """
    return {
        "schema": "mantlecut-forensics-brief/1",
        "case_id": CASE_ID,
        "channel_slug": SLUG,
        "channel_title": LINE_TITLE,
        "node": TARGET_NODE,
        "source": "旧代理回单导出摘要 + 值班记录",
        "receipt_summary": {
            "kind": "package_digest_only",
            "sha256": sha256,
            "note": "旧代理的回单原件只剩这一个包摘要，取件序号与轮次绑定已遗失",
        },
        "duty_log": [
            {
                "at_ms": CLOCK_START_MS + 3 * STEP_MS,
                "actor": "值班员",
                "text": DUTY_NOTE,
                "context": "在配置预览中选择旧端 old-relay-07 时看到叠层合成出的新值",
            }
        ],
        "question": BRIEF_QUESTION,
    }
