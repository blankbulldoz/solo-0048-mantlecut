"""命令行入口：构建样本、用同一份简讯诊断、一键自证。

用法见 ``forensics/README.md``。所有输出（除 ``--out`` 的 JSON 外）均为中文。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

# 允许直接 ``python3 forensics/cli.py`` 运行：把仓库根目录放上 sys.path。
PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from forensics import builder, engine  # noqa: E402

DEFAULT_BRIEF = PACKAGE_DIR / "brief.json"
DEFAULT_CASE_OUT = PACKAGE_DIR / "case"
DEFAULT_BUNDLE = DEFAULT_CASE_OUT / "evidence-bundle.json"
DEFAULT_STATE = REPO_ROOT / ".forensics" / "r051" / "state.sqlite3"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _line(char: str = "=", n: int = 72) -> str:
    return char * n


def render_degraded(report: dict) -> str:
    """渲染单次 ``engine.analyze`` 的中文报告。"""
    brief = report["brief"]
    ha = report["hash_attribution"]
    chain = report["chain"]
    out: list[str] = []
    out.append(_line())
    out.append(f"取证诊断 · 案件 {report['case_id']} · 端 {report['target_node']}")
    out.append(_line())
    out.append(f"简讯摘要 H = {report['digest']}")
    duty = brief.get("duty_log") or []
    for note in duty:
        out.append(f"值班记录：{note['text']}（{note.get('actor', '值班员')}）")
    out.append("")

    out.append("【轴一】包摘要 → 发布轮次（字节层复算，真实 rules/wire 管线）")
    out.append(f"  判定：{ha['verdict']} —— {ha['statement']}")
    for m in ha["matching_rounds"]:
        out.append(
            f"  · 命中 R{m['release_id']} / 封存版 v{m['revision_id']}"
            f"《{m['revision_title']}》 stage={m['release_stage']} sha={m['sha256'][:24]}…"
        )
    if ha["seq_bindings"]:
        out.append("  平台留存的同摘要回执绑定（seq 是字节之外的轮次键）：")
        for b in ha["seq_bindings"]:
            cross = "已复算一致" if b["digest_cross_checked"] else "复算不一致"
            out.append(
                f"  · seq={b['seq']} → R{b['release_id']} / v{b['revision_id']}"
                f" 回执={b['result']} 三方校验：{cross}"
            )
    out.append("")

    out.append("【轴二】seq 领取链 → 具体一轮（绑定校验）")
    if chain["verdict"] == "not_provided":
        out.append("  本轮未提供找回的 seq：只能做到轴一。")
        out.append("  接班人可从代理本机日志/原始回单找回 seq 后执行：")
        out.append("    python3 -m forensics.cli diagnose --recovered-seq <seq>")
    else:
        out.append(f"  找回 seq={chain['seq']} → 链校验结论：{chain['verdict']}")
        for c in chain["checks"]:
            out.append(f"    [{'PASS' if c['ok'] else 'FAIL'}] {c['check']}：{c['detail']}")
        if chain.get("attribution"):
            a = chain["attribution"]
            out.append(
                f"  ★ 包认到具体一轮：R{a['release_id']}（封存版 v{a['revision_id']}《{a['revision_title']}》）"
                f"，seq={a['seq']}，审计事件 {a['event_ids']}"
            )
    out.append("")

    out.append("【轴三】预览新值候选 → 对该旧端能否生成")
    for c in report["candidates"]:
        te = c["target_evaluation"]
        combo = c["exclusive_combo"]
        if te.get("generatable"):
            out.append(f"  · 候选 {c['key']}《{c['title']}》：可生成 ✓ sha={te.get('sha256', '')[:24]}…")
        else:
            out.append(
                f"  · 候选 {c['key']}《{c['title']}》：无法生成 ✗ "
                f"{te.get('error')} —— {te.get('message')}"
            )
        out.append(
            f"    命中叠层 {combo['matched_layers_on_target']}；"
            f"同组合端={combo['nodes_with_identical_combo']}；"
            f"独占={combo['unique_to_target']}"
        )
        seal = c.get("seal_attempt") or c.get("seal_result")
        if seal:
            if seal.get("ok"):
                out.append(f"    封存：通过 signature={str(seal.get('signature'))[:24]}…")
            else:
                out.append(f"    封存：被拒 {seal.get('error') or seal.get('code')}")
    out.append("")

    out.append("【交接路由】")
    out.append(f"  总建议：先交 {('取件调查' if report['routing']['primary_owner'] == 'pickup' else '改稿人')} —— {report['routing']['summary']}")
    for i, item in enumerate(report["routing"]["handoffs"], 1):
        owner = "取件调查" if item["owner"] == "pickup" else "改稿人"
        out.append(f"  问题{i}：{item['question']}")
        out.append(f"    → 交给：{item['owner_label']}")
        for basis in item["basis"]:
            out.append(f"      依据：{basis}")
        for action in item["next_actions"]:
            out.append(f"      下一步：{action}")
    out.append(_line())
    return "\n".join(out)


def render_checks(checks: list[dict]) -> str:
    lines = [_line(), "样本自证检查", _line()]
    for c in checks:
        lines.append(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['id']} — {c['detail']}")
    passed = sum(1 for c in checks if c["ok"])
    lines.append(_line())
    lines.append(f"{passed}/{len(checks)} 项通过")
    return "\n".join(lines)


def cmd_build(args) -> int:
    brief = load_json(Path(args.brief))
    result = builder.build_case(
        out_dir=args.out, state_path=args.state, brief=brief, wipe_state=not args.keep_state,
    )
    print(render_checks(result["checks"]))
    print()
    print(f"证据包：{Path(args.out) / 'evidence-bundle.json'}")
    print(f"综合报告：{Path(args.out) / 'diagnosis-report.json'}")
    print(f"状态库：{args.state}")
    truth = result["bundle"]["sample_ground_truth"]
    print(f"案情答案（自检用）：摘要源自 R{truth['degraded_summary_origin']['release_id']} "
          f"seq={truth['degraded_summary_origin']['seq']}；"
          f"同字节两轮 seq={truth['round1_target_seq']}/{truth['round2_target_seq']}")
    return 0 if all(c["ok"] for c in result["checks"]) else 1


def cmd_diagnose(args) -> int:
    brief = load_json(Path(args.brief))
    if args.state:
        bundle = builder.load_bundle_from_state(args.state, brief)
        source = f"state:{args.state}"
    else:
        bundle = load_json(Path(args.bundle))
        source = f"bundle:{args.bundle}"
    report = engine.analyze(brief, bundle, recovered_seq=args.recovered_seq)
    report["evidence_source"] = source
    print(render_degraded(report))
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        print(f"\n报告已写入：{args.out}")
    return 0


def cmd_run(args) -> int:
    """在临时目录完整重建 + 诊断 + 自证，供一键回归（也是仓库留的可运行样本）。"""
    brief = load_json(DEFAULT_BRIEF)
    with tempfile.TemporaryDirectory(prefix="r051-forensics-") as tmp:
        tmp_path = Path(tmp)
        result = builder.build_case(
            out_dir=tmp_path / "case", state_path=tmp_path / "state.sqlite3", brief=brief,
        )
        print(render_checks(result["checks"]))
        print()
        levels = result["report"]["diagnosis"]
        print(render_degraded(levels["degraded"]))
        print()
        print("完整证据层演示（找回 seq 后）：")
        for demo in levels["chain_demonstrations"]:
            chain = demo["report"]["chain"]
            if chain["verdict"] == "specific_round":
                a = chain["attribution"]
                print(f"  seq={demo['recovered_seq']} → 认到 R{a['release_id']}/v{a['revision_id']} "
                      f"（{a['revision_title']}）")
            else:
                print(f"  seq={demo['recovered_seq']} → 链校验 {chain['verdict']}")
        all_ok = all(c["ok"] for c in result["checks"])
        print()
        if all_ok:
            print("✓ r051 诊断样本端到端自证全部通过：两轮同字节、独占候选不可生成、"
                  "seq 认轮与双路交接均成立。")
            return 0
        print("✗ 样本自证存在失败项，请检查上方 FAIL。", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m forensics.cli",
        description="r051 旧端回单取证诊断样本：构建样本、同简讯诊断、一键自证。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="在仓库内构建可复查的样本库与证据包")
    p_build.add_argument("--out", default=str(DEFAULT_CASE_OUT), help="证据输出目录")
    p_build.add_argument("--state", default=str(DEFAULT_STATE), help="SQLite 状态库路径")
    p_build.add_argument("--brief", default=str(DEFAULT_BRIEF), help="简讯 JSON 路径")
    p_build.add_argument("--keep-state", action="store_true", help="不删除已有状态库（默认重建）")
    p_build.set_defaults(func=cmd_build)

    p_diag = sub.add_parser("diagnose", help="用同一份简讯做一轮诊断")
    p_diag.add_argument("--brief", default=str(DEFAULT_BRIEF), help="简讯 JSON 路径")
    p_diag.add_argument("--bundle", default=str(DEFAULT_BUNDLE), help="证据包 JSON 路径")
    p_diag.add_argument("--state", default=None, help="直接读取样本 SQLite 状态库")
    p_diag.add_argument("--recovered-seq", type=int, default=None,
                       help="从代理日志/原始回单找回的领取序号；提供后执行完整认轮校验")
    p_diag.add_argument("--out", default=None, help="把 JSON 报告写到该路径")
    p_diag.set_defaults(func=cmd_diagnose)

    p_run = sub.add_parser("run", help="临时目录重建样本并跑全部自证检查（无需参数）")
    p_run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
