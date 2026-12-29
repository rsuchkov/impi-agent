# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The text checks under scripts/: what each refuses to call a pass."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


facades = _script("check_facades")
names = _script("check_names")
notice = _script("check_license_notice")


def test_the_names_check_reads_the_extensions_sources_beside_the_python() -> None:
    read = {path.suffix for path in names.sources()}
    assert {".py", ".ts"} <= read <= names.SOURCE_KINDS
    assert not [path for path in names.sources() if "node_modules" in path.parts]


def test_a_module_of_nothing_but_imports_is_found_in_a_directory_asked_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "real.py").write_text("import os\n\nHOME = os.sep\n")
    assert facades.main([str(tmp_path)]) == 0
    (tmp_path / "shim.py").write_text('"""Kept for the old path."""\n\nfrom os import sep\n\n__all__ = ["sep"]\n')
    assert facades.main([str(tmp_path)]) == 1
    assert "shim.py: a module of nothing but imports" in capsys.readouterr().out


def test_a_directory_that_is_not_there_is_not_a_pass(tmp_path: Path) -> None:
    assert facades.main([str(tmp_path), str(tmp_path / "missing")]) == 2


def test_the_notice_is_written_in_the_comment_of_the_files_language(tmp_path: Path) -> None:
    python = notice.with_notice(tmp_path / "a.py", '"""Doc."""\n')
    assert python.startswith("# This Source Code Form is subject to the terms of the Mozilla Public\n")
    assert python.endswith('\n\n"""Doc."""\n') and notice.has_notice(tmp_path / "a.py", python)
    script = notice.with_notice(tmp_path / "a.ts", "export {};\n")
    assert script.startswith("// This Source Code Form") and notice.has_notice(tmp_path / "a.ts", script)
    assert not notice.has_notice(tmp_path / "a.ts", python)  # another language's comment is not this file's notice
    shebang = notice.with_notice(tmp_path / "run.py", "#!/usr/bin/env python3\nprint()\n")
    assert shebang.splitlines()[0] == "#!/usr/bin/env python3" and notice.has_notice(tmp_path / "run.py", shebang)


def test_the_notice_check_refuses_an_argument_it_does_not_know() -> None:
    assert notice.main(["--fixx"]) == 2
    assert notice.main(["--fix", "extra"]) == 2
