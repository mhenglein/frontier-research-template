#!/usr/bin/env python3
"""Check repository structure and tooling; optionally execute research experiments."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit

from research import ROOT, build
import experiments


def check_links(root: Path) -> None:
    for document in root.rglob("*.md"):
        if any(part in {".git", ".lake", ".elan", "work", ".venv"} for part in document.relative_to(root).parts):
            continue
        for target in re.findall(r"\]\(([^\s)]+)\)", document.read_text()):
            url = urlsplit(target.strip("<>"))
            if url.scheme or url.netloc or not url.path:
                continue
            path = (document.parent / unquote(url.path)).resolve()
            if not path.is_relative_to(root.resolve()) or not path.exists():
                raise ValueError(f"Broken local link in {document.relative_to(root)}: {target}")


def _lean_imports(text: str) -> list[str]:
    clean = re.sub(r"/-.*?-/", "", text, flags=re.S)
    clean = re.sub(r"--[^\n]*", "", clean)
    return re.findall(r"^[ \t]*(?:(?:public|private|meta|all)\s+)*import\s+([\w.]+)", clean, re.M)


def find_orphan_lean_modules(root: Path) -> list[str]:
    """Return repo-relative paths of Lean files under formal/ not imported by any target."""
    resolved_root = root.resolve()
    formal = resolved_root / "formal"
    lakefile = formal / "lakefile.toml"
    if not formal.is_dir() or not lakefile.is_file():
        return []
    import tomllib
    config = tomllib.loads(lakefile.read_text(encoding="utf-8"))
    ignored_parts = {".git", ".lake", ".elan", "work", ".venv"}

    libs: list[tuple[str, Path]] = []
    for lib in config.get("lean_lib", []):
        name = lib.get("name")
        if isinstance(name, str) and name:
            src_dir = (formal / lib.get("srcDir", ".")).resolve()
            libs.append((name, src_dir))

    root_targets = set(config.get("defaultTargets", []))
    root_targets.update(name for name, _ in libs)

    # Map Lean module name -> resolved Path, and collect all candidate .lean files.
    mod_to_path: dict[str, Path] = {}
    all_files: set[Path] = set()

    for lib_name, src_dir in libs:
        if not src_dir.is_dir():
            continue
        root_file = (src_dir / f"{lib_name}.lean").resolve()
        if root_file.is_file():
            mod_to_path[lib_name] = root_file
            all_files.add(root_file)
        sub_dir = src_dir / lib_name
        if sub_dir.is_dir():
            for path in sub_dir.rglob("*.lean"):
                rel = path.relative_to(src_dir)
                if any(part in ignored_parts for part in rel.parts):
                    continue
                resolved = path.resolve()
                mod = ".".join(rel.with_suffix("").parts)
                mod_to_path[mod] = resolved
                all_files.add(resolved)

    for path in formal.rglob("*.lean"):
        rel = path.relative_to(formal)
        if any(part in ignored_parts for part in rel.parts):
            continue
        if path.name == "lakefile.lean":
            continue
        resolved = path.resolve()
        all_files.add(resolved)
        mod = ".".join(rel.with_suffix("").parts)
        mod_to_path.setdefault(mod, resolved)

    # Seed reachability from declared targets and formal/AxiomAudit.lean.
    todo: list[Path] = []
    reachable: set[Path] = set()
    for target in sorted(root_targets):
        if target in mod_to_path:
            todo.append(mod_to_path[target])
    axiom_audit = (formal / "AxiomAudit.lean").resolve()
    if axiom_audit.is_file():
        todo.append(axiom_audit)

    while todo:
        current = todo.pop()
        if current in reachable or not current.is_file():
            continue
        reachable.add(current)
        for imp in _lean_imports(current.read_text(encoding="utf-8", errors="replace")):
            dep = mod_to_path.get(imp)
            if dep and dep not in reachable:
                todo.append(dep)

    orphans: list[str] = []
    for path in sorted(all_files - reachable):
        try:
            orphans.append(str(path.relative_to(resolved_root)))
        except ValueError:
            orphans.append(str(path))
    return sorted(orphans)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiments", action="store_true")
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    receipt = {"infrastructure": "FAIL", "research_experiments": {"status": "NOT_RUN"},
               "formal": "NOT_RUN", "python": sys.version.split()[0]}
    code = 1
    try:
        if sys.version_info < (3, 11):
            raise ValueError("Python 3.11 or newer is required; CI uses Python 3.12")
        build(check=True)
        experiments.manifest(ROOT)
        check_links(ROOT)
        orphans = find_orphan_lean_modules(ROOT)
        if orphans:
            receipt["orphan_lean_modules"] = orphans
            print(
                f"WARNING: {len(orphans)} orphan Lean module(s) not imported by any target or AxiomAudit.lean:",
                file=sys.stderr,
            )
            for mod_path in orphans:
                print(f"  - {mod_path}", file=sys.stderr)
        result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=ROOT)
        if result.returncode:
            raise ValueError("Tooling regression tests failed")
        receipt["infrastructure"] = "PASS"
        if args.experiments:
            with tempfile.TemporaryDirectory(prefix="research-experiments-") as temporary:
                receipt["research_experiments"] = experiments.run(ROOT, Path(temporary) / "run")
                # Receipts embedded here contain verdicts, not durable log files.
                for row in receipt["research_experiments"]["rows"]:
                    row.pop("logs", None)
        code = int(receipt["research_experiments"]["status"] == "FAIL")
    except (ValueError, OSError) as exc:
        receipt["error"] = str(exc)
    receipt["gate"] = "PASS" if code == 0 else "FAIL"
    research_status = receipt["research_experiments"]["status"]
    receipt["status"] = ("FAIL" if code else
                         "INFRASTRUCTURE_ONLY" if research_status == "NOT_RUN" else research_status)
    if args.receipt:
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        args.receipt.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
