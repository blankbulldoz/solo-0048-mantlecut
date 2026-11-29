from .wire import digest


def freeze(db, slug, release, fraction, endpoints):
    ranked = sorted(endpoints, key=lambda endpoint: (digest(f"{slug}/{release}/{endpoint['node']}".encode()), endpoint["node"]))
    count = (len(ranked) * fraction + 99) // 100
    db.executemany(
        "INSERT INTO seats(release, slug, node, rank, trial) VALUES (?, ?, ?, ?, ?)",
        ((release, slug, endpoint["node"], rank, rank <= count) for rank, endpoint in enumerate(ranked, 1)),
    )
    return count


def _counted_delivery(db, release, node):
    """只认目标未变、字节未变、仍然计入灰度的离线交付结果。"""
    return db.execute(
        """SELECT 1 FROM deliveries d JOIN delivery_receipts r ON r.package = d.package
           WHERE d.release = ? AND d.node = ? AND r.result = 'applied' AND r.counted = 1 LIMIT 1""",
        (release, node),
    ).fetchone()


def _applied_delivery(db, release, node):
    """曾经带回成功应用结果，无论是否仍计入灰度。"""
    return db.execute(
        """SELECT 1 FROM deliveries d JOIN delivery_receipts r ON r.package = d.package
           WHERE d.release = ? AND d.node = ? AND r.result = 'applied' LIMIT 1""",
        (release, node),
    ).fetchone()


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
    result = []
    for row in rows:
        seat = dict(row, trial=bool(row["trial"]), paused=bool(row["paused"]))
        seat["offline_seq"] = bool(_counted_delivery(db, release, seat["node"]))
        seat["offline_history"] = bool(_applied_delivery(db, release, seat["node"])) and not seat["offline_seq"]
        seat["confirmed"] = seat["applied_seq"] is not None or seat["offline_seq"]
        result.append(seat)
    return result
