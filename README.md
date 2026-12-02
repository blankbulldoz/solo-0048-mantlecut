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

## 取证样本：R050/39TA30GK 扩大被拒

`forensics/` 提供一份别人可复走的值班排查样本：脚本用真实 HTTP 服务与持久 SQLite 重建「两条应用成功 + 一次待确认挤在同一毫秒、事后发布页无阻挡」的现场，并刻意放入一笔同毫秒的跨轮/跨端确认（晚登记端对旧稳态发布的回执），使简讯的两种读法都成立。复走者可沿持久事件号、领取序号与席位/发布外键还原拒绝缺口、应追领取件和事后补齐步骤；证据不足处的结论分级写在诊断记录中。

```sh
python3 -m forensics.r050_case verify   # 临时目录确定性重建并跑 8 项取证断言
python3 -m forensics.r050_case build    # 重建 forensics/r050-39ta30gk/ 证据包
python3 -m forensics.r050_case serve   # 用样本状态启动控制台（默认 127.0.0.1:8796）
```

- 诊断记录（结论与结论上限）：[`forensics/R050-DIAGNOSTIC.md`](forensics/R050-DIAGNOSTIC.md)
- 复走手册：[`forensics/README.md`](forensics/README.md)
- 自动结论单：[`forensics/r050-39ta30gk/evidence/conclusions.md`](forensics/r050-39ta30gk/evidence/conclusions.md)

自动化测试延后。`python3 -m compileall -q mantlecut examples` 执行离线构建检查，场景复走启动真实 HTTP 服务并使用临时 SQLite 状态。
