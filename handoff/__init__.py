"""R056 对账交接包工具（层签 Mantlecut 演示实例 + 双方证据重算 + 验收单）。

模块划分：
- common:   演示轮次常量、时间线、机器阵容、确定性 JSON/哈希助手。
- scenario: 驱动真实 mantlecut HTTP 演示实例，编排四类必需情形并生成两边材料。
- exporting: 从实例 SQLite 导出平台仓库记录与制品字节，做一致性快照。
- reconcile: 纯证据重算引擎（只依赖标准库，包内 tooling 副本可独立运行）。
- acceptance: 验收单 / 签署台账 / 补签批次（防重复计算）。
- docs:      交接包内中文说明文档渲染。
- pipeline:  一键构建全流程。
- verify:    不变量校验 + 干净重建逐字节比对 + 包内独立复算。
- cli:       python3 -m handoff.cli 入口。
"""

__version__ = "1.0.0"
SCHEMA_VERSION = "r056-handoff/1"
