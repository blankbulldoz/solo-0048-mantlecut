# 层签 Mantlecut

层签是一个采集代理配置分发服务。运维人员在浏览器里编辑配置并跟进灰度。代理通过 HTTP 领取自己的配置制品，应用后提交回执。

## 启动

需要 Python 3.11 或更新版本及其标准库中的 SQLite。在项目根目录执行以下命令。

```sh
python3 -m mantlecut --seed
```

在浏览器打开 `http://127.0.0.1:8794`。示例包含「脊线采集」的稳态版本、一个未完成的试发和两种协议订阅端。示例端的凭据仅用于本机演示。省略 `--seed` 可使用空实例。默认状态路径为 `.mantlecut/state.sqlite3`，可用 `--state` 和 `--port` 启动独立实例。HTTP 仅监听回环地址，供本机受信运维与代理演练使用。请在受控目录保存状态库。

## 动手操作

在「配置线」创建草稿，粘贴基础 JSON 和标签叠层数组，选择已登记订阅端预览。可从封存版复制草稿。封存后可启动指定比例的试发。「发布」显示端是否属于试发席位、是否已成功应用，以及扩大和切稳门槛。「订阅端」可以暂停或恢复取件。「审计记录」按持久事件号列出实际发生的操作。

## HTTP 接口

控制面接受 `application/json`，GET 返回 JSON。业务错误包含 `error` 和 `message`，状态冲突使用 409。配置参数约束见 [项目规格](PROJECT_SPEC.md)。完整的请求样本见 [API 样例](examples/requests.md)，演示脚本可在临时实例完成完整交付和撤回。

```sh
python3 -m examples.walkthrough
```

代理调用 `/agents/<slug>/<node>/pull` 和 `/agents/<slug>/<node>/receipts`，请求携带 `Authorization: Bearer <领取密钥>`。领取响应包含 `seq`、`revision`、`release`、`expires_ms`、`sha256` 及 Base64 制品 `body_b64`。代理核验 Base64 解码后 UTF-8 字节的摘要，应用后以 `seq`、`sha256` 和 `applied` 提交回执，也可提交 `rejected` 和原因。`idle` 表示当前无待应用领取件。

## 应用证明

登记订阅端时用 `attest` 声明可回报字段（例如 `["inflight", "burst"]`），留空或省略表示不收集证明。代际 1 端只能用 `poll_s`、`flush_s`，代际 2 端可用 `poll_ms`、`flush_ms` 和 `compression`，两端共用 `inflight`、`burst`、`upstream`、`sampling`；越界字段在登记时被拒。

开通证明的端在成功应用回执中附带 `reported`，内容为它实际生效的字段值。服务按该端声明的范围校验：范围外字段、该次下发字节中不存在的字段、以及类型不一致的值都会被拒。证明与领取序号和字节摘要绑定，记录下发值、回报值、被省略字段和差异，之后同一领取件的重送必须一致。

`GET /api/channels/<slug>/releases/<id>/evidence` 按发布汇总证明，覆盖冻结席位和该发布上实际应用过的其他端；`GET /api/channels/<slug>/subscribers/<node>/evidence[?release=<id>]` 按端查询，返回该端陆续领到的各版领取件各自的证明。页面在发布与订阅端详情中展示对照结果。

自动化测试延后。`python3 -m compileall -q mantlecut examples` 执行离线构建检查，场景复走启动真实 HTTP 服务并使用临时 SQLite 状态。
