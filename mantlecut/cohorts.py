from .wire import digest


def freeze(db, slug, release, fraction, endpoints):
    ranked = sorted(endpoints, key=lambda endpoint: (digest(f"{slug}/{release}/{endpoint['node']}".encode()), endpoint["node"]))
    count = (len(ranked) * fraction + 99) // 100
    db.executemany(
        "INSERT INTO seats(release, slug, node, rank, trial) VALUES (?, ?, ?, ?, ?)",
        ((release, slug, endpoint["node"], rank, rank <= count) for rank, endpoint in enumerate(ranked, 1)),
    )
    return count


def mark_missed(db, release, slug, node, now):
    """预约领取件在激活窗口内未完成应用，该端本轮试发退回稳态。"""
    db.execute(
        "INSERT OR IGNORE INTO rollout_misses(release, slug, node, at_ms) VALUES (?, ?, ?, ?)",
        (release, slug, node, now),
    )


def missed_nodes(db, release):
    return {row["node"] for row in db.execute("SELECT node FROM rollout_misses WHERE release = ?", (release,))}


def status(db, release):
    rows = db.execute(
        """SELECT s.node, s.rank, s.trial, u.paused,
             (SELECT state FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release ORDER BY seq DESC LIMIT 1) AS latest,
             (SELECT seq FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release AND state = 'applied' ORDER BY seq DESC LIMIT 1) AS applied_seq,
             EXISTS(SELECT 1 FROM rollout_misses m WHERE m.release = s.release AND m.node = s.node) AS missed
           FROM seats s JOIN subscribers u ON u.slug = s.slug AND u.node = s.node
           WHERE s.release = ? ORDER BY s.rank""", (release,),
    )
    return [dict(row, trial=bool(row["trial"]), paused=bool(row["paused"]), missed=bool(row["missed"])) for row in rows]
