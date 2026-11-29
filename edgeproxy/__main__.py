"""轻量代理命令行入口。

示例::

    python3 -m edgeproxy --base-url http://127.0.0.1:8794 \
        --slug carbon-ridge --node fir-remote --key mantlecut-demo-fir-remote \
        --state-dir ./run/fir --generation 2 run

子命令：
  run      先做启动恢复，再执行一轮（或 --watch 持续轮询）收敛
  verify   复验本地落盘内容、回执归属与运行版本，不发起任何写请求
  status   打印当前阶段、已应用水位和版本线索
"""

import argparse
import json
import sys
import time
from pathlib import Path

from . import GENERATION, VERSION
from .client import Client, TransportError
from .engine import Engine
from .store import Store


def _build(args, generation):
    client = Client(args.base_url, args.slug, args.node, args.key, timeout=args.timeout)
    store = Store(args.state_dir, generation, VERSION)
    return client, store


def cmd_run(args) -> int:
    generation = args.generation
    client, store = _build(args, generation)
    engine = Engine(client, store, crash=args.crash)
    store.journal(
        "process_start",
        generation=generation,
        version=VERSION,
        node=args.node,
        crash=args.crash,
    )
    # 1) 启动恢复：把落盘但未确认的领取件补收敛。
    engine.reconcile()

    # 2) 正常收敛。
    if args.watch:
        return _watch(engine, args)
    try:
        summary = engine.converge_once()
    except TransportError as exc:
        print(f"传输失败（状态已保留，重启后继续收敛）：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


def _watch(engine: Engine, args) -> int:
    deadline = None if args.max_seconds is None else time.monotonic() + args.max_seconds
    while True:
        try:
            engine.converge_once()
        except TransportError as exc:
            print(f"传输失败，{args.interval}s 后重试：{exc}", file=sys.stderr)
        if deadline is not None and time.monotonic() >= deadline:
            return 0
        time.sleep(args.interval)
        if deadline is not None and time.monotonic() >= deadline:
            return 0


def cmd_verify(args) -> int:
    _, store = _build(args, args.generation)
    engine = Engine.for_verify(store)
    report = engine.verify()
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    if args.strict:
        consistent = report["disk_matches_receipt"] or (
            report["stage"] == "applying" and report["disk_matches_pending"]
        )
        if not consistent:
            return 1
    return 0


def cmd_status(args) -> int:
    _, store = _build(args, args.generation)
    info = {
        "node": args.node,
        "generation": store.generation,
        "agent_version": store.version,
        "stage": store.stage,
        "applied_seq": store.applied_seq,
        "current": store.current,
        "pending": store.pending,
        "version_file": str(store.version_path),
        "state_file": str(store.state_path),
        "config_file": str(store.config_path),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="edgeproxy", description="层签轻量采集代理")
    parser.add_argument("--base-url", default="http://127.0.0.1:8794")
    parser.add_argument("--slug", default="carbon-ridge")
    parser.add_argument("--node", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--generation", type=int, default=GENERATION, choices=(1, 2))
    parser.add_argument("--timeout", type=float, default=6.0)

    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="启动恢复并收敛")
    run.add_argument("--watch", action="store_true", help="持续轮询而非只跑一轮")
    run.add_argument("--interval", type=float, default=1.0, help="--watch 轮询间隔秒")
    run.add_argument("--max-seconds", type=float, default=None, help="--watch 最长运行秒数")
    run.add_argument(
        "--crash",
        choices=("before-receipt", "after-receipt"),
        default=None,
        help="演练用：在指定窗口杀死进程一次",
    )
    run.set_defaults(func=cmd_run)

    verify = sub.add_parser("verify", help="复验落盘内容、回执归属和运行版本")
    verify.add_argument("--strict", action="store_true", help="磁盘与回执（或 applying 阶段的 pending）不一致时返回非零")
    verify.set_defaults(func=cmd_verify)

    status = sub.add_parser("status", help="打印当前收敛状态")
    status.set_defaults(func=cmd_status)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
