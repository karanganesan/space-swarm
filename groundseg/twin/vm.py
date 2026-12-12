"""Local stand-in for the onboard deterministic Python-subset VM (/docs/flight-vm §1).

`lint(source, entry)` statically enforces the grammar the server compiles:
  allowed : import math, def, return, if/elif/else, while, for-in range/list, break, continue, pass,
            arithmetic, comparisons, and/or/not, in/not in, ternary, +=, -=, *=, /=, d[k], d.get
  refused : is / is not, lambda, class, try, with, global, nonlocal, del, assert, yield,
            //=, %=, **=, other imports, comprehensions, f-strings, attribute access other than
            math.* and dict .get(...)
`VmProgram` runs `step(telem, mem)` / `step_site(telem, mem)` in a restricted namespace and
enforces source size, a per-step operation budget (approximated by traced line events) and
the persistent `mem` size cap.
"""
from __future__ import annotations

import ast
import json
import math
import sys
from dataclasses import dataclass, field

MAX_SOURCE_BYTES = 24_576
FLIGHT_OPS_PER_STEP = 4_000
SITE_OPS_PER_TICK = 2_400
FLIGHT_MEM_BYTES = 65_536
SITE_MEM_BYTES = 16_384
MAX_COLLECTION = 256
# One traced source line is charged as this many VM ops (conservative proxy).
OPS_PER_LINE = 6

ALLOWED_CALLS = {
    "abs", "fabs", "sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "hypot", "exp", "log",
    "log10", "pow", "floor", "ceil", "round", "radians", "degrees", "clamp", "min", "max", "sum", "len",
    "int", "float", "bool", "isnan", "isinf", "range",
}
MATH_ATTRS = {"pi", "e", "tau"}


class VmCompileError(Exception):
    def __init__(self, msg: str, line: int | None = None):
        super().__init__(f"line {line}: {msg}" if line else msg)
        self.line = line


class VmRuntimeError(Exception):
    pass


@dataclass
class LintReport:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    size_bytes: int = 0


class _Checker(ast.NodeVisitor):
    def __init__(self) -> None:
        self.errors: list[tuple[int, str]] = []
        self.warnings: list[tuple[int, str]] = []
        self.defined: set[str] = set()

    def err(self, node: ast.AST, msg: str) -> None:
        self.errors.append((getattr(node, "lineno", 0), msg))

    def generic_visit(self, node: ast.AST) -> None:
        banned = {
            ast.Lambda: "lambda", ast.ClassDef: "class", ast.Try: "try/except", ast.With: "with",
            ast.Global: "global", ast.Nonlocal: "nonlocal", ast.Delete: "del", ast.Assert: "assert",
            ast.Yield: "yield", ast.YieldFrom: "yield", ast.Await: "await", ast.AsyncFunctionDef: "async",
            ast.ListComp: "list comprehension", ast.DictComp: "dict comprehension", ast.SetComp: "set",
            ast.GeneratorExp: "generator", ast.JoinedStr: "f-string", ast.Set: "set literal",
            ast.Starred: "star-args", ast.NamedExpr: "walrus", ast.Raise: "raise", ast.ImportFrom: "from-import",
        }
        for t, name in banned.items():
            if isinstance(node, t):
                self.err(node, f"'{name}' is not supported by the onboard VM")
        if hasattr(ast, "TryStar") and isinstance(node, ast.TryStar):
            self.err(node, "'try' is not supported")
        if hasattr(ast, "Match") and isinstance(node, ast.Match):
            self.err(node, "'match' is not supported")
        super().generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            if a.name != "math" or a.asname:
                self.err(node, f"import {a.name} not allowed (only 'import math')")

    def visit_Compare(self, node: ast.Compare) -> None:
        for op in node.ops:
            if isinstance(op, (ast.Is, ast.IsNot)):
                self.err(node, "'is'/'is not' unsupported: use == None / != None")
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.op, (ast.FloorDiv, ast.Mod, ast.Pow)):
            self.err(node, "augmented //=, %=, **= are unsupported")
        if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            self.err(node, f"augmented operator {type(node.op).__name__} unsupported")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)):
            self.err(node, f"operator {type(node.op).__name__} unsupported")
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.decorator_list:
            self.err(node, "decorators unsupported")
        a = node.args
        if a.vararg or a.kwarg or a.kwonlyargs or a.defaults or a.kw_defaults or a.posonlyargs:
            self.err(node, "only plain positional parameters are supported")
        self.defined.add(node.name)
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        if node.orelse:
            self.err(node, "for/else unsupported")
        if not isinstance(node.target, ast.Name):
            self.err(node, "for-loop target must be a single name")
        self.generic_visit(node)

    def visit_While(self, node: ast.While) -> None:
        if node.orelse:
            self.err(node, "while/else unsupported")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        base = node.value
        if isinstance(base, ast.Name) and base.id == "math":
            if node.attr not in MATH_ATTRS and node.attr not in ALLOWED_CALLS:
                self.err(node, f"math.{node.attr} not available")
            elif node.attr not in MATH_ATTRS:
                self.warnings.append((node.lineno, f"math.{node.attr}: prefer the bare builtin {node.attr}()"))
        elif node.attr == "get":
            pass  # d.get(k, default)
        else:
            self.err(node, f"attribute access .{node.attr} unsupported (only math.* and dict.get)")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        if node.keywords:
            self.err(node, "keyword arguments unsupported")
        if isinstance(f, ast.Name):
            if f.id not in ALLOWED_CALLS and f.id not in self.defined:
                # may be defined later in the module; re-checked in lint()
                self.warnings.append((node.lineno, f"call to '{f.id}' (must be a builtin or a def in this file)"))
        elif isinstance(f, ast.Attribute):
            if not ((isinstance(f.value, ast.Name) and f.value.id == "math") or f.attr == "get"):
                self.err(node, f"method call .{f.attr}() unsupported")
        else:
            self.err(node, "indirect calls unsupported")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, (bytes, complex)) or node.value is Ellipsis:
            self.err(node, "unsupported literal type")


def lint(source: str, entry: str = "step") -> LintReport:
    size = len(source.encode())
    errors, warnings = [], []
    if size > MAX_SOURCE_BYTES:
        errors.append(f"source is {size} B > {MAX_SOURCE_BYTES} B")
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return LintReport(False, [f"line {e.lineno}: syntax error: {e.msg}"], [], size)
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.Import, ast.Assign, ast.Expr)):
            errors.append(f"line {node.lineno}: top level may only hold imports, constants and defs")
        if isinstance(node, ast.Expr) and not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
            errors.append(f"line {node.lineno}: bare top-level expression")
    ck = _Checker()
    ck.visit(tree)
    defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    ck.defined |= set(defs)
    errors += [f"line {ln}: {m}" for ln, m in ck.errors]
    for ln, m in ck.warnings:
        if m.startswith("call to '"):
            name = m.split("'")[1]
            if name in ck.defined or name in ALLOWED_CALLS:
                continue
            errors.append(f"line {ln}: unknown function '{name}'")
        else:
            warnings.append(f"line {ln}: {m}")
    if entry not in defs:
        errors.append(f"missing entry point def {entry}(telem, mem)")
    elif len(defs[entry].args.args) != 2:
        errors.append(f"{entry} must take exactly (telem, mem)")
    return LintReport(not errors, errors, warnings, size)


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class _MathNS:
    pi, e, tau = math.pi, math.e, math.tau
    sqrt, sin, cos, tan, asin, acos, atan, atan2 = (staticmethod(f) for f in (
        math.sqrt, math.sin, math.cos, math.tan, math.asin, math.acos, math.atan, math.atan2))
    hypot, exp, log, log10, floor, ceil, fabs, radians, degrees = (staticmethod(f) for f in (
        math.hypot, math.exp, math.log, math.log10, math.floor, math.ceil, math.fabs, math.radians, math.degrees))
    isnan, isinf = staticmethod(math.isnan), staticmethod(math.isinf)
    pow = staticmethod(math.pow)


def _safe_builtins() -> dict:
    return {
        "abs": abs, "fabs": math.fabs, "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
        "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2, "hypot": math.hypot,
        "exp": math.exp, "log": math.log, "log10": math.log10, "pow": math.pow, "floor": math.floor,
        "ceil": math.ceil, "round": round, "radians": math.radians, "degrees": math.degrees, "clamp": _clamp,
        "min": min, "max": max, "sum": sum, "len": len, "int": int, "float": float, "bool": bool,
        "isnan": math.isnan, "isinf": math.isinf, "range": range, "True": True, "False": False, "None": None,
        "__import__": _restricted_import,
    }


def _restricted_import(name, *args, **kwargs):
    if name != "math":
        raise ImportError(name)
    return _MathNS


class VmProgram:
    """Compiled, linted onboard program with per-step budget accounting."""

    def __init__(self, source: str, entry: str = "step", ops_budget: int | None = None,
                 mem_budget: int | None = None, strict: bool = True):
        self.source = source
        self.entry = entry
        rep = lint(source, entry)
        if strict and not rep.ok:
            raise VmCompileError("; ".join(rep.errors))
        self.lint_report = rep
        self.ops_budget = ops_budget or (FLIGHT_OPS_PER_STEP if entry == "step" else SITE_OPS_PER_TICK)
        self.mem_budget = mem_budget or (FLIGHT_MEM_BYTES if entry == "step" else SITE_MEM_BYTES)
        ns: dict = {"__builtins__": _safe_builtins(), "math": _MathNS}
        exec(compile(source, f"<vm:{entry}>", "exec"), ns)  # noqa: S102 - linted subset, local twin only
        self.fn = ns[entry]
        self.max_ops_seen = 0
        self.total_ops = 0

    def __call__(self, telem: dict, mem: dict) -> dict:
        count = 0
        budget_lines = self.ops_budget // OPS_PER_LINE
        code = self.fn.__code__.co_filename

        def tracer(frame, event, arg):
            nonlocal count
            if frame.f_code.co_filename != code:
                return None
            if event == "line":
                count += 1
                if count > budget_lines:
                    raise VmRuntimeError(f"op budget exceeded (~{self.ops_budget} ops/step)")
            return tracer

        old = sys.gettrace()
        sys.settrace(tracer)
        try:
            out = self.fn(telem, mem)
        except VmRuntimeError:
            raise
        except Exception as e:  # noqa: BLE001 - surfaces as vm_error like the server
            raise VmRuntimeError(f"{type(e).__name__}: {e}") from e
        finally:
            sys.settrace(old)
        ops = count * OPS_PER_LINE
        self.max_ops_seen = max(self.max_ops_seen, ops)
        self.total_ops += ops
        if not isinstance(out, dict):
            raise VmRuntimeError(f"{self.entry} must return a dict, got {type(out).__name__}")
        try:
            mem_size = len(json.dumps(mem, separators=(",", ":")))
        except (TypeError, ValueError) as e:
            raise VmRuntimeError(f"mem must stay JSON-like: {e}") from e
        if mem_size > self.mem_budget:
            raise VmRuntimeError(f"mem {mem_size} B exceeds {self.mem_budget} B")
        for v in mem.values():
            if isinstance(v, (list, dict)) and len(v) > MAX_COLLECTION:
                raise VmRuntimeError("collection longer than 256")
        return out
