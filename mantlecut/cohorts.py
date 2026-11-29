import json

from . import coverage
from .wire import digest


def plan(slug, release, fraction, endpoints, requirements):
    """计算确定性试发名单，并在冻结前暴露覆盖冲突。"""
    ranked = sorted(
        endpoints,
        key=lambda endpoint: (digest(f"{slug}/{release}/{endpoint['node']}".encode()), endpoint["node"]),
    )
    budget = (len(ranked) * fraction + 99) // 100
    required_nodes = coverage.assert_satisfiable(requirements, ranked, budget)
    required_ranks = {next(rank for rank, endpoint in enumerate(ranked, 1) if endpoint["node"] == node)
                      for node in required_nodes}
    trial_nodes = [endpoint["node"] for rank, endpoint in enumerate(ranked, 1)
                   if rank <= budget or rank in required_ranks]
    return {"ranked": ranked, "budget": budget, "required": required_nodes, "trial_nodes": trial_nodes}


def freeze(db, slug, release, plan):
    trial_nodes = set(plan["trial_nodes"])
    db.executemany(
        "INSERT INTO seats(release, slug, node, rank, trial) VALUES (?, ?, ?, ?, ?)",
        ((release, slug, endpoint["node"], rank, endpoint["node"] in trial_nodes)
         for rank, endpoint in enumerate(plan["ranked"], 1)),
    )
    return len(trial_nodes)


def status(db, release):
    rows = db.execute(
        """SELECT s.node, s.rank, s.trial, u.paused, u.wire, u.tags AS tag_text,
             (SELECT state FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release ORDER BY seq DESC LIMIT 1) AS latest,
             (SELECT seq FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release AND state = 'applied' ORDER BY seq DESC LIMIT 1) AS applied_seq
           FROM seats s JOIN subscribers u ON u.slug = s.slug AND u.node = s.node
           WHERE s.release = ? ORDER BY s.rank""", (release,),
    )
    result = []
    for row in rows:
        seat = {key: row[key] for key in row.keys() if key != "tag_text"}
        seat["tags"] = json.loads(row["tag_text"])
        seat["trial"] = bool(row["trial"])
        seat["paused"] = bool(row["paused"])
        result.append(seat)
    return result
