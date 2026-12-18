"""Local agent entry point. One JSON response on stdout, progress on stderr."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from autoeda import gates, reports, runs
from autoeda.project import (GENERATOR_FIELDS, KINDS, PROFILE, ROOT, VERSION, board_lock, check_name,
                             read, run_dir, save, write_bytes)
from autoeda.stages import EXTRA, STAGES
from autoeda.status import status

SECTIONS = ("parts", "nets", "spec", "board", "enclosure", "release", "concept")


def parser():
    ap = argparse.ArgumentParser(prog="python -m autoeda", description=__doc__)
    commands = ap.add_subparsers(dest="command", required=True)
    for name in ("doctor", "new", "status", "report", "run", "resume", "cancel", "diff", "select",
                 "restore", "open", "decide", "generator-diff", "compare", "firmware",
                 "fit-motion", "quote-diff", "preflight", "audit", "package"):
        p = commands.add_parser(name)
        p.add_argument("--json", action="store_true", help="compact machine-readable output")
        if name == "doctor":
            continue
        if name == "audit":
            p.add_argument("topic", choices=("bypass",))
            p.add_argument("--from-pcb", type=Path, required=True)
        p.add_argument("board", type=Path)
        if name == "compare":
            p.add_argument("after", type=Path)
            p.add_argument("--expect", choices=("drills-only",))
            p.add_argument("--protect", action="append", metavar="NET")
        if name == "quote-diff":
            p.add_argument("quote", type=Path)
        if name in ("firmware", "preflight", "quote-diff"):
            p.add_argument("--baseline", type=Path, help="Previous board or run, or previous quote for quote-diff")
        if name == "firmware":
            p.add_argument("--out", type=Path, help="New directory for the firmware handoff and pin header")
        if name == "package":
            p.add_argument("--run", required=True)
            p.add_argument("--attachments", type=Path, help="Hash-bound optional kit file list")
        if name == "new":
            p.add_argument("--brief", required=True)
        if name in ("run", "resume"):
            p.add_argument("--through", choices=STAGES + EXTRA)
            p.add_argument("--timeout", default=7200, type=int, help="total seconds for this invocation")
        if name == "run":
            p.add_argument("--from-pcb", type=Path, help="stage an existing board and matching project")
        if name in ("resume", "cancel", "report", "diff", "select", "restore", "open"):
            p.add_argument("--run", required=name not in ("report", "open"))
        if name == "report":
            p.add_argument("--section", required=True, choices=SECTIONS)
        if name == "open":
            p.add_argument("kind", choices=KINDS)
            p.add_argument("question")
            p.add_argument("--summary", type=Path)
            p.add_argument("--details", type=Path, help="JSON flags, questions and deliverables")
        if name == "decide":
            p.add_argument("gate")
            p.add_argument("decision", choices=("approve", "changes"))
            p.add_argument("--comment", required=True, help="Record the user's actual decision")
            p.add_argument("--answers", type=Path, help="JSON answers keyed by question ID")
    return ap


def generator_diff(d):
    """Run an explicitly requested board generator on a disposable input only."""
    with tempfile.TemporaryDirectory() as tmp:
        demo = Path(tmp) / "boards" / d.name
        demo.mkdir(parents=True)
        for f in ("design.json", "netlist.py"):
            shutil.copyfile(d / f, demo / f)
        proc = subprocess.run([sys.executable, "netlist.py"], cwd=demo, text=True, capture_output=True,
                              env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"}, timeout=180)
        if proc.returncode:
            raise RuntimeError(proc.stderr[-1500:])
        before, after = read(d / "design.json"), read(demo / "design.json")
        keys = (*GENERATOR_FIELDS, "board")
        changes = [k for k in keys if before.get(k) != after.get(k)]
        return {"status": "drift" if changes else "consistent", "changed_fields": changes,
                "review": proc.stdout[-1000:]}


def dispatch(args):
    cmd = args.command
    if cmd == "doctor":
        return {"tools": runs.environment(), "defaults": read(PROFILE)}
    d = args.board.resolve()
    if cmd == "new":
        name = check_name(d.name)
        defaults = read(PROFILE)
        d.mkdir(parents=True)
        write_bytes(d / "brief.md", (args.brief.strip() + "\n").encode())
        save(d / "design.json", {"schema_version": VERSION, "name": name,
             "board": {"origin_mm": [100, 100], "size_mm": "auto", "copper_layers": 2,
                       "mounting": {"screw": defaults["screw"]}},
             "build": {"boards": defaults["boards"]}, "parts": [], "nets": {},
             "netclasses": {"Default": {"track_mm": 0.25, "clearance_mm": 0.2, "via_mm": 0.7,
                                        "via_drill_mm": 0.3}}})
        return {"board": str(d), "next": "Draft spec.md and define acceptance tests"}
    if not d.is_dir() or not any((d / f).is_file() for f in ("design.json", "brief.md", "spec.md")):
        raise ValueError("Expected a board directory containing design.json, brief.md or spec.md")
    if cmd == "status":
        return status(d)
    if cmd == "compare":
        from autoeda import compare
        return compare.run(d, args.after.resolve(), expect=args.expect, protect=args.protect)
    if cmd == "preflight":
        from autoeda import preflight
        return preflight.run(d, baseline=args.baseline)
    if cmd == "firmware":
        from autoeda import firmware
        if args.out:
            dest = args.out.resolve()
            if any((parent / "manifest.json").is_file() for parent in dest.parents):
                raise ValueError("Keep handoff outputs outside existing runs")
            dest.mkdir(parents=True, exist_ok=False)
        return firmware.run(d, baseline=args.baseline, out=args.out)
    if cmd == "fit-motion":
        from autoeda.mech import motion
        return motion.run(d)
    if cmd == "quote-diff":
        from autoeda.fab import supplier
        return supplier.run(d, args.quote, baseline=args.baseline)
    if cmd == "audit":
        from autoeda.kicad import bypass
        with tempfile.TemporaryDirectory() as tmp:
            return bypass.run(d / "design.json", args.from_pcb.resolve(), out=Path(tmp) / "bypass.json")
    if cmd == "package":
        from autoeda.handoff import package
        with board_lock(d):
            return package(d, args.run, args.attachments)
    if cmd == "report":
        source = run_dir(d, args.run) if args.run else d
        if not source.exists():
            raise ValueError("Unknown run")
        if args.run and args.section == "board" and (source / "verify.json").is_file():
            verified = read(source / "verify.json")
            if "board" in verified:
                return verified["board"]
        with board_lock(d) if args.section == "board" else contextlib.nullcontext():
            return getattr(reports, args.section)(source)
    if cmd == "generator-diff":
        return generator_diff(d)
    if cmd == "run":
        return runs.run(d, args.through or "check", pcb=args.from_pcb, timeout=args.timeout)
    if cmd == "resume":
        return runs.run(d, args.through, rid=args.run, timeout=args.timeout)
    if cmd == "cancel":
        return runs.cancel(d, args.run)
    if cmd == "diff":
        return {"diff": runs.diff(run_dir(d, args.run))}
    if cmd in ("select", "restore"):
        return runs.promote(d, args.run, restore=cmd == "restore")
    with board_lock(d):
        if cmd == "open":
            request = read(args.details) if args.details else {}
            if args.summary:
                request["summary"] = args.summary.read_text(encoding="utf-8")
            return gates.open_gate(d, request | {"kind": args.kind, "question": args.question, "run": args.run})
        if cmd == "decide":
            if not args.comment.strip():
                raise ValueError("Supply the user's decision")
            return gates.decide(d, args.gate, args.decision == "approve",
                                read(args.answers) if args.answers else {}, args.comment)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        from autoeda.project_library import scope
        board = getattr(args, "board", None)
        if args.command == "report" and args.run:
            board = run_dir(board, args.run)
        with contextlib.redirect_stdout(sys.stderr), scope(board) if board else contextlib.nullcontext():
            result = dispatch(args)
    except Exception as exc:
        result = {"status": "failed", "error": type(exc).__name__, "blockers": [str(exc)]}
    response = {"version": VERSION, "command": args.command, "status": "ok"} | result
    print(json.dumps(response, indent=None if args.json else 2, default=str, allow_nan=False))
    return {"failed": 2, "cancelled": 130, "rejected": 1, "drift": 1}.get(response["status"], 0)


if __name__ == "__main__":
    sys.exit(main())
