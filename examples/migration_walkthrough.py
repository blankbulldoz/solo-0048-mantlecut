"""标签语言换代（site → region）的端到端复走。

在临时真实 HTTP 实例上演示题目要求的三类命中裁决，全部结果可复查：

1. ``conflicting-tags``：同一端短期携带取值不一致的 ``site`` 与 ``region``，
   逐叠层、逐端列出两套命中，指出冲突期间由谁决定命中。
2. ``sealed-history``：封存版本不可原位改写，规则换代只能产生带血缘的新
   草稿；撤回换代后，旧封存规则继续按 ``site`` 决定命中。
3. ``batch-rollback``：端登记分批 adopt/retire，规则批次可撤回；撤回后端
   标签与命中恢复到批次前，证据（before/after、复算计划）落库并可审计。

运行：``python3 -m examples.migration_walkthrough [场景名]``
"""

import argparse
import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

from mantlecut.seed import NODES, SLUG, key, seed
from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

LINE = "/api/channels/" + SLUG


class DemoTime:
    now = 1760000000000

    def __call__(self):
        return self.now


class Demo:
    def __init__(self, url, demo_time):
        self.url, self.demo_time = url, demo_time

    def request(self, path, data=None, *, status=200):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        body = json.dumps(data).encode("utf-8") if isinstance(data, dict) else None
        headers = {"Content-Type": "application/json"} if body else {}
        try:
            response = urlopen(Request(self.url + path, data=body, headers=headers), timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            content = response.read().decode("utf-8")
            if response.status != status:
                raise RuntimeError(f"{path} 应返回 {status}，实际 {response.status} {content[:200]}")
            return json.loads(content)

    def plan(self):
        return self.request(f"{LINE}/migration-plan")

    def create_migration(self, title="site 到 region 标签换代"):
        return self.request(f"{LINE}/migrations", {"title": title, "old_key": "site", "new_key": "region"})

    def adopt(self, migration_id, nodes):
        return self.request(f"{LINE}/migrations/{migration_id}/batches/endpoints",
                            {"mode": "adopt", "targets": nodes})

    def retire(self, migration_id, nodes):
        return self.request(f"{LINE}/migrations/{migration_id}/batches/endpoints",
                            {"mode": "retire", "targets": nodes})

    def rules_batch(self, migration_id, title="region 标签规则换代稿"):
        return self.request(f"{LINE}/migrations/{migration_id}/batches/rules", {"title": title})

    def revert(self, batch_id):
        return self.request(f"{LINE}/migration-batches/{batch_id}/revert", {})

    def detail(self, migration_id):
        return self.request(f"{LINE}/migrations/{migration_id}")

    def preview(self, revision_id, node):
        return self.request(f"{LINE}/revisions/{revision_id}/preview?node={node}")

    def register(self, node, tags, wire=2):
        return self.request(f"{LINE}/subscribers", {"node": node, "wire": wire, "tags": tags})

    def pull(self, node, token=None):
        return self._agent("pull", node, token or key(node))

    def _agent(self, action, node, token):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        req = Request(f"{self.url}/agents/{SLUG}/{node}/{action}", data=b"{}",
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            response = urlopen(req, timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            return json.loads(response.read().decode("utf-8"))

    def _agent_receipt(self, node, offer, token):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        body = json.dumps({"seq": offer["seq"], "sha256": offer["sha256"],
                           "result": "applied"}).encode("utf-8")
        req = Request(f"{self.url}/agents/{SLUG}/{node}/receipts", data=body,
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            response = urlopen(req, timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            return json.loads(response.read().decode("utf-8"))


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


@contextmanager
def serve(path, demo_time):
    storage = Storage(path, demo_time)
    seed(storage)
    with Server(0, storage, ttl_ms=1000) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            yield Demo(f"http://127.0.0.1:{server.server_port}", demo_time)
        finally:
            server.shutdown()
            worker.join(timeout=2)


def scenario_conflicting_tags(demo):
    """冲突标签：双标签取值不一致时，两套规则各按各的标签键决定命中。"""
    # 新代理登记时带了两个不一致的值：site=west（旧代理仍在报），region=south（新值）
    demo.register("split-node", {"site": "west", "region": "south", "tier": "edge"})
    plan = demo.plan()
    conflict = next(item for item in plan["conflicts"] if item["node"] == "split-node")
    require(conflict["site"] == "west" and conflict["region"] == "south", "应识别出不一致的双标签端")
    row = next(item for item in plan["endpoints"] if item["node"] == "split-node")
    # 旧视图（site=west）命中西区叠层；新视图（region=south）不命中
    require("west-colder" in row["old_language_hits"], "旧规则语言按 site 决定命中")
    require("west-colder" not in row["new_language_hits"], "新规则语言按 region 决定命中")
    require(row["hit_changed"] is True, "命中改变必须逐端显式标注")
    # 实际裁决证据：对当前封存版（仍用 site）预览，命中由 site 决定
    sealed_preview = demo.preview(2, "split-node")
    require(sealed_preview["matched"] == ["west-colder"], "封存规则只认 site，冲突期间由旧键裁决")
    migration = demo.create_migration()
    detail = demo.detail(migration["id"])
    require(any(c["node"] == "split-node" for c in detail["live_plan"]["conflicts"]), "冲突随计划持久可复查")
    print("  冲突端 split-node：旧视图命中", row["old_language_hits"], "新视图命中", row["new_language_hits"])


def scenario_sealed_history(demo):
    """封存历史：旧规则封存版不可改写，规则换代产生带血缘的新草稿。"""
    sealed_before = demo.request(f"{LINE}/revisions/2")
    old_signature = sealed_before["signature"]
    require(all("site" in layer["when"] for layer in sealed_before["layers"]), "封存版选择器应仍为 site")
    migration = demo.create_migration()
    batch = demo.rules_batch(migration["id"])
    draft_id = batch["evidence"]["draft_revision"]
    draft = demo.request(f"{LINE}/revisions/{draft_id}")
    require(draft["source_id"] == 2, "换代草稿须保留对封存版的血缘")
    require(all("region" in layer["when"] and "site" not in layer["when"] for layer in draft["layers"]),
            "新草稿选择器应整体换为 region")
    # 封存版原样保留：签名不变、内容不变
    sealed_after = demo.request(f"{LINE}/revisions/2")
    require(sealed_after["signature"] == old_signature and sealed_after["layers"] == sealed_before["layers"],
            "规则换代不得原位修改封存版本")
    # 新草稿对只报 site 的旧端不再命中（预览里 west-colder 消失）
    legacy_preview = demo.preview(draft_id, "agate-west")
    require(legacy_preview["matched"] == [], "新规则读 region，只登记 site 的旧端不命中")
    # 旧封存版对同一端仍按 site 命中——历史版本继续决定稳态命中
    old_preview = demo.preview(2, "agate-west")
    require(old_preview["matched"] == ["west-colder"], "旧封存规则继续按 site 裁决命中")
    print("  换代草稿 #%d 血缘 -> #2；封存版签名保持 %s" % (draft_id, old_signature[:12]))


def scenario_batch_rollback(demo):
    """分批换代与撤回：端批次、规则批次都可撤回，命中恢复且证据可复查。"""
    migration = demo.create_migration()
    mid = migration["id"]
    # 第一批：给两个 west 端补登 region（adopt），双标签并存
    adopted = demo.adopt(mid, ["agate-west", "fir-remote"])
    require(adopted["stage"] == "applied", "端批次应进入已应用")
    for change in adopted["evidence"]["changes"]:
        require(change["before"].get("region") is None and change["after"].get("region") == "west",
                "adopt 证据须记录改写前后标签")
    node_state = demo.request(f"{LINE}/subscribers/agate-west")
    require(node_state["subscriber"]["tags"].get("region") == "west", "补登应持久到端登记")
    # 安全护栏：未补登新键就 retire 必须被拒
    blocked = demo.request(f"{LINE}/migrations/{mid}/batches/endpoints",
                           {"mode": "retire", "targets": ["ember-fan"]}, status=409)
    require(blocked["error"] == "new_tag_missing", "双标签确认前不得退役旧键")
    # 规则批次：生成 region 草稿
    rules_batch = demo.rules_batch(mid)
    # 撤回端批次：标签与命中复算回到批次前
    reverted = demo.revert(adopted["id"])
    require(reverted["stage"] == "reverted", "批次应标记为已撤回")
    restored = demo.request(f"{LINE}/subscribers/agate-west")["subscriber"]
    require("region" not in restored["tags"], "撤回应移除补登的新键")
    plan_after = reverted["evidence"]["plan_after_revert"]
    require(all(not e["conflict"] for e in plan_after["endpoints"]), "撤回后的复算计划应无冲突")
    # 撤回规则批次只把批次标记撤回；已生成的草稿成为普通草稿，封存版仍是 site 规则
    reverted_rules = demo.revert(rules_batch["id"])
    require(reverted_rules["stage"] == "reverted", "规则批次应可撤回")
    sealed = demo.request(f"{LINE}/revisions/2")
    require(any("site" in layer["when"] for layer in sealed["layers"]), "撤回后生效规则仍是封存的 site 版本")
    # 审计与批次流水可复查
    detail = demo.detail(mid)
    require(len(detail["batches"]) == 2 and all(b["stage"] == "reverted" for b in detail["batches"]),
            "撤回后批次流水应完整保留")
    events = demo.request(f"{LINE}/events")["events"]
    kinds = {event["kind"] for event in events}
    require({"migration_created", "migration_batch_applied", "migration_batch_reverted",
             "subscriber_retagged"} <= kinds, "换代全过程应进入持久审计序列")
    print("  批次", [b["id"] for b in detail["batches"]], "全部撤回，端登记恢复 site 单键")


def scenario_full_cutover(demo):
    """完整换代：adopt 全部端 → 规则换代封存发布 → retire 旧键 → 完成。"""
    migration = demo.create_migration()
    mid = migration["id"]
    nodes = list(NODES)
    demo.adopt(mid, nodes)
    rules_batch = demo.rules_batch(mid)
    draft_id = rules_batch["evidence"]["draft_revision"]
    sealed = demo.request(f"{LINE}/revisions/{draft_id}/seal", {"generation": 1})
    require(bool(sealed["signature"]), "换代草稿预检通过后应可封存")
    # 结束种子里的在途发布后发布 region 版本并切稳
    demo.request(f"{LINE}/releases/2/withdraw", {})
    release = demo.request(f"{LINE}/releases", {"revision": draft_id, "fraction": 100})
    for node in nodes:
        offer = demo.pull(node)
        require(offer["revision"] == draft_id, "端应领取 region 规则版本")
        demo._agent_receipt(node, offer, key(node))
    demo.request(f"{LINE}/releases/{release['id']}/widen", {})
    demo.request(f"{LINE}/releases/{release['id']}/settle", {})
    # 全部端已确认新键后退役旧键
    demo.retire(mid, nodes)
    completed = demo.request(f"{LINE}/migrations/{mid}/complete", {})
    require(completed["stage"] == "completed", "旧键清零后应能宣告换代完成")
    plan = demo.detail(mid)["live_plan"]
    require(all("site" not in row["tags"] for row in plan["endpoints"]), "完成后不应再有 site 登记")
    print("  换代完成，稳态发布 #%d 使用 region 规则，%d 个端已切到新标签语言" % (release["id"], len(nodes)))


SCENARIOS = {
    "conflicting-tags": scenario_conflicting_tags,
    "sealed-history": scenario_sealed_history,
    "batch-rollback": scenario_batch_rollback,
    "full-cutover": scenario_full_cutover,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", choices=SCENARIOS)
    args = parser.parse_args()
    Handler.log_message = lambda *_: None
    for name in (args.scenario,) if args.scenario else SCENARIOS:
        with tempfile.TemporaryDirectory(prefix="mantlecut-mig-") as directory:
            state = Path(directory) / "state.sqlite3"
            with serve(state, DemoTime()) as demo:
                SCENARIOS[name](demo)
            print(f"{name}: 通过")


if __name__ == "__main__":
    main()
