"""Assembly motion, cable and print-stack checks from an optional design['motion'] plan.

    from autoeda.mech import motion
    motion.run(Path("boards/x"))          # board folder, run folder (out/runs/<id>) or design.json

The plan names rigid bodies as boxes in the mechanical frame (mm, origin at the outline's lower-left
corner, x right, y towards the back, z = 0 at the board's bottom face), every box drawn where the
part sits when assembled. Steps move bodies along sampled paths of offsets and rotations that end
where the step leaves them; children follow their parents. The checks:

* collisions and clearance at every sample of installation and of removal (reversed by default),
  with insertion strokes allowed only along the declared mating axis;
* tool, finger and latch access at the state where each is used; latches open while mating;
* each cable bound to named endpoints: route continuity, stiffener attachment at every pose,
  the contact face and pin 1 after folding, bend radius, flex twist, slack in motion and at rest,
  and pinching by later parts;
* user poses: grips against openings, simultaneous plugs and finger presses;
* thin printed and bonded stacks: installed adhesive, liners, compression, tolerances, slicer
  layers, unsupported spans and coupons for critical seats.

The result carries status passed, failed or unverified, findings in the fitcheck format and the
limits that always apply. See docs/fit-motion.md and autoeda/mech/motion_example.json.
"""
from __future__ import annotations

import math
from pathlib import Path

from autoeda.mech.fitcheck import finding, summarise
from autoeda.project import read

EPS = 1e-3                  # mm treated as touching
REPORT_MM = 2.0             # gaps up to clearance + this are measured for the step summary
DEFAULTS = {"clearance_mm": 0.2, "end_tol_mm": 0.05, "angle_tol_deg": 10.0, "end_allowance_mm": 1.0}
PRINT = {"layer_mm": 0.2, "first_layer_mm": 0.2, "min_layers": 3, "max_bridge_mm": 10.0}
LIMITS = [
    "Rigid nominal geometry from the declared boxes: no tolerances, deformation, snap or insertion forces.",
    "Gaps are separating-axis lower bounds at sampled poses.",
    "A cable's shape is modelled only on its installed route; in motion only its length is checked.",
    "Hands, grips, plugs and tools are declared envelopes, not measurements.",
    "Physical fit, slicer output and dry fits remain separate evidence.",
]


# ---- small vector and pose algebra (rows of a 3x3 matrix, translation) --------------------------------

def _add(a, b): return (a[0] + b[0], a[1] + b[1], a[2] + b[2])
def _sub(a, b): return (a[0] - b[0], a[1] - b[1], a[2] - b[2])
def _mul(a, k): return (a[0] * k, a[1] * k, a[2] * k)
def _dot(a, b): return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
def _cross(a, b): return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
def _norm(a): return math.sqrt(_dot(a, a))


def _unit(a, what="direction"):
    n = _norm(a)
    if n < 1e-9:
        raise ValueError(f"{what} has zero length")
    return _mul(a, 1 / n)


I3 = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
IDENT = (I3, (0.0, 0.0, 0.0))


def _rot(axis, deg):
    x, y, z = _unit(axis, "rotation axis")
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    k = 1 - c
    return ((c + x * x * k, x * y * k - z * s, x * z * k + y * s),
            (y * x * k + z * s, c + y * y * k, y * z * k - x * s),
            (z * x * k - y * s, z * y * k + x * s, c + z * z * k))


def _mv(m, v): return (_dot(m[0], v), _dot(m[1], v), _dot(m[2], v))
def _col(m, j): return (m[0][j], m[1][j], m[2][j])


def _mm(a, b):
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)) for i in range(3))


def _apply(pose, p): return _add(_mv(pose[0], p), pose[1])
def _compose(a, b): return (_mm(a[0], b[0]), _add(_mv(a[0], b[1]), a[1]))      # a after b


def _is_identity(pose, tol=1e-6):
    return all(abs(pose[0][i][j] - I3[i][j]) < tol for i in range(3) for j in range(3)) and _norm(pose[1]) < tol


def _key_pose(off, deg, pivot, axis):
    """x -> R (x - pivot) + pivot + off, in the assembled frame."""
    r = _rot(axis, deg) if deg else I3
    return (r, _sub(_add(pivot, off), _mv(r, pivot)))


def _basis(axis):
    a = _unit(axis)
    helper = (1.0, 0.0, 0.0) if abs(a[0]) < 0.9 else (0.0, 1.0, 0.0)
    u = _unit(_cross(a, helper))
    return a, u, _cross(a, u)


# ---- boxes: oriented boxes as (centre, axes, half extents) ---------------------------------------------

def _obb(box, pose=IDENT):
    lo, hi = box[:3], box[3:]
    return (_apply(pose, _mul(_add(lo, hi), 0.5)), (_col(pose[0], 0), _col(pose[0], 1), _col(pose[0], 2)),
            _mul(_sub(hi, lo), 0.5))


def _aabb(o):
    c, u, e = o
    r = [sum(e[i] * abs(u[i][k]) for i in range(3)) for k in range(3)]
    return tuple(c[k] - r[k] for k in range(3)) + tuple(c[k] + r[k] for k in range(3))


def _aabb_gap(a, b):
    return max(max(a[k] - b[k + 3], b[k] - a[k + 3]) for k in range(3))


def _gap(a, b):
    """Largest separation over the 15 separating axes: negative when the boxes overlap, and a lower
    bound on the distance between them when positive."""
    ca, ua, ea = a
    cb, ub, eb = b
    d = _sub(cb, ca)
    best = -math.inf
    for axis in list(ua) + list(ub) + [_cross(p, q) for p in ua for q in ub]:
        n = _norm(axis)
        if n < 1e-9:
            continue
        axis = _mul(axis, 1 / n)
        g = (abs(_dot(d, axis)) - sum(e * abs(_dot(u, axis)) for e, u in zip(ea, ua, strict=True))
             - sum(e * abs(_dot(u, axis)) for e, u in zip(eb, ub, strict=True)))
        best = max(best, g)
    return best


def _point_dist(p, o):
    c, u, e = o
    d = _sub(p, c)
    return math.sqrt(sum(max(abs(_dot(d, ui)) - ei, 0.0) ** 2 for ui, ei in zip(u, e, strict=True)))


def _prism(start, axis, width, length, turn=0.0):
    """A square prism of side `width` along `axis` from `start`, rotated `turn` degrees about it."""
    a, u, v = _basis(axis)
    if turn:
        r = _rot(a, turn)
        u, v = _mv(r, u), _mv(r, v)
    return (_add(start, _mul(a, length / 2)), (a, u, v), (length / 2, width / 2, width / 2))


# ---- reading the plan ----------------------------------------------------------------------------------

def _vec(v, what):
    if not isinstance(v, (list, tuple)) or len(v) != 3 or not all(isinstance(x, (int, float)) for x in v):
        raise ValueError(f"{what}: expected [x, y, z] in mm")
    return tuple(float(x) for x in v)


def _box(b, what):
    if not isinstance(b, (list, tuple)) or len(b) != 6 or not all(isinstance(x, (int, float)) for x in b):
        raise ValueError(f"{what}: expected a box [x0, y0, z0, x1, y1, z1] in mm")
    lo = [min(b[k], b[k + 3]) for k in range(3)]
    hi = [max(b[k], b[k + 3]) for k in range(3)]
    if any(h - l <= 0 for l, h in zip(lo, hi, strict=True)):
        raise ValueError(f"{what}: box has no volume")
    return tuple(float(x) for x in lo + hi)


def _names(v, bodies, what):
    names = [v] if isinstance(v, str) else list(v or [])
    for n in names:
        if n not in bodies:
            raise ValueError(f"{what}: unknown body {n!r}")
    return names


def _bodies(design, spec):
    out = {}
    for name, b in (spec.get("bodies") or {}).items():
        boxes = [_box(x, f"bodies.{name}") for x in b.get("boxes", [])]
        if b.get("board"):
            w, h = design["board"]["size_mm"]
            if not all(isinstance(x, (int, float)) for x in (w, h)):
                raise ValueError("bodies: the board needs numeric size_mm")
            boxes.append((0.0, 0.0, 0.0, float(w), float(h), float(design["board"].get("thickness_mm", 1.6))))
        if not boxes:
            raise ValueError(f"bodies.{name}: no boxes")
        out[name] = {"boxes": boxes, "parent": b.get("parent"), "start": b.get("start", "absent"),
                     "stand_in": bool(b.get("stand_in"))}
    for name, b in out.items():
        seen, p = {name}, b["parent"]
        while p is not None:
            if p not in out:
                raise ValueError(f"bodies.{name}: unknown parent {p!r}")
            if p in seen:
                raise ValueError(f"bodies.{name}: parent loop")
            seen.add(p)
            p = out[p]["parent"]
    return out


def _step(s, bodies, i, clearance):
    name = s.get("name") or f"step {i + 1}"
    move = _names(s.get("move"), bodies, name)
    if not move:
        raise ValueError(f"{name}: nothing to move")
    keys = []
    for k in s.get("path") or []:
        if isinstance(k, dict):
            keys.append((_vec(k.get("off", [0, 0, 0]), name), float(k.get("deg", 0))))
        else:
            keys.append((_vec(k, name), 0.0))
    if len(keys) < 2:
        raise ValueError(f"{name}: a path needs at least two poses")
    axis = s.get("axis")
    if any(d for _, d in keys) and axis is None:
        raise ValueError(f"{name}: rotation needs an axis")
    mate = s.get("mate")
    if mate:
        mate = {"with": _names(mate.get("with"), bodies, name), "stroke_mm": float(mate["stroke_mm"]),
                "axis": _unit(_vec(mate.get("axis"), f"{name}: mate.axis"))}
    return {"name": name, "move": move, "keys": keys, "pivot": _vec(s.get("pivot", [0, 0, 0]), name),
            "axis": _vec(axis, name) if axis is not None else None, "mate": mate, "mate_end": "end",
            "clearance": float(s.get("clearance_mm", clearance)), "remove": bool(s.get("remove")),
            "phase": "install"}


def _reverse(step):
    return dict(step, name=f"undo {step['name']}", keys=step["keys"][::-1], mate_end="start", phase="removal")


def _pairs(v, bodies, what):
    out = set()
    for pair in v or []:
        _names(pair, bodies, what)
        if len(pair) != 2:
            raise ValueError(f"{what}: expected pairs of bodies")
        out.add(frozenset(pair))
    return out


def _tool(t, what, bodies):
    if not t.get("shaft_mm") and not t.get("finger_mm"):
        raise ValueError(f"{what}: give shaft_mm or finger_mm as [diameter, length]")
    points = t["at"] if t.get("at") and isinstance(t["at"][0], (list, tuple)) else [t.get("at")]
    return {"name": t.get("name") or what, "at": [_vec(p, what) for p in points],
            "axis": _unit(_vec(t.get("axis"), f"{what}: axis")),
            "parts": [tuple(map(float, p)) for p in (t.get("shaft_mm") or t["finger_mm"], t.get("handle_mm")) if p],
            "on": _names(t.get("on"), bodies, what)[0] if t.get("on") else None,
            "ignore": _names(t.get("ignore"), bodies, what), "clearance": float(t.get("clearance_mm", 0.0)),
            "when": t.get("when", "start"), "steps": [t["step"]] if isinstance(t.get("step"), str) else t.get("step", [])}


# ---- the sequence ----------------------------------------------------------------------------------------

class _Sequence:
    def __init__(self, plan):
        self.plan = plan
        self.bodies = plan["bodies"]
        self.local = {b: IDENT for b in self.bodies}
        self.introduced = {b for b, v in self.bodies.items() if v["start"] == "installed"}
        self.mated = set()
        self.found = []
        self.steps = []

    def lineage(self, b):
        while b is not None:
            yield b
            b = self.bodies[b]["parent"]

    def present(self, b):
        return any(x in self.introduced for x in self.lineage(b))

    def world(self, b):
        pose = IDENT
        for x in self.lineage(b):
            pose = _compose(self.local[x], pose)
        return pose

    def related(self, a, b):
        return a in self.lineage(b) or b in self.lineage(a)

    def boxes(self, names):
        return [(n, _obb(box, self.world(n))) for n in names for box in self.bodies[n]["boxes"]]

    def group(self, move):
        return [b for b in self.bodies if any(m in self.lineage(b) for m in move)]

    # -- one step
    def run_step(self, step):
        plan = self.plan
        group = self.group(step["move"])
        for m in step["move"]:
            if any(m != x and x in step["move"] for x in self.lineage(m)):
                raise ValueError(f"{step['name']}: {m} moves with its parent already")
        start = _key_pose(*step["keys"][0], step["pivot"], step["axis"] or (0, 0, 1))
        for m in step["move"]:
            if self.present(m):
                corners = [(b[i], b[j], b[k]) for b in self.bodies[m]["boxes"]
                           for i in (0, 3) for j in (1, 4) for k in (2, 5)]
                jump = max(_norm(_sub(_apply(self.local[m], c), _apply(start, c))) for c in corners)
                if jump > self.plan["end_tol"]:
                    self.found.append(finding("sequence", "error", f"{m} jumps {jump:.2f} mm at the start of "
                                              f"'{step['name']}' ({step['phase']})", [m], jump_mm=jump))
            self.introduced.add(m)
            self.local[m] = start
        self.check_mate_axis(step)
        self.check_latches(step)
        self.check_tools(step, "start")
        static = [b for b in self.bodies if self.present(b) and b not in group]
        obstacles = [(n, o, _aabb(o)) for n, o in self.boxes(static)]
        moving = [b for b in group if self.present(b)]
        worst, tight = {}, (math.inf, None, 0.0)
        samples = list(self._samples(step, moving))
        total = samples[-1][1]
        mate_with = set(step["mate"]["with"]) if step["mate"] else set()
        stroke = step["mate"]["stroke_mm"] if step["mate"] else 0.0
        for pose, travelled in samples:
            for m in step["move"]:
                self.local[m] = pose
            from_mate = (total - travelled) if step["mate_end"] == "end" else travelled
            for n, o in self.boxes(moving):
                box = _aabb(o)
                for f, s, sbox in obstacles:
                    pair = frozenset((n, f))
                    if pair in self.mated:
                        continue
                    near_mate = f in mate_with and from_mate <= stroke + step["clearance"] + 1e-6
                    if near_mate and from_mate <= stroke + 1e-6:
                        continue
                    touch = pair in plan["contacts"] or self.related(n, f) or near_mate
                    limit = -EPS if touch else step["clearance"]
                    if _aabb_gap(box, sbox) >= (limit if touch else limit + REPORT_MM):
                        continue
                    g = _gap(o, s)
                    if g < limit and g < worst.get(pair, (math.inf,))[0]:
                        worst[pair] = (g, travelled, touch)
                    if not touch and g < tight[0]:
                        tight = (g, sorted(pair), travelled)
            for cable in plan["cables"]:
                self.check_cable(cable, step, moving, travelled)
        for pair, (g, at, touch) in sorted(worst.items(), key=lambda kv: kv[1][0]):
            a, b = sorted(pair)
            if g < -EPS:
                self.found.append(finding("collision", "error", f"{step['phase']}: {a} hits {b} during '{step['name']}' "
                                          f"{at:.1f} mm along the path", [a, b], overlap_mm=-g, at_mm=at))
            elif not touch:
                self.found.append(finding("clearance", "warning", f"{step['phase']}: {a} passes {b} with "
                                          f"{max(g, 0):.2f} mm during '{step['name']}', under {step['clearance']} mm",
                                          [a, b], gap_mm=g, at_mm=at))
        for m in step["move"]:
            self.local[m] = samples[-1][0]
        if step["mate"]:
            pairs = {frozenset((m, w)) for m in moving for w in step["mate"]["with"]}
            self.mated = self.mated | pairs if step["mate_end"] == "end" else self.mated - pairs
        self.check_tools(step, "end")
        if step["remove"]:
            self.introduced -= set(step["move"])
        self.steps.append({"phase": step["phase"], "name": step["name"], "moves": step["move"],
                           "samples": len(samples), "path_mm": round(total, 3),
                           "min_gap_mm": None if tight[1] is None else round(tight[0], 3),
                           "tightest": tight[1], "at_mm": round(tight[2], 3)})

    def _samples(self, step, moving):
        corners = [(b[i], b[j], b[k]) for n in moving for b in self.bodies[n]["boxes"]
                   for i in (0, 3) for j in (1, 4) for k in (2, 5)]
        radius = max((_norm(_sub(c, step["pivot"])) for c in corners), default=0.0) if step["axis"] else 0.0
        h = self.plan["sample_mm"]
        travelled = 0.0
        keys = step["keys"]
        for i, ((o0, d0), (o1, d1)) in enumerate(zip(keys, keys[1:], strict=False)):
            length = _norm(_sub(o1, o0)) + abs(math.radians(d1 - d0)) * radius
            n = max(1, math.ceil(length / h))
            for j in range(n + (i == len(keys) - 2)):
                f = j / n
                off = _add(o0, _mul(_sub(o1, o0), f))
                yield (_key_pose(off, d0 + (d1 - d0) * f, step["pivot"], step["axis"] or (0, 0, 1)),
                       travelled + length * f)
            travelled += length

    def check_mate_axis(self, step):
        mate = step["mate"]
        if not mate:
            return
        keys = step["keys"] if step["mate_end"] == "end" else step["keys"][::-1]
        need = mate["stroke_mm"]
        for (o0, d0), (o1, d1) in reversed(list(zip(keys, keys[1:], strict=False))):
            v = _sub(o1, o0)
            length = _norm(v)
            if length < 1e-9 and d0 == d1:
                continue
            if d0 != d1 or _dot(_unit(v), mate["axis"]) < math.cos(math.radians(self.plan["angle_tol"])):
                self.found.append(finding("mating", "error", f"'{step['name']}': the last {need:.2f} mm of the stroke "
                                          "does not follow the mating axis", step["move"] + mate["with"],
                                          axis=list(mate["axis"])))
                return
            need -= length
            if need <= 1e-6:
                return
        self.found.append(finding("mating", "error", f"'{step['name']}': the path is shorter than the "
                                  f"{mate['stroke_mm']} mm stroke", step["move"]))

    def check_latches(self, step):
        if not step["mate"]:
            return
        partners = set(step["mate"]["with"]) | set(step["move"])
        for latch in self.plan["latches"]:
            if latch["connector"] in partners and _is_identity(self.local[latch["body"]]):
                self.found.append(finding("latch", "error", f"'{step['name']}' {'mates with' if step['mate_end'] == 'end' else 'releases'} {latch['connector']} "
                                          f"while {latch['body']} is closed", [latch["body"], latch["connector"]]))

    def check_tools(self, step, when):
        tools = [t for t in self.plan["tools"] if step["base"] in t["steps"] and t["when"] == when]
        for latch in self.plan["latches"]:
            if latch["body"] in step["move"] and when == "start":
                if latch["tool"]:
                    tools.append(dict(latch["tool"], on=latch["tool"]["on"] or latch["body"]))
                else:
                    self.found.append(finding("latch", "warning", f"No tool or finger shown for {latch['body']} "
                                              f"in '{step['name']}'", [latch["body"]]))
        for tool in tools:
            skip = set(self.group(step["move"])) | set(tool["ignore"])
            obstacles = self.boxes([b for b in self.bodies if self.present(b) and b not in skip])
            pose = self.world(tool["on"]) if tool["on"] else IDENT
            result = reach(tool, obstacles, pose)
            result.update(step=step["name"], phase=step["phase"])
            self.plan["tool_results"].append(result)
            if result["status"] != "clear":
                sev = "error" if result["status"] == "blocked" else "warning"
                self.found.append(finding("tool", sev, f"{tool['name']} is {result['status']} by {result['by']} at "
                                          f"'{step['name']}' ({step['phase']})", [result["by"]],
                                          gap_mm=result["gap_mm"], at=result["at"]))

    # -- cables during motion
    def check_cable(self, cable, step, moving, travelled):
        ends = cable["ends"]
        if not all(self.present(e["body"]) for e in ends):
            return
        poses = [self.world(e["body"]) for e in ends]
        st = cable.get("stiffener")
        if st and st.get("body") and self.present(st["body"]):
            e = ends[st["end"]]
            drift = _norm(_sub(_apply(poses[st["end"]], e["at"]), _apply(self.world(st["body"]), e["at"])))
            if drift > self.plan["end_tol"] and not cable["_stiff"]:
                cable["_stiff"] = True
                self.found.append(finding("stiffener", "error", f"{cable['name']}: the stiffener {st['body']} leaves "
                                          f"the tail by {drift:.2f} mm during '{step['name']}' ({step['phase']})",
                                          [st["body"], e["body"]], drift_mm=drift, at_mm=travelled))
        if all(_is_identity(p) for p in poses):
            near = [(n, o) for n, o in self.boxes(moving) if _aabb_gap(_aabb(o), cable["_box"]) < 0]
            hits = [(n, p) for n, o in near for p, r, s in cable["_points"]
                    if not self._exempt(cable, n, s) and _point_dist(p, o) < r - EPS]
            if hits and not cable["_pinch"]:
                cable["_pinch"] = True
                self.found.append(finding("cable", "error", f"{cable['name']}: {hits[0][0]} pinches the cable during "
                                          f"'{step['name']}' ({step['phase']})", [hits[0][0]],
                                          at=[round(x, 3) for x in hits[0][1]]))
            return
        a = _apply(poses[0], ends[0]["at"])
        b = _apply(poses[1], ends[1]["at"])
        da, db = _mv(poses[0][0], ends[0]["dir"]), _mv(poses[1][0], ends[1]["dir"])
        sa, sb = ends[0]["straight"], ends[1]["straight"]
        need = sa + sb + _norm(_sub(_sub(b, _mul(db, sb)), _add(a, _mul(da, sa))))
        slack = cable["length"] - need
        if slack < cable["_min"][0]:
            cable["_min"] = (slack, step["name"], step["phase"], travelled)

    def _exempt(self, cable, body, s):
        if body in cable["ignore"]:
            return True
        allow = self.plan["end_allowance"]
        return ((s <= allow and body in self.lineage(cable["ends"][0]["body"]))
                or (s >= cable["_route"] - allow and body in self.lineage(cable["ends"][1]["body"])))

    def static_overlaps(self, label):
        names = [b for b in self.bodies if self.present(b)]
        items = self.boxes(names)
        for i, (a, oa) in enumerate(items):
            for b, ob in items[i + 1:]:
                if a == b or self.related(a, b) or frozenset((a, b)) in self.mated:
                    continue
                if _aabb_gap(_aabb(oa), _aabb(ob)) < -EPS and (g := _gap(oa, ob)) < -EPS:
                    self.found.append(finding("collision", "error", f"{label}: {a} overlaps {b}", [a, b], overlap_mm=-g))


def reach(tool, obstacles, pose=IDENT):
    """A tool or finger as a cylinder (shaft, then optional handle) from each target point outwards.
    Clear if either of two circumscribed square prisms misses an obstacle, blocked if the inscribed
    prism hits it, otherwise inconclusive."""
    axis = _mv(pose[0], tool["axis"])
    worst = {"status": "clear", "by": None, "gap_mm": None, "at": None}
    margin = math.inf
    rank = {"clear": 0, "inconclusive": 1, "blocked": 2}
    for at in tool["at"]:
        start = _apply(pose, at)
        offset = 0.0
        for width, length in tool["parts"]:
            base = _add(start, _mul(axis, offset))
            outer = [_prism(base, axis, width, length), _prism(base, axis, width, length, 45.0)]
            inner = _prism(base, axis, width / math.sqrt(2), length)
            for name, o in obstacles:
                g = max(_gap(p, o) for p in outer)
                margin = min(margin, g)
                if g >= tool["clearance"] - EPS:
                    continue
                status = "blocked" if _gap(inner, o) < -EPS else "inconclusive"
                if rank[status] > rank[worst["status"]] or (status == worst["status"] and g < worst["gap_mm"]):
                    worst = {"status": status, "by": name, "gap_mm": round(g, 3), "at": [round(x, 3) for x in at]}
            offset += length
    return dict(worst, tool=tool["name"], min_gap_mm=None if margin == math.inf else round(margin, 3))


# ---- cables at rest ----------------------------------------------------------------------------------------

def _transport(vec, t0, t1):
    """Rotate `vec` by the smallest rotation taking direction t0 to t1 (no twist)."""
    axis = _cross(t0, t1)
    s, c = _norm(axis), _dot(t0, t1)
    if s < 1e-9:
        if c > 0:
            return vec
        raise ValueError("a cable route turns 180 deg at one point; draw a fold as two corners")
    return _mv(_rot(axis, math.degrees(math.atan2(s, c))), vec)


def cable_report(cable, plan, bodies):
    """Continuity, contact face, pin 1, bends and installed slack from the route alone."""
    found, name = [], cable["name"]
    route, ends = cable["route"], cable["ends"]
    segs = [_sub(b, a) for a, b in zip(route, route[1:], strict=False)]
    if any(_norm(s) < 1e-6 for s in segs):
        raise ValueError(f"cables.{name}: repeated route point")
    dirs = [_unit(s) for s in segs]
    lengths = [_norm(s) for s in segs]
    total = sum(lengths)
    tol, cos_tol = plan["end_tol"], math.cos(math.radians(plan["angle_tol"]))
    for i, (end, point, d) in enumerate(((ends[0], route[0], dirs[0]), (ends[1], route[-1], dirs[-1]))):
        if _norm(_sub(point, end["at"])) > tol:
            found.append(finding("cable_end", "error", f"{name}: route end {i + 1} is "
                                 f"{_norm(_sub(point, end['at'])):.2f} mm from {end['body']}", [end["body"]]))
        if _dot(d, end["dir"]) < cos_tol:
            found.append(finding("cable_end", "error", f"{name}: the route leaves end {i + 1} at "
                                 f"{math.degrees(math.acos(max(-1, min(1, _dot(d, end['dir']))))):.0f} deg "
                                 f"to {end['body']}'s direction", [end["body"]]))
        gap = min(_point_dist(end["at"], _obb(b)) for b in bodies[end["body"]]["boxes"])
        if gap > tol:
            found.append(finding("cable_end", "error", f"{name}: end {i + 1} is {gap:.2f} mm off {end['body']}",
                                 [end["body"]]))
    report = {"name": name, "kind": cable["kind"], "route_mm": round(total, 3), "length_mm": cable["length"],
              "slack_installed_mm": round(cable["length"] - total, 3), "bends": []}
    # straight sections and bend radius at each corner
    budget = [[L / 2, L / 2] for L in lengths]          # room for the fillets at each end of a segment
    if len(lengths) > 1:
        budget[0][1] = lengths[0] - ends[0]["straight"]
        budget[-1][0] = lengths[-1] - ends[1]["straight"]
    for i, (s, end) in enumerate(((lengths[0], ends[0]), (lengths[-1], ends[1]))):
        if s < end["straight"] - 1e-6:
            found.append(finding("bend", "error", f"{name}: end {i + 1} needs {end['straight']} mm straight, "
                                 f"the route bends after {s:.2f} mm", [end["body"]]))
    radius = cable["min_bend_radius"]
    for i in range(1, len(dirs)):
        turn = math.acos(max(-1.0, min(1.0, _dot(dirs[i - 1], dirs[i]))))
        if turn < 1e-6:
            continue
        room = min(budget[i - 1][1], budget[i][0])
        r = max(room, 0.0) / math.tan(turn / 2) if turn < math.pi - 1e-6 else 0.0
        report["bends"].append({"at": [round(x, 3) for x in route[i]], "turn_deg": round(math.degrees(turn), 1),
                                "max_radius_mm": round(r, 3)})
        if radius is not None and r < radius - 1e-6:
            found.append(finding("bend", "error", f"{name}: the bend at {[round(x, 2) for x in route[i]]} allows "
                                 f"R{r:.2f} mm, under the R{radius} mm minimum", [], radius_mm=r))
    if radius is None:
        found.append(finding("bend", "warning", f"{name}: no min_bend_radius_mm; bend radius not checked"))
    # contact face, pin 1 and twist by transporting the cable's frame along the route
    if cable["kind"] == "fpc":
        face = ends[0].get("face")
        pin1 = ends[0].get("pin1")
        want_face, want_pin = ends[1].get("face"), ends[1].get("pin1")
        if face is None or want_face is None:
            found.append(finding("contact_face", "warning", f"{name}: give face at both ends to check the contact side"))
        n, b = face, pin1
        for i in range(1, len(dirs)):
            bend_axis = _cross(dirs[i - 1], dirs[i])
            if n is not None and _norm(bend_axis) > 1e-6 and abs(_dot(_unit(bend_axis), n)) > math.sin(
                    math.radians(plan["angle_tol"])):
                found.append(finding("twist", "warning", f"{name}: the flex turns in its own plane at "
                                     f"{[round(x, 2) for x in route[i]]}; model it as folds or verify a sample"))
            n = _transport(n, dirs[i - 1], dirs[i]) if n else None
            b = _transport(b, dirs[i - 1], dirs[i]) if b else None
        for label, got, want in (("contact_face", n, want_face), ("pin1", b, want_pin)):
            if got is None or want is None:
                continue
            c = _dot(got, want)
            report[label] = {"arrives": [round(x, 3) for x in got], "required": list(want), "ok": c > cos_tol}
            if c < -cos_tol:
                found.append(finding(label, "error", f"{name}: {'conductors face' if label == 'contact_face' else 'pin 1 lies'} "
                                     f"{[round(x, 2) for x in got]} at {ends[1]['body']}, which needs "
                                     f"{list(want)}", [ends[1]["body"]]))
            elif c < cos_tol:
                found.append(finding(label, "warning", f"{name}: {label} arrives at {math.degrees(math.acos(c)):.0f} "
                                     f"deg to the required direction", [ends[1]["body"]]))
    # slack and where the excess goes
    slack = cable["length"] - total
    if slack < -1e-6:
        found.append(finding("slack", "error", f"{name}: the route is {-slack:.2f} mm longer than the cable",
                             [], slack_mm=slack))
    elif slack > cable["max_excess"] and not cable["store"]:
        found.append(finding("slack", "warning", f"{name}: {slack:.1f} mm of excess has no declared place (store)",
                             [], slack_mm=slack))
    # sample points across the width for pinch and collision checks
    points, s0 = [], 0.0
    half = cable["thickness"] / 2
    frames = []
    w = _cross(dirs[0], ends[0]["face"]) if cable["kind"] == "fpc" and ends[0].get("face") else None
    for i, d in enumerate(dirs):
        if i and w is not None:
            w = _transport(w, dirs[i - 1], d)
        frames.append(w)
    across = max(2, math.ceil(cable["width"] / 1.0))          # points no more than 1 mm apart across a flex
    offsets = [0.0] if frames[0] is None else [cable["width"] * (k / across - 0.5) for k in range(across + 1)]
    for (a, d, L, w) in zip(route, dirs, lengths, frames, strict=False):
        n = max(1, math.ceil(L / plan["sample_mm"]))
        for j in range(n + 1):
            p = _add(a, _mul(d, L * j / n))
            points += [(_add(p, _mul(w, k)) if w is not None else p, half, s0 + L * j / n) for k in offsets]
        s0 += L
    cable["_points"], cable["_route"] = points, total
    cable["_box"] = tuple(min(p[k] for p, _, _ in points) - half for k in range(3)) + tuple(
        max(p[k] for p, _, _ in points) + half for k in range(3))
    return report, found


def _cable(c, bodies, i):
    name = c.get("name") or f"cable {i + 1}"
    ends = []
    for k, e in enumerate(c.get("ends") or []):
        what = f"cables.{name}.ends[{k}]"
        ends.append({"body": _names(e.get("body"), bodies, what)[0], "at": _vec(e.get("at"), what),
                     "dir": _unit(_vec(e.get("dir"), what), what), "straight": float(e.get("straight_mm", 0)),
                     "face": _unit(_vec(e["face"], what)) if e.get("face") else None,
                     "pin1": _unit(_vec(e["pin1"], what)) if e.get("pin1") else None})
    if len(ends) != 2:
        raise ValueError(f"cables.{name}: needs two ends")
    route = [_vec(p, f"cables.{name}.route") for p in c.get("route") or []]
    if len(route) < 2:
        raise ValueError(f"cables.{name}: needs a route")
    kind = c.get("kind", "fpc" if ends[0]["face"] else "wire")
    st = c.get("stiffener")
    if st:
        if st.get("end", 1) not in (0, 1):
            raise ValueError(f"cables.{name}: stiffener end is 0 or 1")
        st = {"end": int(st.get("end", 1)), "body": _names(st.get("body"), bodies, name)[0] if st.get("body") else None}
    if "length_mm" not in c:
        raise ValueError(f"cables.{name}: needs length_mm")
    thickness = float(c.get("thickness_mm", c.get("diameter_mm", 0.3 if kind == "wire" else 0.12)))
    length = float(c["length_mm"])
    return {"name": name, "kind": kind, "ends": ends, "route": route, "length": length,
            "min_bend_radius": float(c["min_bend_radius_mm"]) if "min_bend_radius_mm" in c else None,
            "thickness": thickness, "width": float(c.get("width_mm", 0)), "stiffener": st,
            "min_slack": float(c.get("min_slack_mm", 0.2)), "store": c.get("store"),
            "max_excess": float(c.get("max_excess_mm", 1.0 if kind == "fpc" else max(5.0, 0.1 * length))),
            "ignore": _names(c.get("ignore"), bodies, name), "_min": (math.inf, None, None, 0.0),
            "_stiff": False, "_pinch": False}


# ---- user poses ---------------------------------------------------------------------------------------------

def use_report(use, plan, seq):
    found = []
    action = use.get("action", "use")
    hands = [(f"hand {i + 1}", _obb(_box(b, action))) for i, b in enumerate(use.get("hand", []))]
    plugs = [(n, _obb(_box(b, action))) for n, boxes in (use.get("plugs") or {}).items() for b in boxes]
    zones = []
    for z in use.get("keep_clear", []):
        if z in plan["zones"]:
            zones += [(z, _obb(b)) for b in plan["zones"][z]]
        elif z in seq.bodies:
            zones += seq.boxes([z])
        else:
            raise ValueError(f"use '{action}': unknown zone {z!r}")
    hits = set()
    for xs, ys in ((hands, zones), (hands, plugs), (plugs, plugs)):
        for i, (a, oa) in enumerate(xs):
            for j, (b, ob) in enumerate(ys):
                if a != b and (xs is not ys or j > i) and _gap(oa, ob) < -EPS:
                    hits.add((a, b))
    for a, b in sorted(hits):
        found.append(finding("use", "error", f"'{action}': {a} covers {b}", [b]))
    installed = seq.boxes([b for b in seq.bodies if seq.present(b)])
    results = []
    for k, p in enumerate(use.get("press", [])):
        tool = _tool(p, f"use '{action}' press {k + 1}", seq.bodies)
        skip = set(tool["ignore"])
        r = reach(tool, [x for x in installed if x[0] not in skip] + hands + plugs)
        results.append(r)
        if r["status"] != "clear":
            found.append(finding("use", "error" if r["status"] == "blocked" else "warning",
                                 f"'{action}': {tool['name']} is {r['status']} by {r['by']}", [r["by"]]))
    return {"action": action, "presses": results}, found


# ---- printed and bonded stacks ------------------------------------------------------------------------------

def stack_report(stack, printer):
    found, name = [], stack.get("name", "stack")
    rows, installed, tol_sum, tol_sq = [], 0.0, 0.0, 0.0
    for layer in stack.get("layers", []):
        t, tol = float(layer["mm"]), float(layer.get("tol_mm", 0))
        row = {"name": layer.get("name"), "nominal_mm": t}
        if layer.get("adhesive") or layer.get("compression"):
            t = (t - float(layer.get("liner_mm", 0))) * (1 - float(layer.get("compression", 0)))
            row["installed_mm"] = round(t, 4)
        if layer.get("printed"):
            lh = float(layer.get("layer_mm", printer["layer_mm"]))
            first = float(layer.get("first_layer_mm", printer["first_layer_mm"]))
            n = max(1, 1 + round((t - first) / lh))
            printed = first + (n - 1) * lh
            row.update(layers=n, printed_mm=round(printed, 4))
            if abs(printed - t) > 0.005:
                found.append(finding("print_layers", "warning", f"{name}: {layer.get('name')} {t} mm prints as "
                                     f"{printed:.2f} mm ({n} layers of {lh} mm)", [], nominal_mm=t, printed_mm=printed))
            if n < int(layer.get("min_layers", printer["min_layers"])):
                found.append(finding("print_layers", "error", f"{name}: {layer.get('name')} is only {n} layers",
                                     [], layers=n))
            span = layer.get("span_mm")
            if span is not None and span > float(layer.get("max_bridge_mm", printer["max_bridge_mm"])):
                found.append(finding("print_span", "warning", f"{name}: {layer.get('name')} spans {span} mm unsupported",
                                     [], span_mm=span))
            t = printed
        installed += t
        tol_sum += tol
        tol_sq += tol * tol
        rows.append(row)
    available = float(stack["available_mm"])
    a_tol = float(stack.get("available_tol_mm", 0))
    need = float(stack.get("min_gap_mm", 0))
    gap = available - installed
    worst = gap - tol_sum - a_tol
    report = {"name": name, "available_mm": available, "installed_mm": round(installed, 4), "gap_mm": round(gap, 4),
              "worst_gap_mm": round(worst, 4), "rss_gap_mm": round(gap - math.sqrt(tol_sq + a_tol ** 2), 4),
              "layers": rows, "source": stack.get("source")}
    if gap < need - 1e-6:
        found.append(finding("stack", "error", f"{name}: {installed:.2f} mm installed in {available} mm "
                             f"(gap {gap:.2f}, need {need})", [], gap_mm=gap))
    elif worst < need - 1e-6:
        found.append(finding("stack", "warning", f"{name}: the worst-case tolerance leaves {worst:.2f} mm "
                             f"(need {need})", [], worst_gap_mm=worst))
    if stack.get("critical"):
        coupon = stack.get("coupon")
        report["coupon"] = coupon or "Print a local test piece of this seat with the same slicer settings."
        if not coupon:
            found.append(finding("stack", "warning", f"{name}: critical seat without a coupon result"))
    if not stack.get("source"):
        found.append(finding("stack", "info", f"{name}: no source given for the available height"))
    return report, found


# ---- all of it ----------------------------------------------------------------------------------------------

def plan_of(design: dict) -> dict:
    spec = design["motion"]
    if not isinstance(spec, dict) or not any(spec.get(k) for k in ("bodies", "stacks")):
        raise ValueError("Provide a motion plan with bodies or a stack to check")
    for key in (*DEFAULTS, "sample_mm"):
        if key in spec:
            v = spec[key]
            if (type(v) not in (int, float) or not math.isfinite(v) or v < 0
                    or (key == "sample_mm" and v == 0)):
                raise ValueError(f"Invalid {key}")
    clearance = float(spec.get("clearance_mm", DEFAULTS["clearance_mm"]))
    bodies = _bodies(design, spec)
    steps = [_step(s, bodies, i, clearance) for i, s in enumerate(spec.get("steps", []))]
    for s in steps:
        s["base"] = s["name"]
    if len({s["name"] for s in steps}) != len(steps):
        raise ValueError("steps: names must be unique")
    first = {}
    for s in steps:
        for m in s["move"]:
            first.setdefault(m, s["name"])
    removal = spec.get("removal", "reverse")
    if removal == "reverse":
        rev = []
        for s in reversed(steps):
            r = _reverse(s)
            r["remove"] = all(first[m] == s["name"] for m in s["move"])
            rev.append(r)
    else:
        rev = [dict(_step(s, bodies, i, clearance), phase="removal", mate_end=s.get("mate_end", "start"))
               for i, s in enumerate(removal or [])]
        for r in rev:
            r["base"] = r["name"]
    names = {s["name"] for s in steps} | {r["base"] for r in rev}
    tools = [_tool(t, f"tools[{i}]", bodies) for i, t in enumerate(spec.get("tools", []))]
    for t in tools:
        for n in t["steps"]:
            if n not in names:
                raise ValueError(f"{t['name']}: unknown step {n!r}")
    latches = []
    for i, l in enumerate(spec.get("latches", [])):
        what = f"latches[{i}]"
        latches.append({"body": _names(l.get("body"), bodies, what)[0],
                        "connector": _names(l.get("connector"), bodies, what)[0],
                        "tool": _tool(dict(l["tool"], step=[]), what, bodies) if l.get("tool") else None})
    return {"bodies": bodies, "steps": steps, "removal": rev, "auto_removal": removal == "reverse",
            "contacts": _pairs(spec.get("contacts"), bodies, "contacts"),
            "bonded": _pairs(spec.get("bonded"), bodies, "bonded"),
            "cables": [_cable(c, bodies, i) for i, c in enumerate(spec.get("cables", []))],
            "tools": tools, "latches": latches, "tool_results": [],
            "zones": {k: [_box(b, f"zones.{k}") for b in v] for k, v in (spec.get("zones") or {}).items()},
            "sample_mm": float(spec.get("sample_mm", min(0.25, clearance) if clearance > 0 else 0.1)),
            "end_tol": float(spec.get("end_tol_mm", DEFAULTS["end_tol_mm"])),
            "angle_tol": float(spec.get("angle_tol_deg", DEFAULTS["angle_tol_deg"])),
            "end_allowance": float(spec.get("end_allowance_mm", DEFAULTS["end_allowance_mm"])),
            "clearance": clearance, "spec": spec}


def check(design: dict) -> dict:
    """Run every check on a design dict carrying design['motion']."""
    plan = plan_of(design)
    seq = _Sequence(plan)
    found = seq.found
    limits = list(LIMITS)
    limits[1] = f"Gaps are separating-axis lower bounds at poses sampled every {plan['sample_mm']} mm of travel."
    for name, b in plan["bodies"].items():
        if b["stand_in"]:
            found.append(finding("stand_in", "warning", f"{name} is a stand-in shape, not the part's model", [name]))
    cables = []
    for cable in plan["cables"]:
        report, f = cable_report(cable, plan, plan["bodies"])
        cables.append(report)
        found += f
    seq.static_overlaps("start")
    for step in plan["steps"]:
        seq.run_step(step)
    for name in plan["bodies"]:
        if not seq.present(name):
            found.append(finding("sequence", "warning", f"{name} is never installed", [name]))
        elif not _is_identity(seq.local[name]):
            found.append(finding("sequence", "error", f"{name} does not end where it is drawn", [name]))
    seq.static_overlaps("assembled")
    for cable in plan["cables"]:
        if all(seq.present(e["body"]) for e in cable["ends"]):
            hits = {n for n, o in seq.boxes([b for b in plan["bodies"] if seq.present(b)])
                    for p, r, s in cable["_points"] if not seq._exempt(cable, n, s) and _point_dist(p, o) < r - EPS}
            for n in sorted(hits):
                found.append(finding("cable", "error", f"{cable['name']}: the installed route passes through {n}", [n]))
    for use in plan["spec"].get("use", []):
        report, f = use_report(use, plan, seq)
        found += f
        seq.plan.setdefault("uses", []).append(report)
    removed_with = {}
    for step in plan["removal"]:
        if plan["bonded"]:
            group = set(seq.group(step["move"]))
            for pair in plan["bonded"]:
                a, b = sorted(pair)
                if (a in group) != (b in group) and seq.present(a) and seq.present(b):
                    removed_with[(a, b)] = step["name"]
        seq.run_step(step)
    for (a, b), name in removed_with.items():
        found.append(finding("bonded", "warning", f"'{name}' separates {a} from {b}, which are bonded: "
                             "removal is destructive or needs a debond step", [a, b]))
    if plan["auto_removal"]:
        limits.append("Removal is the installation reversed; declare motion.removal where service differs.")
    for cable in plan["cables"]:
        slack, step, phase, at = cable["_min"]
        rep = next(c for c in cables if c["name"] == cable["name"])
        if step is not None:
            rep["min_slack_in_motion_mm"] = round(slack, 3)
            rep["tightest_step"] = f"{step} ({phase})"
            if slack < -1e-6:
                found.append(finding("slack", "error", f"{cable['name']}: {-slack:.2f} mm too short during "
                                     f"'{step}' ({phase})", [], slack_mm=slack, at_mm=at))
            elif slack < cable["min_slack"]:
                found.append(finding("slack", "warning", f"{cable['name']}: only {slack:.2f} mm slack during "
                                     f"'{step}' ({phase})", [], slack_mm=slack, at_mm=at))
    printer = dict(PRINT, **(plan["spec"].get("print") or {}))
    stacks = []
    for stack in plan["spec"].get("stacks", []):
        report, f = stack_report(stack, printer)
        stacks.append(report)
        found += f
    if not plan["steps"] and not stacks and not plan["spec"].get("use"):
        found.append(finding("plan", "warning", "The motion plan has no steps, stacks or user poses"))
    summary = summarise(found)
    status = "failed" if summary["counts"]["error"] else "unverified" if summary["counts"]["warning"] else "passed"
    return dict(summary, status=status, steps=seq.steps, cables=cables, tools=plan["tool_results"],
                uses=plan.get("uses", []), stacks=stacks, limits=limits,
                settings={"clearance_mm": plan["clearance"], "sample_mm": plan["sample_mm"],
                          "end_tol_mm": plan["end_tol"], "angle_tol_deg": plan["angle_tol"], "print": printer})


def run(board: Path) -> dict:
    """Check a board folder, run folder or design.json. Never raises for a bad plan: it is reported."""
    board = Path(board)
    path = board if board.is_file() else board / "design.json"
    design = read(path)
    if "motion" not in design:
        return {"status": "unverified", "ok": True, "counts": {"error": 0, "warning": 1, "info": 0},
                "findings": [finding("plan", "warning", "No design['motion'] plan: assembly motion not checked")],
                "limits": LIMITS, "design": str(path)}
    try:
        result = check(design)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError) as e:
        msg = f"Motion plan unreadable: {e}" if not isinstance(e, KeyError) else f"Motion plan is missing {e}"
        return {"status": "failed", "ok": False, "counts": {"error": 1, "warning": 0, "info": 0},
                "findings": [finding("plan", "error", msg)], "limits": LIMITS, "design": str(path)}
    result["design"] = str(path)
    return result


if __name__ == "__main__":
    import json
    import sys
    out = run(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("."))
    print(json.dumps(out, indent=2))
    raise SystemExit(0 if out["status"] == "passed" else 1)
