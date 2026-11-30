from .wire import digest


def freeze(db, slug, release, fraction, endpoints):
    ranked = sorted(endpoints, key=lambda endpoint: (digest(f"{slug}/{release}/{endpoint['node']}".encode()), endpoint["node"]))
    count = (len(ranked) * fraction + 99) // 100
    db.executemany(
        "INSERT INTO seats(release, slug, node, rank, trial) VALUES (?, ?, ?, ?, ?)",
        ((release, slug, endpoint["node"], rank, rank <= count) for rank, endpoint in enumerate(ranked, 1)),
    )
    return count


def status(db, release, now):
    rows = db.execute(
        """SELECT s.node, s.rank, s.trial, u.paused,
             (SELECT state FROM offers o WHERE o.slug = s.slug AND o.node = s.node
              AND o.release = s.release ORDER BY seq DESC LIMIT 1) AS latest,
             (SELECT o.seq FROM offers o JOIN receipts a ON a.seq = o.seq
              WHERE o.slug = s.slug AND o.node = s.node AND o.release = s.release
              AND o.state = 'applied' AND a.result = 'applied'
              ORDER BY o.seq DESC LIMIT 1) AS applied_seq,
             (SELECT a.received_ms FROM offers o JOIN receipts a ON a.seq = o.seq
              WHERE o.slug = s.slug AND o.node = s.node AND o.release = s.release
              AND o.state = 'applied' AND a.result = 'applied'
              ORDER BY o.seq DESC LIMIT 1) AS applied_ms
           FROM seats s JOIN subscribers u ON u.slug = s.slug AND u.node = s.node
           WHERE s.release = ? ORDER BY s.rank""", (release,),
    )
    window = db.execute("SELECT evidence_ttl_ms FROM releases WHERE id = ?", (release,)).fetchone()["evidence_ttl_ms"]
    seats = []
    for row in rows:
        seat = dict(row, trial=bool(row["trial"]), paused=bool(row["paused"]))
        seat["evidence_fresh"] = seat["applied_ms"] is None or window is None or now - seat["applied_ms"] <= window
        seats.append(seat)
    return seats
