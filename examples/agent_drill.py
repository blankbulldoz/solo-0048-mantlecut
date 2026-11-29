"""端到端演练：两代轻量代理的落盘、重启收敛与撤回回退。

脚本启动一个真实的层签 HTTP 服务（临时 SQLite、临时端口）和两个真实的
``edgeproxy`` 子进程（各自独立状态目录），完整复走：

1. 新配置试发，代理落盘成功但回执应答丢失 → 进程被故意杀死（退出码 42）。
2. 用同一状态目录重启代理 → 幂等补送回执，收敛到 acked（replayed=True）。
3. 运维撤回试发 → 服务端重新下发编号更晚、内容更旧的稳态配置；
   代理以单调序号水位正确处理回退，最终落盘回到旧稳态。
4. 重新全量发布后，在"回执已送达但应答丢失"窗口再杀一次进程，
   重启后补送得到同一笔持久回执（归属不变）。
5. 两代代理分别复验：最终落盘内容、回执归属，以及当前运行版本的查询位置。

只用标准库；用 ``python3 -m examples.agent_drill`` 运行。
"""

import argparse
import hashlib
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CRASH_EXIT_CODE = 42

SLUG = "carbon-ridge"
MODERN = "fir-remote"      # 协议代际 2（毫秒、可压缩）
LEGACY = "agate-west"      # 协议代际 1（整数秒、关闭压缩）


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Control:
    """层签控制面 + 只读核对接口（本机回环，无需代理密钥）。"""

    def __init__(self, base_url: str):
        self.base_url = base_url

    def _call(self, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=6) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                body = exc.read().decode("utf-8")
            raise RuntimeError(f"{path} -> {exc.code} {body}") from exc

    def create_channel(self):
        return self._call("/api/channels", {"slug": SLUG, "title": "演练配置线"})

    def register(self, node, wire, tags):
        return self._call(f"/api/channels/{SLUG}/subscribers", {"node": node, "wire": wire, "tags": tags})

    def draft(self, base, layers):
        return self._call(f"/api/channels/{SLUG}/revisions", {"title": "演练版本", "base": base, "layers": layers})

    def seal(self, revision_id):
        return self._call(f"/api/channels/{SLUG}/revisions/{revision_id}/seal", {"generation": 1})

    def start_release(self, revision_id, fraction):
        return self._call(f"/api/channels/{SLUG}/releases", {"revision": revision_id, "fraction": fraction})

    def advance(self, release_id, action):
        return self._call(f"/api/channels/{SLUG}/releases/{release_id}/{action}", {})

    def release_status(self, release_id):
        return self._call(f"/api/channels/{SLUG}/releases/{release_id}")

    def subscriber(self, node):
        return self._call(f"/api/channels/{SLUG}/subscribers/{node}")

    def overview(self):
        return self._call(f"/api/channels/{SLUG}")


class ServerProcess:
    def __init__(self, state_db: Path, port: int):
        self.state_db = state_db
        self.port = port
        self.process = None

    def __enter__(self):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "mantlecut", "--state", str(self.state_db), "--port", str(self.port)],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._wait_ready()
        return self

    def _wait_ready(self, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                output = self.process.stdout.read() if self.process.stdout else ""
                raise RuntimeError(f"层签服务提前退出：{output}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=1) as response:
                    if response.status == 200:
                        return
            except (urllib.error.URLError, ConnectionError, OSError):
                time.sleep(0.1)
        raise RuntimeError("层签服务在超时内未就绪")

    def __exit__(self, *exc):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()


class ProxyProcess:
    """以子进程方式运行一次 edgeproxy 命令，返回 (退出码, stdout)。"""

    def __init__(self, base_url: str, workdir: Path):
        self.base_url = base_url
        self.workdir = workdir

    def _common(self, node, key, state_dir, generation):
        return [
            sys.executable, "-m", "edgeproxy",
            "--base-url", self.base_url,
            "--slug", SLUG,
            "--node", node,
            "--key", key,
            "--state-dir", str(state_dir),
            "--generation", str(generation),
        ]

    def run(self, node, key, state_dir, generation, crash=None):
        command = self._common(node, key, state_dir, generation) + ["run"]
        if crash:
            command += ["--crash", crash]
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
        return completed.returncode, completed.stdout.strip()

    def verify(self, node, key, state_dir, generation):
        command = self._common(node, key, state_dir, generation) + ["verify"]
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
        require(completed.returncode == 0, f"{node} 复验失败：{completed.stdout}\n{completed.stderr}")
        return json.loads(completed.stdout)

    def verify_strict(self, node, key, state_dir, generation):
        command = self._common(node, key, state_dir, generation) + ["verify", "--strict"]
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
        require(completed.returncode == 0, f"{node} 严格复验未通过：{completed.stdout}\n{completed.stderr}")
        return json.loads(completed.stdout)

    def status(self, node, key, state_dir, generation):
        command = self._common(node, key, state_dir, generation) + ["status"]
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
        require(completed.returncode == 0, f"{node} 状态查询失败：{completed.stderr}")
        return json.loads(completed.stdout)


def decode_offer_disk(report: dict) -> dict:
    config_file = Path(report["config_file"])
    raw = config_file.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == report["disk_sha256"], "复验报告中的磁盘摘要自相矛盾")
    return json.loads(raw.decode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="结束后保留临时目录并打印路径")
    args = parser.parse_args()

    temp_root = tempfile.mkdtemp(prefix="edgeproxy-drill-")
    temp_path = Path(temp_root)
    state_db = temp_path / "server" / "state.sqlite3"
    modern_dir = temp_path / "agent-modern"
    legacy_dir = temp_path / "agent-legacy"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"

    # 与代际 1 兼容的两套基底：不使用压缩，时间为整秒。
    base_v1 = {"poll_ms": 2000, "flush_ms": 8000, "inflight": 64, "burst": 24,
               "upstream": "collector-main", "sampling": 100}
    base_v2 = dict(base_v1, burst=48, sampling=55)

    with ServerProcess(state_db, port) as server:
        control = Control(base_url)
        proxy = ProxyProcess(base_url, temp_path)

        # -- 建线、登记两代订阅端（登记接口回显一次性密钥）----------------
        control.create_channel()
        modern_key = control.register(MODERN, 2, {"site": "west", "tier": "edge"})["key"]
        legacy_key = control.register(LEGACY, 1, {"site": "west", "tier": "edge"})["key"]
        print("① 建线并登记代际 1/2 订阅端，取得各自领取密钥")

        # -- 修订 1：建立稳态 -------------------------------------------
        rev1 = control.draft(base_v1, [])
        control.seal(rev1["id"])
        release1 = control.start_release(rev1["id"], 100)
        require(release1["stage"] == "trial", "首个发布应进入试发")
        # 全量席位先由两代代理真实领取、落盘并回执，才满足扩大/切稳门槛。
        rc, out = proxy.run(MODERN, modern_key, modern_dir, 2)
        require(rc == 0, f"现代代理首次收敛异常：{out}")
        rc, out = proxy.run(LEGACY, legacy_key, legacy_dir, 1)
        require(rc == 0, f"旧代代理首次收敛异常：{out}")
        modern_first = proxy.verify(MODERN, modern_key, modern_dir, 2)
        legacy_first = proxy.verify(LEGACY, legacy_key, legacy_dir, 1)
        require(modern_first["current"]["revision"] == rev1["id"], "现代代理应运行修订 1")
        require(legacy_first["current"]["revision"] == rev1["id"], "旧代代理应运行修订 1")
        control.advance(release1["id"], "widen")
        settled1 = control.advance(release1["id"], "settle")
        require(settled1["stage"] == "stable", "修订 1 应切为稳态")
        print(f"② 修订 {rev1['id']} 经两代代理确认后全量切稳（发布 {release1['id']}）")
        print("③ 两代代理均已落盘稳态修订 1 并提交 applied 回执")

        # 节点档案：node -> (协议代际, 领取密钥, 独立状态目录)。
        nodes = {
            MODERN: (2, modern_key, modern_dir),
            LEGACY: (1, legacy_key, legacy_dir),
        }

        def gen_of(node):
            return nodes[node][0]

        def dir_of(node):
            return nodes[node][2]

        def expect_rev2_value(node, disk):
            if gen_of(node) == 1:
                # 代际 1：整秒字段、无压缩，但有效业务值仍是修订 2。
                require("poll_s" in disk and "poll_ms" not in disk, f"{node} 代际 1 应下发 poll_s")
                require("compression" not in disk, f"{node} 代际 1 不表达压缩字段")
            else:
                require("poll_ms" in disk, f"{node} 代际 2 应保留毫秒字段")
            require(disk["burst"] == 48 and disk["sampling"] == 55, f"{node} 应承载修订 2 的有效值")

        def expect_rev1_value(node, disk):
            require(disk["burst"] == 24 and disk["sampling"] == 100, f"{node} 应回退到修订 1 的有效值")

        # -- 修订 2：50% 试发，确定性席位恰好命中一个端 ------------------
        rev2 = control.draft(base_v2, [])
        control.seal(rev2["id"])
        release2 = control.start_release(rev2["id"], 50)
        trial_nodes = [seat["node"] for seat in release2["seats"] if seat["trial"]]
        require(len(trial_nodes) == 1, f"50% 试发应冻结恰好一个席位，实际 {trial_nodes}")
        canary = trial_nodes[0]
        canary_gen = gen_of(canary)
        print(f"④ 修订 {rev2['id']} 以 50% 试发，确定性席位为 {canary}（代际 {canary_gen}），另一端留在稳态")

        # -- 场景 A：落盘成功但回执应答丢失，进程被杀 --------------------
        rc, out = proxy.run(canary, nodes[canary][1], dir_of(canary), canary_gen, crash="before-receipt")
        require(rc == CRASH_EXIT_CODE, f"应注入崩溃（{CRASH_EXIT_CODE}），实际 {rc}: {out}")
        crashed_status = proxy.status(canary, nodes[canary][1], dir_of(canary), canary_gen)
        require(crashed_status["stage"] == "applying", "崩溃后本地应停留在 applying")
        require(crashed_status["pending"] is not None and crashed_status["pending"]["revision"] == rev2["id"],
                "pending 应指向已落盘的修订 2")
        # 关键：磁盘已经是新配置，即便回执从未送达。
        crashed_verify = proxy.verify(canary, nodes[canary][1], dir_of(canary), canary_gen)
        expect_rev2_value(canary, decode_offer_disk(crashed_verify))
        require(crashed_verify["disk_matches_pending"] is True, "崩溃窗口磁盘应与待补送的 pending 摘要一致")
        require(crashed_verify["disk_matches_receipt"] is False, "未确认窗口磁盘尚不应与旧回执摘要一致")
        # --strict 也应接受"落盘待补送"这一自洽状态，而非误报损坏。
        require(proxy.verify_strict(canary, nodes[canary][1], dir_of(canary), canary_gen)["disk_matches_pending"] is True,
                "崩溃窗口的严格复验应通过 pending 一致性")
        server_side = control.subscriber(canary)
        offer_for_rev2 = next(o for o in server_side["offers"] if o["release"] == release2["id"])
        require(offer_for_rev2.get("received_ms") is None, "崩溃窗口内服务端不应已有该领取件的回执")
        print(f"⑤ {canary} 落盘修订 2 后、回执发出前被杀死；磁盘已是新配置，服务端无回执")

        # -- 重启：幂等补送，收敛到 acked --------------------------------
        rc, out = proxy.run(canary, nodes[canary][1], dir_of(canary), canary_gen)
        require(rc == 0, f"重启补送失败：{out}")
        recovered = proxy.verify(canary, nodes[canary][1], dir_of(canary), canary_gen)
        require(recovered["stage"] == "acked", "重启后应收敛到 acked")
        require(recovered["current"]["seq"] == crashed_status["pending"]["seq"], "补送必须复用同一领取序号")
        expect_rev2_value(canary, decode_offer_disk(recovered))
        server_side = control.subscriber(canary)
        applied = [o for o in server_side["offers"] if o.get("received_ms")]
        require(any(o["seq"] == recovered["current"]["seq"] for o in applied), "服务端应已记录该序号回执")
        print("⑥ 同状态目录重启 → 补送原领取件回执，服务端落账，阶段变为 acked")

        # -- 场景 B：撤回，服务端补发编号更晚、内容更旧的稳态 ------------
        withdrawn = control.advance(release2["id"], "withdraw")
        require(withdrawn["stage"] == "withdrawn", "试发应被撤回")
        # 撤回后再拉取：金丝雀端曾领取候选，必须重新领取稳态（序号更大）。
        rc, out = proxy.run(canary, nodes[canary][1], dir_of(canary), canary_gen)
        require(rc == 0, f"撤回后收敛失败：{out}")
        rolled_back = proxy.verify(canary, nodes[canary][1], dir_of(canary), canary_gen)
        rollback_disk = decode_offer_disk(rolled_back)
        require(rolled_back["current"]["revision"] == rev1["id"], "撤回后当前配置应回到修订 1")
        expect_rev1_value(canary, rollback_disk)
        require(rolled_back["current"]["seq"] > recovered["current"]["seq"], "回退稳态应使用编号更晚的新领取件")
        print("⑦ 撤回后服务端下发编号更晚、内容更旧的稳态；代理落盘回到修订 1，水位不回退")

        # 再次运行应进入 idle/current，不会重复应用。
        rc, out = proxy.run(canary, nodes[canary][1], dir_of(canary), canary_gen)
        require(rc == 0, f"稳态后空闲轮询失败：{out}")
        idle_summary = json.loads(out)
        require(idle_summary["action"] == "idle" and idle_summary["reason"] == "current",
                f"稳态确认后应空闲，实际 {idle_summary}")
        print("⑧ 稳态已确认，重复轮询返回 idle/current，不重复应用")

        # -- 重新全量发布修订 2：金丝雀正常升级，另一端走回执后崩溃 ------
        other = LEGACY if canary == MODERN else MODERN
        other_gen = gen_of(other)
        release3 = control.start_release(rev2["id"], 100)
        # 金丝雀端从回退的修订 1 正常升级到修订 2。
        rc, _ = proxy.run(canary, nodes[canary][1], dir_of(canary), canary_gen)
        require(rc == 0, "金丝雀代理升级新稳态失败")
        canary_final = proxy.verify(canary, nodes[canary][1], dir_of(canary), canary_gen)
        expect_rev2_value(canary, decode_offer_disk(canary_final))

        # 场景 C：另一端在"回执已送达但应答丢失"窗口被杀。
        rc, out = proxy.run(other, nodes[other][1], dir_of(other), other_gen, crash="after-receipt")
        require(rc == CRASH_EXIT_CODE, f"{other} 应在回执后崩溃，实际 {rc}: {out}")
        other_crashed = proxy.status(other, nodes[other][1], dir_of(other), other_gen)
        # after-receipt 时服务端已落账，但进程在更新本地阶段前被杀，故仍是 applying。
        require(other_crashed["stage"] == "applying", "回执后崩溃应保留 applying 待重启确认")
        crashed_seq = other_crashed["pending"]["seq"]
        server_offer = next(o for o in control.subscriber(other)["offers"] if o["seq"] == crashed_seq)
        require(server_offer.get("received_ms") is not None, "回执应已在服务端持久化")
        server_received_ms = server_offer["received_ms"]
        print(f"⑨ 修订 2 全量发布；{canary} 正常升级，{other} 回执已送达但应答丢失、进程被杀")

        # 两端的回执都已在服务端持久（含崩溃那笔），门槛满足，可扩大并切稳。
        control.advance(release3["id"], "widen")
        control.advance(release3["id"], "settle")
        require(control.overview()["channel"]["stable_release"] == release3["id"], "修订 2 应成为新稳态")
        print("⑩ 即使一端在回执后崩溃，服务端回执仍计入门槛，发布正常切稳")

        # 重启崩溃端：补送命中同一笔持久回执。
        rc, out = proxy.run(other, nodes[other][1], dir_of(other), other_gen)
        require(rc == 0, f"{other} 重启失败：{out}")
        other_final = proxy.verify(other, nodes[other][1], dir_of(other), other_gen)
        require(other_final["stage"] == "acked", f"{other} 重启后应 acked")
        require(other_final["current"]["seq"] == crashed_seq, "必须复用同一领取序号")
        require(other_final["current"]["received_ms"] == server_received_ms,
                "补送必须命中同一笔持久回执（received_ms 不变）")
        require(other_final["current"]["replayed"] is True, "回执重放应标记 replayed=True")
        expect_rev2_value(other, decode_offer_disk(other_final))
        print(f"⑪ {other} 重启补送 → 命中同一笔回执（replayed=True，received_ms 不变），落盘为代际 {other_gen} 制品")

        # -- 两代代理独立复验 + 运行版本查询位置 ------------------------
        finals = {canary: (canary_final, canary_gen), other: (other_final, other_gen)}
        for node, (report, generation) in finals.items():
            # --strict 在收敛完成后必须通过（磁盘 == 回执归属摘要）。
            strict_report = proxy.verify_strict(node, nodes[node][1], dir_of(node), generation)
            require(strict_report["disk_matches_receipt"] is True, f"{node} 严格复验应确认磁盘与回执一致")
            status = proxy.status(node, nodes[node][1], dir_of(node), generation)
            require(report["disk_matches_receipt"] is True, f"{node} 落盘摘要应与回执归属一致")
            require(report["generation"] == generation, f"{node} 运行代际应可查")
            require(Path(report["version_file"]).exists(), f"{node} VERSION 文件应存在")
            version_text = Path(report["version_file"]).read_text(encoding="utf-8")
            require(f"generation={generation}" in version_text and "version=" in version_text,
                    f"{node} 运行版本应可从 VERSION 文件查到")
            require(status["agent_version"] == report["agent_version"], f"{node} status 应回显运行版本")
        print("⑫ 两代代理复验通过：落盘内容 == 回执归属摘要；运行版本见 VERSION 文件与 status/verify 输出")

    print("\n全部演练通过。")
    print(f"  服务端状态库 : {state_db}")
    print(f"  现代代理目录 : {modern_dir}  (state.json / config.json / VERSION / journal.log)")
    print(f"  旧代代理目录 : {legacy_dir}")
    if args.keep:
        print(f"临时目录已保留：{temp_root}")
    else:
        print(f"（临时目录：{temp_root}，加 --keep 可保留）")


if __name__ == "__main__":
    main()
