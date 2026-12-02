"""备份/恢复端到端演练（临时实例，可重复复走）。

在临时目录里用真实 HTTP 服务和真实 SQLite 状态库走完一次故障切换：

  旧主在线（含 WAL）
    ├─ 代理 A 领取发布 #2 的在途领取件，但*不确认*（已领取、未确认的恢复点）
    ├─ 对运行中的旧主做在线一致性备份，记录恢复点判据
    ├─ 备份完成后，旧主又收下一笔回执（故障窗口里的“多收的一笔”）
    ├─ 围栏旧主：优雅停服，验证端口不再接受任何写入，落围栏标记
    └─ 用备份在新实例拉起服务
         ├─ 验收 R1-R4：备份完整、审计序列逐行恢复、在途领取件仍是 open、
         │   备份后的回执不在新实例
         ├─ 验收 R5：代理凭原 (seq, sha256) 重送回执完成收敛，
         │   再送一次为幂等 replayed，冲突终态被 409 拒绝
         ├─ 验收 R6：发布门槛连续，可继续 widen/settle 直到切稳
         └─ 验收 R7：旧主写入始终被拒

运行：

    python3 -m drills.backup_recovery

退出码 0 表示全部判据通过；临时工作目录默认保留（路径会打印），便于运维
事后核对，也可用 --keep-gone 在结束时清理。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

from mantlecut.seed import SLUG, key, seed
from mantlecut.server import Handler, Server
from mantlecut.storage import Storage

from drills.sqlite_backup import consistent_backup, verify_backup, write_manifest

LINE = f"/api/channels/{SLUG}"


class Report:
    """收集恢复点判据的验收结果。"""

    def __init__(self):
        self.items = []

    def check(self, name, condition, detail=""):
        self.items.append({"criterion": name, "passed": bool(condition), "detail": detail})
        if not condition:
            raise AssertionError(f"{name} 未通过：{detail}")
        return condition

    def all_passed(self):
        return all(item["passed"] for item in self.items)


class Client:
    def __init__(self, base_url):
        self.base_url = base_url

    def request(self, path, data=None, *, token=None, status=200):
        headers = {}
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(self.base_url + path, data=body, headers=headers, method="POST" if data is not None else "GET")
        try:
            with urlopen(request, timeout=6) as response:
                payload = response.read().decode("utf-8")
                actual = response.status
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8")
            actual = exc.code
        if actual != status:
            raise RuntimeError(f"{path} 期望 {status}，实际 {actual}：{payload[:200]}")
        return json.loads(payload)

    def pull(self, node):
        return self.request(f"/agents/{SLUG}/{node}/pull", {}, token=key(node))

    def receipt(self, node, offer, result="applied", reason=None, status=200):
        return self.request(
            f"/agents/{SLUG}/{node}/receipts",
            {"seq": offer["seq"], "sha256": offer["sha256"], "result": result, "reason": reason},
            token=key(node), status=status,
        )

    def write_refused(self, attempts=10, delay=0.1):
        """探测旧主端口是否已经关闭（唯一可接受的围栏结果是连接被拒绝）。

        只要 TCP 还能建立、哪怕服务返回 401/403/409，都说明旧主仍在接受请求，
        围栏不合格，必须返回 False。短暂重试以覆盖内核回收监听 socket 的窗口。
        """
        request = Request(
            self.base_url + f"/agents/{SLUG}/agate-west/receipts",
            data=b"{}",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key('agate-west')}"},
            method="POST",
        )
        last_error = None
        for _ in range(attempts):
            try:
                urlopen(request, timeout=2)
                return False
            except urllib.error.HTTPError:
                # 端口仍在监听并给出了 HTTP 应答：写入面没有真正关闭。
                return False
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                last_error = reason
                if isinstance(reason, ConnectionRefusedError) or "refused" in str(reason).lower():
                    return True
            except OSError as exc:
                last_error = exc
                if "refused" in str(exc).lower():
                    return True
            time.sleep(delay)
        raise RuntimeError(f"旧主端口未明确拒绝连接，最后错误：{last_error!r}")


def start_service(state_path, *, do_seed):
    storage = Storage(state_path)
    if do_seed:
        seed(storage)
    server = Server(0, storage)
    worker = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True,
    )
    worker.start()
    return storage, server, worker, f"http://127.0.0.1:{server.server_port}"


def stop_service(storage, server, worker):
    # 先停止事件循环、关闭监听 socket，再等所有请求线程退出，
    # 确保端口不再接受新连接、也没有连接持有 WAL 读锁。
    server.shutdown()
    server.server_close()
    worker.join(timeout=3)
    # 检查点截断 WAL，确保此后即使有只读连接也不会再产生未合并的页；
    # 侧车文件的实际移除放在演练最后一步（只读核对会重新创建它们）。
    db = sqlite3.connect(str(storage.path), timeout=8, isolation_level=None)
    try:
        result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result[0] != 0:
            raise RuntimeError(f"WAL 截断失败，返回 {result}")
    finally:
        db.close()


def remove_sidecars(state_path):
    """演练最后一步：确认 WAL 为空后移除 -wal/-shm，留下单个状态库留证。"""
    wal = state_path.with_name(state_path.name + "-wal")
    shm = state_path.with_name(state_path.name + "-shm")
    if wal.exists() and wal.stat().st_size != 0:
        raise RuntimeError(f"WAL 截断后仍有 {wal.stat().st_size} 字节，保留侧车文件并中止清理")
    for sidecar in (wal, shm):
        sidecar.unlink(missing_ok=True)


def ro_connect(path):
    # 只读 URI 连接：演练的核对查询绝不改写被检查的状态库。
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=8)


def dump_events(path):
    db = ro_connect(path)
    try:
        return [tuple(row) for row in db.execute(
            "SELECT id, slug, at_ms, kind, detail FROM events ORDER BY id").fetchall()]
    finally:
        db.close()


def scalar(path, sql, parameters=()):
    db = ro_connect(path)
    try:
        return db.execute(sql, parameters).fetchone()[0]
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, help="工作目录，默认新建临时目录并保留")
    parser.add_argument("--keep-gone", action="store_true", help="结束时删除工作目录")
    args = parser.parse_args()
    Handler.log_message = lambda *_: None

    workspace = args.workspace or Path(tempfile.mkdtemp(prefix="mantlecut-drill-"))
    primary_dir = workspace / "old-primary"
    backup_dir = workspace / "backup"
    restored_dir = workspace / "new-primary"
    for directory in (primary_dir, backup_dir, restored_dir):
        directory.mkdir(parents=True, exist_ok=True)
    primary_state = primary_dir / "state.sqlite3"
    backup_file = backup_dir / "state.consistent.sqlite3"
    manifest_file = backup_dir / "manifest.json"
    restored_state = restored_dir / "state.sqlite3"

    report = Report()
    summary = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "workspace": str(workspace),
        "channel": SLUG,
    }
    print(f"== 演练工作目录：{workspace}")
    try:
        run_drill(workspace, primary_state, backup_file, manifest_file, restored_state,
                 report, summary)
    finally:
        summary["finished_utc"] = datetime.now(timezone.utc).isoformat()
        summary["criteria"] = report.items
        summary["passed"] = report.all_passed()
        (workspace / "drill-report.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # 演练收尾：此后不再有任何连接访问旧主库，移除侧车文件，
        # 让围栏目录只保留单个状态库（便于只读归档与审计交接）。
        try:
            remove_sidecars(primary_state)
        except OSError as exc:
            print(f"警告：旧主侧车文件清理失败（不影响判据）：{exc}")

        print("\n== 恢复点判据验收")
        for item in report.items:
            mark = "PASS" if item["passed"] else "FAIL"
            print(f"[{mark}] {item['criterion']}  {item['detail']}")
        print(f"\n报告：{workspace / 'drill-report.json'}")
        print(f"围栏标记：{primary_dir / 'FENCED.json'}")
        if args.keep_gone:
            shutil.rmtree(workspace)
        if not report.all_passed():
            sys.exit(1)
        print("全部判据通过。")


def run_drill(workspace, primary_state, backup_file, manifest_file, restored_state,
              report, summary):
    primary_dir = workspace / "old-primary"

    # ---- 1. 启动旧主并构造“已领取、未确认”的恢复点 -------------------------
    storage, server, worker, old_url = start_service(primary_state, do_seed=True)
    old = Client(old_url)
    summary["old_primary_url"] = old_url
    release = old.request(f"{LINE}/releases/2")
    report.check("试发 #2 存在未确认试发席位", release["blockers"], f"blockers={release['blockers']}")
    node_a = release["blockers"][0]
    summary["claimed_node"] = node_a

    offer = old.pull(node_a)
    report.check("代理领取成功", offer["kind"] == "offer", f"响应 kind={offer['kind']}")
    seq, fingerprint = offer["seq"], offer["sha256"]
    summary["open_offer"] = {"seq": seq, "sha256": fingerprint, "release": offer["release"]}

    subscriber = old.request(f"{LINE}/subscribers/{node_a}")
    open_offer = next(item for item in subscriber["offers"] if item["seq"] == seq)
    report.check("领取件在旧主为 open 且无回执", open_offer["state"] == "open",
                 f"state={open_offer['state']}")
    report.check("回执表尚无该 seq",
                 scalar(primary_state, "SELECT COUNT(*) FROM receipts WHERE seq = ?", (seq,)) == 0,
                 f"seq={seq}")

    events_before = dump_events(primary_state)
    rp_event_id = events_before[-1][0]
    rp_detail = json.loads(events_before[-1][4])
    report.check("备份前最后一个审计事件是 offer_issued",
                 events_before[-1][3] == "offer_issued" and rp_detail.get("seq") == seq,
                 f"event_id={rp_event_id} kind={events_before[-1][3]} detail={rp_detail}")
    summary["recovery_point"] = {"last_event_id": rp_event_id, "open_offer_seq": seq}
    print(f"== 恢复点：events 最大 id={rp_event_id}，在途领取件 seq={seq}（已领取、未确认）")

    # ---- 2. 对运行中的旧主做在线一致性备份 ---------------------------------
    manifest = consistent_backup(primary_state, backup_file, label="drill-rp")
    write_manifest(manifest, manifest_file)
    summary["backup_manifest"] = manifest
    # 备份期间服务仍可读：热备不应阻塞实例。
    report.check("备份期间旧主健康检查可用", old.request("/health")["status"] == "ready")
    report.check("备份文件完整性 ok", manifest["integrity_check"] == "ok",
                 f"page_count={manifest['page_count']}")

    verification = verify_backup(backup_file, manifest["sha256"])
    report.check("备份摘要与完整性复核通过", verification["ok"], json.dumps(verification, ensure_ascii=False))
    report.check("备份中的领取件保持 open",
                 scalar(backup_file, "SELECT state FROM offers WHERE seq = ?", (seq,)) == "open")
    report.check("备份审计序列止于恢复点",
                 scalar(backup_file, "SELECT MAX(id) FROM events") == rp_event_id,
                 f"max_event={scalar(backup_file, 'SELECT MAX(id) FROM events')}")
    report.check("备份中无该回执",
                 scalar(backup_file, "SELECT COUNT(*) FROM receipts WHERE seq = ?", (seq,)) == 0)

    # ---- 3. 备份完成后，旧主多收一笔回执 -----------------------------------
    stray = old.receipt(node_a, offer)
    report.check("旧主收下备份后的回执（非重放）", stray["replayed"] is False,
                 f"received_ms={stray['received_ms']}")
    stray_event_id = scalar(primary_state, "SELECT MAX(id) FROM events")
    report.check("旧主审计序列在恢复点之后新增 receipt_recorded",
                 stray_event_id == rp_event_id + 1
                 and scalar(primary_state, "SELECT kind FROM events WHERE id = ?", (stray_event_id,)) == "receipt_recorded",
                 f"stray_event_id={stray_event_id}")
    summary["stray_receipt"] = {"seq": seq, "event_id": stray_event_id, "received_ms": stray["received_ms"]}
    print(f"== 备份后旧主多收回执：seq={seq}，落在事件 id={stray_event_id}（备份快照不含它）")

    # ---- 4. 围栏旧主：停服并验证不再接受写入 -------------------------------
    stop_service(storage, server, worker)
    refused = old.write_refused()
    report.check("旧主代理写入已被拒绝（端口关闭）", refused)
    fence = {
        "fenced_utc": datetime.now(timezone.utc).isoformat(),
        "state_path": str(primary_state),
        "reason": "备份恢复演练切换：该状态库为废弃分支，禁止重新挂载或起服",
        "backup_label": manifest["label"],
        "backup_sha256": manifest["sha256"],
        "recovery_point_event_id": rp_event_id,
        "abandoned_event_id": stray_event_id,
        "write_probe": "connection_refused" if refused else "unexpectedly_accepted",
    }
    (primary_dir / "FENCED.json").write_text(
        json.dumps(fence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary["fence"] = fence

    # ---- 5. 用备份恢复到新实例 ---------------------------------------------
    second_check = verify_backup(backup_file, manifest["sha256"])
    report.check("恢复前再次校验备份通过", second_check["ok"])
    shutil.copyfile(backup_file, restored_state)
    new_storage, new_server, new_worker, new_url = start_service(restored_state, do_seed=False)
    new = Client(new_url)
    summary["new_primary_url"] = new_url
    try:
        report.check("新实例健康检查就绪", new.request("/health")["status"] == "ready")

        # R3：在途领取件随备份恢复，仍是 open，且可原样重送同一个信封。
        restored_release = new.request(f"{LINE}/releases/2")
        report.check("新实例回滚到备份时门槛：确认数=1、节点 A 仍阻塞",
                     restored_release["confirmed"] == 1 and node_a in restored_release["blockers"],
                     f"confirmed={restored_release['confirmed']} blockers={restored_release['blockers']}")
        restored_subscriber = new.request(f"{LINE}/subscribers/{node_a}")
        restored_offer = next(item for item in restored_subscriber["offers"] if item["seq"] == seq)
        report.check("恢复的领取件仍为 open", restored_offer["state"] == "open",
                     f"state={restored_offer['state']}")
        pull_again = new.pull(node_a)
        report.check("重复拉取返回同一领取件（seq/sha256/字节不变）",
                     (pull_again["seq"], pull_again["sha256"], pull_again["body_b64"])
                     == (seq, fingerprint, offer["body_b64"]))

        # R2/R4：审计序列逐行恢复，且不含备份后的那笔回执。
        events_new = dump_events(restored_state)
        report.check("新实例审计事件 id 连续且止于恢复点",
                     [row[0] for row in events_new] == list(range(1, rp_event_id + 1)),
                     f"count={len(events_new)} max={events_new[-1][0]}")
        report.check("审计序列与备份前逐行一致（顺序/kind/detail 不漂移）",
                     events_new == events_before)
        events_old = dump_events(primary_state)
        report.check("旧主仅在恢复点之后分叉，前缀与新实例完全一致",
                     events_old[:rp_event_id] == events_new and len(events_old) == rp_event_id + 1)
        report.check("备份后的 receipt_recorded 不在新实例",
                     scalar(restored_state, "SELECT COUNT(*) FROM events WHERE id > ?", (rp_event_id,)) == 0)
        report.check("新实例回执表没有那笔多收的回执",
                     scalar(restored_state, "SELECT COUNT(*) FROM receipts WHERE seq = ?", (seq,)) == 0)

        # R5：凭原幂等键重送，新实例首收；再送一次为 replayed；冲突终态被拒。
        redriven = new.receipt(node_a, offer)
        report.check("重送回执在新实例被当作首收（replayed=false）",
                     redriven["replayed"] is False,
                     f"new_received_ms={redriven['received_ms']} old_received_ms={stray['received_ms']}")
        report.check("新实例落账时间独立于旧主那笔废弃回执",
                     redriven["received_ms"] != stray["received_ms"])
        applied_view = next(item for item in new.request(f"{LINE}/subscribers/{node_a}")["offers"]
                            if item["seq"] == seq)
        report.check("领取件转为 applied 且回执落账",
                     applied_view["state"] == "applied"
                     and scalar(restored_state, "SELECT result FROM receipts WHERE seq = ?", (seq,)) == "applied")
        event_after_redrive = scalar(restored_state, "SELECT MAX(id) FROM events")
        report.check("重送只追加一个 receipt_recorded 事件",
                     event_after_redrive == rp_event_id + 1
                     and scalar(restored_state, "SELECT kind FROM events WHERE id = ?",
                                (event_after_redrive,)) == "receipt_recorded")
        replayed = new.receipt(node_a, offer)
        report.check("相同回执再次重送为幂等 replayed，且 received_ms 不变、不新增事件",
                     replayed["replayed"] is True
                     and replayed["received_ms"] == redriven["received_ms"]
                     and scalar(restored_state, "SELECT MAX(id) FROM events") == event_after_redrive)
        conflict = new.receipt(node_a, offer, result="rejected", reason="演练冲突终态", status=409)
        report.check("不同终态的回执被 409 receipt_conflict 拒绝",
                     conflict["error"] == "receipt_conflict")

        # R6：业务门槛连续，完成扩大与切稳。
        widened = new.request(f"{LINE}/releases/2/widen", {})
        report.check("试发门槛满足后可扩大", widened["stage"] == "wide")
        while widened["blockers"]:
            node = widened["blockers"][0]
            new.receipt(node, new.pull(node))
            widened = new.request(f"{LINE}/releases/2")
        settled = new.request(f"{LINE}/releases/2/settle", {})
        overview = new.request(LINE)
        report.check("全部席位确认后切稳，业务流在新实例继续",
                     settled["stage"] == "stable"
                     and overview["channel"]["stable_release"] == 2
                     and settled["confirmed"] == 5,
                     f"confirmed={settled['confirmed']}")

        # R7：旧主全程保持围栏状态。
        report.check("演练结束时旧主仍拒绝写入", old.write_refused())
    finally:
        new_server.shutdown()
        new_server.server_close()
        new_worker.join(timeout=3)


if __name__ == "__main__":
    main()
