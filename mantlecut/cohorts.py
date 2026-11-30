from .wire import digest


def freeze(db, slug, release, fraction, endpoints):
    ranked = sorted(endpoints, key=lambda endpoint: (digest(f"{slug}/{release}/{endpoint['node']}".encode()), endpoint["node"]))
    count = (len(ranked) * fraction + 99) // 100
    db.executemany(
        "INSERT INTO seats(release, slug, node, rank, trial, step, site) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            # 试发席位落在第 0 步；其余席位先不激活（step 为 NULL），等待扩大时再分配步号。
            (release, slug, endpoint["node"], rank, rank <= count, 0 if rank <= count else None,
             endpoint["tags"].get("site"))
            for rank, endpoint in enumerate(ranked, 1)
        ),
    )
    return count


def status(db, release):
    rows = db.execute(
        """SELECT s.node, s.rank, s.trial, s.step, s.site, u.paused,
             (SELECT state FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release ORDER BY seq DESC LIMIT 1) AS latest,
             (SELECT seq FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release AND state = 'applied' ORDER BY seq DESC LIMIT 1) AS applied_seq
           FROM seats s JOIN subscribers u ON u.slug = s.slug AND u.node = s.node
           WHERE s.release = ? ORDER BY s.rank""", (release,),
    )
    return [
        dict(row, trial=bool(row["trial"]), paused=bool(row["paused"]))
        for row in rows
    ]


def steps(db, release):
    rows = db.execute(
        """SELECT w.step, w.site, w.created_ms,
             (SELECT COUNT(*) FROM seats s WHERE s.release = w.release AND s.step = w.step) AS seats,
             (SELECT COUNT(*) FROM seats s WHERE s.release = w.release AND s.step = w.step
                AND EXISTS (SELECT 1 FROM offers o WHERE o.slug = s.slug AND o.node = s.node
                            AND o.release = s.release AND o.state = 'applied')) AS confirmed
           FROM widen_steps w WHERE w.release = ? ORDER BY w.step""",
        (release,),
    )
    return [dict(row) for row in rows]
