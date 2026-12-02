"""SQLite 一致性备份工具（在线热备）。

只依赖 Python 3.11 标准库，适用于 Mantlecut 的 WAL 状态库，也可用于任意
SQLite 数据库文件。

两种用法：

1. 命令行，对正在运行的实例做热备并产出含校验摘要的清单：

       python3 -m drills.sqlite_backup /path/state.sqlite3 /backup/state.bak \
           --label rp-2026-12-02 --manifest /backup/manifest.json

2. 作为库函数 :func:`consistent_backup`，被备份恢复演练
   ``python3 -m drills.backup_recovery`` 调用。

为什么不用文件拷贝：状态库运行在 WAL 模式（``PRAGMA journal_mode=WAL``），
最近提交可能还停留在 ``-wal`` 文件里，直接复制 ``.sqlite3`` 主文件会得到
旧页甚至损坏的库。这里使用 SQLite 在线备份接口（``Connection.backup``），
它以数据库页为单位把源库的一致性快照写入目标库，源库可以继续接受读写；
备份完成后再对目标库执行 ``PRAGMA integrity_check``，并记录 sha256 与
应用侧恢复点判据，供恢复时逐项核对。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _connect(path: Path) -> sqlite3.Connection:
    # 以普通读写 URI 连接，SQLite 会自动重放 WAL；超时与服务侧保持一致。
    return sqlite3.connect(str(path), timeout=8, isolation_level=None)


def consistent_backup(
    source: Path,
    destination: Path,
    *,
    label: str | None = None,
    pages: int = 128,
) -> dict:
    """把 ``source`` 的一致性在线快照写入 ``destination``。

    返回备份清单（dict）。备份期间源实例无需停服；``pages`` 控制每轮复制的
    数据库页数，SQLite 在线备份接口会在轮间自动释放源库上的读锁，写入繁忙
    的实例也能持续推进。
    """
    source = Path(source)
    destination = Path(destination)
    if not source.exists():
        raise FileNotFoundError(f"源状态库不存在：{source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # 目标必须是一个全新的文件，避免把旧内容与新快照混合。
    if destination.exists():
        raise FileExistsError(f"备份目标已存在，请先更换路径：{destination}")

    started = time.time()
    source_db = _connect(source)
    backup_db = sqlite3.connect(str(destination), timeout=8, isolation_level=None)
    page_count = 0
    steps = 0
    try:
        # Connection.backup 内部按 pages 分批复制，每批之间按 sleep 释放源库读锁；
        # 若备份期间源库写入使已复制页失效，SQLite 会自动重放，整库一致性快照
        # 在这一次调用内完成。progress 每完成一批回调一次（参数随版本为
        # remaining,total 或 status,remaining,total，统一用可变参数接收）。
        def progress(*_args):
            nonlocal steps
            steps += 1

        source_db.backup(backup_db, pages=pages, progress=progress, sleep=0.05)
        page_count = backup_db.execute("PRAGMA page_count").fetchone()[0]
        integrity = backup_db.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"备份完整性检查失败：{integrity}")
        journal = backup_db.execute("PRAGMA journal_mode").fetchone()[0]
        application_id = backup_db.execute("PRAGMA application_id").fetchone()[0]
        user_version = backup_db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        backup_db.close()
        source_db.close()

    finished = time.time()
    size = destination.stat().st_size
    manifest = {
        "label": label or f"backup-{int(started * 1000)}",
        "tool": "drills.sqlite_backup",
        "method": "sqlite-online-backup-api",
        "source": str(source),
        "destination": str(destination),
        "created_utc": datetime.fromtimestamp(finished, tz=timezone.utc).isoformat(),
        "duration_ms": round((finished - started) * 1000, 3),
        "sqlite_version": sqlite3.sqlite_version,
        "page_count": page_count,
        "backup_steps": steps,
        "journal_mode": journal,
        "application_id": application_id,
        "user_version": user_version,
        "bytes": size,
        "sha256": _sha256_file(destination),
        "integrity_check": integrity,
    }
    return manifest


def write_manifest(manifest: dict, manifest_path: Path) -> None:
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def verify_backup(destination: Path, expected_sha256: str) -> dict:
    """恢复前核对备份文件摘要与完整性，返回检查结果。"""
    destination = Path(destination)
    actual = _sha256_file(destination)
    result = {
        "destination": str(destination),
        "expected_sha256": expected_sha256,
        "actual_sha256": actual,
        "sha256_match": actual == expected_sha256,
    }
    if not result["sha256_match"]:
        result["integrity_check"] = "skipped"
        return result
    db = sqlite3.connect(str(destination), timeout=8, isolation_level=None)
    try:
        result["integrity_check"] = db.execute("PRAGMA integrity_check").fetchone()[0]
        result["page_count"] = db.execute("PRAGMA page_count").fetchone()[0]
        result["user_version"] = db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        db.close()
    result["ok"] = result["sha256_match"] and result["integrity_check"] == "ok"
    return result


def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="在线状态库路径，如 .mantlecut/state.sqlite3")
    parser.add_argument("destination", type=Path, help="备份输出路径（必须不存在）")
    parser.add_argument("--label", help="备份标签，写入清单")
    parser.add_argument("--manifest", type=Path, help="把备份清单写入该 JSON 文件")
    args = parser.parse_args()
    manifest = consistent_backup(args.source, args.destination, label=args.label)
    if args.manifest:
        write_manifest(manifest, args.manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    _main()
