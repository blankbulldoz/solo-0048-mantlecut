"""代理本地状态的持久化。

状态目录布局::

    <dir>/
      state.json        # 收敛状态（原子写入、重启后可读回）
      config.json       # 当前已应用并落盘的配置制品字节
      VERSION           # 写入该状态的代理代际与版本
      journal.log       # 追加式动作流水（仅用于追溯，不参与收敛判定）

所有对 ``state.json`` 的更新都经过"临时文件 + fsync + os.replace"，
保证进程在任意时刻被杀都只会留下上一个完整版本或新版本，不会出现半写文件。
"""

import json
import os
import tempfile
from pathlib import Path

STATE_NAME = "state.json"
CONFIG_NAME = "config.json"
VERSION_NAME = "VERSION"
JOURNAL_NAME = "journal.log"

# 收敛状态机阶段。
STAGE_IDLE = "idle"            # 还没有任何已应用配置
STAGE_APPLYING = "applying"    # 制品已落盘，回执尚未确认
STAGE_ACKED = "acked"          # 服务端已确认 applied 回执
STAGE_REJECTED = "rejected"    # 服务端记录了 rejected 终局


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # 某些文件系统不支持目录 fsync，不影响 replace 本身的原子性。
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


class Store:
    """以 JSON 文件承载的可重开收敛状态。"""

    def __init__(self, directory: Path, generation: int, version: str):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.state_path = self.directory / STATE_NAME
        self.config_path = self.directory / CONFIG_NAME
        self.version_path = self.directory / VERSION_NAME
        self.journal_path = self.directory / JOURNAL_NAME
        self.generation = generation
        self.version = version
        self.state = self._load()
        self._write_version()

    def _load(self) -> dict:
        if not self.state_path.exists():
            return {
                "generation": self.generation,
                "agent_version": self.version,
                "stage": STAGE_IDLE,
                "applied_seq": 0,
                "current": None,
                "pending": None,
                "history": [],
            }
        with self.state_path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
        # 用当前进程信息刷新运行版本线索，但保留既有收敛事实。
        state["generation"] = self.generation
        state["agent_version"] = self.version
        return state

    def _write_version(self) -> None:
        _atomic_write(
            self.version_path,
            f"generation={self.generation}\nversion={self.version}\n".encode("utf-8"),
        )

    def save(self) -> None:
        _atomic_write(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"))

    def journal(self, event: str, **detail) -> None:
        record = {"event": event, **detail}
        with self.journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    # -- 配置制品落盘 -----------------------------------------------------

    def write_config(self, raw: bytes) -> None:
        _atomic_write(self.config_path, raw)

    def read_config_bytes(self) -> bytes | None:
        if not self.config_path.exists():
            return None
        return self.config_path.read_bytes()

    # -- 收敛事实访问 -----------------------------------------------------

    @property
    def stage(self) -> str:
        return self.state["stage"]

    @property
    def applied_seq(self) -> int:
        return int(self.state["applied_seq"])

    @property
    def pending(self) -> dict | None:
        return self.state["pending"]

    @property
    def current(self) -> dict | None:
        return self.state["current"]

    def mark_applying(self, offer: dict, raw: bytes) -> None:
        self.write_config(raw)
        self.state["pending"] = {
            "seq": offer["seq"],
            "sha256": offer["sha256"],
            "revision": offer["revision"],
            "release": offer["release"],
            "expires_ms": offer["expires_ms"],
        }
        self.state["stage"] = STAGE_APPLYING
        self.save()

    def mark_acked(self, ack: dict, offer: dict) -> None:
        entry = {
            "seq": offer["seq"],
            "sha256": offer["sha256"],
            "revision": offer["revision"],
            "release": offer["release"],
            "result": ack["result"],
            "received_ms": ack["received_ms"],
            "replayed": ack.get("replayed", False),
        }
        history = self.state["history"]
        if not any(item["seq"] == entry["seq"] for item in history):
            history.append(entry)
        self.state["applied_seq"] = max(self.applied_seq, offer["seq"])
        self.state["current"] = entry
        self.state["pending"] = None
        self.state["stage"] = STAGE_ACKED
        self.save()

    def mark_rejected(self, ack: dict, offer: dict) -> None:
        entry = {
            "seq": offer["seq"],
            "sha256": offer["sha256"],
            "revision": offer["revision"],
            "release": offer["release"],
            "result": "rejected",
            "reason": ack.get("reason"),
            "received_ms": ack["received_ms"],
            "replayed": ack.get("replayed", False),
        }
        history = self.state["history"]
        if not any(item["seq"] == entry["seq"] for item in history):
            history.append(entry)
        self.state["pending"] = None
        self.state["stage"] = STAGE_REJECTED
        self.save()
