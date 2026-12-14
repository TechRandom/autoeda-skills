"""Autoroute a KiCad board with Freerouting via Specctra DSN/SES.

Runs under KiCad's bundled Python (pcbnew). On KiCad 10 the DSN/SES hand-off is only
reachable through the SWIG bindings or the GUI; KiCad 11 will need a different path.

    "<KiCad>/bin/python.exe" -m autoeda.kicad.route board.kicad_pcb [--passes 100]
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

import pcbnew

from autoeda.kicad import freerouting_log, via_rules
from autoeda.kicad.footprints import ESCAPE_STUB_MM, STUB_LAND_MM
from autoeda.kicad.pours import pour_net_codes

REPO = Path(__file__).resolve().parents[2]
# The 2.5.0 native CLI dies with a GraalVM UnsupportedFeatureError and then hangs
# (freerouting issue #957, fixed upstream, unreleased). Use the JAR on a portable Java 25.
FREEROUTING_JAR = REPO / "tools" / "freerouting" / "freerouting-2.5.0.jar"
JAVA = next((REPO / "tools" / "jre").glob("*/bin/java.exe"), None)


def _via_width(via) -> int:
    """KiCad 10 vias can have per-layer widths; PCB_VIA.GetWidth then wants a layer argument.

    (Probing this on a throwaway BOARD hangs pcbnew on a hidden wx assert dialog, so ask the via.)
    """
    try:
        return via.GetWidth(pcbnew.F_Cu)
    except TypeError:
        return via.GetWidth()


def net_track_widths(board) -> tuple[dict[str, float], float]:
    """({net: track width in mm}, default width) from the project file beside the board.

    (pcbnew's GetEffectiveNetClass() comes back untyped in KiCad 10's Python, so read what
    build_board wrote.)"""
    pro = Path(board.GetFileName()).with_suffix(".kicad_pro")
    try:
        settings = json.loads(pro.read_text(encoding="utf-8"))["net_settings"]
    except (OSError, KeyError, ValueError):
        return {}, 0.25
    width = {c["name"]: c["track_width"] for c in settings.get("classes", [])}
    nets = {p["pattern"]: width[p["netclass"]] for p in settings.get("netclass_patterns") or []
            if p["netclass"] in width}
    return nets, width.get("Default", 0.25)


def _boxed_in_pads(board):
    """(footprint, pad, exit direction (ux, uy), rule-area edge coordinate along that direction) for
    every pad that sits against a "no tracks" rule area of its own footprint."""
    MM = pcbnew.FromMM
    for fp in board.GetFootprints():
        rules = [z for z in fp.Zones() if z.GetIsRuleArea() and z.GetDoNotAllowTracks()]
        if not rules:
            continue
        c = fp.GetPosition()
        for pad in fp.Pads():
            if not pad.GetNetCode():
                continue
            p = pad.GetPosition()
            # Only pads that sit against a keep-out (not, say, every pin of a module whose antenna
            # keep-out is far away).
            reach = max(pad.GetSize().x, pad.GetSize().y) // 2 + MM(0.05)
            touching = [z for z in rules if z.Outline().Collide(p, reach)]
            if not touching:
                continue
            box = touching[0].Outline().BBox()
            dx, dy = p.x - c.x, p.y - c.y
            if abs(dx) >= abs(dy):  # leave along the axis the pad sits on
                yield fp, pad, ((1, 0), int(box.GetRight())) if dx > 0 else ((-1, 0), int(box.GetLeft()))
            else:
                yield fp, pad, ((0, 1), int(box.GetBottom())) if dy > 0 else ((0, -1), int(box.GetTop()))


def _along(pad_pos, exit_, dist_nm: int):
    """Point `dist_nm` past the rule-area edge, on the line the stub runs along."""
    (ux, uy), edge = exit_
    if ux:
        return pcbnew.VECTOR2I(edge + ux * dist_nm, int(pad_pos.y))
    return pcbnew.VECTOR2I(int(pad_pos.x), edge + uy * dist_nm)


def escape_stubs(board, width_mm: float = 0.25) -> int:
    """Draw a short track straight out from every pad that sits in a keep-out notch.

    Some footprints (e.g. Sensirion SHT4x) carry a rule area that forbids tracks under the part,
    leaving only a notch around each pad. A track can only leave such a pad straight out through
    its notch, so that piece is drawn here: from the pad centre to STUB_LAND_MM past the rule area.
    The router never sees it (see _routing_copy); it is given a stand-in pad whose centre is the
    stub's far end, and its tracks end exactly there.
    """
    MM = pcbnew.FromMM
    added = 0
    for _, pad, exit_ in _boxed_in_pads(board):
        p = pad.GetPosition()
        if any(t.GetClass() == "PCB_TRACK" and (t.GetStart() == p or t.GetEnd() == p) for t in board.GetTracks()):
            continue  # already has its stub
        t = pcbnew.PCB_TRACK(board)
        t.SetStart(p)
        t.SetEnd(_along(p, exit_, MM(STUB_LAND_MM)))
        t.SetWidth(MM(width_mm))
        # not GetPrincipalLayer: it answers F.Cu for a pad of a flipped footprint
        t.SetLayer(pcbnew.B_Cu if pad.IsOnLayer(pcbnew.B_Cu) and not pad.IsOnLayer(pcbnew.F_Cu) else pcbnew.F_Cu)
        t.SetNet(pad.GetNet())
        t.SetLocked(True)  # ours, not the router's
        board.Add(t)
        added += 1
    return added


def _reshape(pad, size) -> None:
    """Make an SMD pad an oval of `size` (KiCad 10 takes the copper layer first; older builds do not)."""
    try:
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_OVAL)
        pad.SetSize(pcbnew.F_Cu, size)
    except TypeError:
        pad.SetShape(pcbnew.PAD_SHAPE_OVAL)
        pad.SetSize(size)


def _routing_copy(board, pcb_path: Path, only: set | None = None) -> Path:
    """Copy of the board for Freerouting: no pours, and pour-net pads detached from their net.

    Freerouting treats pours as power planes and routes around them, and would otherwise try to
    route GND as tracks. Pours (and autoeda.kicad.stitch) connect the pour nets after routing.

    A pad boxed in by its footprint's own keep-out is shown to the router somewhere it can reach: an
    oval stand-in pad outside the keep-out, centred on the far end of the pad's escape stub and as
    wide as the net's tracks; the stub itself is left out. KiCad lets copper touch a rule area's
    edge, Freerouting keeps its clearance from it, so the real pad and anything drawn through its
    notch are unusable to the router: it cannot reach the pad (7 unrouted), and it cannot reliably
    join a track to a pre-drawn stub either, because it needs clearance plus half the new track's
    width free around the stub's centre line (a 0.25 mm net joined a stub with 0.25 mm cut away
    around it 4 times in 4; a 0.5 mm net failed 6 times in 6). A stand-in pad needs none of that:
    the keep-out stays whole and the router sees an ordinary pin.
    """
    MM = pcbnew.FromMM
    copy_path = pcb_path.with_name(pcb_path.stem + ".route.kicad_pcb")
    pcbnew.SaveBoard(str(copy_path), board)
    rb = pcbnew.LoadBoard(str(copy_path))
    pours = [z for z in rb.Zones() if not z.GetIsRuleArea()]
    # not the net of a pour marked "routed": the router wires that one. With `only`, every net but
    # those is left out like a pour net: its pads lose their net, its copper becomes keep-outs.
    pour_nets = pour_net_codes(rb, only)
    # A pour on a plane layer (layer type "power") stays: the DSN then defines a plane there, and
    # Freerouting keeps its tracks off that layer. Without it Freerouting says "declared as a power
    # layer but no plane is defined for it" and routes signals across the ground plane.
    pours = [z for z in pours if rb.GetLayerType(z.GetLayer()) != pcbnew.LT_POWER]
    # Before anything is removed from rb: after a Remove(), pcbnew hands back untyped objects.
    net_width, default_width = net_track_widths(board)
    clearance = rb.GetDesignSettings().m_NetSettings.GetDefaultNetclass().GetClearance()
    stub_starts = set()
    for _, pad, exit_ in list(_boxed_in_pads(rb)):
        if pad.GetNetCode() in pour_nets:
            continue  # a pour-net pad: its stub and via become keep-outs below, like all pour copper
        p = pad.GetPosition()
        stub_starts.add((int(p.x), int(p.y)))
        length = MM(ESCAPE_STUB_MM) - clearance          # from clearance past the keep-out to the reach
        width = MM(net_width.get(pad.GetNetname(), default_width))
        turned = round(pad.GetOrientation().AsDegrees()) % 180 == 90
        along_x = bool(exit_[0][0]) != turned             # is the pad's own x axis the exit direction?
        _reshape(pad, pcbnew.VECTOR2I(length, width) if along_x else pcbnew.VECTOR2I(width, length))
        pad.SetPosition(_along(p, exit_, MM(STUB_LAND_MM)))
    orphan = rb.GetNetInfo().OrphanedItem() if hasattr(rb.GetNetInfo(), "OrphanedItem") else None
    for pad in rb.GetPads():
        if pad.GetNetCode() in pour_nets:
            if orphan is not None:
                pad.SetNet(orphan)
            else:
                pad.SetNetCode(0)
    def keepout(layer, pts, vias=True):
        keep = pcbnew.ZONE(rb)
        keep.SetIsRuleArea(True)
        keep.SetDoNotAllowTracks(True)
        keep.SetDoNotAllowVias(vias)
        keep.SetDoNotAllowZoneFills(False)
        keep.SetDoNotAllowPads(False)
        keep.SetDoNotAllowFootprints(False)
        keep.SetLayer(layer)
        o = keep.Outline()
        o.NewOutline()
        for x, y in pts:
            o.Append(int(round(x)), int(round(y)))
        rb.Add(keep)

    for t in list(rb.GetTracks()):
        if t.GetNetCode() in pour_nets:
            # Keep pour-net copper (escape stubs, fan-out tracks and vias) as obstacles, so routed
            # tracks keep their clearance from it; it is restored on the real board after import.
            # Each keep-out follows the copper's real shape: a bounding box around a diagonal
            # fan-out track can swallow a neighbouring pad, which the router then cannot reach.
            is_via = t.GetClass() == "PCB_VIA"
            width = _via_width(t) if is_via else t.GetWidth()
            half = width / 2 + pcbnew.FromMM(0.05)
            if is_via:
                p = t.GetPosition()
                r = half / math.cos(math.pi / 8)  # octagon around the round pad
                pts = [(p.x + r * math.cos(math.pi / 8 + k * math.pi / 4),
                        p.y + r * math.sin(math.pi / 8 + k * math.pi / 4)) for k in range(8)]
                inner = [pcbnew.In1_Cu, pcbnew.In2_Cu, pcbnew.In3_Cu, pcbnew.In4_Cu][:max(0, rb.GetCopperLayerCount() - 2)]
                for layer in (pcbnew.F_Cu, *inner, pcbnew.B_Cu):  # a via stands in every copper layer
                    keepout(layer, pts)
            else:
                s, e = t.GetStart(), t.GetEnd()
                dx, dy = e.x - s.x, e.y - s.y
                n = math.hypot(dx, dy) or 1.0
                ux, uy = dx / n * half, dy / n * half   # along the track (covers the round ends)
                vx, vy = -uy, ux                        # across it
                keepout(t.GetLayer(), [(s.x - ux + vx, s.y - uy + vy), (e.x + ux + vx, e.y + uy + vy),
                                       (e.x + ux - vx, e.y + uy - vy), (s.x - ux - vx, s.y - uy - vy)])
            rb.Remove(t)
        elif t.GetClass() == "PCB_TRACK" and (int(t.GetStart().x), int(t.GetStart().y)) in stub_starts:
            rb.Remove(t)  # an escape stub: the stand-in pad takes its place for the router
    # Pours go last: on KiCad 10.0.8, GetPads() after removing a zone from a re-loaded board
    # dereferences freed memory and crashes the interpreter.
    for z in pours:
        rb.Remove(z)
    pcbnew.SaveBoard(str(copy_path), rb)
    return copy_path


def _exact_wiring(dsn: Path, board, protect: set | None = None) -> int:
    """Write the tracks and vias of a DSN again from the board: one wire per track, to a tenth of a
    micron. Returns the number of tracks handed over.

    KiCad prints every DSN number with six significant digits. On a board whose origin is at 100 mm
    that is a whole micron for a track end (135208.5 um is written 135208), while a pin keeps its
    fraction: its position is the part's (rounded) plus a small offset (exact). Freerouting only
    takes a track as joined to a pin when it ends exactly on the pin's centre, so a routed board
    handed back to it had one pin of most nets "unconnected": a round that was to finish 18 open
    connections began at 77 and routed the board again. KiCad also joins tracks in a line into one
    path, and a track that ends on a corner inside such a path is not joined to it either: one wire
    per track keeps every junction at a wire's end."""
    text = dsn.read_bytes().decode("utf-8")
    at = text.rfind("\n  (wiring")
    if at < 0:
        return 0

    def name(token: str) -> str:
        return token[1:-1] if len(token) > 1 and token[0] == token[-1] == '"' else token

    def num(v: float) -> str:
        return f"{v:.4f}".rstrip("0").rstrip(".")

    # names as KiCad wrote them (it quotes the ones that need it)
    net_token = {name(t): t for t in re.findall(r'\(net ("[^"]*"|[^\s()]+)', text)}
    layer_token = {name(t): t for t in re.findall(r'\(path ("[^"]*"|[^\s()]+) ', text)}
    wires, vias = [], {}
    # `protect`: nets routed before and widened (pipeline, routing.route_first). Their copper goes to
    # the router as fixed wiring, which it routes around and may not move. (As keep-outs, the way
    # pour copper goes, a pass took 100 s instead of 20: a keep-out per track piece.)
    fixed = set(protect or ())
    for t in board.GetTracks():
        net = t.GetNetname()
        if t.GetClass() == "PCB_VIA":
            p = t.GetPosition()
            vias.setdefault(net, []).append((p.x / 1000.0, -p.y / 1000.0))
        elif t.GetClass() == "PCB_TRACK":
            s, e = t.GetStart(), t.GetEnd()
            if (s.x, s.y) == (e.x, e.y) or net not in net_token:
                continue
            layer = board.GetLayerName(t.GetLayer())
            wires.append(f"    (wire (path {layer_token.get(layer, layer)} {num(t.GetWidth() / 1000.0)}  "
                         f"{num(s.x / 1000.0)} {num(-s.y / 1000.0)}  {num(e.x / 1000.0)} {num(-e.y / 1000.0)})"
                         f"(net {net_token[net]})(type {'protect' if net in fixed else 'route'}))")

    def via(m) -> str:
        x, y = float(m.group(2)), float(m.group(3))
        best = min(vias.get(name(m.group(4)), []), key=lambda q: max(abs(q[0] - x), abs(q[1] - y)), default=None)
        if best is not None and max(abs(best[0] - x), abs(best[1] - y)) <= 1.01:
            x, y = best
        kind = m.group(5).replace("(type route)", "(type protect)") if name(m.group(4)) in fixed else m.group(5)
        return f"{m.group(1)}{num(x)} {num(y)} (net {m.group(4)}){kind}"

    # Take out whole wires, not lines: KiCad breaks a long path over several lines, and one such tail
    # left behind made Freerouting drop everything after it (every via) without a word.
    head = "\n  (wiring"
    body = re.sub(r'\n\s*\(wire \(path [^()]*\)\(net (?:"[^"]*"|[^\s()]+)\)\(type [^()]*\)\)', "", text[at:])
    body = head + "".join("\n" + w for w in wires) + body[len(head):]
    odd = [ln for ln in body.split("\n")[2:] if ln.strip() and not re.match(r"\s*(\(wire \(path |\(via |\)\s*$)", ln)]
    if odd:
        raise RuntimeError(f"the DSN's wiring has lines that are neither a wire nor a via: {odd[:3]}")
    body = re.sub(r'(\(via (?:"[^"]*"|\S+)\s+)(-?[\d.]+) (-?[\d.]+) \(net ("[^"]*"|[^\s()]+)\)(\(type [^\n]*)', via, body)
    dsn.write_bytes((text[:at] + body).encode("utf-8"))
    return len(wires)


def route(pcb_path: Path, passes: int = 100, timeout_s: int = 900, tries: int = 4, keep_log: bool = False,
          only: set | None = None, done: set | None = None, outer: bool = False,
          outer_classes: set | None = None, retry: set | None = None) -> dict:
    """Route what is open on the board. Tracks already there are handed to the router as they are
    (it may move or rip them), so a second call on a board that was left with open connections
    goes on from where the first stopped: `keep_log` then adds to the first call's log, and the
    router's own fan-out stage is left out (the pins that needed an escape have their tracks)."""
    board = pcbnew.LoadBoard(str(pcb_path))
    if retry:
        excluded = set(done or ()) | {z.GetNetname() for z in board.Zones()}
        if retry & excluded or not all(board.FindNet(n) for n in retry):
            raise ValueError("Cannot retry protected, zone or unknown nets")
        for t in list(board.GetTracks()):
            if t.GetNetname() in retry and not t.IsLocked():
                board.Delete(t)
    stubs = escape_stubs(board)
    if not retry:
        pcbnew.SaveBoard(str(pcb_path), board)
    dsn = pcb_path.with_suffix(".dsn")
    ses = pcb_path.with_suffix(".ses")
    ses.unlink(missing_ok=True)
    rcopy = _routing_copy(board, pcb_path, only)
    shown = pcbnew.LoadBoard(str(rcopy))
    if not pcbnew.ExportSpecctraDSN(shown, str(dsn)):
        raise RuntimeError("ExportSpecctraDSN failed")
    handed_back = _exact_wiring(dsn, shown, done)
    if outer:
        # A run for the outer layers only (power nets routed first: the inner copper is 15 um thin, and
        # even on an empty board the router lays every sideways run there, by its layer directions).
        # Every net class of this run is told to use the outer layers; vias still go through. (A
        # rule area over the inner layers that forbids tracks but not vias came out as a plain
        # keep-out: no via at all, and the parts on the other face stayed unconnected.)
        text = dsn.read_bytes().decode("utf-8")
        dsn.write_bytes(re.sub(r"(\(circuit\s*\n)", r"\1        (use_layer F.Cu B.Cu)\n", text).encode("utf-8"))
    for cls in sorted(outer_classes or ()):
        # The same for single net classes in an ordinary run (a design's net class with
        # "layers": "outer"): nets with real current stay off the thin inner copper.
        text = dsn.read_bytes().decode("utf-8")
        new, n = re.subn(r"(\(class\s+\"?" + re.escape(cls) + r"\"?\s[^()]*?\(circuit\s*\n)",
                         r"\1        (use_layer F.Cu B.Cu)\n", text)
        if n != 1:
            raise RuntimeError(f"net class {cls} not found in the DSN (to keep it on the outer layers)")
        dsn.write_bytes(new.encode("utf-8"))

    t0 = time.time()
    if JAVA is None or not FREEROUTING_JAR.exists():
        raise FileNotFoundError("Freerouting JAR or tools/jre missing; see tools/README.md")

    def unrouted_in(text: str) -> int | None:
        # "Auto-routing stage completed: ... final score: 881.50 (12 unrouted and 18 violations)"
        found = None
        for ln in text.splitlines():
            if "Auto-routing stage completed" in ln:
                mm = re.search(r"\((\d+) unrouted", ln)
                found = int(mm.group(1)) if mm else found
        return found

    # Freerouting is not deterministic: run it up to `tries` times and keep the best; stop at the
    # first complete route. (The -us and -is options only steer the optimiser that runs after the
    # autorouter, says its own help: they do not make a different routing attempt, the re-run does.)
    strategies = [[], ["-us", "global"], ["-is", "random"], ["-us", "hybrid", "-is", "sequential"]][:max(1, tries)]
    best = None
    attempts = []
    # The router stops itself a minute before our limit and still writes what it has
    # ("Auto-routing stage completed with timeout"); killed from outside it would leave nothing.
    own_limit = max(60, timeout_s - 60)
    limit = f"{own_limit // 3600:02d}:{own_limit % 3600 // 60:02d}:{own_limit % 60:02d}"
    log_path = pcb_path.with_suffix(".freerouting.log")
    if not keep_log:
        log_path.unlink(missing_ok=True)
    given = {"groups": {}, "fixed": []}
    more = ["--router.fanout.enabled=false"] if keep_log else []
    if done and (not keep_log or not log_path.exists()) and timeout_s >= 150:
        # A short import exposes incompatibilities between locked copper and
        # the DSN obstacle shapes before paying for a long routing attempt.
        probe = ses.with_suffix(".preflight.ses")
        probe.unlink(missing_ok=True)
        try:
            check = subprocess.run(
                [str(JAVA), "-Djava.awt.headless=true", "-jar", str(FREEROUTING_JAR),
                 "--gui.enabled=false", "-de", str(dsn), "-do", str(probe),
                 "--router.autorouter.max_passes=1", "--router.job_timeout=00:00:04"],
                capture_output=True, text=True, timeout=60)
            preflight = check.stdout + check.stderr
            pcb_path.with_suffix(".preflight.log").write_text(preflight, encoding="utf-8")
            conflicts = freerouting_log.input_violations(preflight)["fixed"]
            if conflicts:
                raise RuntimeError("Freerouting rejected fixed copper during import: " + "; ".join(conflicts))
        except subprocess.TimeoutExpired:
            pass  # The normal run repeats the input checks.
        finally:
            probe.unlink(missing_ok=True)
    for k, extra in enumerate(strategies):
        out_ses = ses.with_name(f"{ses.stem}.{k}.ses")
        out_ses.unlink(missing_ok=True)
        try:
            proc = subprocess.run(
                [str(JAVA), "-Djava.awt.headless=true", "-jar", str(FREEROUTING_JAR),
                 "--gui.enabled=false", "-de", str(dsn), "-do", str(out_ses),
                 f"--router.autorouter.max_passes={passes}", f"--router.job_timeout={limit}", *more, *extra],
                capture_output=True, text=True, timeout=timeout_s + 240,
            )
        except subprocess.TimeoutExpired:  # did not even stop at its own limit: try the next strategy
            attempts.append({"strategy": extra, "unrouted": None, "timed_out_s": timeout_s})
            continue
        text = proc.stdout + proc.stderr
        with open(log_path, "a", encoding="utf-8") as f:  # every pass with its count: the trend, for later
            f.write(f"=== strategy {extra or 'default'} ===\n{text}\n")
        if not out_ses.exists():
            attempts.append({"strategy": extra, "unrouted": None})
            continue
        u = unrouted_in(text)
        attempts.append({"strategy": extra, "unrouted": u,
                         "passes_done": len(re.findall(r"Auto-routing pass #\d+ .* completed", text)),
                         "stopped_by_time": "completed with timeout" in text})
        if k == 0:
            given = freerouting_log.input_violations(proc.stdout + proc.stderr)
            if given["fixed"]:
                # Copper we fixed before routing is illegal in the router's eyes. Retrying or growing
                # the board cannot cure that; the hand-off (stubs, keep-outs) has to be put right.
                raise RuntimeError("Freerouting was given fixed copper it considers a clearance violation: "
                                   + "; ".join(given["fixed"]))
        if best is None or (u is not None and (best[0] is None or u < best[0])):
            best = (u, out_ses, proc)
        if u == 0:
            break
    elapsed = round(time.time() - t0, 1)
    if best is None:
        raise RuntimeError(f"Freerouting produced no session file:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    unrouted, chosen, proc = best
    chosen.replace(ses)
    for k in range(len(strategies)):
        ses.with_name(f"{ses.stem}.{k}.ses").unlink(missing_ok=True)

    # The session import replaces every track and via, so save the pour-net copper (stubs, fan-out
    # tracks and vias) first and put it back afterwards.
    pour_codes = pour_net_codes(board, only)
    # Nets handed over as fixed wiring come back exactly as they went: whatever the session holds of
    # them is dropped after the import and the saved copper put back, like pour copper.
    done_codes = {board.FindNet(n).GetNetCode() for n in (done or ()) if board.FindNet(n) is not None}
    pour_codes |= done_codes
    # Copy plain numbers: pcbnew's GetStart()/GetPosition() return references into the track itself,
    # which ImportSpecctraSES frees; reading them afterwards gives garbage (shorts, lost vias).
    def xy(v):
        return int(v.x), int(v.y)

    keep_tracks = [(xy(t.GetStart()), xy(t.GetEnd()), int(t.GetWidth()), int(t.GetLayer()), t.GetNetname(), t.IsLocked())
                   for t in board.GetTracks() if t.GetClass() == "PCB_TRACK" and t.GetNetCode() in pour_codes]
    keep_vias = [(xy(t.GetPosition()), int(_via_width(t)), int(t.GetDrillValue()), t.GetNetname(), t.IsLocked())
                 for t in board.GetTracks() if t.GetClass() == "PCB_VIA" and t.GetNetCode() in pour_codes]
    if not pcbnew.ImportSpecctraSES(board, str(ses)):
        raise RuntimeError("ImportSpecctraSES failed")
    # Import may retain locked originals even on nets hidden from an --only
    # pass. Replace every saved net exactly once, including those originals.
    for t in [t for t in board.GetTracks() if t.GetNetCode() in pour_codes]:
        # These session copies are discarded. Remove leaves detached objects
        # that can break subsequent SWIG track iteration on KiCad 10.
        board.Delete(t)
    # The router may use the small via on a net whose class asks for the big one; the import then
    # gives it the small diameter with the big class's drill. Preserve intentional
    # 0.30/0.45 vias only for projects that explicitly request this combination.
    profile = via_rules.project_profile(pcb_path)
    thin_ring = 0
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            old = int(t.GetDrillValue())
            drill = via_rules.import_drill_nm(int(_via_width(t)), old, profile)
            if drill != old:
                t.SetDrill(drill)
                thin_ring += int(drill < old)
    for s, e, w, layer, net, locked in keep_tracks:
        t = pcbnew.PCB_TRACK(board)
        t.SetStart(pcbnew.VECTOR2I(*s))
        t.SetEnd(pcbnew.VECTOR2I(*e))
        t.SetWidth(w)
        t.SetLayer(layer)
        t.SetNet(board.FindNet(net))
        t.SetLocked(locked)
        board.Add(t)
    for p, w, drill, net, locked in keep_vias:
        v = pcbnew.PCB_VIA(board)
        v.SetPosition(pcbnew.VECTOR2I(*p))
        v.SetWidth(w)
        v.SetDrill(drill)
        v.SetNet(board.FindNet(net))
        v.SetLocked(locked)
        v.SetViaType(pcbnew.VIATYPE_THROUGH)
        board.Add(v)
    escape_stubs(board)  # any stub not restored above (normally none)
    rcopy.unlink(missing_ok=True)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(str(pcb_path), board)

    tracks = [t for t in board.GetTracks() if t.GetClass() == "PCB_TRACK"]
    vias = [t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]
    out = proc.stdout + proc.stderr
    log_tail = [ln[24:] for ln in out.splitlines() if "WARN" in ln or "completed" in ln][-6:]
    return {
        "strategies": attempts,
        "board": str(pcb_path),
        "seconds": elapsed,
        "tracks": len(tracks),
        "vias": len(vias),
        "track_length_mm": round(sum(pcbnew.ToMM(t.GetLength()) for t in tracks), 1),
        "unrouted": unrouted,
        "escape_stubs": stubs,
        "via_holes_reduced": thin_ring,
        "tracks_handed_back": handed_back,
        "input_violations": given["groups"],
        "freerouting_exit": proc.returncode,
        "freerouting_log": log_tail,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("board", type=Path)
    ap.add_argument("--passes", type=int, default=100)
    ap.add_argument("--timeout", type=int, default=900, help="seconds for each Freerouting run")
    ap.add_argument("--tries", type=int, default=4, help="how many Freerouting runs to try")
    ap.add_argument("--keep-log", action="store_true", help="a further round on a routed board: add to the log")
    ap.add_argument("--retry-net", action="append", help="reroute unlocked copper of one net on a trial copy")
    ap.add_argument("--only", default="", help="route these nets alone (comma separated): a supply net before the rest")
    ap.add_argument("--done", default="", help="nets routed already that must stay as they are (comma separated)")
    ap.add_argument("--outer", action="store_true", help="this run may lay tracks on the outer layers only")
    ap.add_argument("--outer-classes", default="", help="net classes kept on the outer layers (comma separated)")
    a = ap.parse_args()
    ap_done = {n for n in a.done.split(",") if n} or None
    only = {n for n in a.only.split(",") if n} or None
    classes = {n for n in a.outer_classes.split(",") if n} or None
    print(json.dumps(route(a.board, a.passes, a.timeout, a.tries, a.keep_log, only, ap_done, a.outer, classes,
                           set(a.retry_net or [])), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
