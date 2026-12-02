"""一键构建 R056 交接包：演示实例 → 两边材料 → 重算 → 验收单/台账 → 清单。"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from . import acceptance, common as C, docs, reconcile, scenario


def copy_bundled_tooling(pack: Path) -> None:
    """把 handoff 源码副本放进包内 tooling/，使交接包可脱离仓库复算。"""
    src_pkg = Path(__file__).resolve().parent
    dst_pkg = pack / C.P_TOOLING / "handoff"
    if dst_pkg.exists():
        shutil.rmtree(dst_pkg)
    dst_pkg.mkdir(parents=True, exist_ok=True)
    for py in sorted(src_pkg.glob("*.py")):
        shutil.copy2(py, dst_pkg / py.name)

    launcher = pack / C.P_TOOLING / "run_reconcile.py"
    launcher.write_text(
        "#!/usr/bin/env python3\n"
        '"""交接包内独立复算入口：仅用标准库与 tooling/handoff 副本。"""\n'
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
        "from handoff.reconcile import main\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n",
        encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    shell = pack / "reconcile.sh"
    shell.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        'exec python3 "$DIR/tooling/run_reconcile.py" --pack "$DIR" "$@"\n',
        encoding="utf-8")
    shell.chmod(shell.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def write_manifest(pack: Path, report: dict, ledger: dict, build_info: dict) -> dict:
    files = []
    for p in sorted(pack.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(pack).as_posix()
        if rel == C.MANIFEST_NAME:
            continue
        files.append({"path": rel, "bytes": p.stat().st_size,
                      "sha256": C.sha256_file(p)})
    manifest = {
        "manifest_kind": "r056-handoff-package-manifest",
        "schema": C.SCHEMA_VERSION,
        "round": C.ROUND,
        "package": C.PACK_DIRNAME,
        "generated_by": "handoff.pipeline.build_all",
        "reproduce": "./run_handoff.sh （仓库根） 或 ./reconcile.sh （包内仅复算）",
        "scope": {
            "cutoff_event_id": report["cutoff"]["event_id"],
            "cutoff_at_ms": report["cutoff"]["at_ms"],
            "confirmable_count": report["scope"]["confirmable_pre_withdrawal_count"],
            "scope_digest": report["scope"]["scope_digest"],
            "party_digests_match": report["party_recomputation"]["digests_match"],
        },
        "ledger": {
            "lots": [{"lot_id": lot["lot_id"], "increment": lot["increment"],
                      "item_ids": lot["item_ids"]} for lot in ledger["lots"]],
            "total_signed_unique_items":
                acceptance.ledger_invariants(ledger)["total_signed_unique_items"],
        },
        "file_count": len(files),
        "files": files,
    }
    C.dump_json(pack / C.MANIFEST_NAME, manifest)
    return manifest


def build_all(pack_dir: str | Path = C.PACK_DIRNAME,
              work_dir: str | Path = C.WORK_DIRNAME, *, clean: bool = True) -> dict:
    pack = Path(pack_dir)
    work = Path(work_dir)
    if clean:
        if pack.exists():
            shutil.rmtree(pack)
        if work.exists():
            shutil.rmtree(work)
    pack.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    print(f"[build] 1/5 启动演示实例并编排 R056 场景 -> {pack}")
    build_info = scenario.run(pack, work)

    print("[build] 2/5 复制包内复算工具与入口")
    copy_bundled_tooling(pack)

    print("[build] 3/5 双方证据重算")
    recon = reconcile.run_on_pack(pack, "both")
    report = recon["report"]

    print("[build] 4/5 生成 LOT-1 验收单与 LOT-2 补签附录")
    acceptance.create_lot1(pack, report)
    ledger = acceptance.create_lot2(pack, report)

    print("[build] 5/5 渲染说明文档并写 MANIFEST")
    docs.write_site_manifest_md(pack)
    docs.write_handoff_notes(pack, build_info, report, ledger)
    docs.write_readme(pack)
    manifest = write_manifest(pack, report, ledger, build_info)

    print(f"[build] 完成：{manifest['file_count']} 个文件；"
          f"撤回前可确认 {report['scope']['confirmable_pre_withdrawal_count']} 台；"
          f"台账累计签署 {manifest['ledger']['total_signed_unique_items']} 个唯一项")
    return {"pack": pack, "work": work, "build_info": build_info,
            "report": report, "ledger": ledger, "manifest": manifest}
