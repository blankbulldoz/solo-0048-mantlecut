import argparse
import json
from pathlib import Path

from .documents import parse
from .retention import export_bundle, load_bundle
from .seed import seed
from .server import Server
from .standby import StandbyStore, build_report
from .storage import Storage


def main():
    parser = argparse.ArgumentParser(description="启动层签配置分发服务")
    parser.add_argument("--port", type=int, default=8794, help="本机 HTTP 端口")
    parser.add_argument("--state", type=Path, default=Path(".mantlecut/state.sqlite3"), help="SQLite 状态文件")
    parser.add_argument("--seed", action="store_true", help="在空实例写入演示配置线")
    parser.add_argument("--export-retention", type=Path, metavar="FILE",
                        help="把当前稳态导出为备站保留包 JSON 后退出")
    parser.add_argument("--standby-bundle", type=Path, metavar="FILE",
                        help="以备站紧急模式启动，仅使用该稳态保留包，不读写主站状态库")
    parser.add_argument("--standby-report", type=Path, metavar="FILE",
                        help="读取备站状态库并导出交接回执报告后退出（配合 --state 指向备站库）")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("端口必须介于 0 和 65535")

    if args.export_retention:
        storage = Storage(args.state)
        if args.seed:
            seed(storage)
        with storage.transaction(write=True) as (db, now):
            bundle = export_bundle(db, now)
        args.export_retention.parent.mkdir(parents=True, exist_ok=True)
        args.export_retention.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"稳态保留包已写入 {args.export_retention}（发布 {bundle['stable_release']} / 版本 {bundle['revision']}）")
        return

    if args.standby_report:
        bundle = load_bundle(parse(args.standby_bundle.read_text(encoding="utf-8")))
        store = StandbyStore(args.state, bundle)
        report = build_report(store)
        args.standby_report.parent.mkdir(parents=True, exist_ok=True)
        args.standby_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"备站交接报告已写入 {args.standby_report}（{len(report['receipts'])} 条回执）")
        return

    if args.standby_bundle:
        bundle = load_bundle(parse(args.standby_bundle.read_text(encoding="utf-8")))
        standby_store = StandbyStore(args.state, bundle)
        with Server(args.port, None, standby_store=standby_store) as server:
            print(f"层签备站运行于 http://127.0.0.1:{server.server_port}（紧急模式，稳态发布 {bundle['stable_release']}）", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return

    storage = Storage(args.state)
    with Server(args.port, storage) as server:
        if args.seed:
            seed(storage)
        print(f"层签运行于 http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
