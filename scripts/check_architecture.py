"""Check source boundaries and prevent growth of grandfathered large units."""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIMITS = ROOT / "scripts/architecture_limits.json"
BACKEND = Path("backend/src/opentradeledger")
WEB = Path("web/src")
CALCULATIONS = {"accounting", "fees", "stocks", "executions", "daily", "futures", "copy_trading", "records", "reconciliation"}


def check_imports(path: Path, tree: ast.Module, venues: set[str]) -> list[str]:
    relative = path.relative_to(BACKEND)
    if relative.parts[0] != "adapters":
        return []
    owner = relative.parts[1] if len(relative.parts) > 2 else None
    package = ".".join(("opentradeledger", *relative.parent.parts))
    errors = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
            imports = [module + "." + name.name for name in node.names]
        elif isinstance(node, ast.Import):
            imports = [name.name for name in node.names]
        elif relative.as_posix() == "adapters/registry.py" and isinstance(node, ast.ClassDef) and node.name != "AdapterRegistry":
            errors.append(f"{path}:{node.lineno} define concrete adapters under adapters/<venue>/adapter.py")
            continue
        else:
            continue
        for target in imports:
            parts = target.split(".")
            if parts[:2] != ["opentradeledger", "adapters"] or len(parts) < 3 or parts[2] not in venues:
                continue
            if owner in venues and owner != parts[2]:
                errors.append(f"{path}:{node.lineno} cross-venue import of {target}")
            elif path.stem in CALCULATIONS and len(parts) > 3 and parts[3] in {"client", "history", "transport", "sync", "adapter"}:
                errors.append(f"{path}:{node.lineno} calculation imports a network or sync module {target}")
    return errors


def measure() -> tuple[dict[str, int], list[str]]:
    sizes = {}
    errors = []
    venues = {p.name for p in (BACKEND / "adapters").iterdir() if p.is_dir() and not p.name.startswith("_")}
    for path in sorted(BACKEND.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        sizes[path.as_posix()] = len(text.splitlines())
        tree = ast.parse(text, filename=str(path))
        errors.extend(check_imports(path, tree, venues))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = f"{path.as_posix()}::{node.name}"
                sizes[key] = max(sizes.get(key, 0), node.end_lineno - node.lineno + 1)
    files = []
    for path in sorted(WEB.rglob("*")):
        if path.suffix not in {".ts", ".tsx"} or "__tests__" in path.parts:
            continue
        files.append(path.as_posix())
        sizes[path.as_posix()] = len(path.read_text(encoding="utf-8").splitlines())
    result = subprocess.run(
        ["node", "scripts/measure_web.mjs"], input=json.dumps(files), capture_output=True, text=True,
    )
    if result.returncode:
        sys.exit(result.stderr)
    web = json.loads(result.stdout)
    sizes.update(web["sizes"])
    return sizes, errors + web["errors"]


def large_units(sizes: dict[str, int]) -> dict[str, int]:
    return {name: n for name, n in sorted(sizes.items()) if n > (250 if "::" in name else 700)}


def check_growth(current: dict[str, int], limits: dict[str, int]) -> list[str]:
    errors = []
    for name, n in large_units(current).items():
        limit = limits.get(name, 250 if "::" in name else 700)
        if n > limit:
            errors.append(f"{name} has {n} lines (max {limit}). Extract a cohesive responsibility.")
    return errors


def check_base(base: str, limits: dict[str, int]) -> list[str]:
    """A PR may retire a size exception, but cannot grant itself a larger one."""
    if not base or not base.strip("0"):
        return []
    path = LIMITS.relative_to(ROOT).as_posix()
    tracked = subprocess.check_output(["git", "ls-tree", base, "--", path], text=True)
    if not tracked:  # First revision introducing the guard.
        return []
    previous = json.loads(subprocess.check_output(["git", "show", f"{base}:{path}"]))
    return check_growth(limits, previous)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tighten", action="store_true", help="Lower existing ceilings after a successful check")
    parser.add_argument("--base", default="", help="Compare ceilings against an earlier Git revision")
    args = parser.parse_args()
    sizes, errors = measure()
    limits = json.loads(LIMITS.read_text(encoding="utf-8"))
    errors.extend(check_growth(sizes, limits))
    errors.extend(check_base(args.base, limits))
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    current = large_units(sizes)
    if args.tighten:
        LIMITS.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    elif limits != current:
        print("Lower stale ceilings with python scripts/check_architecture.py --tighten", file=sys.stderr)
        return 1
    print(f"Architecture OK. Checked {sum('::' not in key for key in sizes)} files, {len(current)} legacy ceilings.")
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    raise SystemExit(main())
