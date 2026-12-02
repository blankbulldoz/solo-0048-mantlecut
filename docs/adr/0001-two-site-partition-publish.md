# ADR-0001：层签双异地站点部署与网络分区下的发布决策

- 状态：**Proposed（待评审）**
- 日期：2026-12-02
- 作者：平台/中间件组
- 评审人：运维值班、代理端（采集代理）负责人、SRE、安全
- 基线：`35643df feat: initialize solo-0048-mantlecut baseline`
- 关联文档：[`PROJECT_SPEC.md`](../../PROJECT_SPEC.md)、[`README.md`](../../README.md)、[`examples/requests.md`](../../examples/requests.md)
- 验证基线：`python3 -m compileall -q mantlecut examples` 通过；`python3 -m examples.walkthrough` 15/15 场景全部通过。本文第 2、8 节的数字来自对该基线真实进程的双实例探针（方法与原始输出见附录 A），**未修改任何仓库代码**。

---

## 0. 结论速览（先给决策）

1. **问题**：把层签从单机部署扩展到两个异地站点 W（西站）与 E（对侧站）后，跨站链路分区时，是否允许其中一侧继续发布？当两侧对同一批订阅端看到**不同目标**时，旧端、取件、撤回分别会怎样？
2. **我们的选择：采用路线一——单写者主备 + 分区围栏（Active-Passive + Fencing）**。固定 W 为唯一写主，E 为通过 SQLite 复制获得同一状态的备站；分区期间**授权 W 侧继续发布**（封存、试发、扩大、切稳、撤回、签收全部可用），E 进入只读围栏，其写路径要么转发 W、要么返回可重试的 503。
3. **明确否决"两站各跑一份可写库 + 自由路由"的路线 0**：当前实现的领取序号 `offers.seq`、回执主键 `receipts.seq`、事件游标都是**单库内局部身份**，没有跨站全局 ID 与复制/合并层。探针实测：两库会在同一坐标 `revision=4 / release=3 / seq=7` 上签发**不同字节**的制品（W `dcbcc415…` vs E `595a22f7…`）；同一笔旧领取件在 W 已被撤回判废、在 E 却能签收并推动扩大。现有校验链能挡住错误落账（404/409），但无法让两侧业务事实一致。
4. **路线二（站点分片双活自治）是满足"分区时两站都必须能独立发布"的目标架构**，但需要 `home_site` 归属、发布作用域、全局业务 ID、联邦合并器与审计游标迁移，工作量与测试面显著更大，列为二期演进；本 ADR 给出其时间线与恢复代价供评审。
5. 无论哪条路线，代理侧的正确重试纪律不变：**回执只重发给签发该领取件的站点/逻辑库，携带原 `seq`+`sha256`+`result`；收到 `offer_expired`/`superseded_offer` 后重新 pull 获取新序号**。第 8 节给出一笔跨站重试在途回执的完整台账与实测结果。

> 术语约定：本文的"**旧端**"指仍持有、运行上一目标制品（旧稳态或已失效在途版本）的订阅端代理，其中包括协议代际 1 的旧协议端（如种子中的 `agate-west`、`moraine-hub`）。

---

## 1. 现状实现中与双站决策相关的事实

层签当前是"受信单机操作环境"（[`PROJECT_SPEC.md`](../../PROJECT_SPEC.md) 服务边界）：发布、汇总读、代理交换共用**同一个 SQLite 状态路径**。以下事实全部来自基线代码，是本 ADR 所有承诺的前提。

| # | 事实 | 代码位置 | 对双站的含义 |
|---|------|----------|--------------|
| F1 | 所有写事务用 `BEGIN IMMEDIATE` + `synchronous=FULL` + WAL，单库串行；锁忙映射为 503 `storage_busy` | [`mantlecut/storage.py:37-50`](../../mantlecut/storage.py#L37-L50) | 单库内线性化写；异地双写同一文件不可行，必须靠复制或分片 |
| F2 | `offers.seq` 是 `INTEGER PRIMARY KEY AUTOINCREMENT`，**全库全局自增**；`receipts.seq` 为主键且以复合外键 `(seq, sha256)` 引用领取件 | [`mantlecut/schema.sql:51-74`](../../mantlecut/schema.sql#L51-L74) | `seq` 只是库内身份；两个独立库的同号 seq 不是同一笔领取 |
| F3 | 回执幂等只在同库内成立：同 `seq` 已有回执且结果/原因相同 → 返回 `replayed:true` 与原 `received_ms`；结果不同 → 409 `receipt_conflict` | [`mantlecut/receipts.py:23-27`](../../mantlecut/receipts.py#L23-L27) | "原样重送安全"的承诺域是**一个状态库**，不是跨站网络 |
| F4 | 每配置线至多一个 `trial/wide` 在途发布（部分唯一索引）；每订阅端至多一个 `state='open'` 领取件 | [`mantlecut/schema.sql:38-39,64`](../../mantlecut/schema.sql#L38-L64) | 这些不变量目前由单库索引保证；分库后只在库内成立 |
| F5 | 端的目标是**每次请求实时派生**的：有在途发布且端在冻结席位内（trial 席或 wide 全席）→ 在途发布；否则取 `channels.stable_release` | [`mantlecut/targets.py:9-18`](../../mantlecut/targets.py#L9-L18) | "两边看到不同目标"= 两库的 `releases` 阶段/`channels.stable_release`/`seats` 内容不同，派生结果自然分叉 |
| F6 | 回执落账前的完整校验链：密钥鉴权 → 领取件必须属于 `(slug,node,seq)`（不存在 404 `not_found`）→ 摘要常量时间比对（不符 409 `digest_mismatch`）→ 暂停（409 `paused_subscriber`）→ 过期（409 `offer_expired`）→ **重算当前目标必须仍等于 `offer.release` 且领取件仍 open**（否则 409 `superseded_offer`）→ 同事务插入回执、翻转 offer 终态、写事件 | [`mantlecut/receipts.py:11-38`](../../mantlecut/receipts.py#L11-L38)、[`mantlecut/offers.py:5-9`](../../mantlecut/offers.py#L5-L9)、[`mantlecut/subscribers.py:70-82`](../../mantlecut/subscribers.py#L70-L82) | 即使跨站重试打错库，校验链也不会把异字节回执记成成功；但业务确认会缺失，需要正确路由/重试 |
| F7 | pull 对"同目标且未过期的 open 件"重送同一信封；目标变化把旧件置 `superseded`、到期置 `expired`；无目标返回 `idle` 原因 `no_target/current/rejected/paused` | [`mantlecut/offers.py:29-69`](../../mantlecut/offers.py#L29-L69) | 取件本身是 POST 写事务（[`mantlecut/server.py:94`](../../mantlecut/server.py#L94)），签发新 seq 会写库 |
| F8 | 发布阶段机：`trial→wide` 要求本轮 required 席位全部有 `applied_seq`（否则 409 `receipts_pending`）；`wide→stable` 才更新 `channels.stable_release`；`withdraw` 把发布置 `withdrawn`、**不动稳态指针**，并把所有目标不再匹配的 open 件批量置 `superseded` | [`mantlecut/rollout.py:17-30,56-77`](../../mantlecut/rollout.py#L56-L77) | 撤回=回到上一稳态；撤回是库内一次事务的终局操作，没有跨站传播通道 |
| F9 | 撤回后稳态补发：若该端存在比最近 applied 件更新的 `expired/superseded` 件，pull 不返回 `current`，而是重新合成稳态制品、签发新 seq（即使新旧制品字节相同） | [`mantlecut/offers.py:43-69`](../../mantlecut/offers.py#L43-L69)；走查 `withdraw` 场景 [`examples/walkthrough.py:222-230`](../../examples/walkthrough.py#L222-L230) | 旧候选可能与稳态字节相同（叠层未命中该端），但 seq 不同；回执永远绑定自己的 seq+sha |
| F10 | 试发席位排名 = `sha256(f"{slug}/{release_id}/{node}")` 确定性排序 + 向上取整；**哈希输入含本地 release id** | [`mantlecut/cohorts.py:4-11`](../../mantlecut/cohorts.py#L4-L11) | 两库若各自为"同一业务发布"分配不同 release id，冻结名单会不同；跨站身份必须另有全局 ID |
| F11 | 审计事件 `events.id` 为库内 AUTOINCREMENT，翻页游标 `before=<id>`；事件 detail 是 canonical JSON，记录业务事实但**不记录制品 sha 与 payload** | [`mantlecut/events.py:6-17`](../../mantlecut/events.py#L6-L17) | 旧游标在分叉库上会指向不同事实；事件流不能直接当跨站复制日志 |
| F12 | 封存签名 `signature = sha256(canonical({base, layers}))`，是纯内容指纹；封存后不可改，只能复制新草稿 | [`mantlecut/revisions.py:80-89`](../../mantlecut/revisions.py#L80-L89) | 内容相同的修订在任意站点封存得到同一签名——这是路线二联邦去重的可用锚点 |
| F13 | HTTP 服务硬绑 `127.0.0.1`，Host 白名单仅 `127.0.0.1:<port>`/`localhost:<port>`，写请求校验 Origin；代理接口靠每端 Bearer 密钥（库内只存 `key_sha256`） | [`mantlecut/server.py:15-20,52-59`](../../mantlecut/server.py#L52-L59)、[`mantlecut/subscribers.py:49-54`](../../mantlecut/subscribers.py#L49-L54) | 跨站暴露必须经过本机反代/TLS 与 Host 改写；现有代码没有站点路由、复制或集群能力 |
| F14 | 订阅端的"站点"目前只是 `tags` JSON 中的 `site` 标签（种子有 `west/south/north`），schema 无 site 列、无 home 路由；规格承诺"站点和协议自登记起固定"目前靠约定与叠层匹配实现 | [`mantlecut/seed.py:5-11`](../../mantlecut/seed.py#L5-L11)、[`PROJECT_SPEC.md:13`](../../PROJECT_SPEC.md#L13) | 路线二需要把该约定升级为显式归属字段与路由闸门 |
| F15 | 领取有效期默认 `ttl_ms=45000`（45 秒），`__main__` 未暴露配置；过期判定用服务端注入时钟 | [`mantlecut/server.py:15-18`](../../mantlecut/server.py#L15-L18)、[`mantlecut/__main__.py:17-18`](../../mantlecut/__main__.py#L17-L18) | 跨站重试与分区时长受 TTL 约束；需要配置化或依赖"过期即重拉"协议 |
| F16 | 同库关闭后重开可继续原领取件并完成回执（`reopen` 走查通过）；规格允许用 SQLite 一致性备份迁移状态 | [`examples/walkthrough.py:278-285`](../../examples/walkthrough.py#L278-L285)、[`PROJECT_SPEC.md:24`](../../PROJECT_SPEC.md#L24) | 冷备/恢复路线不需要新代码即可成立 |

---

## 2. 评审场景：一次可复现的"目标分歧"快照

为避免纸面推演，我们用仓库自身的 `Storage` + 真实 `Server`（端口 0）搭了两个实例：W 执行 `seed()` 得到演示线 `carbon-ridge`，再用 SQLite Online Backup API 把 W **一致性克隆**为 E（等价于分区前两站共享同一状态），随后只在 W 上推进，制造分区分歧。时钟锚定 `2026-12-02T09:00:00Z`（`T0 = 1796202000000` ms），领取 TTL 用生产默认 45s（第二个探针用 10min 隔离过期因素）。

**分区前共同祖先 S0（种子结束态）**：

- 修订：`#1` 稳态（gen1 封存，签名 `53b20eef…ff39c5`，含 `west-colder` 层：`site=west → sampling=70`）；`#2`「北区压缩试发」（签名 `6e5685fd…a3dda4f`，新增仅命中 `site=north` 的 `north-batch` 层）；`#3` 是种子遗留的**未封存**南区草稿。
- 发布：`#1` 已 settle，`channels.stable_release=1`；`#2` 处于 `trial`、`fraction=40`。确定性排名实算为：

  ```text
  release#2 ranking: [(1,'agate-west'), (2,'fir-remote'), (3,'ember-fan'),
                      (4,'moraine-hub'), (5,'reed-aux')]  trial count = 2
  ```

  即试发席位是 `agate-west`（rank1，代际 1）与 `fir-remote`（rank2，代际 2）。种子已替 rank1 的 `agate-west` 完成 seq=6 回执。
- 一个关键细节：`#2` 新增的北区层不命中 west 端，因此 `agate-west` 在 release `#1`（seq=1，sha `71ed50fa9fdd…`）与 release `#2`（seq=6，**同一 sha** `71ed50fa9fdd…`）上拿到的 UTF-8 制品字节完全相同——**字节摘要相同不等于领取目标相同，身份由 seq+release 绑定**。

**分区后 W 分支（探针 1，实测）**：

| T（相对 T0） | 操作 | 实测结果 |
|---|---|---|
| +120s | W `POST /releases/2/withdraw` | 200 `stage=withdrawn`；事件 28 `release_withdrawn {release:2, confirmed:1, required:2}` |
| +180s | W 新建西站修订（west 窗口 `flush_ms=12000`、west-edge `sampling=70`） | 草稿 `revision=4`（#3 是种子遗留草稿，故新号为 4）；事件 29 |
| +181s | W 封存 rev#4 | 200，`signature=2656a3ddc275b2abfa5ecbd94b875e16a3ebf17f4b445cc4d8e4022aec2252f8`；事件 30 |
| +183s | W `POST /releases` `{revision:4, fraction:100}` | 200，**`release id=3`**，`stage=trial, required=5, confirmed=0`；事件 31 |
| +200s | `agate-west` 在 W pull | offer **seq=7, release=3, revision=4**，`sha256=dcbcc4155e2afaa24ab9d4d9af5c4057dbcfbcb49271f991e26f5fcd7a579a50`，`issued_ms=1796202200000`，`expires_ms=1796202245000`（09:04:05Z）；事件 32 |
| +203s | 回执 `{seq:7,sha:dcbcc415…,result:applied}` 发 W | 200 `replayed=false`，`received_ms=1796202203000`；`receipts` 落一行、offer seq7 → `applied`；事件 33 |
| +204s | 同一报文原样重发 W | 200 `replayed=true`，`received_ms` 仍为 `1796202203000`（F3） |
| +204s | 同一笔回执**跨站重试到 E**（E 仍是 S0 克隆，库内最大 seq=6） | **HTTP 404 `{"error":"not_found","message":"未找到领取件"}`**（F6），E 无写入 |
| +300s | W 撤回 release#3（此时 seq7 已 applied） | 200 `stage=withdrawn`；事件 34 `release_withdrawn {release:3, confirmed:1, required:5}`；applied 历史保留 |
| +301s | `agate-west` 再 pull | 新 offer **seq=8, release=1, revision=1**，sha 回到稳态 `71ed50fa9fdd…`，state `open`；事件 35（F9） |

**E 侧在"双活反模式"下的自治分支（同一探针的对照，实测）**：E 没有被围栏，于是它也撤回 #2、封存自己的 rev#4「北站批量」（内容为 north 层 `burst=32, compression=gzip`），签名 `a4bfefdcf09886ae780aae32879f958bfcf37bce5d49eff82775a34fc79a397b`，并启动自己的 **release id=3**。当 `agate-west`（west 标签，不命中 north 层）在 E pull 时，E 也签发 **seq=7**，但字节摘要是 `595a22f7e5dea30f0819fe9316a37c108604931dca6de22a44674cd3ab0b2150`（默认 `sampling=100/flush_ms=8000`，与 W 的 `dcbcc415…` 不同）。把 W 的回执载荷（`seq=7 + dcbcc415…`）发给 E → **HTTP 409 `digest_mismatch`**；改用 E 自己的 `seq=7 + 595a22f7…` → 200 `applied`。

**更尖锐的对照——同一笔旧领取件在两侧得到相反裁定（探针 2，TTL 10min）**：在克隆前，先让 rank2 试发端 `fir-remote`（代际 2）在共同祖先上拉取 release#2，留下开放件 **seq=7**，sha `62b8bf4b5deed4142ac981412c968d79308e0b54e39dd33c512eaf24ed2c36a1`（它与该端稳态 seq=2 字节相同，因为北区层不命中 west）。克隆后：

- **W（已推进）**：T+120s 撤回 release#2 → 撤回事务把 seq7 置 `superseded`；T+121s 这笔旧件的 applied 回执 → **409 `superseded_offer`「领取件的发布目标已改变」**；T+122s 重新 pull 得到稳态 **seq=8 / release=1 / 同 sha `62b8bf4b…`**；T+123s 新回执 200。W 库最终该端 offer 序列：`seq2 applied(rel1) → seq7 superseded(rel2) → seq8 applied(rel1)`。
- **E（停在 S0）**：T+40s 重 pull 返回**完全相同的 seq7 信封**（同 seq 同 sha，幂等重送成立）；T+41s 对 seq7 的 applied 回执 → **200 `replayed=false`**；E 的 release#2 门槛从 `confirmed=1/required=2` 变为 **2/2、blockers=[]**；随后 `POST /releases/2/widen` → **200 `stage=wide`**（事件 30 `release_wide`）。
- 两侧事件流在同一事件号上已是不同事实：事件 29 在 W 是 `release_withdrawn`，在 E 是 `receipt_recorded`；事件 30 在 W 是稳态补发 `offer_issued(seq=8)`，在 E 是 `release_wide`。

这组实测就是第 3 节行为裁定的依据。

---

## 3. 两边看到不同目标时：旧端、取件、撤回分别发生什么

### 3.1 旧端（仍在旧目标的订阅端，含代际 1 端）

1. **已经应用到代理本机的配置不受分区影响**。层签只交付可分发运行参数，不在代理的数据采集路径上；服务端分区、切换、撤回都不会远程回滚端上已生效的配置。代理应继续按 [`examples/requests.md`](../../examples/requests.md) 第 32 行的纪律，以本地最高序号防止旧制品覆盖较新应用结果。这是本架构在双站场景下最重要的可承诺点：**配置分发面中断不等于采集面中断**。
2. **旧领取件是否还有效，取决于回执落到哪个目标视图**（F6）：
   - 落到已执行撤回/推进的一侧（W）：撤回或阶段推进事务中的 `_invalidate_wrong_offers` 已把错位 open 件置为 `superseded`（[`rollout.py:25-30`](../../mantlecut/rollout.py#L25-L30)），回执在 `offer["state"] != "open"` 处被拒 → **409 `superseded_offer`**（探针 2 实测）。若领取已过 `expires_ms` → **409 `offer_expired`**（[`receipts.py:30-31`](../../mantlecut/receipts.py#L30-L31)；`expire-reject` 走查覆盖）。端被暂停时其开放件会被直接翻废且回执 → **409 `paused_subscriber`**（[`subscribers.py:64-65`](../../mantlecut/subscribers.py#L64-L65)；`pause-resume` 走查覆盖）。
   - 落到仍停在旧目标的一侧（E 的陈旧副本或独立旧库）：只要 seq+sha 属于该端且未过期，回执会被**正常接受**，甚至补齐放量门槛（探针 2：E 接受 seq7 后 release#2 达到 2/2 并 widen）。**同一笔端侧应用事实因此可能在两侧得到相反裁定**——这是分区设计必须消除或显式圈定的风险，而不是靠回执校验链解决（校验链只保证"不记错对象"，不保证"两侧目标一致"）。
3. **代际 1 旧协议端不会因双站分叉收到不可表达的制品**：封存预检 `revisions.preflight` 对全部登记端试编码（[`revisions.py:65-77`](../../mantlecut/revisions.py#L65-L77)），登记时 `_check_current_versions` 还要核对稳态与在途版本（[`subscribers.py:27-38`](../../mantlecut/subscribers.py#L27-L38)），gen1 的整数秒/关闭压缩约束在 [`wire.py:13-25`](../../mantlecut/wire.py#L13-L25) 强制。任何一侧走正常封存/发布路径都无法绕过。但两侧若封存了**不同内容**，同一旧端在两站会合成出不同有效值（探针 1 中 `agate-west` 在 W 得到 `dcbcc415…`（`flush_ms=12000, sampling=70`），在自治 E 得到 `595a22f7…`（默认窗口与采样））。
4. **凭据与登记是库内局部事实**：密钥只存哈希（F13），未知端用 dummy 哈希做等长比较并返回 401 `invalid_key`（[`subscribers.py:70-82`](../../mantlecut/subscribers.py#L70-L82)）。种子克隆的两库密钥相同所以演示端两边都能鉴权；生产中"分区后才在 W 新登记的端"在 E 不存在 → 打到 E 会 401。路线一的复制会把新登记同步到 E；路线二需要登记/密钥的联邦同步或按站登记。

### 3.2 取件（pull）

1. **同一库、同一目标、未过期**：并发或重复 pull 得到同一个 open 领取件信封（F7；`concurrent-receipt` 走查用双线程实测两次 pull 完全相等）。
2. **目标已变**：pull 遇到挂在本端的 open 件且其 release 不再等于派生目标时，先把旧件翻为 `superseded`（目标变）或 `expired`（到期）并记 `offer_superseded/offer_expired` 事件，然后按新目标签发新 seq（[`offers.py:34-40`](../../mantlecut/offers.py#L34-L40)）。注意：**撤回/启动时的批量失效只改 offer 状态、不逐条写事件**（[`rollout.py:25-30`](../../mantlecut/rollout.py#L25-L30)）；旧件的作废可由回执的 409 `superseded_offer` 直接观测，事件则在该端下一次 pull 遇到已翻态旧件后的补发路径中继续产生；评审与审计对账时应以 offer 状态 + 事件流联合判断。
3. **无新件可发的五种 idle**：`paused`（暂停）、`no_target`（无稳态且无在途席位）、`current`（最近 applied 即当前目标且无"后来失效版本"痕迹）、`rejected`（当前目标已有该端的 rejected 终局——拒绝是当前端+本轮目标的终局，只能由运维撤回改稿重新发布，[`offers.py:55-60`](../../mantlecut/offers.py#L55-L60)）。
4. **跨站取件的身份陷阱**：`seq` 是库内自增（F2），两个独立库可以给同一端、同一业务坐标签发同号 seq 但不同 sha（探针 1 的 seq=7）。因此：
   - 代理协议里的幂等/去重键应理解为 **`(签发站点, seq, sha256)`**（当前 HTTP 报文只有 `seq+sha`，站点靠入口/凭据隐含）；
   - 代理不能用 `seq` 单独判断"我是否已应用过"，必须以 **sha256 字节摘要**去重（同字节可对应不同 seq，如探针 2 的 seq7/seq8）；
   - 分区期间请求落到哪一侧，决定了它看到的目标：主 W=最新发布；围栏备 E=复制最后点位的陈旧但自洽视图；双活 E=本站自治目标。
5. **只读副本上的写路径必须显式处理**：pull 与 receipt 都是 POST 写事务。当前 `Storage.transaction` 只把 `SQLITE_BUSY/LOCKED` 转成 503（[`storage.py:43-46`](../../mantlecut/storage.py#L43-L46)）；若 SQLite 以只读方式打开或写闸门关闭，`SQLITE_READONLY` 会以未包装异常中断请求（客户端表现为连接断开）。路线一落地时必须增加站点写闸门并把只读/围栏错误映射为 **503 + `Retry-After`**，让代理走既定重试而不是撞连接重置。

### 3.3 撤回（withdraw）

1. **单库内语义不变且强一致**：仅 `trial/wide` 可撤回；撤回在一个事务内完成阶段置 `withdrawn`、写 `ended_ms`、批量翻废错位 open 件、记 `release_withdrawn` 事件（F8）。撤回不删任何制品、领取件与回执：`applied/rejected` 终态与审计历史仍可经端视图/事件/发布视图读取（`withdraw` 走查与探针 W 库均验证）。
2. **撤回后所有端重新指向被撤回发布之前的稳态**（因为只有 `settle` 才移动 `stable_release`）。曾收到候选件的端，下一次 pull 会收到稳态新领取件；若候选与稳态合成字节相同，会出现"同 sha、新 seq"（探针 2 seq7→seq8），代理核对摘要后应用即可，回执必须用新 seq。
3. **跨站分歧下撤回命令的效力取决于拓扑**：
   - **路线一（主备复制）**：撤回只在 W 提交，复制流把同一事务传播到 E；愈合后两站撤回状态一致。分区窗口内 E 的陈旧视图可能仍显示旧发布 `trial/wide`（探针 2 的 E 甚至能对它 widen），所以**围栏必须同时挡住 E 上的控制写与代理写**，或让代理/反代把写请求转发 W；否则撤回的全局效力会被对侧的陈旧命令架空。
   - **路线二（站点作用域双活）**：撤回是 `scope_site` 内动作，只终止本站作用域发布；他站目标不受影响，愈合后按作用域合并，不存在"同一 release 坐标两种阶段"。
   - **路线 0（无界双写）**：同一 release 坐标在两库分叉出 `withdrawn`（W）与 `wide`（E，探针 2 实测）两条都合法的状态迁移。SQLite 的 CHECK 与部分唯一索引无法跨库仲裁；事后合并也没有全局 ID 可重映射（F2/F11）。这是不可自动愈合的语义冲突，只能靠业务规则人工裁决（建议默认"撤回是 kill-switch，优先于在途扩大"，并以运维授权记录为准），且 E 上基于旧目标凑齐的签收在 W 契约里属于"旧目标回执"，不能替代当前目标回执（[`PROJECT_SPEC.md:18`](../../PROJECT_SPEC.md#L18)）。

### 3.4 行为汇总矩阵

| 对象 | 分区期间打到主 W（路线一授权侧） | 打到围栏备 E（路线一） | 打到自治 E（路线 0/路线二分支） |
|---|---|---|---|
| 旧端已应用配置 | 继续运行，无影响 | 同左 | 同左 |
| 旧 open 领取件（W 已撤回/推进） | 撤回事务已置 `superseded`；回执 409 `superseded_offer`；过期则 409 `offer_expired` | E 快照可能仍承认旧件；**围栏下写请求被 503/转发**，不会落分叉账 | E 可能接受旧件回执甚至凑齐门槛（探针 2），形成相反裁定 |
| 取件 pull | 返回 W 当前目标的新/重送信封 | 可读快照返回陈旧目标；签发新件的写被闸门拒绝（应 503 重试/转发） | 返回 E 本站目标；同 `seq` 可能是不同字节（探针 1） |
| 回执重试 | 同 `seq+sha+result` 幂等：首次落账、重放 `replayed:true` | 转发 W 后幂等；直打只读快照可能 404（新 seq 未复制）或 503 | 错库同号异摘要 → 409 `digest_mismatch`；无此件 → 404；**不会错误落账但业务未确认** |
| 撤回 withdraw | 一次事务终止在途、回退稳态、翻废旧件、补发稳态 | 控制写被围栏拒绝（503）；复制愈合后获得 W 的撤回 | 两站可对同一坐标做出相反终态（withdrawn vs wide），需人工/合并裁决 |
| 审计 | 事件号连续增长 | 复制后与 W 同号同事实 | 同事件号不同事实（探针 2 事件 29/30），旧游标失效 |

---

## 4. 路线一：单写者主备 + 分区围栏（**推荐**）

### 4.1 拓扑与机制

- **角色**：W 为固定写主（也可引入租约选举，但一期采用"固定 W 为主"的静态策略，理由见 4.4）；E 为备站，运行同版本 Mantlecut、同一 `schema.sql` 版本，状态由 SQLite 复制获得。
- **复制二选一（按基础设施成熟度）**：
  - **1H 热备（首选）**：块级复制卷（DRBD 协议 C 同步 + Pacemaker 管理挂载/漂移/VIP）——Mantlecut 仍直接打开同一个 SQLite 文件路径，**零代码适配**，`synchronous=FULL` 下每提交跨站确认，RPO≈0；或采用 LiteFS 类 SQLite 复制（W 为 leader，E 为 replica，读可在 E 本地、写转发 W）。rqlite/dqlite 共识化需要替换 `Storage` 适配层与事务边界，列为后期选项。
  - **1C 冷备（保底）**：每 15 分钟及每次发布/切稳后用一致性备份归档到 E，例如 `sqlite3 /data/mantlecut/state.sqlite3 ".backup '/backup/mantlecut/state-$(date -u +%Y%m%dT%H%M%SZ).sqlite3'"`（或 SQL `VACUUM INTO`）；E 平时不提供写服务，保留最近 N 份备份与恢复 Runbook。这正是 [`PROJECT_SPEC.md:24`](../../PROJECT_SPEC.md#L24) 已认可的迁移手段。
- **流量与边界**：两站各设本机反代终止 TLS 并转发到 `127.0.0.1:8794`；反代把 `Host` 改写为服务白名单值（或给 `Server` 增加可配置允许 Host 列表，替换 F13 的硬编码）。代理配置两个入口，正常优先 W；E 入口对 `/agents/*` 的 POST 做**写转发到 W**（或在 E 只读模式下直接回 503 让代理重试 W）。控制面控制台写操作只对 W 开放，E 控制台以只读/跳转 W 呈现。
- **围栏（Fencing）**：跨站心跳连续 3 次失败（约 6–10s）判定分区。E 进入 `fenced`：新增站点角色闸门，`Storage.transaction(write=True)` 在围栏态直接抛 `Rejected("site_fenced", …, 503)`（并带 `Retry-After`）；W 不依赖 E 存活即可继续写（复制中断只影响备库追赶）。W 整体故障（非分区）时，由 Pacemaker/值班把 E 提升为主并漂移 VIP；提升前用租约/Stonith 确保旧 W 不再挂载写卷，防止双主。
- **配套小改（P0，均不动状态机）**：暴露 `--offer-ttl`/环境变量（建议跨站演练值 120–300s，或保持 45s 但严格执行"过期即重拉"）；监听地址与允许 Host 可配置；`/health` 在现有 `SELECT 1` 之外返回 `role` 与复制 lag（[`mantlecut/server.py:66-69`](../../mantlecut/server.py#L66-L69)）；代理侧 outbox 持久化与按 sha 去重（代理代码不在本仓库，需与代理负责人确认）。

### 4.2 具体时间线（分区演练，数字沿用第 2 节探针）

| 时刻 | 事件 | 承诺/观测 |
|---|---|---|
| T-稳态 | W 主库承载全部读写；1H 模式 E 复制滞后 <1s；代理按各自 `poll_ms` 周期 pull；运维在 W 控制台操作 | 现有全部不变量在**全局**成立 |
| T+0s | W–E 跨站链路中断 | 两站进程存活 |
| T+3s | 心跳超时计数开始 | — |
| T+8s | E 围栏判定完成，写闸门关闭；控制写/代理写返回 503 `site_fenced`；E 只读快照停在最后复制点（对应探针 S0） | E 不再产生分叉写（F4 类不变量不被破坏） |
| T+10s | W 检测到复制断连，主角色不变；值班按本 ADR 授权决定 **W 侧继续发布** | 决策问题的答案在此兑现 |
| T+120s | W 撤回遗留 trial #2（探针事件 28），目标回稳态 #1 | 旧 open 件在 W 被翻废 |
| T+180–183s | W 封存西站 rev#4（sig `2656a3…`）、启动 release#3（id=3，5 席冻结） | 发布门槛/席位确定性照旧 |
| T+200s | `agate-west` 在 W pull 得 seq=7/sha `dcbcc415…`，TTL 至 09:04:05Z | 取件正常 |
| T+203s | 代理应用后回执到达 W 并提交（receipts seq7、offer applied、event 33）；**若响应回程丢失，代理 outbox 中该回执为"在途/未知"** | 服务端恰好一行回执 |
| T+204s | 代理同报文重发 W → `replayed:true`（实测）；若故障转移改投 E 入口，反代转发 W 或回 503，最终仍幂等命中 | 见第 8 节完整台账 |
| T+245s | seq7 到达 TTL 边界；若此前未确认，W 对该 seq 的新回执将判 `offer_expired`；代理重拉获新 seq | 时间语义与现状一致（F15） |
| T+15min（示例） | 链路愈合；复制流从 W 追赶 E（唯一写源，**无合并**）；E 解除围栏、恢复只读；核对两站 `GET /api/channels/carbon-ridge` 与事件游标一致 | E 事件号与 W 同号同事实 |
| W 站点整体故障分支 | T+0 W 失联；T+60s 内 SRE 确认；1H 模式 E 提升（挂载/启动/VIP），RPO≈0、RTO 1–5min；1C 冷备模式恢复最近 `.backup`，RPO≤备份间隔（建议发布后即备，压到"最后一次发布点"），RTO 15–60min | 代理重连新主；丢失窗口内未复制的回执由代理按协议重送/重拉，端上已应用配置不回退 |

### 4.3 可承诺语义

- **A1 单写线性化**：任意时刻只有一个接受写的逻辑库；发布阶段迁移、席位确认、回执落账在该库单写事务内串行，`one_inflight_release`/`one_open_offer`/一回执一终态在两站合计范围内成立。
- **A2 分区可用性边界清晰**：分区期间**主 W 的发布全流程不中断**（回答决策问题：可以在一侧继续发布）；备 E 的控制写与代理写不可用或被转发，E 本地只读视图可能陈旧——这是显式降级而非隐式分叉。
- **A3 回执不重不漏（主库域）**：同一 `(seq, sha256, result)` 的任意次重送在主库只有一条持久回执，首次 `replayed:false`、后续 `replayed:true` 且 `received_ms` 不变（探针与 `concurrent-receipt` 双重实证）。
- **A4 愈合零冲突**：E 仅复制、从不接受独立写，愈合是纯追赶；审计序列与主键在复制后完全一致，无需 ID 重映射或人工合并。
- **A5 回滚/撤回契约不变**：撤回后旧目标回执稳定得到 409 `superseded_offer`，稳态补发保证曾收到候选的端核对到稳态制品。
- **不承诺**：E 在分区期间独立发布；异步复制/冷备的 RPO 优于其复制/备份间隔；超过 TTL 的领取件仍可回执；代理本地应用与 outbox 的持久性（属代理边界）。

### 4.4 恢复代价

| 项 | 1H 热备（DRBD 同步/LiteFS） | 1C 冷备（一致性备份） |
|---|---|---|
| 新增基础设施 | 复制卷/复制进程、心跳与围栏脚本、VIP/反代；每站一份 | 备份 cron + 对象存储/对站目录；恢复 Runbook |
| 日常性能代价 | 每个写事务增加跨站复制确认；层签写频低（人工发布 + 每端每版本一笔回执 + pull 签发），可接受；若用同步块复制，跨站 RTT（同城/异地通常 20–80ms）计入提交延迟 | 备份在业务低峰或发布后，对在线事务无影响 |
| 分区愈合 | 复制自动追赶，分钟级，无合并 | 不适用（E 平时无状态） |
| W 故障恢复 | 提升 E：RTO 1–5min，RPO≈0（同步）或=复制 lag（异步） | 恢复最近备份：RTO 15–60min，RPO=备份间隔；丢失窗口的发布/回执需代理重拉重签，业务可自愈但需要值班核对 |
| 数据合并/人工裁决 | 无 | 无（单写源原则不变） |
| 代码改造 | P0 小改（角色闸门、503 映射、配置化 Host/TTL、health）；若选 rqlite 则需 Storage 适配（中改） | 同左，且可先只做部署侧 + Runbook，代码改造紧随 |
| 演练要求 | 季度切换演练 + 每次分区演练核对围栏 | 月度恢复演练（用临时目录起实例，复用 `examples.walkthrough` 模式） |
| 主要风险 | 围栏误判导致主被锁；脑裂（需 STONITH/租约）；复制延迟 | 备份过期；恢复后代理重试风暴（需退避与幂等） |

**为什么一期选静态 W 主而不是自动选举**：当前代码没有共识/租约原语，两站 + 无第三方仲裁时选举本身会引入脑裂；静态主 + 块复制/冷备把"分区时谁能写"变成可审计的运维决策，与层签"受信运维环境"的定位一致。自动选举（含第三方见证站）留待路线二/共识存储阶段。

---

## 5. 路线二：站点分片双活自治（Site-scoped Active-Active，二期目标架构）

### 5.1 机制与改造

当业务要求"**分区期间 W 与 E 都能对自己的订阅端继续发布**"时，单写主备不再满足，需要把 F14 的站点约定升级为显式主权边界：

1. **归属字段**：`subscribers` 增加 `home_site TEXT NOT NULL`，从 `tags.site` 回填（种子的 `west→W`、`south/north→E` 或按真实两站映射；无标签端归默认站并人工确认）；归属自登记起固定、不可变更（与规格"站点自登记起固定"一致），跨站迁移走显式的 home 迁移流程并记审计。
2. **作用域发布**：`releases` 增加 `scope_site`；部分唯一索引改为 `(slug, scope_site) WHERE stage IN ('trial','wide')`（替换 F4 的线级单在途）；`targets.for_node` 先按 `subscriber.home_site` 取本站在途，再取**站级稳态指针**（新增 `channel_site_stable(slug, site, stable_release)`，替换 `channels.stable_release` 的全局单指针）；`cohorts.freeze` 只冻结本站 active 端，排名哈希加入 scope 或依赖全局 release uid 消歧（F10）。
3. **全局身份**：`offers/receipts/releases/events` 增加签发站生成的 `uid`（ULID/UUID，唯一约束）；跨站重试幂等键升级为 `(origin_site, offer_uid, sha256)`；审计事件带 `origin_site` + 站级序号，游标改为复合/uid 游标（迁移 F11）。
4. **分库 + 联邦**：两站各持独立 SQLite（SQLite 无法跨地理节点双写同一文件）；`revisions` 为不可变内容，按已有 `signature`（F12）跨站去重同步；愈合后合并器按 uid 并入 release/seat/offer/receipt，按 `(origin_site, origin_id)` 去重事件并重排全局审计序。代理入口按 home_site 路由，误投他站返回显式 403/409 `wrong_site`（把探针 1 的 404/`digest_mismatch` 变成可解释的归属拒绝）。
5. **跨站编排（可选）**：若仍需要"全配置线统一切稳"，由协调流程在两站作用域都完成本站门槛后，发布一个共享内容的稳态 revision（两站 signature 相同即可关联），而不是维护一个全局可变指针。

### 5.2 具体时间线（分区演练，复用第 2 节实测坐标）

| 时刻 | W（west 主权） | E（north/south 主权） |
|---|---|---|
| T0 前 | 两站库的 revision 目录联邦一致到 rev#3；各站只写本站端 | 同左 |
| T+0 | 跨站链路中断 | 同 |
| T+5s | 路由健康检查失败，进入 `site-autonomous`（归属静态，无需选举） | 同 |
| T+60s | 运维撤回迁移期遗留的全局坐标 release#2——其实测席位 rank1/2 恰为 `agate-west/fir-remote`（均 west），即 W 作用域候选；探针 2 W 分支：seq7 旧件翻废、晚回执 409、稳态 seq8 补发 | E 不参与该撤回（该 release 席位无 E home 端） |
| T+120–200s | 封存 west rev#4（sig `2656a3…`），启动 west 作用域 release（仅冻结 2 个 west home 端；探针全局席位模型下同内容对 gen1 `agate-west` 的制品即第 8 节 seq7/sha `dcbcc415…`，对 gen2 `fir-remote` 直接编译实测 sha `f89c1754c6aa3e5ce3907330bbcc71cd61cc868860c3a912ea175e91a642f59a`）；`agate-west` 回执在 W 落账（第 8 节台账） | 封存自己的 north rev#4（sig `a4bfefdc…`，north 层 `burst=32, compression=gzip`），启动 north 作用域 release；`reed-aux`（gen2，north/edge）命中 north 层，直接编译实测制品 sha `d231a40b76c6a813fe62801e844509df080f72c831cc4c892ff96820b480e5d6`；其领取 seq 由 E 库内自增分配，与 W 的 seq7 不构成同一身份 |
| T+204s | west 代理的在途回执误投 E 入口 → E 按 home_site 判定 `agate-west` 不属本站 → **403 `wrong_site`，不落账**；代理回 W 重试，幂等成功 | 同 |
| T+15min 愈合 | 联邦合并：两份 rev#4 内容不同、signature 不同，作为两条配置分支各自保留；offer/receipt 按 uid 合入；事件去重重排；站级稳态指针不变；运维核对两站目标矩阵 | 同 |
| 单站故障 | W 宕机：west 端在 W 恢复前不能取新件/签收（旧配置继续运行）；灾备接管需把 W 库复制到 E 并执行 home 迁移 + 归属变更审计，RTO 分钟~小时 | E 可继续服务本站端 |

> 说明：上表复用第 2 节探针的修订内容、签名与实测摘要；路线二落地为分库 + 作用域 schema 后，席位集合与自增序号会按新模型重新编号，但"发布按端标签/代际重新合成确定字节、两站不同内容必然得到不同摘要"的机制已由双实例探针和直接 `wire.compile_for` 计算证实。

### 5.3 可承诺语义

- **B1 双站分区均可发布**：分区期间每个 home 站对本站端拥有完整的现有状态机能力（试发/扩大/切稳/撤回/签收），这是对原始决策问题最强的肯定回答。
- **B2 端级唯一裁定**：任一订阅端在任一时刻只被其 home 站的目标视图裁定；不存在探针 2 那种"同一端同一 seq 两侧相反终态被同时承认"。
- **B3 站内语义零改变**：F1–F10 的事务、幂等、门槛、撤回/补发在每站库内原样成立。
- **B4 合并恰好一份事实**：愈合合并以 uid 去重、以内容签名去重修订；不承诺跨站操作的全局线性顺序，审计为最终一致的合并序。
- **不承诺**：分区期间跨站全局放量/切稳门槛；两站从同一草稿各自编辑出的内容分叉可自动合并（草稿代数是库内的，需人工或借 `source_id` 血缘复制重做，见 [`revisions.py:23-40`](../../mantlecut/revisions.py#L23-L40)）；跨站强一致审计时间序（时钟仍为各站本地注入时钟）。

### 5.4 恢复代价

- **改造量**：schema 迁移（`home_site`/`scope_site`/uid/站级稳态表/事件全局号）、路由与归属闸门、联邦复制与合并器、审计游标与控制台按站视图、代理协议升级（uid 键与 `wrong_site` 处理）、双站授权与 Runbook；约为路线一 P0 的 5–10 倍，且因仓库"自动化测试延后"，需先把 `examples.walkthrough` 的临时实例模式产品化为双实例集成测试（本 ADR 探针可直接产品化）。
- **愈合成本**：常规自动合并分钟级；人工介入集中在草稿内容分叉与跨站编排决策；需要合并器的长期维护与升级兼容（`SCHEMA_VERSION` 目前为 1，[`storage.py:8,21-22`](../../mantlecut/storage.py#L8-L22)）。
- **故障成本**：单站故障影响本站全部端的新配置分发；跨站接管依赖库副本与 home 迁移流程，不能像主备那样直接提升同一逻辑库。
- **运维成本**：两套库的备份、监控、版本升级与 schema 迁移协调；但换来分区期间双站发布能力与站点级故障爆炸半径隔离。

---

## 6. 被否决路线：无复制双副本 + 自由路由（路线 0）

形态：两站各起一个 Mantlecut、各用独立 SQLite（至多种子同源），前端 DNS 轮询或让代理随意配置两个入口。它**不满足**本 ADR 的可评审语义，列为反模式，其实测失败证据同时证明了现有校验链的防御深度：

1. **身份碰撞**：两库独立自增导致相同业务坐标不同实体（第 2 节：同 `revision=4/release=3/seq=7`，sha 分别 `dcbcc415…` 与 `595a22f7…`，封存签名 `2656a3…` vs `a4bfefdc…`）。
2. **跨站重试无幂等域**：W 签发的 seq7 回执投到未推进的 E → 404 `not_found`；投到自治 E 的同号件 → 409 `digest_mismatch`。完整性没有被破坏（不会错账），但该笔应用回执在错误站点永远不会成为确认；代理若"见 409 就放弃"会丢签收。
3. **同一旧件相反裁定**：探针 2 中 seq7 在 W 为 `superseded`（晚回执 409），在 E 为 `applied` 并使旧发布 widen；两库事件同号异义。
4. **不可事后合并**：`receipts` 对 `offers(seq,sha256)` 的复合外键、`receipts.seq` 主键、两个部分唯一索引与 `events.id` 游标都假设单库序号空间；没有全局 uid 的行合并必然产生主键/外键冲突，等价于人工重建状态。

**结论**：路线 0 不是"双活"，而是"两套互相不知道对方的系统"，正是本题要决策消除的状态。任何双站部署都必须在路线一（单写复制）与路线二（分片主权）之间二选一，不能停留在路线 0。

---

## 7. 决策与演进条件

**决策：一期实施路线一（单写者主备 + 围栏），优先 1H 热备（DRBD 同步或 LiteFS 类复制），以 1C 冷备作为不具备复制基础设施时的保底；正式授权分区期间 W 侧继续发布，E 侧围栏只读/写转发。**

理由：

1. 与当前实现的假设完全同构：一个 SQLite 状态路径、库内自增身份、派生目标、单写事务与幂等回执（F1–F16）在主备复制下原样保留，核心状态机零修改，评审风险与改造量最小。
2. 正面回答业务问题：分区时**有且仅有主侧可以继续发布**，语义可承诺、可审计、可演练；对侧代理不会拿到互相矛盾的终局裁定。
3. 恢复路径确定：热备 RPO≈0/RTO 分钟级且无合并；冷备 RPO=备份间隔且协议层支持代理重拉自愈。
4. 为路线二预留了干净的演进台阶：复制部署积累的双站运维经验、反代/密钥/入口配置与双实例测试，正是未来 `home_site`/uid/分片改造的基础设施。

**升级到路线二的触发条件（满足任一即立项）**：

- 业务要求分区期间 E 站管辖的订阅端也必须能领取**新发布目标**（而不仅是继续运行已应用配置）；
- 两站运维团队需要各自独立的发布权限与发布节奏；
- W 单主成为跨站可用性瓶颈或合规要求两站对等主权。

**评审会需拍板的待决问题**：

1. 主站点是否固定 W？是否引入第三见证站做自动租约选举？（建议一期固定。）
2. 复制技术选型与 RPO/RTO 目标（DRBD 同步 vs LiteFS vs 备份）；跨站链路 RTT 对提交延迟的实测。
3. 真实两站与种子三个 `site` 标签（west/south/north）的归属映射；生产订阅端标签清洗。
4. 代理入口域名、Anycast/DNS、反代 TLS 与 Host 改写方案；代理 outbox 持久性与重试退避现状（需代理团队确认）。
5. 领取 TTL 取值（默认 45s 是否调整并配置化）与分区演练中"在途回执"的超时策略。
6. 控制面运维访问路径（回环绑定下经 SSH 隧道/VPN/反代的具体方案）与 E 只读控制台形态。
7. 分区/切换演练频率、围栏误判回滚 Runbook、冷备恢复验收标准。

---

## 8. 跨站点重试的在途回执（完整样例）

本节是第 2 节探针 1 中那笔回执的完整业务台账，可直接作为代理 outbox 与评审验收的样例。所有服务端数字均为基线代码真实运行输出。

### 8.1 回执与代理 outbox 记录

代理 `agate-west`（`carbon-ridge` 线，代际 1，west/edge 标签）在 W 站领取到分区内发布的制品，应用后产生一笔回执。当前协议的回执身份是 `(slug, node, seq, sha256, result)`；建议代理持久化的 outbox 条目（字段为建议的客户端台账）：

```json
{
  "outbox_id": "agate-west|carbon-ridge|seq=7|dcbcc415",
  "channel": "carbon-ridge",
  "node": "agate-west",
  "site_issued_by": "W",
  "seq": 7,
  "sha256": "dcbcc4155e2afaa24ab9d4d9af5c4057dbcfbcb49271f991e26f5fcd7a579a50",
  "result": "applied",
  "reason": null,
  "offer_release": 3,
  "offer_revision": 4,
  "offer_issued_ms": 1796202200000,
  "offer_expires_ms": 1796202245000,
  "applied_at_ms": 1796202202000,
  "state": "in_flight",
  "attempts": []
}
```

请求报文（生产使用每端独立领取密钥；下例密钥为种子演示值）：

```http
POST /agents/carbon-ridge/agate-west/receipts HTTP/1.1
Host: mc-w.example
Authorization: Bearer mantlecut-demo-agate-west
Content-Type: application/json

{"seq":7,"sha256":"dcbcc4155e2afaa24ab9d4d9af5c4057dbcfbcb49271f991e26f5fcd7a579a50","result":"applied"}
```

### 8.2 尝试台账（实测时间，UTC = 本地锚定时钟）

| # | 时间 | 目标 | 动作 | 实测响应 | 服务端持久化效果 |
|---|---|---|---|---|---|
| A1 | 09:03:23（`received_ms=1796202203000`） | W 主入口 | 首次提交 | `200 {"seq":7,"sha256":"dcbcc415…","result":"applied","reason":null,"received_ms":1796202203000,"replayed":false}` | 同一事务内：`INSERT receipts(seq=7,…)`；`UPDATE offers SET state='applied' WHERE seq=7`；`INSERT events` id=33 `receipt_recorded {node:agate-west,seq:7,release:3,result:applied}`。**若该 200 响应在回程丢失，代理视角此笔即为"在途/结果未知"** |
| A2 | 09:03:24 | W 主入口 | 响应未知后的**同报文原样重发** | `200 {…,"received_ms":1796202203000,"replayed":true}` | 命中 `receipts.seq=7` 既有行且结果相同，直接返回原记录（[`receipts.py:23-27`](../../mantlecut/receipts.py#L23-L27)）；**receipts 表仍只有一行**，不产生新事件 |
| A3 | 09:03:24 | E（S0 冻结克隆，分区后未收到 W 的 seq7） | **跨站点重试** | `404 {"error":"not_found","message":"未找到领取件"}` | `offers.get_owned` 按 `(slug,node,seq=7)` 查无此行（E 该端最大 seq=6）；事务回滚，无任何写入 |
| A3′ | 09:04:02（探针对照分支：E 已自治发布并自签 seq7=`595a22f7…`） | E（路线 0 自治双库） | 同一 W 载荷跨站重试 | `409 {"error":"digest_mismatch","message":"回执摘要与领取字节不一致"}` | 找到 E 的 seq7 但摘要不等，常量时间比对失败（[`receipts.py:21-22`](../../mantlecut/receipts.py#L21-L22)）；无写入。同分支中改用 E 自己的 `seq=7+595a22f7…` 则 200 落账 |
| A4 | 09:03:24 起（路线一正确行为） | E 围栏反代 | 跨站请求被转发 W，或 E 回 `503 site_fenced` + `Retry-After` | 转发后等同 A2：`replayed:true`；503 时代理退避后仍向 W 重发 | 幂等命中 A1 的持久回执 |
| 边界 | 09:04:05（`expires_ms`）之后 | W | 若仍持 seq7 重试 | `409 {"error":"offer_expired",…}` | 领取已过期；代理应重新 `pull`，用新 seq（如撤回后场景的 seq=8）绑定新回执 |

### 8.3 服务端核对语句与实测结果

```sql
-- 回执（W 主库，探针 1 实跑）
SELECT seq, sha256, result, reason, received_ms FROM receipts WHERE seq = 7;
--  seq=7  sha256=dcbcc4155e2afaa24ab9d4d9af5c4057dbcfbcb49271f991e26f5fcd7a579a50
--  result=applied  reason=NULL  received_ms=1796202203000

-- 领取件终态
SELECT seq, release, state, sha256, issued_ms, expires_ms FROM offers WHERE seq = 7;
--  seq=7 release=3 state=applied sha=dcbcc415… issued_ms=1796202200000 expires_ms=1796202245000

-- 审计链（W，事件号连续且与状态变更同事务）
SELECT id, kind, detail FROM events WHERE slug='carbon-ridge' AND id BETWEEN 31 AND 35 ORDER BY id;
--  31 release_started   {"release":3,"revision":4,"total":5,"trial":5}
--  32 offer_issued      {"node":"agate-west","seq":7,"release":3,"revision":4}
--  33 receipt_recorded  {"node":"agate-west","seq":7,"release":3,"result":"applied"}
--  34 release_withdrawn {"confirmed":1,"release":3,"required":5}
--  35 offer_issued      {"node":"agate-west","seq":8,"release":1,"revision":1}
```

### 8.4 这笔在途回执给出的三条可承诺结论

1. **"在途"的安全重发是有条件的幂等**：代理已持久化 outbox、请求未获终态响应时，服务端可能已提交（A1 实测路径）也可能未提交；由于幂等键 `(seq,sha256,result)` 与主键 `receipts.seq` 绑定，重发到**同一状态库**时两种结局都正确——已提交则 `replayed:true`，未提交则首次落账。
2. **跨站重试不是通用幂等重试**：当前协议下 `seq` 不跨库唯一（F2）。跨站直打他库的实测结果是 404 或 409，完整性安全但确认缺失。路线一用"写转发/围栏 + 代理只认主入口"把跨站重试收回到同一逻辑库；路线二则用 `home_site`+uid 让误投得到显式 `wrong_site` 并引导回 home。
3. **时间窗与重拉义务**：默认 45s TTL 内必须完成重试；超过 TTL 后旧 seq 不可新记，代理须重新 pull。新领取件可以承载相同字节（摘要相同），但回执必须绑定新 seq——这与"防止旧领取件覆盖本地较高序号应用结果"的代理纪律一致。

---

## 9. 落地计划与验证

**P0（路线一上线前，建议一个迭代内）**

1. 部署 W 主库 + E 复制（选定 DRBD 同步或 LiteFS；无基础设施则先上 1C 冷备），配置反代/TLS/Host、VIP 或 DNS 主入口、心跳围栏与提升 Runbook。
2. 代码小改 PR：站点角色写闸门与 503 `site_fenced`/只读映射；`--offer-ttl` 与允许 Host/监听地址配置化；`/health` 返回 role/lag；（可选）响应头增加站点标识便于代理诊断。
3. 代理侧确认：outbox 持久化、同报文幂等重发、按 sha 去重、409/503/超时退避与"过期/目标变化即重拉"、主入口故障切换顺序。
4. 运维文档：分区判定与"W 继续发布"授权模板、E 围栏核对、愈合追赶校验（通道 `overview` 与事件游标）、W 故障提升、冷备恢复与代理重试风暴防护。
5. 把本 ADR 附录 A 的双实例探针产品化为仓库内集成场景（建议 `examples/` 下新增 `two_site_lab`，沿用临时目录 + 真实 HTTP 服务 + 可注入时钟），并在 CI 中与现有 15 个走查场景一起跑；仓库当前自动化测试延后，双站语义尤其需要这条回归基线。

**P1（路线二立项时）**：`home_site`/`scope_site`/uid/schema v2 迁移、联邦合并器、审计复合游标、按站控制台与授权、双站分区全流程演练。

**评审验收标准（本 ADR 自身的可检验条件）**

- [ ] 评审确认路线选择（A 或改选 B）与主站/复制选型。
- [ ] 第 3.4 节矩阵中每个"409/404/503/200"行为有对应自动化场景（可直接复用 `withdraw`、`expire-reject`、`concurrent-receipt`、`reopen` 与附录探针）。
- [ ] 第 8 节回执台账在演练环境复现一次（A1–A4 全部分支）。
- [ ] 分区演练中 E 不产生任何分叉写（复制库校验 `events`/`receipts` 与 W 一致或被围栏拒绝）。
- [ ] W 故障切换演练达到承诺的 RPO/RTO，并验证代理重连后回执/重拉闭环。

---

## 附录 A：实证方法与原始输出摘要

- 代码基线：`35643df`，工作树干净；`python3 -m compileall -q mantlecut examples` → `COMPILE_OK`；`python3 -m examples.walkthrough` → 15 场景全部"通过"（agent-enroll、draft-edit、layered-preview、seal-check、trial-roster、wire-pull、pause-resume、signed-receipt、widen-settle、withdraw、expire-reject、concurrent-receipt、audit-cursor、html-console、reopen）。
- 探针方法：在 `/tmp/adr-lab`（仓库外临时目录）编写两个一次性脚本，`sys.path` 指向 `/workspace` 导入基线包；每个站点一个 `mantlecut.storage.Storage`（可注入毫秒时钟）+ 一个绑定端口 0 的真实 `mantlecut.server.Server`（TTL 分别 45000ms/600000ms）；W 执行 `mantlecut.seed.seed`；E 用标准库 `sqlite3` Online Backup API 从 W 的状态文件做一致性克隆（等价分区前同状态）；客户端用 `urllib` 打真实 HTTP 路由与鉴权；探针未对仓库做任何修改。
- 探针 1 关键输出：见第 2 节 W/E 分支表与第 8.3 节 SQL 结果；E 库最终修订签名：rev#1 `53b20eefdc27dbb6c41e920ce2f06aefc92560f858721288dfc8af00cdff39c5`、rev#2 `6e5685fd39545b1558486c3a88565b4dab0c698a3bc746ba7bb8aee5da3dda4f`、rev#4（E 自治）`a4bfefdcf09886ae780aae32879f958bfcf37bce5d49eff82775a34fc79a397b`；W rev#4 签名 `2656a3ddc275b2abfa5ecbd94b875e16a3ebf17f4b445cc4d8e4022aec2252f8`。
- 探针 2 关键输出：祖先 `fir-remote` seq=7 sha `62b8bf4b5deed4142ac981412c968d79308e0b54e39dd33c512eaf24ed2c36a1`；W 侧 `409 superseded_offer` → seq=8（release=1，同 sha）→ 200；E 侧 seq=7 回执 200 `replayed=false` → release#2 `confirmed=2/required=2` → widen 200 `wide`；事件号 29/30 两侧含义分叉（见第 2 节末）。
- 复现要点：探针依赖种子演示密钥 `mantlecut-demo-<node>`（仅本机演练用，生产密钥由登记接口生成并只在登记时返回一次，[`mantlecut/subscribers.py:49-55`](../../mantlecut/subscribers.py#L49-L55)）；所有时间戳为探针注入时钟，相对偏移与错误码不依赖具体时钟值。

## 附录 B：参考的现有走查场景与本 ADR 结论的对应关系

| ADR 结论 | 已有场景（`python3 -m examples.walkthrough <name>`） |
|---|---|
| 同目标重送同一领取件、并发 pull 得同一信封 | `wire-pull`、`concurrent-receipt` |
| 回执幂等：仅首次写状态与门槛，重放不改 `received_ms`，异结果冲突 | `signed-receipt`、`concurrent-receipt` |
| 过期件首次回执被拒、换号重领、rejected 为终局且阻挡放量 | `expire-reject` |
| 撤回后旧候选回执 409、稳态补发新 seq、签收后 `current` | `withdraw` |
| 暂停使旧件失效、恢复后新 seq、席位不移动 | `pause-resume` |
| 门槛与阶段推进（trial→wide→stable、未确认阻挡） | `trial-roster`、`widen-settle` |
| 同库重开继续原领取件并完成回执、门槛恢复 | `reopen` |
| 审计持久事件号与游标分页 | `audit-cursor` |
| 封存内容不可变、预检按全部登记端守协议可表达性 | `seal-check`、`agent-enroll` |
