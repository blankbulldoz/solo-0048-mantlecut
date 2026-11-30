# 撤回后关单手册（层签 Mantlecut）

本手册交给下一任维护人，规定**发布撤回之后，凭什么证据、查到哪一级、关到哪一级**。
全部判断只使用仓库现有操作：本机网页控制台、控制面 JSON 接口、代理取件/回执接口、持久审计事件。
同一条事故记录的可复走样例见 [`examples/closure_drill.py`](../examples/closure_drill.py)，在临时实例与临时 SQLite 状态上运行，不触碰默认实例：

```sh
python3 -m examples.closure_drill
```

下文中的发布号、端名、领取件序号（seq）均以该演练产出的记录为准；真实事故请替换为现场编号，判断口径不变。

---

## 1. 适用范围与基本事实

- 撤回（`withdraw`）终止在途发布，发布进入终态 `withdrawn`，配置线不再有在途发布，页面重新指向上一个稳态发布。
- 撤回会把仍 `open` 的旧目标领取件置为 `superseded`（目标已变），**旧件不能再提交新回执**，补交一律得到 `409 superseded_offer`。
- 对曾领取过失效候选件的端，平台会**重新下发稳态制品**（新 seq），要求代理重新核对并应用；即使该端最后一笔成功回执本来就指向稳态。
- 回执绑定「端身份 + 领取序号 seq + 字节 SHA-256」，只在代理接口凭该端领取密钥写入。控制面没有任何接口能代端补写回执。
- 暂停的端不能取件（`idle/paused`）也不能提交新回执（`409 paused_subscriber`）；暂停前已落账的回执可幂等重送，但 `received_ms` 不变，不构成新证据。

**一条贯穿全册的判定原则：关单只认平台内、晚于本次候选领取件的稳态 `applied` 回执。** 更早的稳态回执只能说明「撤回前是稳态」，不能说明「撤回后已回到稳态」。

---

## 2. 事故记录（同一份样例）

| 对象 | 记录 |
| --- | --- |
| 配置线 | `carbon-ridge`（脊线采集），稳态为发布 #1 |
| 前序在途 | 种子发布 #2（北区压缩试发，40%）先撤回 |
| 事故发布 | 发布 #3：由稳态版本 #1 复制成稿、封存后以 80% 试发启动，随后撤回 |
| 端 A | `agate-west`（协议 v1）。与端 B 同属 #3 冻结试发席位，领取过候选件 seq 7，未回执；值班表只记了一条「回执请求超时」 |
| 端 B | `fir-remote`（协议 v2）。领取过候选件 seq 8，撤回后领到稳态重发件 seq 10，随后被暂停且联系不上 |

两端在撤回**之前**都签过稳态（种子阶段对发布 #1 的 applied，分别是 seq 1、seq 2）。这条旧证据两端都有，但都不足以单独关单。

---

## 3. 关单前该查谁、查什么

按「发布 → 端 → 审计」三层查，全部为只读操作，网页和 JSON 接口等价。

### 3.1 查发布级终态与门槛

```sh
curl -s http://127.0.0.1:8794/api/channels/carbon-ridge/releases/3
```

- `stage` 必须为 `withdrawn`。撤回是终态，`widen/settle` 不再适用，也不再有放量或切稳门槛——**发布本身在撤回成功时就已具备归档关闭条件**。
- `seats[]` 是撤回时冻结的席位快照，逐端给出 `paused`、`latest`（该轮最新领取件状态）、`applied_seq`（该轮的 applied 序号，无则为 `null`）。
- 网页：`/lines/carbon-ridge/releases/3`，看「阶段」徽标与席位表；撤回后页面提示「本轮已结束，席位保留供复核」。

同时确认配置线指向：

```sh
curl -s http://127.0.0.1:8794/api/channels/carbon-ridge
```

- `active` 应为 `null`（无在途发布）；`channel.stable_release` 应为 `1`，即页面已重新指向稳态。

### 3.2 逐端查领取/回执证据链

```sh
curl -s http://127.0.0.1:8794/api/channels/carbon-ridge/subscribers/agate-west
curl -s http://127.0.0.1:8794/api/channels/carbon-ridge/subscribers/fir-remote
```

`offers[]` 按 seq 新到旧列出每件的 `release`、`state`、`received_ms`。端级关单判定：

1. 找到该端**本次事故候选发布（#3）的领取件 seq**；
2. 找该端针对**稳态发布 #1 的 `applied`** 中最大的 seq；
3. 只有「稳态 applied 的 seq **大于** 候选件 seq」才算撤回后的新稳态证据，端级可关；
4. 若稳态 applied 都早于候选件，说明只有撤回前旧证据，端级不可关；
5. 再看 `subscriber.paused` 与 `target`：暂停端 `target` 为 `null`，恢复取件前在机制上就无法产生新证据。

样例两端的对照：

| 端 | 候选件（#3） | 稳态 #1 的 applied | 比较 | 端级结论 |
| --- | --- | --- | --- | --- |
| `agate-west` | seq 7，`superseded` | seq 9（撤回后重发并 applied） | 9 > 7 | **已证实恢复，可关** |
| `fir-remote` | seq 8，`superseded` | seq 2（撤回前旧件）；seq 10 为稳态重发但 `superseded`、无回执 | 2 < 8 | **不可关，挂起** |

注意 `agate-west` 值班表上的「回执请求超时」不是关单依据，也不是否决依据：以平台记录为准。它后来对重发稳态件 seq 9 的 applied 才是证据。值班表只用来提示运维「这里曾有一次未确认的请求，需要核对平台侧到底落没落账」。

### 3.3 查审计事件还原时间线

```sh
curl -s http://127.0.0.1:8794/api/channels/carbon-ridge/events
```

按持久事件号新到旧翻页（`?before=<next_before>`）。本事故应能依次对上：
`release_started`（#3）→ 两端 `offer_issued`（候选件）→ `release_withdrawn`（#3）→
`offer_issued`（稳态重发件）→ A 的 `receipt_recorded` → `subscriber_paused`（B）。
网页「审计记录」页同源。关单附记引用事件号，而不是口头描述。

---

## 4. 关到哪一级（两种主管授权都给规则）

### 4.1 授权一：允许全站一起关单

- 发布 #3 标记为撤回归档，配置线层面整单关闭。
- 但**必须在关单附记里保留端 B 的未证实项**：B 处于暂停、无撤回后稳态回执，当前只有「本地可能已回稳、平台未证实」的风险。
- 附记至少写明：B 的候选件 seq 8、稳态重发件 seq 10（已 `superseded`）、暂停时间（对应 `subscriber_paused` 事件号）、待办为「恢复取件并补新稳态 applied」。
- 全站关单不等于证据齐全；它是主管接受残余风险后的行政关闭，风险项要可追溯、可复查。

### 4.2 授权二：暂时无法接触的端单列交现场，已证实部分先关

- **端 A `agate-west` 端级关闭**：seq 9 的稳态 applied 晚于候选件 seq 7，恢复已证实，附事件号归档。
- **端 B `fir-remote` 挂起并开现场移交单**，不纳入本次关闭。移交单携带：端 ID、暂停状态、待领稳态发布号 #1、现场恢复后的标准动作（见第 6 节）。
- 发布 #3 保持「撤回、部分端已证实」状态，待 B 回收新证据后再做最终归档说明；发布不会因为 B 挂起而重新进入在途。

两种授权下，**发布级可关的条件相同（撤回成功即终态），差别只在端级风险如何处置**。端级「已证实恢复」的技术标准不随授权改变。

---

## 5. 现场补来一条代理落盘记录后：哪些结论能变、哪些不能

现场到店后带外采集到一条代理本地记录（未经过层签回执接口），例如：代理进程存活、磁盘运行配置的 SHA-256 与稳态发布 #1 制品一致、记录了观测时间。演练把它模拟为现场证据文件，平台状态在收到后**不发生任何写入**。

### 5.1 可以变化的结论

- 用平台持有的稳态制品摘要（端视图里稳态领取件的 `sha256`）与落盘记录中的摘要比对。一致则可证实「**B 本地磁盘上的配置字节就是稳态字节**」。
- 故障定性可从「可能仍在运行已撤回的候选版本」**降级**为「本地配置已回稳，仅缺平台侧回执」。
- 在授权二下，B 的移交单可从「未知风险、需紧急接触」调整为「带验收条件的低风险跟进」；在授权一下，关单附记的残余风险描述可相应减轻。
- 落盘记录本身应作为外部证据附件登记，注明采集人、采集时间、带外来源、比对所用的平台摘要与对应 seq。

### 5.2 仍然不能变化、必须等新稳态证据的结论

- 平台 `offers/receipts` 不会出现新 applied，`subscriber.paused` 也不会被外部记录改写——没有任何接口能替代理落回执。
- 端级「已证实恢复」**仍不成立**：关单标准是平台内、晚于候选件 seq 8 的稳态 applied，落盘记录不满足。
- B 仍暂停时，下一轮发布的席位确认、扩大与切稳门槛仍缺这一端的有效证据；历史回执（seq 2）即使重送也只是 `replayed`，`received_ms` 不变。
- 摘要一致只能证明「磁盘字节」，不能替代「代理经正常取件—应用—回执链路确认当前目标」这一平台证据；两者的证明对象不同，不可互换。

一句话：**落盘记录能改风险定性，不能改关单级别。**

---

## 6. 现场恢复后的标准收尾动作（把挂起项变成可关）

仅当端 B 恢复联系、且确认应回到正常取件状态时执行，全部是仓库现有操作：

1. 恢复取件：
   ```sh
   curl -s -X POST http://127.0.0.1:8794/api/channels/carbon-ridge/subscribers/fir-remote/pause \
     -H 'Content-Type: application/json' -d '{"paused": false}'
   ```
2. 让代理重新取件。暂停期间未确认的旧稳态件（seq 10）已在暂停时置为 `superseded`，恢复后会领到**新的稳态件**（演练中为 seq 11），而不是复活旧件：
   ```sh
   curl -s -X POST http://127.0.0.1:8794/agents/carbon-ridge/fir-remote/pull \
     -H 'Authorization: Bearer mantlecut-demo-fir-remote' -d '{}'
   ```
3. 代理核验摘要、应用后，凭返回的 `seq` 与 `sha256` 提交回执：
   ```sh
   curl -s -X POST http://127.0.0.1:8794/agents/carbon-ridge/fir-remote/receipts \
     -H 'Authorization: Bearer mantlecut-demo-fir-remote' \
     -H 'Content-Type: application/json' \
     -d '{"seq": 11, "sha256": "<上一步返回的摘要>", "result": "applied"}'
   ```
4. 再次取件应得到 `{"kind":"idle","reason":"current","release":1}`，并在端视图确认最新稳态 applied 的 seq 大于候选件 seq 8。此时端级证据链闭合，B 允许关闭，发布 #3 可做最终归档。

若恢复时代理已无法确认本地字节，应先以平台重新下发的稳态件为准重新应用，再回执；不得用历史回执或落盘记录倒填。

---

## 7. 判定口径速查

| 信号（只看平台记录） | 含义 | 能否端级关单 |
| --- | --- | --- |
| 稳态 applied 的 seq > 候选件 seq | 撤回后经重发件确认回稳 | 可以 |
| 稳态 applied 的 seq < 候选件 seq | 只有撤回前旧证据 | 不可以 |
| 候选件状态 `superseded` 且无更晚稳态 applied | 候选已失效但回稳未证实 | 不可以 |
| `paused=true`、`target=null` | 机制上无法产生新证据 | 不可以，先恢复 |
| 取件 `idle/current` | 当前目标已确认，无待应用件 | 配合上一条 applied 才可关 |
| 回执报 `superseded_offer` | 在补交已撤回发布的旧件 | 拒绝，改领新稳态件 |
| 回执报 `paused_subscriber` | 暂停端提交新回执 | 拒绝，先恢复取件 |
| 回执 `replayed=true` | 历史回执幂等重送 | 不算新证据 |
| 现场落盘记录摘要与稳态一致 | 证实本地磁盘字节 | 只能降风险，不能关单 |

复走命令：`python3 -m examples.closure_drill`；离线构建检查：`python3 -m compileall -q mantlecut examples`。
