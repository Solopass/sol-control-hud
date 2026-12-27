"""Lightweight static guardrail for sol_control_hud: flags direct JSON writes and bare `except OSError: pass`.

Run from repo root:
    .\\.venv\\Scripts\\python.exe scripts\\check_hygiene.py [paths...]

Exit code 0 = clean, 1 = findings reported.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TARGET = ROOT / "sol_control_hud"


def _is_direct_json_write(node: ast.Call) -> bool:
    """True for `<expr>.write_text(json.dumps(...))` unless `<expr>` looks like a temp file."""
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "write_text"):
        return False
    target = node.func.value
    if isinstance(target, ast.Name) and "tmp" in target.id.lower():
        return False
    if not node.args:
        return False
    first = node.args[0]
    # Matches json.dumps(...) or json.dumps(...) + "\n"
    if isinstance(first, ast.BinOp) and isinstance(first.op, ast.Add):
        first = first.left
    return (
        isinstance(first, ast.Call)
        and isinstance(first.func, ast.Attribute)
        and first.func.attr == "dumps"
        and isinstance(first.func.value, ast.Name)
        and first.func.value.id == "json"
    )


def _is_bare_oserror_pass(node: ast.ExceptHandler, lines: list[str] | None = None) -> bool:
    """True for `except OSError: pass` (with no swallow.note, logging, fallback, or `# hygiene: ok` marker)."""
    if len(node.body) != 1 or not isinstance(node.body[0], ast.Pass):
        return False
    if lines is not None:
        for ln in (node.lineno, node.body[0].lineno):
            if 1 <= ln <= len(lines) and "hygiene: ok" in lines[ln - 1]:
                return False
    exc = node.type
    if isinstance(exc, ast.Name) and exc.id == "OSError":
        return True
    if isinstance(exc, ast.Tuple):
        return any(isinstance(elt, ast.Name) and elt.id == "OSError" for elt in exc.elts)
    return False


def _is_fixed_tmp_path(node: ast.Call) -> bool:
    """True for `.with_name(... + ".tmp")` or `.with_suffix("...tmp...")` without PID/thread uniqueness."""
    if not (isinstance(node.func, ast.Attribute) and node.func.attr in ("with_name", "with_suffix")):
        return False
    if not node.args:
        return False
    arg = node.args[0]
    if node.func.attr == "with_suffix" and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return ".tmp" in arg.value.lower()
    if node.func.attr == "with_name" and isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Add):
        right = arg.right
        return isinstance(right, ast.Constant) and isinstance(right.value, str) and right.value.lower().endswith(".tmp")
    return False


def _is_unlink_call(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and stmt.value.func.attr == "unlink"
    )


def scan_file(path: Path) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    try:
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            hits.append((1, "UTF-8 BOM (U+FEFF) — save file as UTF-8 without BOM"))
        src = raw.decode("utf-8-sig", errors="replace")
        tree = ast.parse(src, filename=str(path))
    except (OSError, SyntaxError) as exc:
        return [(0, f"unreadable/syntax error: {exc}")]

    src_lines = src.splitlines()
    ignored_handlers: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and len(node.body) == 1 and _is_unlink_call(node.body[0]):
            for handler in node.handlers:
                if _is_bare_oserror_pass(handler, src_lines):
                    ignored_handlers.add(id(handler))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_direct_json_write(node):
            hits.append((node.lineno, "direct write_text(json.dumps(...)) — prefer paths.atomic_write_json/text"))
        elif isinstance(node, ast.Call) and _is_fixed_tmp_path(node):
            hits.append((node.lineno, "fixed .tmp filename — use PID+thread suffix or paths.atomic_write_text"))
        elif (
            isinstance(node, ast.ExceptHandler)
            and id(node) not in ignored_handlers
            and _is_bare_oserror_pass(node, src_lines)
        ):
            hits.append((node.lineno, "bare except OSError: pass — consider swallow.note(...) if not harmless cleanup"))
        elif isinstance(node, ast.Try):
            for stmt in node.finalbody:
                if _is_unlink_call(stmt):
                    hits.append((stmt.lineno, "unguarded .unlink() in finally — wrap in try/except OSError: pass"))
    return sorted(hits)


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    paths = [Path(a) for a in args] if args else [DEFAULT_TARGET]
    files: list[Path] = []
    for p in paths:
        if p.is_dir():
            files.extend(sorted(p.rglob("*.py")))
        elif p.suffix == ".py" and p.exists():
            files.append(p)

    total = 0
    for f in files:
        if "__pycache__" in f.parts:
            continue
        hits = scan_file(f)
        if not hits:
            continue
        try:
            rel = f.resolve().relative_to(ROOT)
        except ValueError:
            rel = f
        for lineno, msg in hits:
            print(f"{rel}:{lineno}: {msg}")
            total += 1
    if total:
        print(f"\n{total} finding(s) across {len(files)} file(s).")
        return 1
    print(f"OK: 0 findings across {len(files)} file(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
