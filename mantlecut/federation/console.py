"""联合审阅聚合。

所有函数都是只读的：对实例只发 GET，对本地缓存只做读和“追加新鲜应答”。
聚合结果逐实例独立，绝不把同名站点标签或同名版本跨实例归并。
"""

from . import client
from .evidence import FRESH, STALE, UNVERIFIED, EvidenceCache, classify, status_body


def _index_entry(revision):
    return {
        "id": revision["id"], "title": revision["title"], "generation": revision["generation"],
        "source_id": revision.get("source_id"), "signature": revision["signature"],
        "sealed_ms": revision.get("sealed_ms"),
    }


def _entry_from_snapshot(snapshot):
    entry = dict(snapshot["payload"])
    entry["snapshot_fetched_ms"] = snapshot["fetched_ms"]
    return entry


def review_index(instances, cache, now_ms):
    """每个实例的配置线概览与版本清单，附三态证据标记。"""
    results, summary = [], {FRESH: 0, STALE: 0, UNVERIFIED: 0}
    for instance in instances:
        snapshot = cache.load(instance, "overview", "current")
        error = None
        overview = None
        try:
            overview = client.get_overview(instance)
            cache.store(instance, "overview", "current", overview, now_ms)
        except client.InstanceError as exc:
            error = exc
        state = classify(error, snapshot)
        summary[state] += 1
        if state == FRESH:
            evidence = status_body(FRESH, fetched_ms=now_ms)
            channel = overview["channel"]
            revisions = [_index_entry(item) for item in overview["revisions"]]
            subscribers = overview["subscribers"]
            releases = overview["releases"]
        else:
            evidence = status_body(
                state,
                detail=str(error) if error else "没有可用快照",
                fetched_ms=snapshot["fetched_ms"] if snapshot else None,
            )
            if snapshot is None:
                channel, revisions, subscribers, releases = None, [], [], []
            else:
                payload = snapshot["payload"]
                channel = payload["channel"]
                revisions = [_entry_from_snapshot(cache.load(instance, "revision", item["id"]) or
                                                  {"payload": item, "fetched_ms": snapshot["fetched_ms"]})
                             for item in payload["revisions"]]
                subscribers, releases = payload["subscribers"], payload["releases"]
        results.append({
            "instance": instance.as_dict(), "evidence": evidence,
            "channel": channel, "revisions": revisions,
            "subscribers": subscribers, "releases": releases,
        })
    return {"instances": results, "summary": summary, "generated_ms": now_ms}


def _revision_lookup(instance, revision_id, cache, now_ms):
    """返回 (版本应答或 None, 三态证据 dict, 在线错误)。"""
    snapshot = cache.load(instance, "revision", revision_id)
    try:
        revision = client.get_revision(instance, revision_id)
    except client.InstanceError as exc:
        state = classify(exc, snapshot)
        return (snapshot["payload"] if snapshot else None,
                status_body(state, detail=str(exc),
                            fetched_ms=snapshot["fetched_ms"] if snapshot else None), exc)
    cache.store(instance, "revision", revision_id, revision, now_ms)
    return revision, status_body(FRESH, fetched_ms=now_ms), None


def _online_or_snapshot(instance, kind, object_id, cache, now_ms, fetcher):
    """统一的在线取数 / 快照降级 / 无证据三态流程。

    返回 (应答或 None, 三态证据 dict)。在线 404 且无快照时归为没有证据，
    与离线（连接失败）走同一分类但 detail 保留各自成因。
    """
    snapshot = cache.load(instance, kind, object_id)
    try:
        payload = fetcher()
    except client.InstanceError as exc:
        state = classify(exc, snapshot)
        return (snapshot["payload"] if snapshot else None,
                status_body(state, detail=str(exc),
                            fetched_ms=snapshot["fetched_ms"] if snapshot else None))
    cache.store(instance, kind, object_id, payload, now_ms)
    return payload, status_body(FRESH, fetched_ms=now_ms)


def review_revision(instances, revision_id, cache, now_ms):
    """选中一个具体版本号，逐实例给出该版本的证据。"""
    results = []
    for instance in instances:
        revision, evidence, error = _revision_lookup(instance, revision_id, cache, now_ms)
        item = {"instance": instance.as_dict(), "evidence": evidence, "revision": None,
                "origin_url": instance.origin_url("revisions", str(revision_id))}
        # 在线但明确没有该版本（HTTP 404）属于“没有证据”，而不是离线降级。
        if error is not None and getattr(error, "status", None) == 404:
            item["evidence"] = status_body(UNVERIFIED, detail=str(error))
        if revision is not None:
            item["revision"] = {key: revision[key] for key in
                                ("id", "title", "generation", "source_id", "signature", "sealed_ms",
                                 "base", "layers")}
        results.append(item)
    return {"revision_id": revision_id, "instances": results, "generated_ms": now_ms}


def trace_sample(instances, revision_id, node, cache, now_ms):
    """沿原环境查证版本如何给某个样本端拼出有效配置。

    预览应答直接来自被审实例的 ``revisions/<id>/preview``，因此命中叠层
    顺序、有效值和协议制品都是原环境的算法产物，联合台不自行重算。
    """
    results = []
    for instance in instances:
        revision, revision_evidence, revision_error = _revision_lookup(
            instance, revision_id, cache, now_ms)
        item = {
            "instance": instance.as_dict(), "node": node,
            "revision_evidence": revision_evidence, "revision": None,
            "subscriber": None, "subscriber_evidence": None,
            "preview": None, "preview_evidence": None,
            "origin_url": instance.origin_url("revisions", str(revision_id)),
        }
        if revision is not None:
            item["revision"] = {key: revision[key] for key in
                                ("id", "title", "signature", "base", "layers")}
        # 订阅端登记信息（站点标签在两个实例不代表同一组代理，逐实例取证）。
        subscriber, sub_evidence = _online_or_snapshot(
            instance, "subscriber", node, cache, now_ms,
            lambda: client.get_subscriber(instance, node))
        item["subscriber"], item["subscriber_evidence"] = subscriber, sub_evidence
        # 原环境逐端合成结果（命中顺序、有效值、协议制品均由原环境算出）。
        preview, preview_evidence = _online_or_snapshot(
            instance, "preview", f"{revision_id}/{node}", cache, now_ms,
            lambda: client.get_preview(instance, revision_id, node))
        item["preview"], item["preview_evidence"] = preview, preview_evidence
        results.append(item)
    return {"revision_id": revision_id, "node": node, "instances": results, "generated_ms": now_ms}
