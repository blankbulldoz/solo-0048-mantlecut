"""封存配置包、双方约定的核对协议和可重试的导入。"""

import base64
import binascii
import json
import re

from . import channels, events, provenance, revisions, rules, selectors, subscribers, wire
from .contract import fields as valid_fields
from .documents import canonical
from .errors import Rejected, conflict, missing
from .inputs import identifier, integer, labels, short_text

FORMAT = "mantlecut.sealed-bundle"
FORMAT_VERSION = 1
PROTOCOLS = (1, 2)
BUNDLE_KEYS = {"format", "format_version", "instance", "channel", "revision", "digest", "base", "layers", "samples"}
LAYER_KEYS = {"id", "priority", "when", "patch", "origin"}
SAMPLE_KEYS = {"tags", "protocol", "matched", "effective", "bytes_b64", "sha256", "preflight"}
MAX_SAMPLES = 400


def _exact(value, keys, label):
    if not isinstance(value, dict) or set(value) != keys:
        extra = sorted(set(value) - keys) if isinstance(value, dict) else []
        absent = sorted(keys - set(value)) if isinstance(value, dict) else []
        detail = "、".join(([f"未知 {key}" for key in extra] + [f"缺少 {key}" for key in absent])) or "必须是对象"
        raise Rejected("invalid_bundle", f"{label}：{detail}")
    return value


def _digest(value, label):
    if not isinstance(value, str) or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        raise Rejected("invalid_bundle", f"{label}应为 64 位小写十六进制摘要")
    return value


def read(bundle):
    """严格读取配置包结构，返回待核对的规范化文档。"""
    bundle = _exact(bundle, BUNDLE_KEYS, "配置包")
    if bundle["format"] != FORMAT or type(bundle["format_version"]) is not int or bundle["format_version"] != FORMAT_VERSION:
        raise Rejected("unsupported_bundle", "配置包格式或版本不受支持")
    instance = bundle["instance"]
    if instance is not None:
        instance = short_text(instance, "来源实例", 80)
    channel = _exact(bundle["channel"], {"slug", "title"}, "配置线")
    revision = _exact(bundle["revision"], {"source_id", "title", "digest", "sealed_ms"}, "版本")
    document = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "instance": instance,
        "channel": {"slug": identifier(channel["slug"], "配置线 ID"), "title": short_text(channel["title"], "配置线名称", 60)},
        "revision": {
            "source_id": integer(revision["source_id"], 1, 2**63 - 1, "来源版本"),
            "title": short_text(revision["title"], "版本标题", 80),
            "digest": _digest(revision["digest"], "来源版本摘要"),
            "sealed_ms": integer(revision["sealed_ms"], 0, 2**63 - 1, "封存时间"),
        },
        "digest": _digest(bundle["digest"], "内容摘要"),
    }
    base = valid_fields(bundle["base"])
    if not isinstance(bundle["layers"], list):
        raise Rejected("invalid_bundle", "layers 应为 JSON 数组")
    raw_layers, origins = [], {}
    for item in bundle["layers"]:
        item = _exact(item, LAYER_KEYS, "叠层")
        raw_layers.append({key: item[key] for key in ("id", "priority", "when", "patch")})
        origin = provenance.validate(item["origin"])
        if origin["layer"] != item["id"]:
            raise Rejected("invalid_origin", "叠层来源的 layer 应与叠层 ID 一致")
        origins[item["id"]] = origin
    layers = selectors.normalize_layers(raw_layers, valid_fields)
    if {layer["id"] for layer in layers} != set(origins):
        raise Rejected("invalid_bundle", "每个叠层都应带一条来源")
    if not isinstance(bundle["samples"], list) or len(bundle["samples"]) > MAX_SAMPLES:
        raise Rejected("invalid_bundle", f"samples 应是最多 {MAX_SAMPLES} 条的 JSON 数组")
    samples = []
    for item in bundle["samples"]:
        item = _exact(item, SAMPLE_KEYS, "协议样本")
        if item["protocol"] not in PROTOCOLS:
            raise Rejected("invalid_sample", "协议样本只约定代际 1 或 2")
        if not isinstance(item["matched"], list) or len(item["matched"]) > 64:
            raise Rejected("invalid_sample", "样本命中清单应为叠层 ID 数组")
        sample = {"tags": labels(item["tags"]), "protocol": item["protocol"],
                  "matched": [identifier(name, "样本命中叠层") for name in item["matched"]],
                  "preflight": short_text(item["preflight"], "样本预检", 40)}
        if sample["preflight"] == "ready":
            sample["effective"] = valid_fields(item["effective"])
            sample["sha256"] = _digest(item["sha256"], "样本摘要")
            if not isinstance(item["bytes_b64"], str) or len(item["bytes_b64"]) > 8192:
                raise Rejected("invalid_sample", "样本字节应以 Base64 字符串提供")
            sample["bytes_b64"] = item["bytes_b64"]
        elif item["effective"] is not None or item["bytes_b64"] is not None or item["sha256"] is not None:
            raise Rejected("invalid_sample", "不可表达的样本不应携带规范值或字节")
        else:
            sample.update(effective=None, bytes_b64=None, sha256=None)
        samples.append(sample)
    document.update(base=base, layers=layers, origins=origins, samples=samples)
    return document


def compile_sample(base, layers, tags, protocol):
    try:
        value, matched = rules.resolve(base, layers, tags)
    except Rejected as exc:
        return {"tags": dict(tags), "protocol": protocol, "matched": [], "effective": None,
                "bytes_b64": None, "sha256": None, "preflight": exc.code}
    try:
        payload = wire.encode(value, protocol)
    except Rejected as exc:
        return {"tags": dict(tags), "protocol": protocol, "matched": matched, "effective": None,
                "bytes_b64": None, "sha256": None, "preflight": exc.code}
    packed = wire.pack(payload)
    return {"tags": dict(tags), "protocol": protocol, "matched": matched, "effective": value,
            "preflight": "ready", "bytes_b64": packed["body_b64"], "sha256": packed["sha256"]}


def environments(layers, subscribers=()):
    result, seen = [], set()
    candidates = [({}, 2)] + [(dict(layer["when"]), 2) for layer in layers]
    candidates += [(dict(subscriber["tags"]), subscriber["wire"]) for subscriber in subscribers]
    for tags, protocol in candidates:
        marker = (canonical(tags), protocol)
        if marker not in seen:
            seen.add(marker)
            result.append((tags, protocol))
    return result


def fingerprint(document):
    return wire.digest(canonical({"base": document["base"], "layers": document["layers"]}).encode("utf-8"))


def check(document):
    """核对内容摘要与双方约定的协议样本，返回逐项结果与失败原因。"""
    failures, compared = [], []
    computed = fingerprint(document)
    if computed != document["digest"]:
        failures.append({"check": "content_digest", "expected": document["digest"], "actual": computed})
    if document["revision"]["digest"] != document["digest"]:
        failures.append({"check": "revision_digest", "expected": document["revision"]["digest"], "actual": document["digest"]})
    for sample in document["samples"]:
        outcome = compile_sample(document["base"], document["layers"], sample["tags"], sample["protocol"])
        entry = {"tags": sample["tags"], "protocol": sample["protocol"], "expected_sha256": sample["sha256"],
                 "actual_sha256": outcome["sha256"], "matched": outcome["matched"], "ok": True}
        if outcome["preflight"] != sample["preflight"]:
            entry.update(ok=False, error="preflight_mismatch", expected_preflight=sample["preflight"],
                         actual_preflight=outcome["preflight"])
            failures.append(dict(entry, check="sample_preflight"))
        elif outcome["matched"] != sample["matched"]:
            entry.update(ok=False, error="matched_mismatch", expected_matched=sample["matched"])
            failures.append(dict(entry, check="sample_matched"))
        elif sample["preflight"] == "ready":
            try:
                raw = base64.b64decode(sample["bytes_b64"], validate=True)
            except (ValueError, binascii.Error):
                raw = None
            try:
                expected_bytes = wire.encode(sample["effective"], sample["protocol"])
            except Rejected:
                expected_bytes = None
            if raw is None or expected_bytes is None or wire.digest(raw) != sample["sha256"] or raw != expected_bytes:
                entry.update(ok=False, error="bytes_mismatch")
                failures.append(dict(entry, check="sample_bytes"))
            elif canonical(outcome["effective"]) != canonical(sample["effective"]):
                entry.update(ok=False, error="effective_mismatch")
                failures.append(dict(entry, check="sample_effective"))
        compared.append(entry)
    return {"digest": computed, "samples": compared, "failures": failures}


def _source(document):
    revision = document["revision"]
    return {"instance": document["instance"], "channel": document["channel"]["slug"],
            "revision": revision["source_id"], "title": revision["title"], "digest": revision["digest"]}


def _review(db, slug, document, exclude=None):
    return provenance.collisions(db, slug, document["layers"], document["origins"], document["instance"], exclude)


def export_bundle(db, slug, number, instance=None):
    revision = revisions.get(db, slug, number)
    if revision["signature"] is None:
        raise conflict("unsealed_revision", "只能导出已封存版本")
    line = channels.get(db, slug)
    origins = provenance.describe(db, slug, number, revision, instance)
    layers = [{"id": layer["id"], "priority": layer["priority"], "when": layer["when"], "patch": layer["patch"],
               "origin": origins[layer["id"]]} for layer in revision["layers"]]
    environments_ = environments(revision["layers"], subscribers.list_subscribers(db, slug))
    if len(environments_) > MAX_SAMPLES:
        raise conflict("samples_too_many", "约定样本超过单份配置包上限，请先精简标签组合")
    bundle = {
        "format": FORMAT, "format_version": FORMAT_VERSION, "instance": instance or None,
        "channel": {"slug": slug, "title": line["title"]},
        "revision": {"source_id": number, "title": revision["title"], "digest": revision["signature"],
                     "sealed_ms": revision["sealed_ms"]},
        "digest": provenance.fingerprint(revision),
        "base": revision["base"], "layers": layers,
        "samples": [compile_sample(revision["base"], revision["layers"], tags, protocol)
                    for tags, protocol in environments_],
    }
    return {"format": FORMAT, "format_version": FORMAT_VERSION, "bundle": bundle, "source": _source(bundle),
            "review": provenance.collisions(db, slug, revision["layers"], origins, instance),
            "samples": bundle["samples"]}


def verify(db, slug, bundle):
    channels.get(db, slug)
    document = read(bundle)
    if document["channel"]["slug"] != slug:
        raise Rejected("channel_mismatch", f"配置包属于配置线 {document['channel']['slug']}，不是 {slug}")
    outcome = check(document)
    return {
        "valid": not outcome["failures"], "bundle_digest": outcome["digest"], "source": _source(document),
        "prepared": {"channel": document["channel"]["slug"], "title": document["channel"]["title"],
                     "revision": document["revision"]["source_id"], "layers": len(document["layers"]),
                     "samples": len(document["samples"])},
        "checks": outcome["samples"], "failures": outcome["failures"], "review": _review(db, slug, document),
    }


KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}\Z")


def _key(value):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise Rejected("invalid_idempotency_key", "导入请求键使用字母、数字、点、下划线或连字符，最长 120 字符")
    return value


def _candidate(db, slug, number):
    revision = revisions.get(db, slug, number)
    return {"id": number, "title": revision["title"], "generation": revision["generation"],
            "source_id": revision["source_id"], "sealed": revision["signature"] is not None,
            "signature": revision["signature"], "layers": [
                {"id": layer["id"], "priority": layer["priority"], "when": layer["when"], "patch": layer["patch"],
                 "origin": revision["origins"][layer["id"]]} for layer in revision["layers"]]}


def _result(db, slug, key, number, replayed):
    row = db.execute("SELECT * FROM imports WHERE slug = ? AND idempotency_key = ?", (slug, key)).fetchone()
    candidate = _candidate(db, slug, number)
    document = json.loads(row["payload"])
    return {
        "idempotency_key": key, "replayed": replayed, "candidate": candidate,
        "source": {"instance": row["source_instance"], "channel": row["source_channel"],
                   "revision": row["source_revision"], "digest": row["digest"]},
        "created_ms": row["created_ms"], "review": _review(db, slug, document, exclude=number),
        "preflight": revisions.preflight(db, revisions.get(db, slug, number)),
    }


def import_bundle(db, now, slug, idempotency_key, bundle):
    channels.get(db, slug)
    key = _key(idempotency_key)
    submitted = wire.digest(canonical(bundle).encode("utf-8"))
    existing = db.execute("SELECT * FROM imports WHERE slug = ? AND idempotency_key = ?", (slug, key)).fetchone()
    if existing is not None:
        if existing["digest"] != submitted:
            raise conflict("import_key_reused", "该导入请求键已绑定另一份配置包")
        return _result(db, slug, key, existing["revision"], True)
    document = read(bundle)
    if document["channel"]["slug"] != slug:
        raise Rejected("channel_mismatch", f"配置包属于配置线 {document['channel']['slug']}，不是 {slug}")
    outcome = check(document)
    if outcome["failures"]:
        first = outcome["failures"][0]
        raise Rejected("bundle_mismatch", f"配置包核对失败（{first['check']}）")
    revision = revisions.create(db, now, slug, document["revision"]["title"], document["base"],
                                document["layers"], origins=document["origins"])
    revision_number = revision["id"]
    db.execute(
        "INSERT INTO imports(slug, idempotency_key, digest, source_channel, source_revision, source_instance,"
        " payload, revision, created_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (slug, key, submitted, document["channel"]["slug"], document["revision"]["source_id"],
         document["instance"], canonical(document), revision_number, now),
    )
    events.record(db, slug, now, "bundle_imported", revision=revision_number, idempotency_key=key,
                  source_channel=document["channel"]["slug"], source_revision=document["revision"]["source_id"],
                  digest=document["digest"])
    return _result(db, slug, key, revision_number, False)


def get_import(db, slug, key):
    channels.get(db, slug)
    row = db.execute("SELECT * FROM imports WHERE slug = ? AND idempotency_key = ?", (slug, _key(key))).fetchone()
    if row is None:
        raise missing("导入记录")
    return _result(db, slug, row["idempotency_key"], row["revision"], True)


def list_imports(db, slug):
    channels.get(db, slug)
    rows = db.execute(
        "SELECT idempotency_key, revision, source_channel, source_revision, source_instance, digest, created_ms"
        " FROM imports WHERE slug = ? ORDER BY created_ms DESC, idempotency_key", (slug,),
    ).fetchall()
    return [dict(row) for row in rows]
