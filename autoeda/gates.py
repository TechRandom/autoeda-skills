"""Durable questions and human decisions shared across agent sessions."""
from __future__ import annotations

import re
from pathlib import Path

from autoeda.project import KINDS, fingerprints, now, read, save, sha, run_dir

VIEWS = ("spec", "concept", "parts", "nets", "board", "3d", "enclosure", "release")
DEFAULT_VIEWS = {"spec": ["spec"], "concept": ["concept"], "parts": ["parts"], "schematic": ["nets", "parts"],
                 "layout": ["board", "3d"], "enclosure": ["enclosure", "3d"], "order": ["release", "board"],
                 "approval": []}
RUN_STAGES = {"layout": "verify", "enclosure": "enclosure", "order": "release"}


def gates_dir(board_dir: Path) -> Path:
    return board_dir / "gates"


def _clean(gate: dict) -> dict:
    kind = gate.get("kind") if gate.get("kind") in KINDS else "approval"
    flags = [{"level": f.get("level") if f.get("level") in ("error", "warning", "info") else "info",
              "text": str(f.get("text", ""))[:600]}
             for f in (gate.get("flags") or []) if isinstance(f, dict) and f.get("text")][:30]
    qs = []
    for i, q in enumerate(gate.get("questions") or []):
        if isinstance(q, str):
            q = {"text": q}
        if isinstance(q, dict) and q.get("text"):
            qs.append({"id": str(q.get("id") or f"q{i + 1}")[:40], "text": str(q["text"])[:400],
                       "default": q.get("default") if q.get("default") in ("yes", "no") else None})
    views = [v for v in (gate.get("deliverables") or DEFAULT_VIEWS[kind])
             if isinstance(v, str) and (v in VIEWS or v.startswith("file:"))][:8]
    return {
        "kind": kind,
        "title": str(gate.get("title") or kind.capitalize())[:120],
        "question": str(gate.get("question") or "")[:400],
        "summary": str(gate.get("summary") or "")[:20000],
        "flags": flags,
        "questions": qs[:20],
        "deliverables": views,
    }


def open_gate(board_dir: Path, gate: dict, turn: int | None = None) -> dict:
    """Write a new gate file. An open gate of the same kind is replaced (the agent re-asks)."""
    d = gates_dir(board_dir)
    d.mkdir(parents=True, exist_ok=True)
    g = _clean(gate)
    if not g["question"].strip():
        raise ValueError("Review requires a question")
    g["fingerprint"] = fingerprints(board_dir)[g["kind"]]
    required = RUN_STAGES.get(g["kind"])
    if required and not gate.get("run"):
        raise ValueError(f"Supply a run completed through {required}")
    if rid := gate.get("run"):
        root = run_dir(board_dir, rid)
        manifest = read(root / "manifest.json")
        if manifest["inputs"] != fingerprints(board_dir) or manifest["status"] != "completed":
            raise ValueError("Review requires a current completed run")
        if required and required not in manifest["completed"]:
            raise ValueError(f"Require a run completed through {required}")
        if not all((root / name).is_file() and sha(root / name) == h for name, h in manifest["artifacts"].items()):
            raise ValueError("Run artifacts changed")
        g["run"] = rid
        # Export refreshes the raw DRC with a new timestamp. The verification
        # snapshot is stable and contains the DRC verdict for this exact PCB.
        g["artifacts"] = {k: v for k, v in manifest["artifacts"].items() if not k.endswith(".drc.json")}
    for old in list_gates(board_dir):
        if old["status"] == "open" and old["kind"] == g["kind"] and g["kind"] != "approval":
            old["status"] = "superseded"
            old["decision"] = {"at": now(), "note": "asked again"}
            _write(board_dir, old)
    nums = [int(m.group(1)) for p in d.glob("*.json") if (m := re.match(r"(\d+)-", p.name))]
    gid = f"{(max(nums) + 1) if nums else 1:02d}-{g['kind']}"
    g = {"id": gid, **g, "status": "open", "created_at": now(), "turn": turn, "decision": None}
    _write(board_dir, g)
    return g


def _write(board_dir: Path, g: dict) -> None:
    save(gates_dir(board_dir) / f"{g['id']}.json", g)


def list_gates(board_dir: Path) -> list[dict]:
    out = []
    for p in sorted(gates_dir(board_dir).glob("*.json")):
        try:
            g = read(p)
            if (not isinstance(g, dict) or g.get("kind") not in KINDS or
                    g.get("status") not in ("open", "changes", "approved", "superseded") or
                    g.get("id", p.stem) != p.stem):
                raise ValueError("unknown or inconsistent gate record")
        except (OSError, ValueError) as e:
            g = {"kind": "approval", "status": "corrupt", "error": str(e)}
        out.append({**g, "id": p.stem})
    return sorted(out, key=lambda g: int(g["id"].split("-")[0]) if g["id"].split("-")[0].isdigit() else -1)


def get_gate(board_dir: Path, gid: str) -> dict | None:
    return next((g for g in list_gates(board_dir) if g["id"] == gid), None)


def currency(d: Path, g: dict, inputs: dict) -> str:
    if not g.get("fingerprint"):
        return "legacy"
    if inputs[g["kind"]] != g["fingerprint"]:
        return "stale"
    if g.get("run"):
        root = run_dir(d, g["run"])
        for name, h in g["artifacts"].items():
            path = root / name
            if not path.is_file() or sha(path) != h:
                return "stale"
    return "current"


def decide(board_dir: Path, gid: str, approve: bool, answers: dict | None = None, comment: str = "",
           pins: list | None = None) -> dict:
    g = get_gate(board_dir, gid)
    if g is None:
        raise KeyError(gid)
    if g.get("status") != "open":
        raise ValueError(f"gate {gid} is already {g.get('status')}")
    if approve and currency(board_dir, g, fingerprints(board_dir)) != "current":
        raise ValueError("Re-open this historical or changed review against the current inputs")
    valid = {q["id"] for q in g.get("questions", [])}
    answers = {k: str(v)[:300] for k, v in (answers or {}).items() if k in valid}
    g["status"] = "approved" if approve else "changes"
    g["decision"] = {"at": now(), "answers": answers, "comment": comment.strip()[:5000],
                     "pins": [p for p in (pins or []) if isinstance(p, dict)][:30]}
    _write(board_dir, g)
    return g
