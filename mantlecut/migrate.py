"""状态库迁移：把版本 1 的 SQLite 库升级为 STRICT 表布局并校验 JSON 列。

用法：
    python3 -m mantlecut.migrate --state .mantlecut/state.sqlite3
    python3 -m mantlecut.migrate --state live.sqlite3 --out rebuilt.sqlite3
    python3 -m mantlecut.migrate --state state.sqlite3 --check

写入方式只通过 SQLite 一致性备份 API 复制源库（不复制仍在写入的 WAL 旁文件），
然后在副本上执行一次与 ``Storage`` 启动时相同的迁移，校验逐表行摘要与外键后，
用 ``os.replace`` 原子替换目标；失败时临时副本会被清理，目标保持原样。
``--check`` 不修改状态库内容（读取 WAL 库时 SQLite 可能新建空的 ``-shm`` 旁文件），
只报告版本、STRICT 标记与外键结果。

回退切点：
    原地迁移先把状态库一致备份为 ``<state>.v1-snapshot``，再把它复制成
    ``<state>.v1-backup``；两份都已存在时拒绝继续，从不覆盖既有切点。回退时先停
    服务，把任一份复制回状态路径即可（回退是不是“切回版本 1”由 ``--check`` 报告
    的版本决定）。``Storage`` 启动时看到 ``user_version = 1`` 会重新执行同一迁移，
    因此迁移、回退、再迁移都是可重复且幂等的。
"""

import argparse
import hashlib
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from . import storage

SIDECARS = ("-wal", "-shm", "-journal")
SNAPSHOT_SUFFIX = ".v1-snapshot"
BACKUP_SUFFIX = ".v1-backup"


def _remove_sidecars(path: Path):
    for suffix in SIDECARS:
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            sidecar.unlink()


def _read(path: Path):
    """Open a database for reading without leaving new WAL sidecars behind.

    ``mode=ro`` connections cannot run the normal WAL cleanup on close and can
    leave empty ``-wal``/``-shm`` files, which would then look like "in use".
    """
    return sqlite3.connect(path)


def _clean_copy(source: Path, destination: Path):
    """Consistent copy of a (possibly live) database, without copying its WAL sidecars."""
    if destination.exists():
        raise RuntimeError(f"拒绝覆盖已有文件：{destination}")
    src = _read(source)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    _remove_sidecars(destination)


def _version(path: Path) -> int:
    db = _read(path)
    try:
        return db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        db.close()


def fingerprint(path: Path) -> dict:
    """Schema text, STRICT markers and per-table row digests, fully checked."""
    db = _read(path)
    try:
        db.row_factory = sqlite3.Row
        tables = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        report = {
            "user_version": db.execute("PRAGMA user_version").fetchone()[0],
            "integrity": db.execute("PRAGMA integrity_check").fetchone()[0],
            "foreign_key_violations": [tuple(row) for row in db.execute("PRAGMA foreign_key_check")],
            "strict": {name: bool(next(r for r in db.execute("PRAGMA table_list") if r[1] == name)[5]) for name in tables},
            "schema": {name: db.execute("SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)).fetchone()[0] for name in tables},
            "columns": {name: [
                (row[1], str(row[2]).upper(), row[3], row[4] != 0)
                for row in db.execute(f'PRAGMA table_info("{name}")')
            ] for name in tables},
            "indexes": sorted(
                (row[0], row[1], db.execute("SELECT sql FROM sqlite_schema WHERE name = ?", (row[0],)).fetchone()[0])
                for row in db.execute("SELECT name, tbl_name FROM sqlite_schema WHERE type = 'index' AND name NOT LIKE 'sqlite_%'")
            ),
            "rows": {},
        }
        for name in tables:
            digest = hashlib.sha256()
            count = 0
            for row in db.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
                digest.update(repr(tuple(row)).encode("utf-8"))
                digest.update(b"\n")
                count += 1
            report["rows"][name] = {"count": count, "sha256": digest.hexdigest()}
        return report
    finally:
        db.close()


def _only_not_null_tightened(source, rebuilt) -> bool:
    """True when the rebuild only spelled out NOT NULL that a primary key already implied.

    v1 declared single-column primary keys before the main-key clause and a few
    columns with an older ``INTEGER PRIMARY KEY`` spelling, so SQLite reported
    ``notnull = 0`` there; the v2 DDL states NOT NULL explicitly. Composite
    primary-key columns were already reported NOT NULL in v1. Names, declared
    types, positions and primary-key membership must be identical.
    """
    if len(source) != len(rebuilt):
        return False
    for old, new in zip(source, rebuilt):
        old_name, old_type, old_notnull, old_key = old
        new_name, new_type, new_notnull, new_key = new
        if (old_name, old_type, old_key) != (new_name, new_type, new_key):
            return False
        if old_notnull != new_notnull and not (new_notnull and old_key):
            return False
    return source != rebuilt


def _compare(source: dict, rebuilt: dict) -> list[str]:
    problems = []
    if source["rows"] != rebuilt["rows"]:
        for table, detail in source["rows"].items():
            if rebuilt["rows"].get(table) != detail:
                problems.append(f"表 {table} 行内容或数量变化")
    if source["columns"] != rebuilt["columns"]:
        drifted = [
            table for table in source["columns"]
            if source["columns"][table] != rebuilt["columns"][table]
            and not _only_not_null_tightened(source["columns"][table], rebuilt["columns"][table])
        ]
        if drifted:
            problems.append("迁移后列布局与迁移前不一致：" + "、".join(sorted(drifted)))
    if set(source["rows"]) != set(rebuilt["rows"]):
        problems.append("迁移后表集合变化")
    if source["indexes"] != rebuilt["indexes"]:
        problems.append("迁移后索引缺失或被改写")
    if rebuilt["integrity"] != "ok":
        problems.append("迁移后完整性检查失败")
    if rebuilt["foreign_key_violations"]:
        problems.append("迁移后存在外键违例")
    if not all(rebuilt["strict"].values()):
        problems.append("迁移后仍有非 STRICT 表")
    if rebuilt["user_version"] != storage.SCHEMA_VERSION:
        problems.append(f"迁移后版本为 {rebuilt['user_version']}")
    return problems


def check(state: Path) -> int:
    report = fingerprint(state)
    print(f"文件      {state}")
    print(f"版本      {report['user_version']}")
    print(f"完整性    {report['integrity']}")
    print(f"外键违例  {len(report['foreign_key_violations'])}")
    for table, strict in report["strict"].items():
        detail = report["rows"][table]
        print(f"{'STRICT' if strict else '非 STRICT':9} {table:12} {detail['count']:6} 行  {detail['sha256'][:16]}")
    return 0 if report["user_version"] == storage.SCHEMA_VERSION and not report["foreign_key_violations"] else 1


def _assert_idle(path: Path):
    """Refuse an in-place rewrite while any process may still hold the file.

    A replaced file leaves a running service writing to the old inode, so its
    committed changes would silently vanish. WAL sidecars mean someone has the
    database open; an immediate write lock proves no writer is active.
    """
    # The service keeps its WAL database open; a leftover pair from an unclean
    # shutdown is refused too, and the operator can move it aside or use --out.
    sidecars = [Path(str(path) + suffix).name for suffix in ("-wal", "-shm") if Path(str(path) + suffix).exists()]
    if sidecars:
        raise SystemExit("状态库仍在被使用或残留 " + "、".join(sidecars) + "；请停止服务后重试，或改用 --out")
    db = sqlite3.connect(path, timeout=0.1, isolation_level=None)
    try:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise SystemExit(f"状态库正被写入（{exc}），请先停止服务再原地迁移，或改用 --out") from exc
        db.execute("ROLLBACK")
    finally:
        db.close()
        _remove_sidecars(path)


def migrate(state: Path, out: Path | None) -> int:
    if not state.exists():
        raise SystemExit(f"未找到状态库：{state}")
    version = _version(state)
    if version == storage.SCHEMA_VERSION:
        print(f"无需迁移  {state} 已是版本 {storage.SCHEMA_VERSION}")
        return 0
    if version != storage.LEGACY_VERSION:
        raise SystemExit(f"只迁移版本 {storage.LEGACY_VERSION} 的状态库，{state} 当前版本为 {version}")

    target = out or state
    source = state
    if target == state:
        _assert_idle(state)
        # The cut point is taken from the untouched v1 file before any rebuild.
        snapshot = Path(str(state) + SNAPSHOT_SUFFIX)
        backup = Path(str(state) + BACKUP_SUFFIX)
        if snapshot.exists() or backup.exists():
            raise SystemExit(
                f"回退切点已存在，拒绝覆盖：{snapshot}（确认不再需要旧切点后可手动移走再重试）"
            )
        _clean_copy(state, snapshot)
        shutil.copy2(snapshot, backup)
        print(f"回退切点  {snapshot}")
        print(f"原库备份  {backup}")
        source = snapshot
    elif target.exists():
        raise SystemExit(f"拒绝覆盖已有输出：{target}")

    staging = Path(str(target) + ".migrating")
    _remove_sidecars(staging)
    if staging.exists():
        staging.unlink()
    try:
        _clean_copy(source, staging)
        original = fingerprint(staging)
        storage.Storage(staging)
        rebuilt = fingerprint(staging)
        problems = _compare(original, rebuilt)
        if problems:
            raise RuntimeError("迁移校验未通过：" + "；".join(problems))
        if target.exists():
            target.unlink()
        _remove_sidecars(target)
        os.replace(staging, target)
        _remove_sidecars(staging)  # no-op after the move; keeps a failed replace tidy
    except BaseException:
        _remove_sidecars(staging)
        if staging.exists():
            staging.unlink()
        raise

    print(f"已迁移    {target}（版本 {storage.LEGACY_VERSION} → {storage.SCHEMA_VERSION}，{len(rebuilt['rows'])} 张表 STRICT）")
    print("回退      停服务后将回退切点或原库备份复制回状态路径即可")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state", type=Path, required=True, help="待迁移或检查的 SQLite 状态文件")
    parser.add_argument("--out", type=Path, help="迁移结果写入新文件，不改动源库")
    parser.add_argument("--check", action="store_true", help="只读检查，不迁移、不写备份")
    args = parser.parse_args(argv)
    if args.check:
        return check(args.state)
    if args.out is not None and args.out == args.state:
        parser.error("--out 不能与 --state 相同")
    return migrate(args.state, args.out)


if __name__ == "__main__":
    sys.exit(main())
