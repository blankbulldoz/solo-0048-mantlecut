"""冻结席位、应用进度与切稳兼容视图。

席位在发布启动时冻结；此后登记的端不会进入本轮席位，只会继续领取稳态。
切稳会把本轮版本变成全体端的稳态，因此未在席位内的晚登记端也必须能在切稳前被看见。
"""

from . import subscribers, wire
from .documents import parse
from .errors import conflict
from .wire import digest


def freeze(db, slug, release, fraction, endpoints):
    ranked = sorted(endpoints, key=lambda endpoint: (digest(f"{slug}/{release}/{endpoint['node']}".encode()), endpoint["node"]))
    count = (len(ranked) * fraction + 99) // 100
    db.executemany(
        "INSERT INTO seats(release, slug, node, rank, trial) VALUES (?, ?, ?, ?, ?)",
        ((release, slug, endpoint["node"], rank, rank <= count) for rank, endpoint in enumerate(ranked, 1)),
    )
    return count


def status(db, release):
    rows = db.execute(
        """SELECT s.node, s.rank, s.trial, u.paused,
             (SELECT state FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release ORDER BY seq DESC LIMIT 1) AS latest,
             (SELECT seq FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release AND state = 'applied' ORDER BY seq DESC LIMIT 1) AS applied_seq
           FROM seats s JOIN subscribers u ON u.slug = s.slug AND u.node = s.node
           WHERE s.release = ? ORDER BY s.rank""", (release,),
    )
    return [dict(row, trial=bool(row["trial"]), paused=bool(row["paused"])) for row in rows]


def readiness(db, slug, release):
    """核对切稳后将成为稳态的版本能否被每个已登记端表达。

    覆盖全部注册端（含暂停端与晚登记端），因为切稳后它们都会拿到这份版本。
    已有回执证据不受影响；这里只回答“这台机器是否准备好了”。
    """
    row = db.execute(
        "SELECT v.base, v.layers FROM releases r JOIN revisions v ON v.id = r.revision WHERE r.id = ? AND r.slug = ?",
        (release, slug),
    ).fetchone()
    if row is None:
        return {"endpoints": [], "blockers": [], "by_node": {}}
    base, layers = parse(row["base"]), parse(row["layers"])
    endpoints, blockers, by_node = [], [], {}
    for subscriber in subscribers.list_subscribers(db, slug):
        gap = wire.readiness(base, layers, subscriber["tags"], subscriber["wire"])
        # 已暂停端此刻不取件，但切稳成稳态后恢复时仍会拿到这份版本，因此同样要算作未就绪。
        endpoints.append(dict(subscriber, ready=gap is None, gap=gap))
        by_node[subscriber["node"]] = gap
        if gap is not None:
            blockers.append(subscriber["node"])
    return {"endpoints": endpoints, "blockers": blockers, "by_node": by_node}


def require_ready(db, slug, release):
    """切稳是全体端共同换到新稳态，未就绪端必须在此处挡住，而不是等切稳后才暴露。"""
    report = readiness(db, slug, release)
    if report["blockers"]:
        first = report["blockers"][0]
        gap = report["by_node"][first]
        detail = "、".join(gap["fields"]) or gap["message"]
        raise conflict(
            "subscribers_not_ready",
            f"切稳会把这些端换成它们无法表达的版本：{'、'.join(report['blockers'][:10])}"
            f"（例如 {first} 的 {detail}）",
        )
    return report
