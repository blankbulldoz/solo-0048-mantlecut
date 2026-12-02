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

## 等待拉取（可选升级）

固定频率空轮询的代理可以在拉取时请求服务端等待，配置不变时不再产生一串立即返回的空请求；适用目标一旦变化（试发扩大使冻结非试发席进入候选、本轮切稳、撤回后重选上一稳态），等待中的请求会在数十毫秒级结束并直接返回新领取件。不带等待参数的旧请求行为不变、立即响应。

```sh
curl -sS -X POST http://127.0.0.1:8794/agents/carbon-ridge/fir-remote/pull \
  -H 'Authorization: Bearer mantlecut-demo-fir-remote' \
  -H 'Content-Type: application/json' \
  -d '{"wait_ms": 20000}'
```

等待意愿也可用 `{"wait": true}`（默认等待 20000 毫秒）、查询串 `?wait_ms=20000` / `?wait=1`，或请求头 `X-Wait-Ms: 20000` / `X-Long-Poll: 1` 表达；`wait_ms` 接受 100–300000 的整数毫秒，非法值返回 400 `invalid_wait`。若本次已有可交付领取件，请求仍立即返回 `kind: "offer"`；否则在 `no_target`、`current`、`rejected` 空闲上挂起，目标变化或端被暂停时提前结束，时限到达则返回与普通拉取同形的 `idle`（例如 `{"kind":"idle","reason":"current","release":2}`），代理核对后可立刻再次发起等待。等待期间服务端不持有数据库写事务，扩大、撤回、暂停等控制面操作照常提交。`python3 -m examples.long_wait` 会在临时实例上用同一机房两个等待端复走“扩大进候选 / 后登记端等稳态 / 撤回落在重新等待交界”的完整核验。

`POST /agents/carbon-ridge/agate-west/receipts` 使用同一凭据。主体中 `seq` 和 `sha256` 从自己的取件响应取值。提交 `result: "applied"` 表示已应用。提交 `result: "rejected"` 时附带 `reason`。

代理单路处理领取件。应用前应校验摘要，验证尚在到期窗口内并防止旧领取件覆盖本地较高序号的应用结果。收到目标变化或过期的拒绝后，重新查询下发目标。长轮询返回的领取件与普通拉取遵循完全相同的过期、幂等和撤回规则：超时或目标变化后旧件失效，回执仍绑定 `seq` 与字节摘要。

## 发布决策

`GET /api/channels/carbon-ridge/releases/2` 查看试发席位以及当前门槛。控制面发往同一路径的 `widen`、`settle` 或 `withdraw` 子路径，使用空对象 `{}`。创建新的发布向发布集合 POST `{"revision":1,"fraction":40}`，需先结束当前在途发布。

`GET /api/channels/carbon-ridge/events` 查看新到旧的事件号。下一页带 `?before=<next_before>`。
