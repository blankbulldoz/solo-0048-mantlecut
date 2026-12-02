# SQLite 备份与恢复演练手册（层签 Mantlecut）

适用对象：负责层签状态库运维的值班同学。
演练目标：在**临时实例**上完整复走一次"在线备份 → 旧主围栏 → 备份恢复 →
代理重收回执 → 审计核对"，并明确两个边界问题：

1. 恢复点恰好在某端**已经领取、还没确认**时，能恢复什么、不能恢复什么；
2. 备份完成之后旧主**又多收的一笔回执**，恢复后该怎么对待。

所有操作只监听回环地址、只用临时目录，不接触生产状态库。脚本退出码为 0
且判据全部 PASS 才算演练通过。

---

## 1. 背景：为什么这样备份

层签的所有状态在单个 SQLite 库（默认 `.mantlecut/state.sqlite3`），运行在
**WAL 模式**。最近提交可能还停留在 `-wal` 文件里，因此**不能直接 `cp` 主
库文件**——那样会得到旧页甚至损坏的库。

`drills/sqlite_backup.py` 使用 SQLite 在线备份接口（`Connection.backup`）：

- 以数据库页为单位，把源库的**事务一致性快照**写入一个全新的目标库文件；
- 源实例**无需停服**，备份期间继续接受读写，接口在每批之间释放读锁；
- 备份完成后对目标库执行 `PRAGMA integrity_check`，并记录 sha256、页数、
  `user_version` 等到清单 `manifest.json`，恢复前逐项核对。

关键的持久化事实（来自代码，演练会逐条验证）：

- 领取（`offers.pull`）和回执（`receipts.accept`）各自在一个持久事务里完成，
  且与对应的审计事件 `offer_issued` / `receipt_recorded` **同一事务**写入
  （`mantlecut/offers.py`、`mantlecut/receipts.py`）。所以审计序号
  `events.id` 可以当作恢复点的可靠刻度。
- 回执按 `(seq, sha256)` 幂等：完全相同的回执重送返回 `replayed=true` 且
  不改写落账时间；不同终态返回 409 `receipt_conflict`。

---

## 2. 一键复走

需要 Python 3.11+（含标准库 SQLite）。在仓库根目录：

```sh
# 离线构建检查
python3 -m compileall -q mantlecut examples drills

# 端到端演练（临时目录，默认保留，便于事后核对）
python3 -m drills.backup_recovery

# 指定工作目录 / 结束后清理
python3 -m drills.backup_recovery --workspace /tmp/drill-1
python3 -m drills.backup_recovery --keep-gone
```

脚本会在工作目录下生成：

```
old-primary/   旧主：state.sqlite3 + FENCED.json（围栏后只剩这两个文件）
backup/        state.consistent.sqlite3（一致性备份）+ manifest.json（清单）
new-primary/   state.sqlite3（用备份拉起的新实例）
drill-report.json  全部恢复点判据的验收报告（passed=true 才通过）
```

单独使用在线热备工具（可对任意运行中的实例）：

```sh
python3 -m drills.sqlite_backup .mantlecut/state.sqlite3 \
    /backup/state-$(date +%Y%m%d-%H%M%S).sqlite3 \
    --label rp-$(date +%Y%m%d) --manifest /backup/manifest.json
```

---

## 3. 演练时间线与两个边界问题的答案

脚本用种子数据（含一个进行中的试发 #2）构造下列时序：

| 步骤 | 旧主（A） | 备份（B） | 新实例（C） |
| --- | --- | --- | --- |
| 1 | 代理 A 领取在途领取件 `seq=N`，**不确认**；该件 `state=open`，无回执 | — | — |
| 2 | 审计末尾是 `offer_issued(seq=N)`，最大 `events.id = R` | 对运行中的 A 做在线一致性备份 | — |
| 3 | **备份后**又收下同一 `seq=N` 的回执，新增事件 `id=R+1` | 快照不含该回执 | — |
| 4 | 优雅停服、关闭监听 socket、截断 WAL，探测确认端口拒绝连接 | — | — |
| 5 | 围栏，写 `FENCED.json`，禁止重新挂载 | 恢复前再次校验 sha256/完整性 | 用备份起服 |

### 3.1 恢复点在"已领取、未确认"时能恢复什么

能完整恢复的（脚本 R1–R4 验证）：

- 备份里的**全部已提交状态**：配置线、版本、发布、席位、订阅端、历史领取
  与回执，以及 `1..R` 的**完整审计序列**，逐行 `(id, kind, detail)` 不漂移；
- 那个 `open` 的在途领取件本身——`seq`、`sha256`、制品字节都随备份恢复，
  代理重复 `pull` 会拿到**同一个信封**（seq/sha256/body 完全相同）；
- 发布门槛回滚到备份时刻：例如此前确认数为 1，节点 A 仍是 blocker。

不能恢复的：备份之后才提交的任何事务（见 3.2）。换句话说，**领取动作已
持久、确认动作未持久**这个中间态被精确保留，业务可以从这里继续，而不是
被迫重新领取或丢失审计。

### 3.2 备份完成后旧主多收的那笔回执怎么对待

结论：**视为废弃分叉，不迁入新实例，由代理向新实例幂等重送。**

- 那笔回执只存在于旧主库（事件 `id=R+1`），备份快照和新实例都没有它；
- 旧主在恢复前必须围栏（停服 + 关闭端口 + 标记），保证它不会再被写入，
  也不会和新实例形成"双主"。脚本用真实连接探测，**只有 TCP 连接被拒绝**
  才算围栏合格；只要还能建立连接（哪怕返回 401/403/409）都视为不合格；
- 代理持有的幂等键 `(seq, sha256)` 与具体实例无关。代理向新实例重送同一
  回执：
  - 第一次在新实例是**首收**（`replayed=false`），领取件转 `applied`，
    只追加一个 `receipt_recorded` 事件（`id=R+1`）；
  - 再送一次为幂等重放（`replayed=true`），落账时间不变、不新增事件；
  - 若改送相反终态（applied↔rejected），返回 409 `receipt_conflict`，
    终态不会被覆盖。
- 旧主那笔回执的 `received_ms` 与新实例的落账时间相互独立，报告里分别记录，
  便于事后对账；旧主库作为只读证据归档，不再挂载。

---

## 4. 生产恢复操作清单（演练通过后照此执行）

1. **冻结与备份**
   - 在旧主仍运行时，用 `sqlite_backup` 做在线一致性备份，保存 `manifest.json`；
   - 记录恢复点刻度：备份时刻 `SELECT MAX(id) FROM events` 与关键在途
     领取件 `SELECT seq,state FROM offers WHERE state='open'`。
2. **围栏旧主（先于恢复，避免双主）**
   - 优雅停服并确认监听 socket 关闭（连接探测必须是 connection refused）；
   - `PRAGMA wal_checkpoint(TRUNCATE)` 后归档旧主目录，放置"禁止重新挂载"
     标记（演练里的 `FENCED.json`）。
3. **校验并恢复备份**
   - 用清单里的 sha256 跑 `verify_backup`，确认 `integrity_check=ok`、
     `user_version` 与服务支持版本一致；
   - 把备份文件复制为新实例状态路径，用 `python3 -m mantlecut --state <path>`
     起服，先访问 `/health` 确认 ready。
4. **核对恢复点**（对照第 5 节判据）
   - 审计 `1..R` 逐行一致；在途领取件仍为 `open`；备份后回执不存在。
5. **让代理收敛**
   - 通知/等待相关代理重送回执（同一 `seq,sha256`），确认首收落账、
     重放幂等、冲突终态被拒；
   - 继续正常的 widen/settle 流程，验证发布门槛连续。
6. **归档与复盘**
   - 保存 `drill-report.json`、`manifest.json`、`FENCED.json` 与旧主只读库；
   - 任何一步判据失败：停止切换，保留现场，按失败报告排查，不得带病切流。

---

## 5. 恢复点判据（验收口径）

`drill-report.json` 的 `criteria` 逐条记录，全部 `passed=true` 才通过。
归并为七组：

- **R1 备份可信**：热备期间旧主 `/health` 可用；备份 `integrity_check=ok`；
  sha256 复核一致；恢复前二次校验仍通过。
- **R2 审计完整有序**：新实例 `events.id` 从 1 连续到恢复点 R，且与备份前
  逐行（id/slug/at_ms/kind/detail）完全一致。
- **R3 在途领取件保留**：目标领取件在备份与新实例中均为 `open`，重复
  `pull` 返回相同 `seq/sha256/body`；发布门槛回到备份时刻。
- **R4 备份后写入被排除**：新实例无 `id>R` 的事件、无那笔多收的回执；
  旧主仅在 R 之后分叉，前缀与新实例一致。
- **R5 回执幂等收敛**：重送在新实例首收（`replayed=false`）、领取件转
  `applied` 并落账、只追加一个事件；再送为 `replayed=true` 且不改时间、
  不增事件；冲突终态收到 409 `receipt_conflict`。
- **R6 业务连续**：门槛满足后可 widen，全部席位确认后可 settle 切稳，
  `stable_release` 正确更新。
- **R7 旧主围栏可靠**：停服后写入探测始终为 connection refused，演练
  结束时仍拒绝任何连接。

判据里的关键刻度建议在生产环境也固定记录：

```sql
-- 恢复点刻度（备份前后各取一次）
SELECT MAX(id) AS last_event_id FROM events;
SELECT seq, slug, node, release, state FROM offers WHERE state = 'open';
-- 备份后旧主分叉点
SELECT id, kind FROM events ORDER BY id DESC LIMIT 5;
```

---

## 6. 常见问题

- **为什么不用 `.backup` 命令或 `sqlite3` CLI？** 本机没有 `sqlite3` CLI，
  且 Python 标准库的在线备份接口与 CLI `.backup` 同源，更便于在演练里
  自动化校验。两者都是页级一致性快照，不是文件拷贝。
- **备份会不会卡服务？** 不会。接口分批复制并在批间释放读锁；演练已验证
  备份过程中 `/health` 始终可用。
- **WAL 侧车文件（`-wal`/`-shm`）怎么处理？** 围栏停服后先
  `wal_checkpoint(TRUNCATE)`；确认 WAL 为 0 字节后，在**所有连接都关闭、
  且不再访问该库**的最后一步删除侧车，只留单个主库归档。只读连接也会
  重新创建侧车，所以清理必须放在最后。
- **演练失败怎么办？** 脚本在 `finally` 中仍会写出 `drill-report.json`
  （`passed=false`，包含截至失败点的判据）并以退出码 1 结束；按失败项
  定位，保留工作目录现场。
