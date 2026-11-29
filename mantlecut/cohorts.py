import json

from .wire import digest


def freeze(db, slug, release, fraction, endpoints):
    ranked = sorted(endpoints, key=lambda endpoint: (digest(f"{slug}/{release}/{endpoint['node']}".encode()), endpoint["node"]))
    count = (len(ranked) * fraction + 99) // 100
    db.executemany(
        "INSERT INTO seats(release, slug, node, rank, trial) VALUES (?, ?, ?, ?, ?)",
        ((release, slug, endpoint["node"], rank, rank <= count) for rank, endpoint in enumerate(ranked, 1)),
    )
    return count


def _seat(row):
    tags = json.loads(row["tags"]) if row["tags"] else {}
    return dict(row, trial=bool(row["trial"]), paused=bool(row["paused"]),
                withdrawn=row["withdrawn_ms"] is not None, site=tags.get("site"),
                pin=row["pin_release"])


def status(db, release):
    rows = db.execute(
        """SELECT s.node, s.rank, s.trial, s.withdrawn_ms, s.pin_release, u.paused, u.tags,
             (SELECT state FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release ORDER BY seq DESC LIMIT 1) AS latest,
             (SELECT seq FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release AND state = 'applied' ORDER BY seq DESC LIMIT 1) AS applied_seq
           FROM seats s JOIN subscribers u ON u.slug = s.slug AND u.node = s.node
           WHERE s.release = ? ORDER BY s.rank""", (release,),
    )
    return [_seat(row) for row in rows]


def set_withdrawn(db, release, nodes, now):
    db.executemany(
        "UPDATE seats SET withdrawn_ms = ? WHERE release = ? AND node = ?",
        ((now, release, node) for node in nodes),
    )


def clear_withdrawn(db, release, nodes):
    db.executemany(
        "UPDATE seats SET withdrawn_ms = NULL, pin_release = NULL WHERE release = ? AND node = ?",
        ((release, node) for node in nodes),
    )


def station_summary(seats):
    """按标签站点归并本轮席位，供收尾核对；不依赖席位排名。"""
    groups = {}
    for seat in seats:
        groups.setdefault(seat["site"], []).append(seat)
    summary = []
    for site, members in sorted(groups.items(), key=lambda item: (item[0] is None, item[0] or "")):
        withdrawn = [seat for seat in members if seat["withdrawn"]]
        summary.append({
            "site": site,
            "nodes": [seat["node"] for seat in members],
            "withdrawn": bool(withdrawn) and len(withdrawn) == len(members),
            "withdrawn_nodes": [seat["node"] for seat in withdrawn],
            "applied": sum(1 for seat in members if seat["applied_seq"] is not None),
        })
    return summary


def accounting(seats):
    """收尾计入口径：撤回站点不计入分母，已签收回执保留为历史证据。"""
    withdrawal = [seat for seat in seats if seat["withdrawn"]]
    return {
        "counted": [seat["node"] for seat in seats if not seat["withdrawn"]],
        "excluded": [seat["node"] for seat in withdrawal],
        "signed_before_withdrawal": [seat["node"] for seat in withdrawal if seat["applied_seq"] is not None],
        "unsigned_before_withdrawal": [seat["node"] for seat in withdrawal if seat["applied_seq"] is None],
    }
