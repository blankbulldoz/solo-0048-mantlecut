"""等待中的领取请求与控制面变更之间的进程内广播。

长轮询请求在挂起期间不持有 SQLite 事务；控制面写事务提交后按配置线
``publish`` 一次，所有挂在该线上的等待拉取线程会立即醒来重新判定目标。

每条配置线维护一个单调递增的变更版本号。等待者用 :meth:`wait_changed`
携带自己上次见到的版本：版本已前进则立即返回，否则在条件变量上等待。
“检查版本”与“进入等待”在同一把条件锁内完成，因此发布与等待之间不存在
丢失唤醒的窗口。定时复查仍是兜底路径（例如进程内未经 ``publish`` 的状态
变化），由调用方按节拍重新读取持久状态。
"""

import threading


class WaitHub:
    def __init__(self):
        self._conditions: dict[str, threading.Condition] = {}
        self._versions: dict[str, int] = {}
        self._guard = threading.Lock()

    def _entry(self, slug: str):
        with self._guard:
            condition = self._conditions.get(slug)
            if condition is None:
                condition = threading.Condition(threading.Lock())
                self._conditions[slug] = condition
                self._versions[slug] = 0
            return condition

    def version(self, slug: str) -> int:
        with self._guard:
            return self._versions.get(slug, 0)

    def publish(self, slug: str) -> None:
        """通知一条配置线上的全部等待者：目标或端状态可能已经变化。"""
        condition = self._entry(slug)
        with condition:
            self._versions[slug] = self._versions.get(slug, 0) + 1
            condition.notify_all()

    def wait_changed(self, slug: str, timeout: float, since: int) -> bool:
        """等待该线版本超过 ``since``，或至多等待 ``timeout`` 秒。

        返回是否观察到新版本。虚假唤醒和超时都返回 ``False``，由调用方
        重新读取状态后决定继续等待还是结束。
        """
        condition = self._entry(slug)
        with condition:
            if self._versions.get(slug, 0) > since:
                return True
            condition.wait(timeout)
            return self._versions.get(slug, 0) > since
