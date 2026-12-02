"""Operator switch THE_LAB_PREAMBLE_FIRST: no line of a script runs before the preamble."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from the_lab.deps import PREAMBLE_SOURCE, SCRIPT_GUARD, _wrap_script

SCRIPT = """#!/usr/bin/env bash
export PROBE="$(touch hoisted.marker; echo set)"
set -euo pipefail
echo "body ran with PROBE=$PROBE"
"""


def _run(wrapped: str, preamble: str) -> tuple[int, str, bool]:
    """Run a wrapped script the way an executor does; return (exit code, stdout, marker exists)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".the_lab").mkdir()
        (root / ".the_lab" / "preamble.sh").write_text(preamble)
        (root / "script.sh").write_text(wrapped)
        proc = subprocess.run(
            ["bash", "script.sh"], cwd=root, capture_output=True, text=True,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "THE_LAB_TOKEN": "t"},
        )
        return proc.returncode, proc.stdout, (root / "hoisted.marker").exists()


class PreambleFirstTest(unittest.TestCase):
    def test_default_hoists_exports_above_the_preamble(self):
        with patch.dict(os.environ, {"THE_LAB_PREAMBLE_FIRST": ""}):
            wrapped = _wrap_script(SCRIPT)
        self.assertLess(wrapped.index("export PROBE"), wrapped.index("source .the_lab/preamble.sh"))
        # Unchanged default: the export is executed although the preamble refuses the script.
        code, _, marker = _run(wrapped, "exit 64\n")
        self.assertEqual(code, 64)
        self.assertTrue(marker)

    def test_switch_keeps_every_line_behind_the_preamble(self):
        with patch.dict(os.environ, {"THE_LAB_PREAMBLE_FIRST": "1"}):
            wrapped = _wrap_script(SCRIPT)
        self.assertTrue(wrapped.startswith("#!/usr/bin/env bash\n" + SCRIPT_GUARD + PREAMBLE_SOURCE))
        self.assertGreater(wrapped.index("export PROBE"), wrapped.index("source .the_lab/preamble.sh"))
        # The script's own lines keep their order and nothing is dropped.
        self.assertTrue(wrapped.endswith(SCRIPT.split("\n", 1)[1]))
        # A refusing preamble now stops the script before anything of it has run.
        code, out, marker = _run(wrapped, "exit 64\n")
        self.assertEqual(code, 64)
        self.assertFalse(marker)
        self.assertNotIn("body ran", out)

    def test_switch_still_runs_an_accepted_script_completely(self):
        with patch.dict(os.environ, {"THE_LAB_PREAMBLE_FIRST": "1"}):
            wrapped = _wrap_script(SCRIPT)
        code, out, marker = _run(wrapped, "true\n")
        self.assertEqual(code, 0)
        self.assertTrue(marker)
        self.assertIn("body ran with PROBE=set", out)

    def test_scripts_without_exports_are_wrapped_identically(self):
        plain = "#!/usr/bin/env bash\nset -euo pipefail\n./run_experiment.sh\n"
        with patch.dict(os.environ, {"THE_LAB_PREAMBLE_FIRST": ""}):
            default = _wrap_script(plain)
        with patch.dict(os.environ, {"THE_LAB_PREAMBLE_FIRST": "1"}):
            strict = _wrap_script(plain)
        self.assertEqual(default, strict)


if __name__ == "__main__":
    unittest.main()
