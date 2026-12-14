"""Screen an optional, board-bound case-study.step in the KiCad mechanical frame."""
from itertools import combinations, product
from pathlib import Path

from autoeda.mech.fitcheck import drilled_holes, finding, summarise
from autoeda.project import read, save, sha


def check_shapes(case, board):
    """Test solid pairs. Internal overlaps within vendor STEP models are out of scope."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from build123d import Shape

    def indexed(model):
        for obj in model.children or [model]:
            for i, solid in enumerate(obj.solids()):
                bounds = solid.bounding_box()
                yield (f"{obj.label or 'body'}[{i}]", solid, tuple(bounds.min), tuple(bounds.max))

    parts, pcb = list(indexed(case)), list(indexed(board))
    if not parts or not pcb or any(not s.is_valid or s.volume <= 0 for _, s, *_ in parts):
        raise ValueError("Expected non-empty assemblies and valid case solids")
    hits, tested = [], 0
    for pairs in (combinations(parts, 2), product(parts, pcb)):
        for (a, u, lo, hi), (b, v, low, high) in pairs:
            if any(min(x, y) - max(p, q) < 1e-6 for p, q, x, y in zip(lo, low, hi, high)):
                continue
            tested += 1
            op = BRepAlgoAPI_Common(u.wrapped, v.wrapped)
            if not op.IsDone():
                raise ValueError(f"Boolean operation failed for {a} / {b}")
            overlap = sum(abs(s.volume) for s in Shape.cast(op.Shape()).solids())
            if overlap > 1e-6:
                hits.append({"parts": [a, b], "volume_mm3": round(overlap, 7)})
    return dict(interference=hits, case_solids=len(parts), board_solids=len(pcb), boolean_tests=tested)


def evaluate(root: Path, pcb: Path):
    from build123d import import_step

    out = root / "out"
    target = out / "enclosure"
    drawing = root / "case-study.step"
    config = read(root / "case-study.json")
    if sha(pcb) != config["board_sha256"] or sha(drawing) != config["case_sha256"]:
        raise ValueError("Case study must match both the routed PCB and the supplied STEP")
    board = out / "mech" / (pcb.stem + ".step")
    missing = read(board.with_name("mechanical.json"))["not_in_step"]["refs"]
    holes = drilled_holes(read(root / "design.json"), pcb)
    checks = [finding("coverage", "warning", "Static fit only. Check tolerances, retention, "
                      "flexes and assembly paths independently.", missing)]
    if holes != config["mounting_mm"]:
        checks.append(finding("mounting", "error", "Declared support centers differ from PCB holes."))
    result = check_shapes(import_step(drawing), import_step(board))
    for hit in result["interference"]:
        checks.append(finding("interference", "error", "Solid overlap", hit["parts"], volume=hit["volume_mm3"]))
    result.update(status="failed" if any(c["severity"] == "error" for c in checks) else "unverified",
                  built=True, checks=summarise(checks), board_sha256=sha(pcb), case_sha256=sha(drawing),
                  board_step_sha256=sha(board), no_3d_model=missing, mounting_mm=holes,
                  files=["../../case-study.step", f"../mech/{board.name}"])
    target.mkdir(parents=True, exist_ok=True)
    save(target / "enclosure.json", result)
    return result
