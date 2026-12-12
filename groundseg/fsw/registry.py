"""Versioned onboard-software pipeline.

  source file -> strip docs -> VM lint -> sha256 version -> DB record -> upload/bind actions

Versioned upload names (`albion-ascent-<sha8>`) make binds unambiguous: the daemon binds by the
exact name it uploaded, and re-uploading identical source is a no-op.
"""
from __future__ import annotations

import ast
import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path

from .. import actions as A
from ..db import GroundDB
from ..twin.vm import LintReport, lint

FSW_DIR = Path(__file__).resolve().parent
MANIFEST = FSW_DIR / "manifest.json"


@dataclass
class FswProgram:
    name: str
    kind: str              # flight | site
    phase: str | None
    entry: str
    path: Path
    qualified: bool
    notes: str
    source: str            # upload-ready source (docstrings stripped)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.source.encode()).hexdigest()

    @property
    def version_name(self) -> str:
        return f"{self.name}-{self.sha256[:8]}"

    def lint(self) -> LintReport:
        return lint(self.source, self.entry)

    def upload_action(self) -> dict:
        if self.kind == "site":
            return {"kind": "upload_site_autonomy", "name": self.version_name, "source": self.source}
        return A.upload_flight_software(self.version_name, self.phase or "ascent", self.source)

    def bind_action(self, assembly_id: str, program_id: str | None = None) -> dict:
        pid = program_id or self.version_name
        if self.kind == "site":
            return {"kind": "bind_site_autonomy", "assembly_id": assembly_id, "program_id": pid}
        return A.bind_flight_software(assembly_id, self.phase or "ascent", pid)


def strip_docstrings(source: str) -> str:
    """Remove module/function docstrings (the VM grammar has no use for them)."""
    tree = ast.parse(source)
    drop: set[int] = set()
    for node in [tree, *[n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]]:
        body = node.body
        if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
                and isinstance(body[0].value.value, str):
            for ln in range(body[0].lineno, body[0].end_lineno + 1):
                drop.add(ln)
    lines = source.splitlines()
    kept = [ln for i, ln in enumerate(lines, start=1) if i not in drop]
    out = "\n".join(kept).strip() + "\n"
    while "\n\n\n\n" in out:
        out = out.replace("\n\n\n\n", "\n\n\n")
    return out


def load_manifest() -> list[FswProgram]:
    m = json.loads(MANIFEST.read_text())
    progs = []
    for p in m["programs"]:
        path = FSW_DIR / p["file"]
        progs.append(FswProgram(p["name"], p.get("kind", "flight"), p.get("phase"), p.get("entry", "step"), path,
                                bool(p.get("qualified")), p.get("notes", ""), strip_docstrings(path.read_text())))
    return progs


def get(name: str) -> FswProgram:
    for p in load_manifest():
        if p.name == name or p.version_name == name:
            return p
    raise KeyError(f"no program {name!r} in manifest")


def record(db: GroundDB, prog: FswProgram, twin_report: dict | None = None) -> None:
    rep = prog.lint()
    with db.tx() as c:
        c.execute("INSERT INTO fsw_programs(sha256,name,kind,phase,source,lint_ok,twin_report,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET lint_ok=excluded.lint_ok,"
                  " twin_report=COALESCE(excluded.twin_report, fsw_programs.twin_report)",
                  (prog.sha256, prog.version_name, prog.kind, prog.phase, prog.source, int(rep.ok),
                   json.dumps(twin_report) if twin_report else None, time.time()))


def mark_uploaded(db: GroundDB, sha256: str, program_id: str, tick: int | None) -> None:
    with db.tx() as c:
        c.execute("UPDATE fsw_programs SET uploaded_program_id=?, uploaded_tick=? WHERE sha256=?",
                  (program_id, tick, sha256))


def uploaded_id(db: GroundDB, prog: FswProgram) -> str | None:
    row = db.conn.execute("SELECT uploaded_program_id FROM fsw_programs WHERE sha256=?", (prog.sha256,)).fetchone()
    return row[0] if row and row[0] else None
