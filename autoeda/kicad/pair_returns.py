"""Place nearby ground stitches after the paired traces have been fixed."""

import math


def measure(design, dump, fills):
    """Recheck all pair vias from the saved board, including orientation branches."""
    cfg = design["routing"]
    board = design["board"]
    ground = board.get("stack", {}).get("ground", "GND")
    nets = {
        n
        for ch in cfg["channels"]
        if ch.get("route", True)
        for leg in ch["legs"]
        for n in leg["nets"]
    }
    layers = dump["copper_layers"]
    candidates = []
    for v in dump["vias"]:
        if v["net"] != ground or {v["top"], v["bottom"]} != {layers[0], layers[-1]}:
            continue
        planes = [
            l
            for l in board.get("planes", [])
            if (ground, l) in fills and fills[ground, l].contains(v["at"])
        ]
        if planes:
            candidates.append((v["at"], planes))
    rows = []
    for v in dump["vias"]:
        if v["net"] not in nets:
            continue
        entry = {"net": v["net"], "at": v["at"], "nearby": False}
        if candidates:
            distance, p, planes = min(
                (math.dist(v["at"], p), p, planes) for p, planes in candidates
            )
            entry.update(
                ground_at=p,
                distance_mm=round(distance, 4),
                ground_planes=planes,
                nearby=distance <= cfg["return_vias_mm"],
            )
        rows.append(entry)
    return {
        "sites": rows,
        "missing": sum(not r["nearby"] for r in rows),
        "limit_mm": cfg["return_vias_mm"],
        "status": "unverified",
        "scope": "Through via proximity and ground fill only. Check reference changes separately.",
    }


def sites(point, low, high):
    """Sample rings, including the outer limit, in deterministic order."""
    steps = max(0, math.ceil((high - low) / 0.1))
    if low > high:
        return
    for i in range(steps + 1):
        r = min(high, low + 0.1 * i)
        for j in range(24):
            a = math.tau * (j + 0.5 * (i % 2)) / 24
            yield tuple(
                round(p + r * delta, 6)
                for p, delta in zip(point, (math.cos(a), math.sin(a)))
            )


def plan(items, existing, ground, diameter, drill, limit, clearance, planes, legal):
    """Every new via must land in ground fill and pass the router's exact checks."""
    if type(limit) not in (float, int) or not 0 < limit <= 5:
        raise ValueError("return_vias_mm must be a distance in (0, 5] mm")
    added, records = [], []
    available = list(existing)
    for via in items:
        if via["kind"] != "via" or via["net"] == ground:
            continue
        c = via["c"]
        row = {"net": via["net"], "at": c, "action": "missing"}
        records.append(row)
        near = sorted(
            (math.dist(c, p), p) for p in available if math.dist(c, p) <= limit
        )
        match = next((p for _, p in near if planes(p)), None)
        if match is None:
            minimum = (via["d"] + diameter) / 2 + clearance(via["net"]) + 0.001
            for p in sites(c, minimum, limit):
                if math.dist(c, p) > limit or not planes(p):
                    continue
                candidate = {
                    "kind": "via",
                    "net": ground,
                    "d": diameter,
                    "drill": drill,
                    "c": p,
                }
                if not legal(candidate):
                    continue
                available.append(p)
                added.append(candidate)
                match = p
                row["action"] = "added"
                break
        else:
            row["action"] = "reused"
        if match is not None:
            row.update(
                ground_at=match,
                distance_mm=round(math.dist(c, match), 4),
                ground_planes=planes(match),
            )
    return added, {
        "limit_mm": limit,
        "added": len(added),
        "sites": records,
        "missing": sum(r["action"] == "missing" for r in records),
        "status": "unverified",
    }
