---
description: Review a change against the project's architecture rules (layers, ports, neutrality, naming) — findings only, no edits
argument-hint: "[base ref — default: the last release tag]"
---

Review the architecture of a change in this repository. Do not edit files;
report findings.

## Scope

- Base: `$ARGUMENTS` if given, else the last release tag
  (`git describe --tags --abbrev=0`).
- The change is `git diff <base>` — committed work since the base AND the
  working tree — plus untracked files (`git ls-files --others --exclude-standard`).
- Read the rules first: the library's `AGENTS.md` (sections *Development
  principles*, *Testing*) — they hold for every package here; it is in the
  library's repository, github.com/impi-lab/crucible, and in a checkout of it
  beside this one (`../crucible/AGENTS.md`) if there is one — then `AGENTS.md`
  (what this repository adds, *The library's version*, *Commits and changes*)
  and `CLAUDE.md`. They are the source of truth; this command only says how
  to apply them.

## Run first

- `make lint` — ruff, import-linter over the contracts that name an
  application, the facade and test-port checks, pyright. Report any failure
  verbatim. A green lint is the floor, not the review.
- `make test` — the applications' suite. The library's own runs in its
  repository; a change there is reviewed there, by its own `/arch-review`.

## What to check

For each item, look at the diff AND the code around it; cite `file:line`.

1. **Layers and ports.** Dependencies point inward through ports (Protocols in
   `crucible/ports/`). A backend's specifics live in one adapter. Composition
   happens in `impi/app.py` (or the application's own root), wiring by
   constructor injection — no globals, no service locators, no module-level
   singletons that a test cannot replace.
   - Does every NEW module fall under an existing import-linter contract? If it
     is a new layer or leaf, does it need a contract of its own
     (`[[tool.importlinter.contracts]]` in the root `pyproject.toml`: the
     contracts that name an application)? Name the contract it should join.
   - A new edge between layers: is it in the direction the contracts intend, or
     does it only pass because no contract covers it yet?
   - A cycle avoided by an import inside a function is a dependency pointing the
     wrong way: report it (ruff `PLC0415` catches the syntax, not the design).
2. **A runtime is named in one place.** The library's core is neutral, and
   keeping it so is its own review. Here the rule is the applications' half:
   `impi` names a concrete runtime driver (`crucible.runtimes.pi`,
   `crucible.runtimes.acp`) in `impi/runtimes.py` — and in the terminal
   session and the login refresh, which are pi's — and nowhere else; `ward`
   names none. The contract in the root `pyproject.toml` holds the imports;
   look at what it cannot see: a driver's word in a name, a message or a
   setting of a module that is meant to work for any runtime.
3. **What the library does not offer is asked of the library.** The library
   knows no application, and it is not in this repository, so the question
   here is the other side of that rule: does the diff need something of the
   library that the library does not offer?
   Then the change belongs there first (a port, a setting, a public name),
   released, and taken here by moving the version — not worked around here
   with a private name, a patched attribute or a copy of its code (the two
   checks in `scripts/` are the one copy there is, said in their docstrings,
   until the library ships them). A library
   name the diff starts to import that is not on its list
   (`tests/public_names.txt` there) is a finding: say which, so it is added.
   A change of the version held in `[tool.uv] constraint-dependencies` comes
   with the lock, and with a changelog bullet for what an operator meets.
4. **No facades.** No module of nothing but imports (`__init__.py` aside).
   Import from where a thing lives.
5. **Names** (the library's `AGENTS.md`: *A name says what the thing does, and one name means
   one thing*). List every name the change adds:
   `git diff -U0 <base> | grep -E '^\+\s*(async )?def |^\+class |^\+[A-Z_]{3,} = '`,
   plus new files and new settings fields. For each: does it say what the thing
   does or returns? Does the same word already mean something else in the repo
   (`grep -rn '\b<word>\b' packages`, and in the library, where most of the
   words live: its installed package, `.venv/lib/python*/site-packages/crucible`,
   with the pinned release installed, not `make dev-crucible`)? Flag catch-alls (`_guard`, `_open`,
   `problems`, `_BASE_*`), a function returning a reason-or-empty instead of a
   `check_*` that raises, a module named broader than its content. Service
   instances end in `_svc`.
6. **Settings.** New knobs are flat env names on the settings model (not
   nested `X__Y`), have a default that keeps an existing deployment working or
   a CHANGELOG **Breaks:** line, and are validated where a bad value would fail
   late. Per-agent overrides follow the existing `AGENTS_<KIND>__<AGENT>` shape.
   The families of keys are the library's `RUNTIME_ENV__<AXIS>` (compose
   overlays cannot merge one list) and impi's two, `CONNECTION_<FIELD>__<NAME>`
   and `MODEL_PROXY_<FIELD>__<PROVIDER>`; a new family needs a reason that
   strong, written down in `AGENTS.md`.
7. **Breaking changes before 1.0** (CLAUDE.md). A break needs (a) evidence it
   was discussed with the maintainer and (b) a **Breaks:** clause under
   *Unreleased* in `CHANGELOG.md` — a break the library brought with a new
   version included, in the operator's words. No legacy aliases or shims kept
   "for compatibility".
8. **Tests.** Every behaviour change has a test that fails without it (ask:
   which single-line mutation of the change would this test catch?). Tests stay
   offline. A test sits with the code it tests: one that tests the library
   alone belongs in the library's repository, not under `tests/` here. What
   an application's tests need of the library's stand-ins comes from
   `crucible.testing`. A test that asserts the exact text of something user-visible is
   fine; one that pins an implementation detail nobody relies on is not.
9. **English only** in code, strings, logs, comments, docstrings (exceptions:
   marked non-ASCII test data, an agent's own `SYSTEM.md`).
10. **Docs move with the code** — a changed behaviour, setting or command is
    reflected in `docs/` in the same change (detail: `/docs-review`).

## Output

A numbered list, most important first. Each finding: `file:line` — the rule it
breaks — what is wrong — why it matters — the smallest fix. Mark each
**must-fix** (breaks a stated rule or a contract) or **should-fix** (drift,
naming, clarity). Then one short paragraph of what you checked and found clean.
If the change is large, split the review by package with subagents and merge
their findings, de-duplicated.
