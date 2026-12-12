"""Versioned onboard-software pipeline.

  source file -> strip docs -> VM lint -> sha256 version -> DB record -> upload/bind actions

Versioned upload names (`albion-ascent-<sha8>`) make binds unambiguous: the daemon binds by the
exact name it uploaded, and re-uploading identical source is a no-op.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .. import actions as A
from ..db import GroundDB
from ..twin.vm import LintReport, VmCompileError, VmProgram, VmRuntimeError, lint
from .contract import FLIGHT_KEYS, check_command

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
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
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


def _resolve_program_path(manifest_path: Path, rel_file: str) -> Path:
    p = Path(rel_file)
    if p.is_absolute():
        return p
    cand = manifest_path.resolve().parent / rel_file
    if cand.exists():
        return cand
    return FSW_DIR / rel_file


def load_manifest(manifest_path: Path | None = None) -> list[FswProgram]:
    """Programs from the manifest. When an entry records `qualified_sha256`, `qualified` holds only
    while the source still matches it, so editing a qualified program un-qualifies it."""
    target = Path(manifest_path) if manifest_path is not None else MANIFEST
    m = json.loads(target.read_text())
    progs = []
    for p in m["programs"]:
        path = _resolve_program_path(target, p["file"])
        src = strip_docstrings(path.read_text())
        sha = hashlib.sha256(src.encode()).hexdigest()
        qualified = bool(p.get("qualified"))
        if qualified and "qualified_sha256" in p:
            qualified = p["qualified_sha256"] == sha
        progs.append(FswProgram(p["name"], p.get("kind", "flight"), p.get("phase"), p.get("entry", "step"), path,
                                qualified, p.get("notes", ""), src))
    return progs


def get(name: str, manifest_path: Path | None = None) -> FswProgram:
    for p in load_manifest(manifest_path):
        if p.name == name or p.version_name == name:
            return p
    raise KeyError(f"no program {name!r} in manifest")


def programs_by_phase(phase: str, manifest_path: Path | None = None) -> list[FswProgram]:
    """Return all manifest programs matching a flight phase."""
    return [p for p in load_manifest(manifest_path) if p.phase == phase]


def site_programs(manifest_path: Path | None = None) -> list[FswProgram]:
    """Return all site autonomy programs in the manifest."""
    return [p for p in load_manifest(manifest_path) if p.kind == "site"]


def set_qualified(name: str, qualified: bool, manifest_path: Path | None = None) -> FswProgram:
    """Atomically update `"qualified"` for `name` in manifest.json and return the updated FswProgram."""
    target = Path(manifest_path) if manifest_path is not None else MANIFEST
    data = json.loads(target.read_text())
    programs = data.get("programs", [])
    matched_name: str | None = None
    current = {prog.name: prog for prog in load_manifest(target)}
    for entry in programs:
        if entry.get("name") == name or (entry.get("name") in current
                                         and current[entry["name"]].version_name == name):
            entry["qualified"] = bool(qualified)
            if qualified:
                # pin the exact source that was qualified; any later edit un-qualifies it
                entry["qualified_sha256"] = current[entry["name"]].sha256
            else:
                entry.pop("qualified_sha256", None)
            matched_name = entry["name"]
            break
    if matched_name is None:
        raise KeyError(f"no program {name!r} in manifest")

    rendered = json.dumps(data, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(rendered)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return get(matched_name, manifest_path=target)


def check_all_contracts(manifest_path: Path | None = None) -> dict[str, list[str]]:
    """Verify every manifest program passes VM lint and contract.check_command() on empty {} telemetry.

    Returns `{program_name: [errors...]}` for failing programs; `{}` means all passed.
    """
    failures: dict[str, list[str]] = {}
    for prog in load_manifest(manifest_path):
        errs: list[str] = []
        rep = prog.lint()
        if not rep.ok:
            errs.extend(f"lint: {e}" for e in rep.errors)
        else:
            try:
                vm = VmProgram(prog.source, prog.entry)
                cmd = vm({}, {})
            except (VmCompileError, VmRuntimeError) as exc:
                errs.append(f"runtime: {exc}")
            else:
                phase_key = "site" if prog.kind == "site" else (prog.phase or "")
                if phase_key != "site" and phase_key not in FLIGHT_KEYS:
                    errs.append(f"contract: unknown phase {phase_key!r}")
                else:
                    errs.extend(f"contract: {e}" for e in check_command(phase_key, cmd))
        if errs:
            failures[prog.name] = errs
    return failures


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
