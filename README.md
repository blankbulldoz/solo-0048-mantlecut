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

## 离线交付

站点每周只能交换一次文件、代理无法直连时，用离线交付代替即时取件和回执。

- 生成交付文件：控制面 `POST /api/channels/<slug>/subscribers/<node>/delivery` 返回 `filename`、`package` 和 `text`；网页在订阅端页面点击「下载交付文件」取得同名文件。文件是自足的 JSON，带发布、版本、协议字节、摘要和有效期（14 天，覆盖一周一次的交换），代理无需再访问服务即可应用。生成文件本身不推进任何门槛。
- 导入应用结果：把代理写回的结果文件作为 `content` 提交到 `POST .../<node>/delivery-results`，或从订阅端页面粘贴导入。同一结果文件重收按首次结论回放，不重复落账。
- 结果分两类：目标仍是该端当前灰度且字节未变时计入本轮门槛；发布已撤回、已换版或根本不在途时只作为历史事实保留，端视图和发布席位都会标出是否计入。

代理侧同样有 `POST /agents/<slug>/<node>/deliveries` 与 `POST /agents/<slug>/<node>/delivery-results`，使用领取密钥，便于能偶尔联网的代理自行打包或回传。文件格式见 [API 样例](examples/requests.md#离线交付)。

自动化测试延后。`python3 -m compileall -q mantlecut examples` 执行离线构建检查，场景复走启动真实 HTTP 服务并使用临时 SQLite 状态。
