# 灰度误判复查 · 匿名交接包

本包供供应商独立复查一桩灰度误判：同一站点的两个代际端都命中同一叠层，只有其中一台进入试发并拒绝；站外另一笔同因拒绝属于稳态。包内为匿名化后的可复放演示场景，不含原端名、站点名、领取密钥或原库。

## 结论速览

| 样本 | 端名集合 | 试发席位（25%，4 取 1） | 试发拒绝 | 扩大结果 |
| --- | --- | --- | --- | --- |
| `original`（原案） | ep-a1 / ep-a2 / ep-b1 / ep-b2 | ep-a2（代际 2） | ep-a2 拒绝（领取件 #5） | **被挡**：409 `receipts_pending`，待确认订阅端：ep-a2 |
| `alt-seq`（替代样本） | node-1 … node-4 | node-3（站外端） | 无 | **放行**：进入放量阶段 |
| `alt-plain`（替代样本） | alpha … delta | alpha（代际 1） | alpha 拒绝 | 被挡，但拒绝者与证据链全部改变 |

原案要点：挡住扩大的是 **ep-a2 对发布 #2 的拒绝（领取件 #5）**；ep-b1 的同因拒绝（领取件 #4）针对稳态发布 #1，不在本轮门槛内，属稳态噪声。两笔拒绝原因相同（「本地缓冲目录只读，拒绝应用新版本」），误判正源于把试发拒绝当成了稳态同因噪声。

## 匿名化与边界

- 端名、站点名、配置线 ID 均为匿名假名，与原标识无一一对应关系可查；映射不随包提供。
- 包内**不含任何领取密钥**。复跑时服务端为每个端临时生成新密钥，只留在进程内存，交接记录不落密钥（C8 检查保证）。
- 包内**不含原库**。每次复跑在临时目录重建全新的 SQLite 状态，复跑结束即清理。
- 假名集合在匿名化时验证过能复现原案的席位格局（站点 a 两台恰好一台进试发、站外端不在试发席位）。席位由端名哈希决定，因此**复跑必须使用包内假名原样**；两个替代样本演示了随意换名的后果。

## 包内容

| 路径 | 说明 |
| --- | --- |
| `scenario.json` | 匿名化场景定义：角色、标签、叠层、三个样本的端名集合与期望 |
| `replay.py` | 复放入口：重建状态、驱动真实 HTTP 服务、生成交接记录并自核对 |
| `record/original.record.json` | 原案交接记录（确定性内容，逐字节可复现） |
| `record/alt-seq.record.json` | 替代样本一：顺序换名，席位落到站外端，结论翻转 |
| `record/alt-plain.record.json` | 替代样本二：席位落到另一代际，证据链全变 |
| `record/MANIFEST.sha256` | 全包文件校验单 |

## 复放入口

需要 Python 3.11+，在仓库根目录执行：

```sh
python3 -m handoff.replay            # 复跑全部样本，逐字节比对随包记录并做 10 项一致性核对
python3 -m handoff.replay --sample original   # 只复跑某个样本，记录打印到标准输出
python3 -m handoff.replay --serve    # 复跑原案后保留服务现场（时钟固定在演示时刻），人工核对
```

`--serve` 会打印本次临时生成的领取密钥和 curl 示例，可直接查询发布状态、以代理身份领取。`--write` 仅供打包方重新生成记录使用。

## 自行核对三件事

### 一、两代实际下发的配置

记录 `offers` 节保存每笔实际下发的制品（已解码为 JSON，`sha256` 可由规范字节复算）：

- 代际 1（ep-a1）收到的是整数秒编码：`poll_s`、`flush_s`，无 `compression` 字段；
- 代际 2（ep-a2）收到的是毫秒编码：`poll_ms`、`flush_ms`，含 `compression`；
- `previews` 节显示两代端对试发版的预览都命中 `layer-site-a`，有效值相同（`sampling: 70`、`flush_ms: 12000`），仅协议编码不同；
- 但实际下发的试发制品只有 ep-a2 一笔（`offers` 中 release 2 只有 seq 5）；ep-a1 的领取在 `transcript` 中返回 `idle / current`，仍停在稳态发布 #1——「都命中叠层」不等于「都收到制品」，席位决定谁真的收到。

### 二、哪笔拒绝挡住了扩大

- `gate` 节是扩大尝试的原始响应：409 `receipts_pending`，「待确认订阅端：ep-a2」；
- 沿 `release_status.blockers` → `offers` 可定位到领取件 #5（ep-a2，发布 #2，状态 `rejected`），其回执在 `receipts`、审计在 `events`（`receipt_recorded`）；
- ep-b1 的领取件 #4 同为 `rejected`、同一原因，但 `release` 为 1（稳态），不在 `blockers` 内；
- `verdict.conclusion` 给出机器可核对的结论。C5 检查保证阻挡链闭合。

### 三、为什么随意换端名会得到另一个席位和结论

席位在发布启动时冻结，排序键是 `sha256('{配置线}/{发布 id}/{端名}')`，取前 ⌈端数 × 百分比⌉ 名。`seat_table` 节给出每个端的 `digest_input` 与 `sha256`，可脱离本包手算复现：

```sh
python3 - <<'EOF'
import hashlib
for node in ("ep-a1", "ep-a2", "ep-b1", "ep-b2"):
    print(node, hashlib.sha256(f"line-01/2/{node}".encode()).hexdigest()[:16])
EOF
```

升序第 1 名是 ep-a2，与 `seat_table` 一致。端名是排序键的一部分，换名即换席位：

- `alt-seq`：换成 node-1..4 后席位落到站外端 node-3，站点 a 无人进试发，试发拒绝根本不发生，扩大直接放行——**结论翻转**；
- `alt-plain`：换成 alpha..delta 后席位落到站点 a 的代际 1 端，仍被挡，但拒绝者、席位、下发制品编码全部改变——**证据链无法与原案对应**。

因此复查、复跑必须使用包内假名原样；任何「统一改名」都会改变席位与结论。

## 交接记录格式

记录为确定性 JSON（`format: mantlecut-handoff-record/1`）：时钟固定在演示时刻，密钥等随机材料不入记录，故逐字节可复现。主要节：

| 节 | 内容 |
| --- | --- |
| `names` / `roles` | 本样本端名与角色（代际、标签） |
| `seat_rule` / `seat_table` | 席位规则与逐端摘要输入、哈希、名次、是否试发 |
| `revisions` / `releases` / `seats` | 版本、发布、冻结席位（转储自重建库） |
| `offers` / `receipts` | 实际下发的制品（解码后 JSON + sha256）与回执 |
| `previews` | 站点 a 两代端对试发版的预览（命中清单、有效值、协议字节摘要） |
| `gate` / `release_status` | 扩大尝试的原始响应与发布后状态（含 blockers） |
| `events` / `transcript` | 持久审计事件与复放操作流水 |
| `verdict` | 结论：挡扩大的拒绝、稳态同因拒绝、文字总结 |

`python3 -m handoff.replay` 对每条记录做 10 项核对（C1–C10）：席位可复算、制品摘要、代际编码、同层命中、阻挡链闭合、回执可 join、事件链完整、无密钥材料、门槛结果符合期望、站点 a 仅席位端收到试发制品。

## 完整性核对

```sh
cd handoff && sha256sum -c record/MANIFEST.sha256
```

校验单覆盖 `README.md`、`scenario.json`、`replay.py`、`__init__.py`、`__main__.py` 与三份交接记录；校验单自身不在其内。
