"""handoff 命令行入口。

用法：
    python3 -m handoff.cli all        # 重建演示实例并生成完整交接包
    python3 -m handoff.cli reconcile   # 仅对已有包重算
    python3 -m handoff.cli verify     # 校验 + 干净重建比对 + 包内复算
    python3 -m handoff.cli check      # 只跑 MANIFEST 与业务不变量
"""

from __future__ import annotations

import argparse
import sys

from . import common as C
from .reconcile import main as reconcile_main
from .verify import verify_pack, CheckFailure


def cmd_all(args) -> int:
    from .pipeline import build_all
    result = build_all(args.pack, args.work)
    report = result["report"]
    print()
    print("=== R056 交接包生成完毕 ===")
    print(f"包目录：{result['pack'].resolve()}")
    print(f"撤回前可确认：{report['scope']['confirmable_pre_withdrawal_count']} 台")
    print(f"争议项：{[d['dispute_id'] + ':' + d['node'] for d in report['disputes']]}")
    print(f"验收单：{result['pack'] / C.P_ACCEPT / C.FORM_LOT1_MD}")
    print(f"补签附录：{result['pack'] / C.P_ACCEPT / C.FORM_LOT2_MD}")
    print("下一步：python3 -m handoff.cli verify")
    return 0


def cmd_check(args) -> int:
    from .verify import check_manifest, check_invariants
    pack = __import__("pathlib").Path(args.pack)
    try:
        mf = check_manifest(pack)
        print(f"[check] MANIFEST {len(mf)} 个文件摘要匹配")
        inv = check_invariants(pack)
        for c in inv:
            print(f"  PASS  {c['check']}  {c.get('detail', '')}")
        print(f"[check] {len(inv)} 项不变量全部通过")
        return 0
    except CheckFailure as exc:
        print(f"[check] 失败：{exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m handoff.cli",
                                   description="R056 对账交接包工具")
    parser.add_argument("--pack", default=C.PACK_DIRNAME,
                        help="交接包目录（默认 handoff_pack）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_all = sub.add_parser("all", help="重建演示实例并生成完整交接包")
    p_all.add_argument("--work", default=C.WORK_DIRNAME, help="演示实例工作目录")
    p_all.set_defaults(func=cmd_all)

    p_rec = sub.add_parser("reconcile", help="对包内证据重算（透传 reconcile 参数）")
    p_rec.add_argument("--party", choices=["both", "site", "platform"], default="both")
    p_rec.set_defaults(func=lambda a: reconcile_main(["--pack", a.pack,
                                                      "--party", a.party]))

    p_ver = sub.add_parser("verify", help="校验包并做干净重建复现比对")
    p_ver.add_argument("--no-rebuild", action="store_true")
    p_ver.set_defaults(func=lambda a: verify_pack(a.pack, rebuild=not a.no_rebuild))

    p_chk = sub.add_parser("check", help="只校验 MANIFEST 与不变量")
    p_chk.set_defaults(func=cmd_check)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
