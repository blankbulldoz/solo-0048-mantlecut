# 兼容评审记录 2026-11-30 · carbon-ridge · 压缩设置显式化与北区启用压缩

| 项目 | 内容 |
| --- | --- |
| 候选 | `2026-11-30-compression-explicit`（maintenance/candidate.json） |
| 候选内容摘要 | `c587645e0cf6d951c63315db8012c38c33d2c2832d1fd6c699b51c780377ea85` |
| 对照稳态 | 发布 1 / 版本 1（摘要 `53b20eef…ff39c5`） |
| 证据文件 | maintenance/reviews/2026-11-30-carbon-ridge-compression.json |
| 证据文件 SHA-256 | `9b1465588e3d31ff9410a223105dd312095dc36887859c97d84df2445bdbdbce` |
| 评审工具 | `python3 -m maintenance.compat_review`（临时种子实例模式） |
| 评审日期 | 2026-11-30 |

## 候选内容

在现行稳态（版本 1）基础上：

1. 基底把省略的 `compression` 改为显式 `"off"`；
2. 保留西区叠层 `west-colder`（sampling 70）；
3. 新增北区叠层 `north-batch`：`site=north` 的站点启用 `gzip` 压缩并把 `burst` 提到 32。

启用压缩的北区新站尚未在旧代理上登记，代际待确认。

## 对照结果

### 已登记端（5/5 兼容）

| 端 | 代际 | 命中叠层 | 压缩 | 与稳态相比 | 结论 |
| --- | --- | --- | --- | --- | --- |
| agate-west | 1 | west-colder | off | 制品逐字节不变 | 兼容 |
| fir-remote | 2 | west-colder | off | 制品逐字节不变 | 兼容 |
| ember-fan | 2 | （无） | off | 制品逐字节不变 | 兼容 |
| moraine-hub | 1 | （无） | off | 制品逐字节不变 | 兼容 |
| reed-aux | 2 | north-batch | gzip | 制品变更（预期内） | 兼容 |

- 四个非北区端候选制品与稳态制品 SHA-256 完全一致，证实「省略压缩 → 显式 off」是逐字节等价的改写，对已登记端无影响。
- 唯一变更端 reed-aux 为代际 2，可表达 gzip。
- 系统交叉核对：候选在临时实例中通过封存预检（5 端、0 失败）并成功封存，封存签名与候选内容摘要一致；系统预检结论与本评审独立分析一致。

### 能提供标签的待接入端（3）

| 端 | 申报代际 | 命中叠层 | 代际 1 可表达 | 代际 2 可表达 | 接入条件 |
| --- | --- | --- | --- | --- | --- |
| birch-east | 2 | （无） | 是 | 是 | 可按声明的代际 2 登记 |
| larch-north | 2 | north-batch | 否 | 是 | 可按声明的代际 2 登记 |
| ashen-north | 1 | north-batch | 否 | 是 | 声明代际 1 无法表达候选有效值（legacy_compression），登记将被系统拒绝；须升级代理或调整标签后再登记 |

### 只知道可能是旧代的站点

按代际 1 假设对 2 条叠层做全组合枚举（4 个组合，可达性的保守上界）：

- 风险组合 2 个：`[north-batch]`、`[west-colder, north-batch]`，均为 `legacy_compression`（代际 1 无法表达 gzip）。
- 无使有效值无效的组合。
- 结论：任何命中 `north-batch`（即带 `site=north` 标签）的代际 1 站点都无法接收候选配置。申报的可能旧代站点：历史外包站点（已失联，无法提供标签或代际确认）。

## 政策评估

| 政策 | 结果 | 依据 |
| --- | --- | --- |
| strict（坚持全体旧端兼容才发） | **不通过** | 待接入端 ashen-north 声明代际 1 与候选不兼容；未知旧代假设下存在不可表达的叠层组合 |
| scoped（附范围和接入条件的发布声明） | **通过** | 已登记端 5/5 兼容（系统强制项满足），范围与接入条件如下 |

## 签字结论

**签发附范围和接入条件的版本兼容声明（scoped）。**

- 范围：本声明覆盖 carbon-ridge 线 5 个已登记端（含暂停端）及满足接入条件的待接入端；未登记且代际未知的站点不在范围内，满足接入条件后方可登记。
- 接入条件：
  1. birch-east：可按声明的代际 2 登记；
  2. larch-north：可按声明的代际 2 登记；
  3. ashen-north：声明代际 1 无法表达候选有效值（legacy_compression），登记将被系统拒绝，须升级代理或调整标签后再登记；
  4. 未知站点登记前必须确认协议代际；确认代际 1 的站点不得命中叠层组合：north-batch；
  5. 对申报的可能旧代站点完成代际普查或停用处置：历史外包站点。
- 若组织政策改为坚持全体旧端兼容（strict），本候选**不得发布**：须先完成 ashen-north 代理升级、未知站点代际清退，或从候选中移除 north-batch 的压缩启用。
- 本声明只覆盖协议可表达性；端侧实际应用结果以回执为准，扩大与切稳门槛不受影响。

签字：层签协议维护人（交接方） · 2026-11-30
证据封存：证据文件 SHA-256 见文首表格，复核命令见下。

## 发布前要补的材料

1. [ ] larch-north、birch-east 的代际 2 部署确认函（登记时与申报标签、代际核对一致）。
2. [ ] ashen-north 的代理升级完成证明，或标签调整记录；未完成前其登记会被系统拒绝，属预期行为，需运维书面跟进。
3. [ ] 「历史外包站点」代际普查结论或停用处置记录；若确认存在命中 `site=north` 的代际 1 代理，须先升级或调整叠层。
4. [ ] 在真实状态库上重跑评审（`python3 -m maintenance.compat_review --state <真实状态库路径>`）并把输出附入本记录；本次证据来自临时种子实例。
5. [ ] 真实实例中封存候选版本、记录封存签名，并附试发席位回执跟进计划（扩大与切稳以回执为准）。
6. [ ] 撤回预案：发布异常时撤回使各端回到稳态版本 1 的操作记录或演练结论。

## 重跑与更新

```sh
# 复核本记录证据是否仍然成立（退出码 0 为一致）
python3 -m maintenance.compat_review --check maintenance/reviews/2026-11-30-carbon-ridge-compression.json

# 候选或端清单变化后重新生成证据，并更新本记录的对照结果、政策评估与签字
python3 -m maintenance.compat_review --out maintenance/reviews/2026-11-30-carbon-ridge-compression.json
```

口径与记录格式见 maintenance/README.md。
