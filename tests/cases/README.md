# 交叉验证样本

每个 JSON 文件是一份自包含样本：`base`（基底）、`layers`（叠层，文件中故意乱序，应用顺序只由 `priority` 决定）、`endpoints`（订阅端及其标签、协议代际与预期）。

`expect` 的写法：

- `matched` + `effective` + `payload`：该端合成成功且可编码，三个值分别对应命中清单、有效配置、协议字节的字面文本；
- `matched` + `effective` + `error`：合成成功但编码阶段失败（如旧端精度、压缩不可表达），`error` 是最小失败码；
- 仅 `error`：合成阶段即失败（如多规则同时命中后合成越界），所有入口都应报同一失败码。

## 预期的独立依据

字面值按 PROJECT_SPEC.md 的文字约定手工推导，不取自产品输出；摘要不在样本中固化，而由字面值经标准库 hashlib 现算。`tests/reference.py` 是只依据规格文字的另一份实现，先在 `fixture` 入口核对样本自洽，再让产品入口（合成、编码、预检、实际领取）逐一对照字面值。新增样本时先写 `expect`，跑出分歧应优先怀疑样本笔误，再怀疑产品行为。

## 复放

```sh
python3 -m tests                          # 全部样本 × 全部入口
python3 -m tests legacy-ms-precision      # 复放一个样本
python3 -m tests legacy-ms-precision claim  # 只复放到实际领取入口
```
