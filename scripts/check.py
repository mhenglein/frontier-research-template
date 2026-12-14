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


_STATE_PLACEHOLDER_RE = re.compile(r"\b(?:TODO|TBD|FIXME)\b|<fill\s+in>", re.I)


def find_state_warnings(root: Path, max_lines: int = 200) -> dict[str, list[str]]:
    """Warn on STATE.md bloat, leftover placeholders, or registry status drift."""
    resolved_root = root.resolve()
    state_path = resolved_root / "STATE.md"
    if not state_path.is_file():
        return {}
    text = state_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    warnings: dict[str, list[str]] = {}

    if len(lines) > max_lines:
        warnings["state_bloat"] = [
            f"STATE.md is {len(lines)} lines (recommended <= {max_lines}); archive older history to notes/"
        ]

    placeholders: list[str] = []
    in_fence = False
    for idx, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _STATE_PLACEHOLDER_RE.search(line)
        if m:
            tok = m.group(0)
            if tok.lower().startswith("<fill") or tok in {"TODO", "TBD", "FIXME"}:
                placeholders.append(f"STATE.md:{idx}: {tok}")
    if placeholders:
        warnings["state_placeholders"] = placeholders

    registry_path = resolved_root / "research" / "registry.json"
    if registry_path.is_file():
        data = json.loads(registry_path.read_text(encoding="utf-8"))
        records = [r for r in data.get("records", []) if isinstance(r, dict) and isinstance(r.get("id"), str)]
        status_by_id = {r["id"]: r.get("status", "") for r in records}

        missing_active = sorted(
            r["id"] for r in records
            if r.get("status") == "active" and not re.search(rf"\b{re.escape(r['id'])}\b", text)
        )
        if missing_active:
            warnings["active_records_missing_from_state"] = missing_active

        inactive_statuses = {"established", "refuted", "abandoned", "superseded", "archived"}
        stale_active: list[str] = []
        in_fence = False
        for idx, line in enumerate(lines, 1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if re.search(r"\b(?:ACTIVE|in progress)\b", line):
                for rid in re.findall(r"\b[ACEQ][0-9]{3,}\b", line):
                    st = status_by_id.get(rid)
                    if st in inactive_statuses:
                        stale_active.append(f"STATE.md:{idx}: {rid} marked active but registry status is '{st}'")
        if stale_active:
            warnings["stale_active_in_state"] = stale_active

    return warnings


def find_dangling_lean_refs(root: Path) -> dict[str, list[str]]:
    """Warn on broken/drifted .lean#L<n> links and missing qualified Lean symbols in docs."""
    resolved_root = root.resolve()
    formal = resolved_root / "formal"
    if not formal.is_dir():
        return {}
    ignored_parts = {".git", ".lake", ".elan", "work", ".venv"}
    warnings: dict[str, list[str]] = {}

    lib_names: set[str] = set()
    lakefile = formal / "lakefile.toml"
    if lakefile.is_file():
        import tomllib
        cfg = tomllib.loads(lakefile.read_text(encoding="utf-8"))
        lib_names.update(cfg.get("defaultTargets", []))
        for lib in cfg.get("lean_lib", []):
            if isinstance(lib.get("name"), str):
                lib_names.add(lib["name"])

    known_modules: set[str] = set()
    known_symbols: set[str] = set()
    all_ident_tokens: set[str] = set()
    mod_tokens: dict[str, set[str]] = {}

    audit_json = formal / "audit.json"
    if audit_json.is_file():
        data = json.loads(audit_json.read_text(encoding="utf-8"))
        for d in data.get("declarations", []):
            if isinstance(d, dict) and isinstance(d.get("name"), str):
                known_symbols.add(d["name"])

    for path in formal.rglob("*.lean"):
        rel = path.relative_to(formal)
        if any(part in ignored_parts for part in rel.parts) or path.name == "lakefile.lean":
            continue
        mod = ".".join(rel.with_suffix("").parts)
        known_modules.add(mod)
        clean = _strip_lean_comments_and_strings(path.read_text(encoding="utf-8", errors="replace"))
        toks = set(re.findall(r"\b[A-Za-z_][\w']*\b", clean))
        mod_tokens[mod] = toks
        all_ident_tokens.update(toks)

    docs: list[Path] = []
    for top in ("STATE.md", "README.md"):
        p = resolved_root / top
        if p.is_file():
            docs.append(p)
    research_dir = resolved_root / "research"
    if research_dir.is_dir():
        docs.extend(sorted(research_dir.rglob("*.md")))

    broken_line_links: list[str] = []
    drifted_line_links: list[str] = []
    dangling_symbols: list[str] = []

    qual_re = (
        re.compile(r"`((?:" + "|".join(re.escape(n) for n in sorted(lib_names)) + r")\.[A-Za-z_][\w.']*)`")
        if lib_names else None
    )

    for doc in docs:
        rel_doc = str(doc.relative_to(resolved_root))
        text = doc.read_text(encoding="utf-8", errors="replace")

        for label, target in re.findall(r"\[([^\]\n]*)\]\(([^\s)]+)\)", text):
            url = urlsplit(target.strip("<>"))
            if url.scheme or url.netloc or not url.path or not url.path.endswith(".lean") or not url.fragment:
                continue
            m = re.fullmatch(r"L([1-9]\d*)(?:-L([1-9]\d*))?", url.fragment)
            if not m:
                continue
            target_path = (doc.parent / unquote(url.path)).resolve()
            if not target_path.is_file():
                continue
            line_no = int(m.group(1))
            file_lines = target_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line_no > len(file_lines):
                broken_line_links.append(f"{rel_doc}: {target} (file has {len(file_lines)} lines)")
                continue
            stripped_label = label.strip()
            is_code_label = stripped_label.startswith("`") and stripped_label.endswith("`")
            clean_label = stripped_label.strip("`")
            is_symbol_name = (
                re.fullmatch(r"[A-Za-z_][\w.']*", clean_label)
                and not clean_label.endswith(".lean")
                and (is_code_label or "." in clean_label or "_" in clean_label)
            )
            if is_symbol_name:
                leaf = clean_label.split(".")[-1]
                lo = max(0, line_no - 3)
                hi = min(len(file_lines), line_no + 2)
                window = "\n".join(file_lines[lo:hi])
                if not re.search(rf"\b{re.escape(leaf)}\b", window):
                    drifted_line_links.append(f"{rel_doc}: [{label}]({target}) not near line {line_no}")

        if qual_re:
            seen_in_doc: set[str] = set()
            for sym in qual_re.findall(text):
                if sym in seen_in_doc or sym in known_symbols or sym in known_modules:
                    continue
                seen_in_doc.add(sym)
                parts = sym.split(".")
                leaf = parts[-1]
                matched_mod = None
                for k in range(len(parts) - 1, 0, -1):
                    cand = ".".join(parts[:k])
                    if cand in mod_tokens:
                        matched_mod = cand
                        break
                if matched_mod is not None:
                    if leaf in mod_tokens[matched_mod]:
                        continue
                    prefix = matched_mod + "."
                    if any(leaf in toks for mname, toks in mod_tokens.items() if mname.startswith(prefix)):
                        continue
                    dangling_symbols.append(f"{rel_doc}: `{sym}`")
                elif leaf not in all_ident_tokens:
                    dangling_symbols.append(f"{rel_doc}: `{sym}`")

    if broken_line_links:
        warnings["broken_lean_line_links"] = sorted(set(broken_line_links))
    if drifted_line_links:
        warnings["drifted_lean_line_links"] = sorted(set(drifted_line_links))
    if dangling_symbols:
        warnings["dangling_lean_symbols"] = sorted(set(dangling_symbols))
    return warnings


def _strip_tex_comments(text: str) -> str:
    return re.sub(r"(?<!\\)%[^\n]*", "", text)


def _strip_tex_verbatim(text: str) -> str:
    return re.sub(
        r"\\begin\{(verbatim|lstlisting|minted)\*?\}.*?\\end\{\1\*?\}",
        "",
        text,
        flags=re.S,
    )


def find_latex_warnings(root: Path) -> dict[str, list[str]]:
    """Fast static checks on paper/*.tex: TODOs/??, unbalanced envs, broken refs/cites."""
    resolved_root = root.resolve()
    ignored_parts = {".git", ".lake", ".elan", "work", ".venv", "output"}
    tex_files: list[Path] = []
    paper_dir = resolved_root / "paper"
    if paper_dir.is_dir():
        tex_files.extend(
            p for p in sorted(paper_dir.rglob("*.tex"))
            if not any(part in ignored_parts for part in p.relative_to(resolved_root).parts)
        )
    tex_files.extend(sorted(resolved_root.glob("*.tex")))
    if not tex_files:
        return {}

    warnings: dict[str, list[str]] = {}
    unfinished: list[str] = []
    unbalanced: list[str] = []
    broken_refs: list[str] = []
    dup_labels: list[str] = []
    missing_cites: list[str] = []

    todo_re = re.compile(r"\\todo\b|\b(?:TODO|FIXME|XXX)\b|(?:^|[\s(\[])\?\?(?=[\s.,;:\)\]]|$)")

    def resolve_tex_input(base: Path, target: str) -> Path | None:
        cands = [base.parent / target, base.parent / f"{target}.tex"]
        if paper_dir.is_dir():
            cands.extend([paper_dir / target, paper_dir / f"{target}.tex"])
        for c in cands:
            if c.is_file():
                return c.resolve()
        return None

    def collect_tree(entry: Path, seen: set[Path]) -> list[Path]:
        res_entry = entry.resolve()
        if res_entry in seen or not res_entry.is_file():
            return []
        seen.add(res_entry)
        out = [res_entry]
        clean = _strip_tex_comments(res_entry.read_text(encoding="utf-8", errors="replace"))
        inc_macros = {"input", "include"}
        for mname in re.findall(r"\\(?:re)?newcommand\{\\([A-Za-z]+)\}\[1\]\{[^}]*\\(?:input|include)\{#1\}", clean):
            inc_macros.add(mname)
        inc_re = r"\\(?:" + "|".join(re.escape(m) for m in sorted(inc_macros)) + r")\{([^}]+)\}"
        for inc in re.findall(inc_re, clean):
            child = resolve_tex_input(res_entry, inc.strip())
            if child:
                out.extend(collect_tree(child, seen))
        return out

    for tf in tex_files:
        rel = str(tf.relative_to(resolved_root))
        raw = tf.read_text(encoding="utf-8", errors="replace")
        no_verb = _strip_tex_verbatim(raw)
        clean = _strip_tex_comments(no_verb)

        for idx, line in enumerate(clean.splitlines(), 1):
            m = todo_re.search(line)
            if m:
                unfinished.append(f"{rel}:{idx}: {m.group(0).strip()}")

        stack: list[tuple[str, int]] = []
        for idx, line in enumerate(clean.splitlines(), 1):
            for kind, env in re.findall(r"\\(begin|end)\{([^}]+)\}", line):
                if kind == "begin":
                    stack.append((env, idx))
                else:
                    if stack and stack[-1][0] == env:
                        stack.pop()
                    else:
                        expected = stack[-1][0] if stack else "none"
                        unbalanced.append(f"{rel}:{idx}: \\end{{{env}}} does not match open \\begin{{{expected}}}")
                        if stack:
                            stack.pop()
        for env, idx in stack:
            unbalanced.append(f"{rel}:{idx}: unclosed \\begin{{{env}}}")

        if "\\documentclass" not in clean:
            continue
        tree = collect_tree(tf, set())
        labels: set[str] = set()
        seen_labels: set[str] = set()
        refs: list[tuple[str, str]] = []
        cites: list[tuple[str, str]] = []
        bib_keys: set[str] = set()
        bib_files: set[Path] = set()

        for node in tree:
            nrel = str(node.relative_to(resolved_root))
            nclean = _strip_tex_comments(_strip_tex_verbatim(node.read_text(encoding="utf-8", errors="replace")))
            for lbl in re.findall(r"\\label\{([^}]+)\}", nclean):
                lbl = lbl.strip()
                if lbl in seen_labels:
                    dup_labels.append(f"{nrel}: duplicate \\label{{{lbl}}}")
                seen_labels.add(lbl)
                labels.add(lbl)
            for ref_grp in re.findall(r"\\(?:eq|c|C|auto|page|name)?ref\*?\{([^}]+)\}", nclean):
                for rk in ref_grp.split(","):
                    rk = rk.strip()
                    if rk:
                        refs.append((nrel, rk))
            for bk in re.findall(r"\\bibitem(?:\[[^\]]*\])?\{([^}]+)\}", nclean):
                bib_keys.add(bk.strip())
            for bspec in re.findall(r"\\(?:bibliography|addbibresource)\{([^}]+)\}", nclean):
                for bname in bspec.split(","):
                    bname = bname.strip()
                    for cand in (node.parent / bname, node.parent / f"{bname}.bib", paper_dir / bname, paper_dir / f"{bname}.bib"):
                        if cand.is_file():
                            bib_files.add(cand.resolve())
            for cite_grp in re.findall(r"\\(?:[a-zA-Z]*cite[a-zA-Z]*)\*?(?:\[[^\]]*\])*\{([^}]+)\}", nclean):
                for ck in cite_grp.split(","):
                    ck = ck.strip()
                    if ck:
                        cites.append((nrel, ck))

        for nrel, rk in refs:
            if rk not in labels:
                broken_refs.append(f"{nrel}: undefined ref '{rk}'")

        for bf in bib_files:
            btxt = bf.read_text(encoding="utf-8", errors="replace")
            for k in re.findall(r"@\w+\s*\{\s*([^,\s]+)\s*,", btxt):
                bib_keys.add(k.strip())
        if bib_keys or bib_files:
            for nrel, ck in cites:
                if ck not in bib_keys:
                    missing_cites.append(f"{nrel}: missing cite '{ck}'")

    if unfinished:
        warnings["latex_unfinished_markers"] = sorted(set(unfinished))
    if unbalanced:
        warnings["latex_unbalanced_envs"] = sorted(set(unbalanced))
    if dup_labels:
        warnings["latex_duplicate_labels"] = sorted(set(dup_labels))
    if broken_refs:
        warnings["latex_broken_refs"] = sorted(set(broken_refs))
    if missing_cites:
        warnings["latex_missing_cites"] = sorted(set(missing_cites))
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
        state_warnings = find_state_warnings(ROOT)
        if state_warnings:
            receipt["state_warnings"] = state_warnings
            for key, items in state_warnings.items():
                print(f"WARNING ({key}): {len(items)} item(s):", file=sys.stderr)
                for item in items[:10]:
                    print(f"  - {item}", file=sys.stderr)
        lean_ref_warnings = find_dangling_lean_refs(ROOT)
        if lean_ref_warnings:
            receipt["lean_ref_warnings"] = lean_ref_warnings
            for key, items in lean_ref_warnings.items():
                print(f"WARNING ({key}): {len(items)} item(s):", file=sys.stderr)
                for item in items[:10]:
                    print(f"  - {item}", file=sys.stderr)
        latex_warnings = find_latex_warnings(ROOT)
        if latex_warnings:
            receipt["latex_warnings"] = latex_warnings
            for key, items in latex_warnings.items():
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
