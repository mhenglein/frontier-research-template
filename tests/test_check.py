from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check


class OrphanLeanModulesTest(unittest.TestCase):
    def _make_repo(self, tmp: Path) -> Path:
        formal = tmp / "formal"
        pkg = formal / "FrontierResearch"
        pkg.mkdir(parents=True)
        (formal / "lakefile.toml").write_text(
            'name = "demo"\ndefaultTargets = ["FrontierResearch"]\n\n[[lean_lib]]\nname = "FrontierResearch"\n',
            encoding="utf-8",
        )
        (formal / "FrontierResearch.lean").write_text(
            "import FrontierResearch.Used\n-- import FrontierResearch.Commented\n/- import FrontierResearch.BlockComment -/\n",
            encoding="utf-8",
        )
        (formal / "AxiomAudit.lean").write_text("import FrontierResearch\n", encoding="utf-8")
        (pkg / "Used.lean").write_text("def x : Nat := 1\n", encoding="utf-8")
        return tmp

    def test_no_orphans_when_all_imported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = self._make_repo(Path(td))
            self.assertEqual(check.find_orphan_lean_modules(root), [])

    def test_detects_unimported_and_commented_out_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = self._make_repo(Path(td))
            pkg = root / "formal" / "FrontierResearch"
            (pkg / "Orphan.lean").write_text("def y : Nat := 2\n", encoding="utf-8")
            (pkg / "Commented.lean").write_text("def z : Nat := 3\n", encoding="utf-8")
            (pkg / "BlockComment.lean").write_text("def w : Nat := 4\n", encoding="utf-8")
            self.assertEqual(
                check.find_orphan_lean_modules(root),
                [
                    "formal/FrontierResearch/BlockComment.lean",
                    "formal/FrontierResearch/Commented.lean",
                    "formal/FrontierResearch/Orphan.lean",
                ],
            )



class StaticLintersTest(unittest.TestCase):
    def test_orphan_research_records_ignores_meta_and_flags_unregistered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "research" / "claims").mkdir(parents=True)
            (root / "research" / "PLAN.md").write_text("# Plan\n", encoding="utf-8")
            (root / "research" / "claims" / "C001.md").write_text("# C001: Ok\n", encoding="utf-8")
            (root / "research" / "claims" / "C002.md").write_text("# C002: Unreg\n", encoding="utf-8")
            (root / "research" / "registry.json").write_text(
                '{"version": 1, "records": [{"id": "C001", "path": "research/claims/C001.md"}]}\n',
                encoding="utf-8",
            )
            self.assertEqual(check.find_orphan_research_records(root), ["research/claims/C002.md"])

    def test_lean_integrity_flags_forbidden_tokens_and_audit_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "formal" / "FrontierResearch"
            pkg.mkdir(parents=True)
            (pkg / "Clean.lean").write_text(
                '-- sorry in comment\ndef msg := "admit in string"\ntheorem ok : True := trivial\n',
                encoding="utf-8",
            )
            (pkg / "Bad.lean").write_text(
                "axiom cheat : False\ntheorem bad : False := by sorry\n",
                encoding="utf-8",
            )
            (root / "formal" / "audit.json").write_text(
                '{"version": 1, "declarations": [{"name": "A.one"}, {"name": "A.only_json"}]}\n',
                encoding="utf-8",
            )
            (root / "formal" / "AxiomAudit.lean").write_text(
                "#print axioms A.one\n#print axioms A.only_lean\n",
                encoding="utf-8",
            )
            w = check.find_lean_integrity_warnings(root)
            self.assertEqual(w["forbidden_lean_tokens"], ["formal/FrontierResearch/Bad.lean: axiom, sorry"])
            self.assertEqual(w["audit_missing_in_axiom_audit_lean"], ["A.only_json"])
            self.assertEqual(w["audit_missing_in_audit_json"], ["A.only_lean"])

    def test_hygiene_flags_local_paths_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "notes").mkdir()
            leaked = "/" + "Users/alice/secret.txt"
            (root / "notes" / "leak.md").write_text(f"See {leaked}\n", encoding="utf-8")
            (root / "notes" / "clean.md").write_text("See research/problem.md\n", encoding="utf-8")
            (root / ".DS_Store").write_bytes(b"junk")
            (root / "bad.olean").write_bytes(b"junk")
            w = check.find_hygiene_warnings(root)
            self.assertEqual(w["hardcoded_local_paths"], ["notes/leak.md"])
            self.assertEqual(w["tracked_build_artifacts"], [".DS_Store", "bad.olean"])



class StateRefsLatexLintersTest(unittest.TestCase):
    def test_state_bloat_placeholders_and_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "research").mkdir()
            (root / "research" / "registry.json").write_text(
                '{"version": 1, "records": ['
                '{"id": "A001", "status": "active"}, '
                '{"id": "A002", "status": "refuted"}'
                ']}\n',
                encoding="utf-8",
            )
            lines = ["# State", "- A002 is ACTIVE", "- TODO finish proof"] + ["line"] * 205
            (root / "STATE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
            w = check.find_state_warnings(root, max_lines=200)
            self.assertIn("state_bloat", w)
            self.assertEqual(w["state_placeholders"], ["STATE.md:3: TODO"])
            self.assertEqual(w["active_records_missing_from_state"], ["A001"])
            self.assertEqual(len(w["stale_active_in_state"]), 1)

    def test_dangling_lean_refs_and_line_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "formal" / "FrontierResearch"
            pkg.mkdir(parents=True)
            (root / "formal" / "lakefile.toml").write_text(
                'name = "demo"\ndefaultTargets = ["FrontierResearch"]\n\n[[lean_lib]]\nname = "FrontierResearch"\n',
                encoding="utf-8",
            )
            (pkg / "Beta.lean").write_text("theorem real_thm : True := trivial\n", encoding="utf-8")
            (root / "STATE.md").write_text(
                "See `FrontierResearch.Beta.real_thm` and `FrontierResearch.Beta.ghost_thm`.\n"
                "Also [real_thm](formal/FrontierResearch/Beta.lean#L1) and [other_thm](formal/FrontierResearch/Beta.lean#L1) "
                "and [oob](formal/FrontierResearch/Beta.lean#L99).\n",
                encoding="utf-8",
            )
            w = check.find_dangling_lean_refs(root)
            self.assertEqual(w["dangling_lean_symbols"], ["STATE.md: `FrontierResearch.Beta.ghost_thm`"])
            self.assertEqual(len(w["broken_lean_line_links"]), 1)
            self.assertEqual(len(w["drifted_lean_line_links"]), 1)

    def test_latex_sanity_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paper = root / "paper"
            paper.mkdir()
            (paper / "refs.bib").write_text("@article{good2026, title={Ok}}\n", encoding="utf-8")
            (paper / "main.tex").write_text(
                "\\documentclass{article}\n"
                "\\begin{document}\n"
                "% TODO in comment is ignored\n"
                "\\section{Intro}\\label{sec:intro}\n"
                "See \\ref{sec:intro} and \\ref{sec:missing} and \\cite{good2026,bad2026}.\n"
                "TODO fix this ??\n"
                "\\begin{proof}\n"
                "\\bibliography{refs}\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            w = check.find_latex_warnings(root)
            self.assertIn("latex_unfinished_markers", w)
            self.assertIn("latex_unbalanced_envs", w)
            self.assertEqual(w["latex_broken_refs"], ["paper/main.tex: undefined ref 'sec:missing'"])
            self.assertEqual(w["latex_missing_cites"], ["paper/main.tex: missing cite 'bad2026'"])


if __name__ == "__main__":
    unittest.main()
