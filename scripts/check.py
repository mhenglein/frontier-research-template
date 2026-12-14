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


def find_orphan_research_records(root: Path) -> list[str]:
    """Return repo-relative paths of record files under research/ missing from registry.json."""
    resolved_root = root.resolve()
    registry_path = resolved_root / "research" / "registry.json"
    if not registry_path.is_file():
        return []
    data = json.loads(registry_path.read_text(encoding="utf-8"))
    registered = {
        (resolved_root / rec["path"]).resolve()
        for rec in data.get("records", [])
        if isinstance(rec, dict) and isinstance(rec.get("path"), str)
    }
    record_dirs = ("approaches", "claims", "experiments", "questions", "conjectures")
    orphans: list[str] = []
    research_dir = resolved_root / "research"
    for sub in record_dirs:
        d = research_dir / sub
        if not d.is_dir():
            continue
        for path in d.rglob("*.md"):
            if path.name.lower() == "readme.md":
                continue
            resolved = path.resolve()
            if resolved not in registered:
                orphans.append(str(resolved.relative_to(resolved_root)))
    for path in research_dir.glob("*.md"):
        if re.match(r"^[ACEQ][0-9]+", path.stem):
            resolved = path.resolve()
            if resolved not in registered:
                orphans.append(str(resolved.relative_to(resolved_root)))
    return sorted(set(orphans))


_FORBIDDEN_LEAN_RE = re.compile(
    r"\b(sorry|sorryAx|unsafe|native_decide|implemented_by|extern)\b"
    r"|^[ \t]*(?:(?:private|protected|noncomputable)\s+)*\b(axiom)\b"
    r"|(?:^|[;·]|\bby)[ \t]+(admit)(?=[ \t]*(?:$|[;]))",
    re.M,
)


def _strip_lean_comments_and_strings(text: str) -> str:
    clean = re.sub(r"/-.*?-/", "", text, flags=re.S)
    clean = re.sub(r"--[^\n]*", "", clean)
    clean = re.sub(r'"(?:\\.|[^"\\])*"', '""', clean)
    return clean


def find_lean_integrity_warnings(root: Path) -> dict[str, list[str]]:
    """Fast static check for forbidden Lean tokens and audit.json <-> AxiomAudit.lean drift."""
    resolved_root = root.resolve()
    formal = resolved_root / "formal"
    if not formal.is_dir():
        return {}
    ignored_parts = {".git", ".lake", ".elan", "work", ".venv"}
    warnings: dict[str, list[str]] = {}

    forbidden_hits: list[str] = []
    for path in sorted(formal.rglob("*.lean")):
        rel = path.relative_to(formal)
        if any(part in ignored_parts for part in rel.parts):
            continue
        if path.name in {"AxiomAudit.lean", "lakefile.lean"}:
            continue
        stripped = _strip_lean_comments_and_strings(path.read_text(encoding="utf-8", errors="replace"))
        tokens = sorted({t for m in _FORBIDDEN_LEAN_RE.findall(stripped) for t in m if t})
        if tokens:
            forbidden_hits.append(f"{path.relative_to(resolved_root)}: {', '.join(tokens)}")
    if forbidden_hits:
        warnings["forbidden_lean_tokens"] = forbidden_hits

    audit_json = formal / "audit.json"
    audit_lean = formal / "AxiomAudit.lean"
    if audit_json.is_file() and audit_lean.is_file():
        data = json.loads(audit_json.read_text(encoding="utf-8"))
        json_names = {
            d["name"] for d in data.get("declarations", [])
            if isinstance(d, dict) and isinstance(d.get("name"), str)
        }
        clean_lean = _strip_lean_comments_and_strings(audit_lean.read_text(encoding="utf-8", errors="replace"))
        lean_names = set(re.findall(r"^[ \t]*#print\s+axioms\s+(\S+)", clean_lean, re.M))
        if lean_names:
            missing_in_lean = sorted(json_names - lean_names)
            missing_in_json = sorted(lean_names - json_names)
            if missing_in_lean:
                warnings["audit_missing_in_axiom_audit_lean"] = missing_in_lean
            if missing_in_json:
                warnings["audit_missing_in_audit_json"] = missing_in_json

    return warnings


_LOCAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:/(?:Users|home)/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)"
)
_TEXT_EXTS = {".md", ".py", ".lean", ".sh", ".tex", ".yml", ".yaml", ".toml", ".json", ".txt"}
_ARTIFACT_EXTS = {".olean", ".ilean", ".pyc", ".pyo"}
_ARTIFACT_DIRS = {".lake", "__pycache__", ".work"}
_MAX_FILE_BYTES = 5 * 1024 * 1024


def _iter_repo_files(root: Path) -> list[Path]:
    resolved_root = root.resolve()
    if (resolved_root / ".git").exists():
        p = subprocess.run(
            ["git", "ls-files", "-z"], cwd=resolved_root, capture_output=True
        )
        if p.returncode == 0:
            files = []
            for raw in p.stdout.split(b"\0"):
                if not raw:
                    continue
                fp = resolved_root / raw.decode("utf-8", errors="replace")
                if fp.is_file():
                    files.append(fp)
            return files
    ignored = {".git", ".lake", ".elan", ".venv", "__pycache__", "node_modules"}
    return [
        p for p in resolved_root.rglob("*")
        if p.is_file() and not any(part in ignored for part in p.relative_to(resolved_root).parts)
    ]


def find_hygiene_warnings(root: Path) -> dict[str, list[str]]:
    """Flag hardcoded machine paths, tracked build artifacts, and >5 MB files."""
    resolved_root = root.resolve()
    warnings: dict[str, list[str]] = {}
    local_paths: list[str] = []
    artifacts: list[str] = []
    large_files: list[str] = []

    for path in sorted(_iter_repo_files(resolved_root)):
        rel = path.relative_to(resolved_root)
        rel_str = str(rel)
        if (
            path.name == ".DS_Store"
            or path.suffix in _ARTIFACT_EXTS
            or (len(rel.parts) > 1 and rel.parts[0] == "work")
            or any(part in _ARTIFACT_DIRS for part in rel.parts[:-1])
        ):
            artifacts.append(rel_str)
            continue
        size = path.stat().st_size
        if size > _MAX_FILE_BYTES:
            large_files.append(f"{rel_str} ({size / (1024 * 1024):.1f} MB)")
            continue
        if path.suffix.lower() in _TEXT_EXTS and rel_str not in {"scripts/check.py", "tests/test_check.py"}:
            text = path.read_text(encoding="utf-8", errors="replace")
            if _LOCAL_PATH_RE.search(text):
                local_paths.append(rel_str)

    if local_paths:
        warnings["hardcoded_local_paths"] = local_paths
    if artifacts:
        warnings["tracked_build_artifacts"] = artifacts
    if large_files:
        warnings["large_tracked_files"] = large_files
    return warnings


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
        orphan_records = find_orphan_research_records(ROOT)
        if orphan_records:
            receipt["orphan_research_records"] = orphan_records
            print(
                f"WARNING: {len(orphan_records)} research record file(s) missing from research/registry.json:",
                file=sys.stderr,
            )
            for rec_path in orphan_records:
                print(f"  - {rec_path}", file=sys.stderr)
        lean_warnings = find_lean_integrity_warnings(ROOT)
        if lean_warnings:
            receipt["lean_warnings"] = lean_warnings
            for key, items in lean_warnings.items():
                print(f"WARNING ({key}): {len(items)} item(s):", file=sys.stderr)
                for item in items[:10]:
                    print(f"  - {item}", file=sys.stderr)
        hygiene_warnings = find_hygiene_warnings(ROOT)
        if hygiene_warnings:
            receipt["hygiene_warnings"] = hygiene_warnings
            for key, items in hygiene_warnings.items():
                print(f"WARNING ({key}): {len(items)} item(s):", file=sys.stderr)
                for item in items[:10]:
                    print(f"  - {item}", file=sys.stderr)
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
