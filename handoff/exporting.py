"""把演示实例的 SQLite 状态导出为交接包内的平台侧证据。

导出是只读逻辑：先把在线状态库用 SQLite backup API 复制成一致性快照，
再从快照读取全部仓库记录、事件与制品字节，写成 JSONL/JSON/二进制。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import common as C


def snapshot_database(src_path: Path, dst_path: Path) -> Path:
    """用 backup API 生成一致性快照（含已提交的 WAL 内容）。"""
    src_path, dst_path = Path(src_path), Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    # 源库以普通连接打开（WAL 下只读连接在某些环境无法挂 shm）；backup 得到一致快照。
    src = sqlite3.connect(src_path)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
            # 快照做成独立的 DELETE 日志模式库：检查点并切换 journal mode，
            # 去掉 -wal/-shm 伴生文件，使交接包里的 .sqlite3 单文件即可打开。
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(dst_path) + suffix)
        try:
            sidecar.unlink(missing_ok=True)
        except OSError:
            pass
    return dst_path


def _rows(db: sqlite3.Connection, sql: str, params=()):
    db.row_factory = sqlite3.Row
    return [dict(r) for r in db.execute(sql, params).fetchall()]


def export_platform(db_path: Path, platform_dir: Path, *,
                    export_name: str = C.PLATFORM_EXPORT) -> dict:
    """从状态库（通常是快照）导出平台仓库服务记录与制品字节。"""
    db_path, platform_dir = Path(db_path), Path(platform_dir)
    pkg_dir = platform_dir / C.PLATFORM_PACKAGES
    pkg_dir.mkdir(parents=True, exist_ok=True)

    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        channels = _rows(db, "SELECT * FROM channels ORDER BY slug")
        revisions = []
        for row in _rows(db, "SELECT * FROM revisions ORDER BY id"):
            row["base"] = json.loads(row["base"])
            row["layers"] = json.loads(row["layers"])
            revisions.append(row)
        subscribers = _rows(db, "SELECT * FROM subscribers ORDER BY node")
        releases = _rows(db, "SELECT * FROM releases ORDER BY id")
        seats = _rows(db, "SELECT * FROM seats ORDER BY release, rank")
        receipts = _rows(db, "SELECT * FROM receipts ORDER BY seq")
        events = _rows(db, "SELECT * FROM events ORDER BY id")
        for ev in events:
            ev["detail"] = json.loads(ev["detail"])

        offers = []
        sums = []
        for row in _rows(db, "SELECT * FROM offers ORDER BY seq"):
            payload = bytes(row.pop("payload"))
            seq = row["seq"]
            bin_name = f"offer-{seq:04d}.bin"
            (pkg_dir / bin_name).write_bytes(payload)
            digest = C.sha256_bytes(payload)
            if digest != row["sha256"]:
                raise RuntimeError(f"领取件 {seq} 字节摘要与库内 sha256 不一致")
            sums.append(f"{digest}  {bin_name}")
            receipt = next((r for r in receipts if r["seq"] == seq), None)
            offers.append({
                **row,
                "payload_file": f"{C.PLATFORM_PACKAGES}/{bin_name}",
                "payload_bytes": len(payload),
                "payload_sha256_recomputed": digest,
                "receipt": receipt,
            })
    finally:
        db.close()

    (pkg_dir / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    C.write_jsonl(platform_dir / C.PLATFORM_EVENTS, events)

    export = {
        "evidence_kind": "platform-warehouse-export",
        "schema": C.SCHEMA_VERSION,
        "round": C.ROUND,
        "slug": C.SLUG,
        "exported_from": str(Path(db_path).name),
        "note": "平台仓库服务记录：领取(offers)、回执(receipts)、撤回(releases.stage=withdrawn)、"
                "持久审计事件(events.id 为持久事件序号)。密钥仅存 key_sha256。",
        "channels": channels,
        "revisions": revisions,
        "subscribers": subscribers,
        "releases": releases,
        "seats": seats,
        "offers": offers,
        "receipts": receipts,
        "events": events,
    }
    C.dump_json(platform_dir / export_name, export)
    return export


def logical_counts(db_path: Path) -> dict:
    """供校验：直接打开 SQLite 统计各表行数。"""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("channels", "revisions", "subscribers", "releases",
                          "seats", "offers", "receipts", "events")}
    finally:
        db.close()
