# 取证结论单（`analyze` 自动生成）· 案号 R050/39TA30GK

- 事件簇时刻：`1794994200000`（2026-11-18 09:30:00.000 UTC）
- 拒绝留痕：transcript 第 34 笔 `POST /api/channels/r050-expand/releases/2/widen` → HTTP 409 `receipts_pending`；拒绝前门槛快照 blockers=`['south-core-01']`

## 问题一：拒绝那次缺的是哪台端对哪个版本的确认

- 端：**`south-core-01`**（发布 #2 冻结席位 rank 1，trial=True，协议代际 2，标签 `{"site": "south", "tier": "core"}`）
- 版本：**发布 #2 → 修订版本 #2《R050 取证版 · 南窗延长》**（封存摘要 `de07051912181b06…`，封存于 2026-11-18 09:00:00.000 UTC）
- 同毫秒簇中本轮另外两席 `west-edge-02`、`north-core-02` 已有绑定发布 #2 的 applied 回执，故门槛唯一缺口就是 `south-core-01`。

## 问题二：有没有应追的领取件

- 有：`south-core-01` 名下领取件 **seq #8**，绑定发布 #2 / 版本 #2，摘要 `a685cd299c2b8ab3…`；签发 2026-11-18 09:29:50.000 UTC，到期 2026-11-18 09:31:50.000 UTC（TTL 120000ms）。
- 拒绝时刻（2026-11-18 09:30:00.000 UTC）该件 `open_and_valid_at_incident=True`，且 `receipt_for_seq_exists=False`——即件已发出、端未回回执，正是应追未追的领取件。
- 该旧件最终状态 `expired`：2026-11-18 09:32:00.000 UTC 的 pull 清理将其置为 expired（事件 #33），旧 seq 不能再补回执。

## 问题三：现在看到的确认是哪一步补齐的

- 2026-11-18 09:32:00.000 UTC：`south-core-01` 重新 pull，旧件 #8 失效（事件 #33 `offer_expired`），新领取件 **seq #10** 签发（事件 #34 `offer_issued`）。
- 2026-11-18 09:32:00.000 UTC：代理对新件 #10 提交 `applied` 回执（回执事件 #35）——发布页 `applied_seq` 指向的就是这笔。
- 2026-11-18 09:32:05.000 UTC：重试扩大成功，事件 #36 `release_wide`（试发门槛 3/3）；随后 C/D 补确认，2026-11-18 09:33:10.000 UTC 切稳（事件 #41），发布 #2 终态 `stable`，稳态指针 = 发布 #2。

## 简讯歧义的拆开

- 同毫秒库内共有 **3 笔** applied 回执：本轮 R2 的 `west-edge-02`(seq#6→R#2/V2)、`north-core-02`(seq#7→R#2/V2)；混入的一笔是 **`east-late-01`(seq#9 → 发布 #1/版本 #1《稳态 · 主采集窗口》)**。
- `east-late-01` 在 2026-11-18 09:20:00.000 UTC 才登记，晚于 R2 启动 2026-11-18 09:05:00.000 UTC，且 R2 席位表无其行（`late_node_has_r2_seat=False`）；它在同一毫秒领取并确认的是上一个稳态轮。
- 裸简讯只有时间戳与文案，任意两枚成功回执的组合都与碎片相容（见 `candidate_bare_brief_mappings`）；只有用席位门槛 + 外键绑定 + 事件号排序回查，才能把“本轮两条”收敛到 A/B，并把 E 判为混入。

## 自动校验

- [x] `scene_fragments_are_three_same_ms`：两枚应用成功 + 一枚待确认，时间戳全部等于事件簇时刻
- [x] `same_ms_cluster_has_three_applied_receipts`：T_INC 同毫秒存在 3 笔 applied 回执（本轮 2 + 跨轮/端 1）
- [x] `rejection_409_receipts_pending`：transcript #34 记录 409；门槛快照 blockers=['south-core-01']
- [x] `missing_is_frozen_trial_seat_for_revision_2`：缺失端 south-core-01 是发布 #2（版本 #2《R050 取证版 · 南窗延长》）rank1 试发席
- [x] `chaseable_offer_existed_at_rejection`：领取件 #8 在拒绝时刻 open 且未过期、无回执，最终于 2026-11-18 09:32:00.000 UTC 转 expired
- [x] `visible_confirmation_filled_by_reissue_receipt`：新件 #10 的 applied 回执事件 #35 补齐 M 确认，其后事件 #36 扩大成功
- [x] `cross_round_endpoint_mixin_identified`：混入回执来自 east-late-01 对发布 #1/版本 #1；该端 2026-11-18 09:20:00.000 UTC 登记，晚于 R2 启动 2026-11-18 09:05:00.000 UTC，R2 无席位
- [x] `final_release_page_has_no_blocker`：发布 #2 终态 stable，稳态指针=2，残留 open 领取件=0
