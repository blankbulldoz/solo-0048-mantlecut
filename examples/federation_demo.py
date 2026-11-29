"""联合审阅端到端演示。

在临时目录启动两个相互独立的层签实例（测试 / 预发布，使用相似的配置线
名，站点标签相同但代理组不同），再启动一个只读联合审阅台，演示：

1. 两个实例在线时，选中同一版本号沿原环境查证样本端如何拼出配置；
2. 关闭其中一个实例后，同名版本在另一个实例仍可查；
3. 联合结果区分新鲜证据、旧快照和没有证据。

只使用各实例既有的 GET 接口和联合台 GET 接口；演示脚本自身的写入仅
通过实例原有领域模块在临时库完成造数。
"""

import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen

from mantlecut import channels, offers, receipts, revisions, rollout, seed, subscribers
from mantlecut.federation import registry
from mantlecut.federation.evidence import FRESH, STALE, UNVERIFIED
from mantlecut.federation.server import FederationServer
from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

Handler.log_message = lambda *_: None

TEST_SLUG = "carbon-ridge"
PRE_SLUG = "carbon-ridge-pre"  # 与测试实例相似但不同的配置线 ID
COMMON_SITE = "west"


def _get(url, timeout=6):
    try:
        with urlopen(url, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            raw = response.read().decode(charset)
    except HTTPError as exc:
        return {"_status": exc.code, **json.loads(exc.read().decode("utf-8"))}
    return raw if "text/html" in response.headers.get("Content-Type", "") else json.loads(raw)


def _build_instance(state_path, slug, title, nodes, *, extra_layer, clock):
    """造一条与种子结构相似、但代理组独立的实例。"""
    storage = Storage(state_path, clock)
    with storage.transaction(write=True) as (db, now):
        channels.create(db, now, slug, title)
        for node, (tags, protocol) in nodes.items():
            subscribers.register(db, now, slug, node, tags, protocol,
                                 demo_key=f"demo-{slug}-{node}")
        base = dict(seed.DEFAULT_CONFIG)
        layers = [{"id": "west-colder", "priority": 10, "when": {"site": "west"},
                   "patch": {"sampling": 70}}]
        first = revisions.create(db, now, slug, "稳态 · 主采集窗口", base, layers)
        revisions.seal(db, now, slug, first["id"], first["generation"])
        release = rollout.start(db, now, slug, first["id"], 100)
        for node in nodes:
            subscriber = subscribers.get(db, slug, node)
            offer = offers.pull(db, now, subscriber, 45000)
            receipts.accept(db, now, subscriber, offer["seq"], offer["sha256"], "applied", None)
        rollout.advance(db, now, slug, release["id"], "widen")
        rollout.advance(db, now, slug, release["id"], "settle")
        second = revisions.create(db, now, slug, "西区窗口调整", base, layers + [extra_layer])
        revisions.seal(db, now, slug, second["id"], second["generation"])
        rollout.start(db, now, slug, second["id"], 40)
    return storage


@contextmanager
def http_server(storage):
    with Server(0, storage) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join(timeout=2)


class FixedClock:
    def __init__(self, start=1760000000000):
        self.now = start

    def __call__(self):
        return self.now


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _states(model):
    return {item["instance"]["name"]: item for item in model["instances"]}


def main():
    clock = FixedClock()
    with tempfile.TemporaryDirectory(prefix="mantlecut-fed-") as directory:
        root = Path(directory)
        # 两个实例的 west 标签下是不同的代理组（同名标签 ≠ 同一组代理）。
        test_nodes = {
            "agate-west": ({"site": COMMON_SITE, "tier": "edge"}, 1),
            "fir-remote": ({"site": COMMON_SITE, "tier": "edge"}, 2),
            "ember-fan": ({"site": "south", "tier": "core"}, 2),
        }
        pre_nodes = {
            "agate-west": ({"site": COMMON_SITE, "tier": "edge"}, 2),  # 同名 node，协议不同
            "delta-west": ({"site": COMMON_SITE, "tier": "core"}, 2),  # 预发布独有的代理
            "moraine-hub": ({"site": "south", "tier": "core"}, 1),
        }
        test_storage = _build_instance(
            root / "test.sqlite3", TEST_SLUG, "脊线采集（测试）", test_nodes,
            extra_layer={"id": "west-window", "priority": 20, "when": {"site": "west"},
                         "patch": {"flush_ms": 12000}}, clock=clock)
        pre_storage = _build_instance(
            root / "pre.sqlite3", PRE_SLUG, "脊线采集（预发布）", pre_nodes,
            extra_layer={"id": "west-gzip", "priority": 20, "when": {"site": "west"},
                         "patch": {"compression": "gzip"}}, clock=clock)

        cache_path = root / "fed-cache.sqlite3"
        registry_path = root / "federation.json"
        # 预发布实例在整个演示期间保持在线；测试实例在第 3 步后单独关闭。
        with http_server(pre_storage) as pre_url:
            with http_server(test_storage) as test_url:
                registry_path.write_text(json.dumps({"instances": [
                    {"name": "testing", "base_url": test_url, "slug": TEST_SLUG,
                     "title": "脊线采集（测试）"},
                    {"name": "prerelease", "base_url": pre_url, "slug": PRE_SLUG,
                     "title": "脊线采集（预发布）"},
                ]}, ensure_ascii=False), encoding="utf-8")
                instances = registry.load(registry_path.read_text(encoding="utf-8"))
                fed = FederationServer(0, instances, cache_path)
                fed.clock = clock
                fed_worker = Thread(target=fed.serve_forever,
                                    kwargs={"poll_interval": .02}, daemon=True)
                fed_worker.start()
                fed_url = f"http://127.0.0.1:{fed.server_port}"
                try:
                    _online_phase(fed_url)
                finally:
                    fed.shutdown()
                    fed_worker.join(timeout=2)

            # 测试实例上下文已退出（服务关闭、端口释放）；预发布仍在线。
            # 重启联合台并复用同一缓存库，验证离线降级与三态证据。
            instances = registry.load(registry_path.read_text(encoding="utf-8"))
            fed = FederationServer(0, instances, cache_path)
            fed.clock = clock
            fed_worker = Thread(target=fed.serve_forever,
                                kwargs={"poll_interval": .02}, daemon=True)
            fed_worker.start()
            fed_url = f"http://127.0.0.1:{fed.server_port}"
            try:
                _offline_phase(fed_url, test_url)
            finally:
                fed.shutdown()
                fed_worker.join(timeout=2)

    print("\n联合审阅演示全部通过。")


def _online_phase(fed_url):
    print("== 1. 两实例在线：联合总览全部为新鲜证据 ==")
    index = _get(fed_url + "/api/instances")
    _require(index["summary"] == {FRESH: 2, STALE: 0, UNVERIFIED: 0},
             f"在线时应全部新鲜，实际 {index['summary']}")
    for entry in index["instances"]:
        print(f"  {entry['instance']['name']}: {entry['evidence']['label']} "
              f"线 {entry['channel']['slug']}，版本数 {len(entry['revisions'])}，"
              f"代理 {[s['node'] for s in entry['subscribers']]}")

    print("\n== 2. 选中版本 #2，沿原环境查证同名端 agate-west 的配置拼法 ==")
    trace = _get(fed_url + "/api/revisions/2/trace?node=agate-west")
    by_name = _states(trace)
    test_preview = by_name["testing"]["preview"]
    pre_preview = by_name["prerelease"]["preview"]
    _require(test_preview["matched"] == ["west-colder", "west-window"], "测试实例命中顺序异常")
    _require(pre_preview["matched"] == ["west-colder", "west-gzip"], "预发布实例命中顺序异常")
    _require(test_preview["effective"]["flush_ms"] == 12000, "测试实例应给出延长窗口")
    _require(pre_preview["effective"].get("compression") == "gzip", "预发布实例应给出 gzip")
    _require(pre_preview["effective"].get("flush_ms") == 8000, "预发布实例窗口应保持基底值")
    for name, item in by_name.items():
        print(f"  {name}: 命中 {item['preview']['matched']} "
              f"effective={json.dumps(item['preview']['effective'], ensure_ascii=False)}")
    _require(
        by_name["testing"]["subscriber"]["subscriber"]["wire"] == 1
        and by_name["prerelease"]["subscriber"]["subscriber"]["wire"] == 2,
        "同名 node 在两个实例的协议登记不同，必须逐实例展示")
    print("  同名标签 west 下：测试=agate-west/fir-remote，"
          "预发布=agate-west/delta-west，代理组确实不同")

    print("\n== 3. 在线但没有该版本（HTTP 404）归为没有证据 ==")
    missing = _get(fed_url + "/api/revisions/3")
    for entry in missing["instances"]:
        _require(entry["evidence"]["state"] == UNVERIFIED, "在线 404 应是没有证据")
    print(f"  两实例对 #3 均为：{missing['instances'][0]['evidence']['label']}")


def _offline_phase(fed_url, test_url):
    print("\n== 4. 测试实例已离线，联合台仍可查预发布的同名版本 ==")
    try:
        urlopen(test_url + "/health", timeout=2)
        raise RuntimeError("测试实例应已关闭")
    except OSError:
        print("  已确认测试实例端口不再接受连接")

    index_offline = _get(fed_url + "/api/instances")
    offline_states = _states(index_offline)
    _require(offline_states["testing"]["evidence"]["state"] == STALE,
             "离线但有缓存应显示旧快照")
    _require(offline_states["prerelease"]["evidence"]["state"] == FRESH,
             "在线实例应保持新鲜证据")
    print(f"  testing: {offline_states['testing']['evidence']['label']}"
          f"（{offline_states['testing']['evidence']['detail']}）")
    print(f"  prerelease: {offline_states['prerelease']['evidence']['label']}")

    revision_view = _get(fed_url + "/api/revisions/2")
    rev_states = _states(revision_view)
    _require(rev_states["testing"]["evidence"]["state"] == STALE, "离线版本证据应为旧快照")
    _require(rev_states["prerelease"]["evidence"]["state"] == FRESH, "在线版本证据应为新鲜")
    _require(rev_states["testing"]["revision"]["id"] == 2
             and rev_states["prerelease"]["revision"]["id"] == 2,
             "同名版本 #2 在两个实例仍各自可查")
    print("  版本 #2：testing 显示旧快照内容，prerelease 仍为新鲜证据")

    trace_offline = _get(fed_url + "/api/revisions/2/trace?node=agate-west")
    trace_states = _states(trace_offline)
    _require(trace_states["testing"]["preview_evidence"]["state"] == STALE,
             "离线实例的合成结果应降级为旧快照")
    _require(trace_states["prerelease"]["preview_evidence"]["state"] == FRESH,
             "在线实例的合成结果应为新鲜证据")
    print("  溯源 #2/agate-west：testing 用旧快照展示命中与有效值，prerelease 现场重算")

    print("\n== 5. 离线且本地从无快照的对象归为没有证据 ==")
    never = _get(fed_url + "/api/revisions/99")
    never_states = _states(never)
    _require(never_states["testing"]["evidence"]["state"] == UNVERIFIED,
             "离线且无快照应为没有证据")
    _require(never_states["prerelease"]["evidence"]["state"] == UNVERIFIED,
             "在线 404 应为没有证据")
    print(f"  版本 #99：testing={never_states['testing']['evidence']['label']}，"
          f"prerelease={never_states['prerelease']['evidence']['label']}")

    html = _get(fed_url + "/")
    _require(isinstance(html, str) and "实例总览" in html and "旧快照" in html,
             "HTML 总览应渲染三态标识")
    trace_html = _get(fed_url + "/revisions/2/trace?node=agate-west")
    _require("样本端配置溯源" in trace_html and "原环境逐端合成结果" in trace_html,
             "HTML 溯源页应渲染原环境合成证据")
    print("\nHTML 入口同样区分三态：", fed_url)


if __name__ == "__main__":
    main()
