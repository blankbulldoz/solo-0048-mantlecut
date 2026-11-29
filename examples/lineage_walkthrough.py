"""在临时 HTTP 实例复走总部封存版 → 地域独立发布 → 总部升级 → 重新领到同一制品。

覆盖：
- 地域线绑定总部、独立保存覆盖叠层，并从指定总部封存版派生可发布草稿；
- 总部与地域在同一站点写同一字段时，地域覆盖按更高优先级生效；
- 代际 1 端在跨代预检中被 gzip 表达性挡住，地域覆盖（null 删除压缩）解除阻挡；
- 地域发布、代理领取与回执全程独立；
- 总部随后升级到新封存版后，先前地域制品仍按原字节、原摘要重新领到；
- 从新总部版再次派生时，地域覆盖继续保留且仍优先于总部叠层。
"""

import base64
import hashlib
import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

HQ = "hq-collector"
REGION = "region-west"
LEGACY = "west-legacy"
MODERN = "west-modern"

HQ_BASE = {"poll_ms": 2000, "flush_ms": 8000, "inflight": 64, "burst": 24,
           "upstream": "collector-main", "sampling": 100}
# 总部在 west 站点同时写了压缩和采样两个字段。
HQ_LAYERS = [
    {"id": "west-gzip", "priority": 10, "when": {"site": "west"}, "patch": {"compression": "gzip"}},
    {"id": "west-sample", "priority": 20, "when": {"site": "west"}, "patch": {"sampling": 80}},
]


class DemoTime:
    now = 1760000000000

    def __call__(self):
        return self.now


class Api:
    def __init__(self, url):
        self.url = url

    def call(self, path, data=None, *, token=None, status=200):
        headers = {}
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = urlopen(Request(self.url + path, data=body, headers=headers), timeout=6)
        except HTTPError as exc:
            response = exc
        with response:
            content = response.read().decode("utf-8")
            if response.status != status:
                raise RuntimeError(f"{path} 应返回 {status}，实际 {response.status} {content[:200]}")
            return json.loads(content)

    def line(self, slug):
        return "/api/channels/" + slug

    def seal(self, slug, revision, status=200):
        return self.call(f"{self.line(slug)}/revisions/{revision['id']}/seal",
                         {"generation": revision["generation"]}, status=status)

    def pull(self, slug, node, token, status=200):
        return self.call(f"/agents/{slug}/{node}/pull", {}, token=token, status=status)

    def receipt(self, slug, node, token, offer, result="applied", reason=None):
        return self.call(f"/agents/{slug}/{node}/receipts",
                         {"seq": offer["seq"], "sha256": offer["sha256"], "result": result, "reason": reason},
                         token=token)


@contextmanager
def serve(path, demo_time):
    storage = Storage(path, demo_time)
    with Server(0, storage, ttl_ms=1000) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            yield Api(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            worker.join(timeout=2)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def payload_bytes(offer):
    raw = base64.b64decode(offer["body_b64"], validate=True)
    require(hashlib.sha256(raw).hexdigest() == offer["sha256"], "制品摘要应与 UTF-8 字节一致")
    return raw


def settle_full_release(api, slug, release_id, keys):
    api.call(f"{api.line(slug)}/releases/{release_id}/widen", {}, status=409)
    release = api.call(f"{api.line(slug)}/releases/{release_id}")
    for seat in release["seats"]:
        node = seat["node"]
        api.receipt(slug, node, keys[node], api.pull(slug, node, keys[node]))
    api.call(f"{api.line(slug)}/releases/{release_id}/widen", {})
    release = api.call(f"{api.line(slug)}/releases/{release_id}")
    for seat in release["seats"]:
        if not seat["applied_seq"]:
            node = seat["node"]
            api.receipt(slug, node, keys[node], api.pull(slug, node, keys[node]))
    settled = api.call(f"{api.line(slug)}/releases/{release_id}/settle", {})
    require(settled["stage"] == "stable" and settled["confirmed"] == 2, "地域发布应可独立切稳")
    return settled


def main():
    Handler.log_message = lambda *_: None
    with tempfile.TemporaryDirectory(prefix="mantlecut-lineage-") as directory:
        state = Path(directory) / "state.sqlite3"
        with serve(state, DemoTime()) as api:
            # 1) 总部配置线，封存 r1。
            api.call("/api/channels", {"slug": HQ, "title": "总部采集"})
            hq_r1 = api.seal(HQ, api.call(
                f"{api.line(HQ)}/revisions", {"title": "总部 r1", "base": HQ_BASE, "layers": HQ_LAYERS}))
            require(hq_r1["signature"], "总部 r1 应已封存")

            # 2) 建地域线并绑定总部，登记一条与总部同字段（sampling）的地域覆盖。
            api.call("/api/channels", {"slug": REGION, "title": "西区地域", "parent_slug": HQ})
            region_overrides = [
                {"id": "west-sample", "priority": 10, "when": {"site": "west"}, "patch": {"sampling": 40}},
            ]
            saved = api.call(f"{api.line(REGION)}/lineage/overrides", {"layers": region_overrides})
            require(saved["overrides"][0]["patch"]["sampling"] == 40, "地域覆盖应独立持久保存")
            lineage = api.call(f"{api.line(REGION)}/lineage")
            require(lineage["parent_slug"] == HQ and len(lineage["parent"]["sealed_revisions"]) == 1,
                    "血缘视图应回链总部及其封存版")

            # 业务拒绝：不能从未封存的总部版本派生。
            unsealed = api.call(f"{api.line(HQ)}/revisions",
                                {"title": "总部草稿", "base": HQ_BASE, "layers": []})
            bad = api.call(f"{api.line(REGION)}/lineage/fork",
                           {"title": "非法派生", "upstream_revision": unsealed["id"]}, status=409)
            require(bad["error"] == "upstream_unsealed", "只能从总部已封存版本派生")

            # 3) 从指定总部封存版 r1 派生地域草稿。
            forked = api.call(f"{api.line(REGION)}/lineage/fork",
                              {"title": "西区派生 r1", "upstream_revision": hq_r1["id"]})
            require(forked["upstream_revision"] == hq_r1["id"], "派生稿应记录总部来源版本")
            ids = [layer["id"] for layer in forked["layers"]]
            require(ids == ["west-gzip", "west-sample", "west-sample-r1"],
                    "同 ID 叠层应确定性改名，并完整保留总部层与地域层")
            priorities = [layer["priority"] for layer in forked["layers"]]
            require(priorities == sorted(priorities) and priorities[-1] > priorities[0],
                    "地域覆盖须排在总部叠层之后")

            # 登记一个代际 1（整数秒、不能表达 gzip）和一个代际 2 的同站点端。
            keys = {}
            for node, wire in ((LEGACY, 1), (MODERN, 2)):
                keys[node] = api.call(f"{api.line(REGION)}/subscribers",
                                      {"node": node, "wire": wire, "tags": {"site": "west"}})["key"]

            # 4) 同站点同字段优先级：两端命中总部层 + 地域层，地域采样 40 必须压过总部 80。
            for node in (LEGACY, MODERN):
                preview = api.call(f"{api.line(REGION)}/revisions/{forked['id']}/preview?node={node}")
                require(preview["effective"]["sampling"] == 40, f"{node} 的同字段应以地域覆盖为准")
                require(preview["matched"] == ["west-gzip", "west-sample", "west-sample-r1"],
                        "应按总部→地域顺序命中")

            # 5) 跨代预检：代际 1 端无法表达总部 gzip，封存被阻挡。
            blocked = api.call(f"{api.line(REGION)}/revisions/{forked['id']}/preflight")
            require({f["node"] for f in blocked["failures"]} == {LEGACY}, "只有代际 1 端应被 gzip 表达性挡住")
            require(api.seal(REGION, forked, status=409)["error"] == "compatibility_blocked",
                    "跨代不兼容应阻止封存")

            # 6) 地域追加 null 覆盖删除压缩，解除代际 1 阻挡；同字段覆盖仍保留。
            region_overrides = [
                {"id": "west-sample", "priority": 10, "when": {"site": "west"}, "patch": {"sampling": 40}},
                {"id": "west-clear", "priority": 20, "when": {"site": "west"}, "patch": {"compression": None}},
            ]
            api.call(f"{api.line(REGION)}/lineage/overrides", {"layers": region_overrides})
            forked = api.call(f"{api.line(REGION)}/lineage/fork",
                              {"title": "西区派生 r1 兼容稿", "upstream_revision": hq_r1["id"]})
            report = api.call(f"{api.line(REGION)}/revisions/{forked['id']}/preflight")
            require(report["failures"] == [], "删除压缩后跨代预检应全部通过")
            legacy_preview = api.call(f"{api.line(REGION)}/revisions/{forked['id']}/preview?node={LEGACY}")
            require(legacy_preview["effective"]["compression"] == "off", "null 覆盖应删除可选压缩字段")
            require(legacy_preview["compatible"] and "poll_s" in legacy_preview["payload"],
                    "代际 1 应回退到整数秒表达")
            regional_rev = api.seal(REGION, forked)

            # 7) 地域独立发布，代理按协议领取并回执，最终切为地域稳态。
            release = api.call(f"{api.line(REGION)}/releases",
                               {"revision": regional_rev["id"], "fraction": 100})
            settled = settle_full_release(api, REGION, release["id"], keys)
            overview = api.call(api.line(REGION))
            require(overview["channel"]["stable_release"] == settled["id"], "地域线应记录自己的稳态发布")
            require(api.call(api.line(HQ))["channel"]["stable_release"] is None, "总部线不应被地域发布影响")

            # 记录地域稳态制品的原始字节与摘要（已应用端在无目标变化时正确返回 current）。
            idle = api.pull(REGION, MODERN, keys[MODERN])
            require(idle["kind"] == "idle" and idle["release"] == settled["id"],
                    "已应用端在稳态下应停在当前发布")
            historical = api.call(f"{api.line(REGION)}/subscribers/{MODERN}")["offers"]
            applied = next(item for item in historical if item["state"] == "applied")
            original_sha = {node: None for node in (LEGACY, MODERN)}
            original_sha[MODERN] = applied["sha256"]
            legacy_offer = next(
                item for item in api.call(f"{api.line(REGION)}/subscribers/{LEGACY}")["offers"]
                if item["state"] == "applied")
            original_sha[LEGACY] = legacy_offer["sha256"]

            # 8) 总部升级到 r2：改基底 + 新增总部叠层，并封存。地域已封存版本内容不变。
            hq2_base = dict(HQ_BASE, inflight=96, burst=48)
            hq2_layers = HQ_LAYERS + [
                {"id": "west-flush", "priority": 30, "when": {"site": "west"}, "patch": {"flush_ms": 16000}},
            ]
            hq_r2 = api.seal(HQ, api.call(
                f"{api.line(HQ)}/revisions", {"title": "总部 r2", "base": hq2_base, "layers": hq2_layers}))
            require(hq_r2["id"] != hq_r1["id"], "总部应产生新一代封存版")
            still = api.call(f"{api.line(REGION)}/revisions/{regional_rev['id']}")
            require(still["signature"] == regional_rev["signature"] and still["base"] == HQ_BASE,
                    "总部升级不得改写已封存的地域版本")

            # 9) 先前地域发布的制品仍能按原内容重新领到：新端走地域稳态，字节摘要与历史制品一致。
            new_key = api.call(f"{api.line(REGION)}/subscribers",
                               {"node": "west-fresh", "wire": 2, "tags": {"site": "west"}})["key"]
            fresh_offer = api.pull(REGION, "west-fresh", new_key)
            require(fresh_offer["revision"] == regional_rev["id"], "新端应领到既有地域稳态版本")
            fresh_bytes = payload_bytes(fresh_offer)
            require(fresh_offer["sha256"] == original_sha[MODERN],
                    "总部升级后重领的地域制品摘要必须与历史制品一致")
            # 代际 1 新端同样应领到与历史代际 1 制品逐字节相同的内容。
            legacy_key = api.call(f"{api.line(REGION)}/subscribers",
                                  {"node": "west-fresh-legacy", "wire": 1, "tags": {"site": "west"}})["key"]
            fresh_legacy = api.pull(REGION, "west-fresh-legacy", legacy_key)
            require(payload_bytes(fresh_legacy) and fresh_legacy["sha256"] == original_sha[LEGACY],
                    "代际 1 重领制品也应与原内容一致")
            require(json.loads(fresh_bytes.decode("utf-8"))["sampling"] == 40, "重领内容仍以地域覆盖为准")

            # 已应用过的旧端重拉仍指向同一地域发布。
            idle = api.pull(REGION, MODERN, keys[MODERN])
            require(idle["kind"] == "idle" and idle["release"] == settled["id"], "已应用端应停在原地域稳态")

            # 10) 从新总部版 r2 再派生：地域覆盖被保留，且同字段仍以地域为准，并带上总部新叠层。
            next_fork = api.call(f"{api.line(REGION)}/lineage/fork",
                                 {"title": "西区派生 r2", "upstream_revision": hq_r2["id"]})
            next_preview = api.call(f"{api.line(REGION)}/revisions/{next_fork['id']}/preview?node={MODERN}")
            require(next_preview["effective"]["sampling"] == 40, "再派生时地域同字段覆盖仍优先")
            require(next_preview["effective"]["inflight"] == 96, "新总部基底改动应进入新派生稿")
            require(next_preview["effective"]["flush_ms"] == 16000, "总部新增叠层应进入新派生稿")
            require(next_preview["effective"]["compression"] == "off", "地域 null 覆盖应继续删除压缩")
            require(next_fork["upstream_revision"] == hq_r2["id"], "新稿应指向总部 r2")

    print("lineage: 通过")


if __name__ == "__main__":
    main()
