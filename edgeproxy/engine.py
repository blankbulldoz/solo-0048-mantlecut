"""代理收敛引擎。

核心不变量：

1. 配置先落盘、状态先持久化，再发回执；因此"回执没收到"时本地已经是新配置，
   重启后只需要补送同一笔回执（服务端幂等，重送返回 replayed）。
2. 以领取序号 ``seq`` 作为单调水位：服务端撤回后可能下发编号更晚但内容更旧的
   稳态配置。任何 ``seq <= 已应用序号`` 的领取件都不能再触发一次"应用"，
   防止旧配置覆盖本地已经生效的较新结果。
3. 重启不依赖内存：所有判定都从 :class:`~edgeproxy.store.Store` 读回。
"""

import base64
import hashlib
import sys

from .client import BusinessReject, TransportError
from .store import STAGE_APPLYING

# 注入崩溃使用的专用退出码，便于演练脚本识别"这是被故意打断的"。
CRASH_EXIT_CODE = 42

# 落盘后、发送回执前的业务拒绝：这些终局意味着该领取件不可能再被确认。
TERMINAL_REJECTS = {"superseded_offer", "offer_expired", "paused_subscriber", "receipt_conflict"}


class Engine:
    def __init__(self, client, store, *, crash=None, log=None):
        self.client = client
        self.store = store
        # crash: None 或 "before-receipt" / "after-receipt"，仅触发一次。
        self.crash = crash
        self._crash_spent = False
        # 日志默认走 stderr，保证 stdout 只承载机器可读的 JSON 结果。
        self.log = log if log is not None else (lambda message: print(message, file=sys.stderr))

    @classmethod
    def for_verify(cls, store, *, log=None):
        """只做本地复验，不需要网络客户端。"""
        return cls(None, store, log=log)

    # -- 工具 -------------------------------------------------------------

    def _decode(self, offer: dict) -> bytes:
        raw = base64.b64decode(offer["body_b64"], validate=True)
        if hashlib.sha256(raw).hexdigest() != offer["sha256"]:
            raise RuntimeError(f"领取件 seq={offer['seq']} 的字节摘要不匹配，拒绝应用")
        return raw

    def _maybe_crash(self, point: str) -> None:
        if self.crash == point and not self._crash_spent:
            self._crash_spent = True
            self.store.journal("injected_crash", point=point, stage=self.store.stage)
            self.log(f"[故障注入] 在 {point} 窗口终止进程（退出码 {CRASH_EXIT_CODE}）")
            sys.stdout.flush()
            sys.exit(CRASH_EXIT_CODE)

    # -- 启动恢复 ---------------------------------------------------------

    def reconcile(self) -> None:
        """进程启动时调用：把上次未确认的应用补收敛到终态。"""
        self.log(f"启动恢复：当前阶段 {self.store.stage}，已应用水位 seq={self.store.applied_seq}")
        if self.store.stage != STAGE_APPLYING:
            self._verify_disk()
            return
        pending = self.store.pending
        if pending is None:
            raise RuntimeError("applying 阶段缺少 pending 领取件记录")
        self.log(f"发现落盘但未确认的领取件 seq={pending['seq']}，补送回执")
        self._send_applied_receipt(pending)

    def _verify_disk(self) -> None:
        current = self.store.current
        if current is None:
            return
        raw = self.store.read_config_bytes()
        if raw is None:
            raise RuntimeError("状态声称已有当前配置，但磁盘缺少 config.json")
        digest = hashlib.sha256(raw).hexdigest()
        if digest != current["sha256"]:
            raise RuntimeError("磁盘配置摘要与已确认记录不一致")
        self.log(f"磁盘配置复验通过：seq={current['seq']} sha256={digest[:12]}…")

    # -- 单轮收敛 ---------------------------------------------------------

    def converge_once(self) -> dict:
        """执行一次 pull → 必要时应用 → 回执，返回本轮结果摘要。"""
        try:
            answer = self.client.pull()
        except TransportError as exc:
            self.store.journal("pull_transport_error", message=str(exc))
            raise

        kind = answer.get("kind")
        if kind == "idle":
            self.store.journal("pull_idle", reason=answer.get("reason"), release=answer.get("release"))
            self.log(f"无待应用领取件：{answer.get('reason')}")
            return {"action": "idle", "reason": answer.get("reason"), "release": answer.get("release")}
        if kind != "offer":
            raise RuntimeError(f"未知的领取响应 kind={kind!r}")

        seq = answer["seq"]
        # 单调水位保护：旧序号（撤回后补发的更旧稳态）不得重新应用覆盖新结果。
        if seq <= self.store.applied_seq:
            self.store.journal("stale_offer_skipped", seq=seq, applied_seq=self.store.applied_seq)
            self.log(f"领取件 seq={seq} 不高于已应用水位 {self.store.applied_seq}，跳过应用")
            return {"action": "skipped_stale", "seq": seq, "applied_seq": self.store.applied_seq}

        raw = self._decode(answer)
        # 先真正落盘并把 applying 状态持久化，再谈回执。
        self.store.mark_applying(answer, raw)
        self.store.journal("config_applied_to_disk", seq=seq, revision=answer["revision"], release=answer["release"])
        self.log(f"已落盘配置：seq={seq} revision={answer['revision']} release={answer['release']}")

        pending = self.store.pending
        self._maybe_crash("before-receipt")
        return self._send_applied_receipt(pending)

    def _send_applied_receipt(self, pending: dict) -> dict:
        try:
            ack = self.client.receipt(pending["seq"], pending["sha256"], "applied")
        except BusinessReject as reject:
            return self._handle_receipt_reject(pending, reject)
        except TransportError:
            # 回执可能已经到达服务端，只是应答丢失。状态保持 applying，
            # 留给下一次启动/下一轮幂等补送。
            self.store.journal("receipt_transport_uncertain", seq=pending["seq"])
            self.log(f"回执 seq={pending['seq']} 传输结果不确定，保留 applying 待补送")
            raise

        self._maybe_crash("after-receipt")
        self.store.mark_acked(ack, pending)
        self.store.journal(
            "receipt_confirmed",
            seq=pending["seq"],
            replayed=ack.get("replayed", False),
            received_ms=ack["received_ms"],
        )
        self.log(
            f"回执已归属：seq={pending['seq']} replayed={ack.get('replayed', False)} "
            f"received_ms={ack['received_ms']}"
        )
        return {"action": "acked", "seq": pending["seq"], "replayed": ack.get("replayed", False), "ack": ack}

    def _handle_receipt_reject(self, pending: dict, reject: BusinessReject) -> dict:
        self.store.journal("receipt_rejected", seq=pending["seq"], code=reject.code, message=reject.message)
        if reject.code in TERMINAL_REJECTS:
            # 领取件已失效（撤回/过期/暂停/终局冲突）。记录但不改写已确认水位，
            # 下一轮 pull 会拿到服务端当前目标。
            self.store.mark_rejected(
                {"result": "rejected", "reason": reject.message, "received_ms": None, "replayed": False},
                pending,
            )
            self.log(f"领取件 seq={pending['seq']} 已终局失效：{reject.code}，等待重新领取")
            return {"action": "terminal_reject", "seq": pending["seq"], "code": reject.code}
        raise RuntimeError(f"回执被未预期的业务错误拒绝：{reject.code} {reject.message}")

    # -- 复验 -------------------------------------------------------------

    def verify(self) -> dict:
        """复验本地落盘内容、回执归属与运行版本线索。"""
        current = self.store.current
        pending = self.store.pending
        disk = self.store.read_config_bytes()
        disk_sha = hashlib.sha256(disk).hexdigest() if disk is not None else None
        result = {
            "stage": self.store.stage,
            "applied_seq": self.store.applied_seq,
            "generation": self.store.generation,
            "agent_version": self.store.version,
            "state_file": str(self.store.state_path),
            "config_file": str(self.store.config_path),
            "version_file": str(self.store.version_path),
            "journal_file": str(self.store.journal_path),
            "disk_present": disk is not None,
            "disk_sha256": disk_sha,
            "current": current,
            "pending": pending,
            "history": self.store.state["history"],
        }
        # 已确认窗口：磁盘应与最近一笔回执归属的摘要一致。
        result["disk_matches_receipt"] = bool(
            current is not None and disk_sha is not None and disk_sha == current["sha256"]
        )
        # 落盘但未确认窗口：磁盘应与待补送的 pending 摘要一致。
        result["disk_matches_pending"] = bool(
            pending is not None and disk_sha is not None and disk_sha == pending["sha256"]
        )
        return result
