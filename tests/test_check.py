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


if __name__ == "__main__":
    unittest.main()
