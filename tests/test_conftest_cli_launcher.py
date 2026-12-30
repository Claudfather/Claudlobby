"""`test_cli` takes a console script of this Python and no other, in both forms an installer writes (#3246)."""
from __future__ import annotations

import sys

import pytest

from tests.conftest import _names_this_python


@pytest.mark.parametrize("form", ["#!{}\n", "#!/bin/sh\n'''exec' {} \"$0\" \"$@\"\n' '''\n"], ids=["direct", "launcher"])
def test_a_console_script_names_its_python(tmp_path, form):
    script = tmp_path / "claudlobby"
    for python, ours in ((sys.executable, True), ("/elsewhere/bin/python", False)):
        script.write_text(form.format(python) + "import sys\n")
        assert _names_this_python(script) is ours
