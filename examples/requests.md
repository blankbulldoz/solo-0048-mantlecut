# 配置分发 HTTP 样例

用 `python3 -m mantlecut --seed` 启动本机实例，从下列 URL 读取演示对象。通过 `python3 -m examples.walkthrough` 可在临时端口和数据目录走完整交互。

## 配置线与版本

`GET /api/channels/carbon-ridge` 返回当前稳态、在途发布、订阅端和版本索引。

`POST /api/channels/carbon-ridge/revisions` 创建一份草稿。以下草稿在西区先放宽时间窗口，再对边缘端降低采样比例。

```json
{
  "title": "西区窗口",
  "base": {"poll_ms": 2000, "flush_ms": 8000, "inflight": 64, "burst": 24, "upstream": "collector-main", "sampling": 100},
  "layers": [
    {"id": "west-window", "priority": 10, "when": {"site": "west"}, "patch": {"flush_ms": 12000}},
    {"id": "west-edge", "priority": 20, "when": {"site": "west", "tier": "edge"}, "patch": {"sampling": 70}}
  ]
}
```

`GET /api/channels/carbon-ridge/revisions/2/preview?node=reed-aux` 预览种子版本和订阅端。压缩层只命中北区订阅端。查询 `preflight` 可获取版本在当前登记人群中的所有兼容问题。

`POST /api/channels/carbon-ridge/revisions/3/seal` 检查并封存演示草稿。传 `{"generation":1}`。复制封存版则在创建草稿的入口使用 `{"title":"复核副本","source_id":1}`。

## 代理取件

`POST /agents/carbon-ridge/agate-west/pull`，使用 JSON 主体 `{}` 和头 `Authorization: Bearer mantlecut-demo-agate-west`。`agate-west` 是代际 1，`fir-remote` 是代际 2。两个端均可使用各自的演示密钥 `mantlecut-demo-<订阅端ID>`。已有端可能直接收到 `current`，可先创建新发布或注册新端体验领取。若收到 `offer`，解码制品并比对摘要。

`POST /agents/carbon-ridge/agate-west/receipts` 使用同一凭据。主体中 `seq` 和 `sha256` 从自己的取件响应取值。提交 `result: "applied"` 表示已应用。提交 `result: "rejected"` 时附带 `reason`。

### 批量签收

`POST /agents/carbon-ridge/agate-west/receipts/batch` 供站点边车在断网恢复后一次重送多条回执，主体为 `{"items": [...]}`，每个元素与单条回执同形，单批最多 64 条。整批在一个事务内逐件处理，单件失败不影响其余条目，HTTP 始终返回 200 并逐件给出 `status`：

- `recorded`：首次成功落账，附带 `received_ms` 且 `replayed=false`；
- `replayed`：旧回执安全重送，原样返回既有终态和原始签收时间，`replayed=true`，不重复落账也不重复审计；
- `refused`：请求形状或业务字段有误，`action` 为 `revise`，修正后可按原 `seq` 重提；
- `repull`：领取件过期、目标已变、端暂停或本地序号/摘要与服务端不一致，`action` 为 `repull`，需要先重新 `pull` 再签收。

响应还包含 `received` 和 `summary`（四种状态的计数）。整批原样重发是幂等的：已落账条目只会从 `recorded` 变为 `replayed`，并发重发同一批也只有一笔真正写入，放量门槛只统计首次确认。

```json
{
  "items": [
    {"seq": 7, "sha256": "…", "result": "applied", "reason": null},
    {"seq": 8, "sha256": "…", "result": "applied", "reason": null}
  ]
}
```

代理单路处理领取件。应用前应校验摘要，验证尚在到期窗口内并防止旧领取件覆盖本地较高序号的应用结果。收到目标变化或过期的拒绝后，重新查询下发目标。

## 发布决策

`GET /api/channels/carbon-ridge/releases/2` 查看试发席位以及当前门槛。控制面发往同一路径的 `widen`、`settle` 或 `withdraw` 子路径，使用空对象 `{}`。创建新的发布向发布集合 POST `{"revision":1,"fraction":40}`，需先结束当前在途发布。

`GET /api/channels/carbon-ridge/events` 查看新到旧的事件号。下一页带 `?before=<next_before>`。
