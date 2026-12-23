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


def _is_bare_oserror_pass(node: ast.ExceptHandler) -> bool:
    """True for `except OSError: pass` (with no swallow.note, logging, or fallback)."""
    if len(node.body) != 1 or not isinstance(node.body[0], ast.Pass):
        return False
    exc = node.type
    if isinstance(exc, ast.Name) and exc.id == "OSError":
        return True
    if isinstance(exc, ast.Tuple):
        return any(isinstance(elt, ast.Name) and elt.id == "OSError" for elt in exc.elts)
    return False


def scan_file(path: Path) -> list[tuple[int, str]]:
    try:
        src = path.read_text(encoding="utf-8-sig", errors="replace")
        tree = ast.parse(src, filename=str(path))
    except (OSError, SyntaxError) as exc:
        return [(0, f"unreadable/syntax error: {exc}")]

    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_direct_json_write(node):
            hits.append((node.lineno, "direct write_text(json.dumps(...)) — prefer paths.atomic_write_json/text"))
        elif isinstance(node, ast.ExceptHandler) and _is_bare_oserror_pass(node):
            hits.append((node.lineno, "bare except OSError: pass — consider swallow.note(...) if not harmless cleanup"))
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
