# impi

See [AGENTS.md](AGENTS.md) for project overview, commands, and development
principles. It is the single source of truth for working in this repository.

One rule repeated here because it gates an action rather than describing one:
**before cutting a MINOR or MAJOR release, review the bundled `support` agent**
— its tool allowlist, `SYSTEM.md` and skills — against what is shipping. The
checklist is in [AGENTS.md](AGENTS.md#commits-and-changes).

**Backward compatibility is not owed before 1.0.** While the major version is
0 — the release in progress included — a change may break compatibility
(a renamed setting, a changed key, a dropped shim) rather than carry a legacy
alias for it: a crutch kept for a version that never had a stable contract is
worse than the break. Two conditions: discuss each specific break with the
maintainer **before** making it, and say what breaks in `CHANGELOG.md`. A
break in the library is made, and told, in its own repository
(impi-lab/crucible); it reaches this one when the version held here moves,
and is told here then, in the operator's words.

**Names are reviewed before work is called done.** Every module, function,
class, constant and setting a change adds is listed and read once: does the
name say what it does, and does the same word already mean something else
here? The rule and its examples are in
[the library's AGENTS.md](https://github.com/impi-lab/crucible/blob/main/AGENTS.md#development-principles).

**The library is not in this repository.** `crucible` is installed from PyPI
(`crucible-kit`) at the one version the root `pyproject.toml` holds it to; a
change that needs something of it is made in impi-lab/crucible and reaches
this repository as a new version. How the two are released together is in
[AGENTS.md](AGENTS.md#the-librarys-version).
