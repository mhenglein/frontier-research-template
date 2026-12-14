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


if __name__ == "__main__":
    unittest.main()
