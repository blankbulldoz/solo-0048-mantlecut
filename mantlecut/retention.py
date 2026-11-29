"""主站稳态保留包：把已切稳的一版冻结为备站紧急路径可用的制品目录。

保留包只包含 *已切稳* 的发布事实和按端重合成的确定字节，不含草稿或在途试发。
整包内容做确定序列化并绑定 SHA-256，备站与回主复核都以该摘要为准。
"""

import base64

from . import channels, revisions, subscribers, wire
from .documents import canonical
from .errors import Rejected, conflict, missing

BUNDLE_KIND = "mantlecut-standby-bundle"
BUNDLE_VERSION = 1


def export_bundle(db, now):
    channel = channels.list_channels(db)
    if len(channel) != 1:
        raise Rejected("bundle_requires_single_line", "稳态保留包当前仅支持单配置线实例")
    slug = channel[0]["slug"]
    stable_id = channels.get(db, slug)["stable_release"]
    if stable_id is None:
        raise conflict("no_stable_release", "尚无切稳版本，无法生成稳态保留包")
    release = db.execute("SELECT * FROM releases WHERE id = ?", (stable_id,)).fetchone()
    revision = revisions.get(db, slug, release["revision"])
    nodes = []
    for subscriber in subscribers.list_subscribers(db, slug):
        _, _, payload = wire.compile_for(
            revision["base"], revision["layers"], subscriber["tags"], subscriber["wire"],
        )
        nodes.append({
            "node": subscriber["node"],
            "wire": subscriber["wire"],
            "tags": subscriber["tags"],
            "key_sha256": db.execute(
                "SELECT key_sha256 FROM subscribers WHERE slug = ? AND node = ?",
                (slug, subscriber["node"]),
            ).fetchone()["key_sha256"],
            "artifact": {**wire.pack(payload), "body_b64": base64.b64encode(payload).decode("ascii")},
        })
    nodes.sort(key=lambda item: item["node"])
    body = {
        "kind": BUNDLE_KIND,
        "bundle_version": BUNDLE_VERSION,
        "slug": slug,
        "exported_ms": now,
        "stable_release": stable_id,
        "revision": revision["id"],
        "revision_signature": revision["signature"],
        "nodes": nodes,
    }
    return {**body, "bundle_sha256": wire.digest(canonical(body).encode("utf-8"))}


def _require(condition, code, message):
    if not condition:
        raise Rejected(code, message)


def _artifact(entry):
    artifact = entry.get("artifact")
    _require(isinstance(artifact, dict), "invalid_bundle", "保留包缺少按端制品")
    raw = base64.b64decode(artifact.get("body_b64", ""), validate=True)
    _require(
        artifact.get("sha256") == wire.digest(raw),
        "bundle_digest_mismatch", "保留包制品摘要与字节不一致",
    )
    return raw, artifact["sha256"]


def load_bundle(bundle):
    _require(isinstance(bundle, dict), "invalid_bundle", "保留包必须是 JSON 对象")
    declared = bundle.get("bundle_sha256")
    _require(isinstance(declared, str), "invalid_bundle", "保留包缺少整包摘要")
    body = {key: value for key, value in bundle.items() if key != "bundle_sha256"}
    _require(
        wire.digest(canonical(body).encode("utf-8")) == declared,
        "bundle_digest_mismatch", "保留包整包摘要不一致，制品已被改动",
    )
    _require(bundle.get("kind") == BUNDLE_KIND, "invalid_bundle", "不是层签稳态保留包")
    _require(bundle.get("bundle_version") == BUNDLE_VERSION, "invalid_bundle", "保留包版本不受支持")
    _require(isinstance(bundle.get("slug"), str) and bundle["slug"], "invalid_bundle", "保留包缺少配置线")
    _require(isinstance(bundle.get("nodes"), list) and bundle["nodes"], "invalid_bundle", "保留包缺少订阅端")
    nodes = {}
    for entry in bundle["nodes"]:
        _require(isinstance(entry, dict) and isinstance(entry.get("node"), str), "invalid_bundle", "保留端端条目非法")
        node = entry["node"]
        _require(node not in nodes, "invalid_bundle", f"保留包中订阅端 {node} 重复")
        raw, fingerprint = _artifact(entry)
        _require(isinstance(entry.get("key_sha256"), str), "invalid_bundle", "保留包缺少端凭据摘要")
        nodes[node] = {
            "wire": entry["wire"], "tags": entry["tags"], "key_sha256": entry["key_sha256"],
            "payload": raw, "sha256": fingerprint,
        }
    return {
        "slug": bundle["slug"], "exported_ms": bundle["exported_ms"],
        "stable_release": bundle["stable_release"], "revision": bundle["revision"],
        "revision_signature": bundle["revision_signature"], "bundle_sha256": declared, "nodes": nodes,
    }


def require_node(bundle, slug, node):
    if bundle["slug"] != slug or node not in bundle["nodes"]:
        raise missing("备站保留的订阅端")
    return bundle["nodes"][node]
