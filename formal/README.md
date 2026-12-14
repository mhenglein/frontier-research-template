# Optional Lean lane

Run from the repository root with the pinned Lean toolchain.

| Command | What it checks |
| --- | --- |
| `python3 scripts/check_formal.py --edit` | Rebuild changed dependencies with Lake and check every listed axiom set. Skips kernel replay. |
| `python3 scripts/check_formal.py --verify` | Reuse the local Lake cache, audit axioms and replay the audit and its imports in a fresh kernel. This is the default. |
| `python3 scripts/check_formal.py --release` | Run full verification in a temporary copy of the current formal sources without the local Lake cache. |

Use edit mode for feedback in a trusted checkout. Before reporting a proof as
checked, run full verification. It checks that every listed module is included
in the replay. Release mode includes uncommitted source changes.
Use a clean commit for a reproducible release.

This directory is an optional proof lane for a frontier-research repository.
The included theorem is an infrastructure smoke test. It says nothing about a
future project's scientific problem.

The pinned toolchain is Lean `v4.33.1`. From the repository root, run:

```sh
python3 scripts/check_formal.py
```

The check builds the package, checks the runtime version, audits every
declaration listed in `formal/audit.json`, and runs `lake env leanchecker
--fresh AxiomAudit` against the compiled `.olean`. `leanchecker` replays the
audit and its imports through Lean's kernel. An independent mathematical review
is a separate step.

When adding a reviewed formal claim:

1. Put definitions and theorems in a named module under `formal/`.
2. Add an `#print axioms` line for the declaration to `AxiomAudit.lean`.
3. Add its fully qualified name, source module, and permitted axioms to
   `formal/audit.json`.
4. Record the exact statement, quantifiers, hypotheses, and semantic mapping in
   the relevant research claim and review files.

The audit inventory is intentionally explicit. A declaration is not covered by
the formal check until it appears in both the Lean audit module and the JSON
inventory. A passing build or kernel replay does not promote a conjecture to an
established research result.
