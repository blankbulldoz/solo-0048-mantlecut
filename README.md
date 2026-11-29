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

## 只读联合审阅

测试与预发布实例可以使用相似的配置线名，但同名站点标签在两个实例并不代表同一组代理。联合审阅台是一个独立的只读入口，只向各实例的回环 GET 接口取证，不持有任何写入凭据，也不跨实例归并同名标签或版本。

先准备注册簿（仅允许 `127.0.0.1`、`localhost`、`::1` 等本机回环地址），再启动联合台：

```json
{"instances": [
  {"name": "testing",    "base_url": "http://127.0.0.1:8794", "slug": "carbon-ridge"},
  {"name": "prerelease", "base_url": "http://127.0.0.1:8795", "slug": "carbon-ridge"}
]}
```

```sh
python3 -m mantlecut.federation --registry federation.json --port 8810
```

- `GET /api/instances`：逐实例给出配置线、版本清单和订阅端，并附证据状态。
- `GET /api/revisions/<id>`：选中一个具体版本，逐实例展示该版本内容和封存摘要。
- `GET /api/revisions/<id>/trace?node=<端>`：沿原环境的 preview 接口查证该版本如何给样本端拼出有效配置（命中叠层顺序、有效值、协议制品都由原环境算出，联合台不重算），并提供原环境页面链接。

每条证据分三态：`fresh` 新鲜证据（本轮在线取到，应答同时写入本地缓存）、`stale` 旧快照（实例此刻不可达，展示上一次成功取证的本地快照及取证时间）、`unverified` 没有证据（实例可达但返回 404，或实例不可达且本地从无快照）。缓存是联合台自己的 SQLite，与被审实例的状态库完全独立，任何快照都不会被标记成新鲜证据。`python3 -m examples.federation_demo` 会在临时目录启动两个独立实例和联合台，演示一个实例离线后另一实例同名版本仍可查，以及三态证据的区分。

自动化测试延后。`python3 -m compileall -q mantlecut examples` 执行离线构建检查，场景复走启动真实 HTTP 服务并使用临时 SQLite 状态。
