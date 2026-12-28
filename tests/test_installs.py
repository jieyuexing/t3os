"""Run the scripts that first boot and the WSL package share, with stand-ins for all programs that change something.
Run: python3 -m unittest discover tests"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

STICK = Path(__file__).resolve().parents[1] / "stick"
# All that the scripts get from this computer.
SYSTEM_TOOLS = "bash cat chmod env grep head install ln ls mkdir mktemp mv python3 rm sed sh".split()


class InstallsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        for name in ("home", "bin", "system", "scratch", "etc/apt/sources.list.d", "etc/t3os", "etc/xdg/openbox", "etc/xdg/t3os"):
            (self.tmp / name).mkdir(parents=True)
        for name in SYSTEM_TOOLS:
            (self.tmp / "system" / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))

    def run_script(self, text, umask="022", env=(), **programs):
        """The status, the output, and the arguments of each program that ran."""
        for name, body in programs.items():
            (self.tmp / "bin" / name.replace("_", "-")).write_text(f'#!/bin/bash\necho "{name} $*" >>"$FAKE/log"\n{body}\n')
            (self.tmp / "bin" / name.replace("_", "-")).chmod(0o755)
        # On macOS, mktemp does not look at TMPDIR.
        (self.tmp / "bin/mktemp").write_text('#!/bin/bash\n[[ $* != -d ]] || set -- -d "$TMPDIR/tmp.XXXXXX"\nexec "$FAKE/system/mktemp" "$@"\n')
        (self.tmp / "bin/mktemp").chmod(0o755)
        (self.tmp / "log").write_text("")
        done = subprocess.run(["bash", "--noprofile", "--norc", "-c", f"umask {umask}\n{text}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=60, cwd=self.tmp,
                              env={"PATH": f"{self.tmp}/bin:{self.tmp}/system", "HOME": f"{self.tmp}/home", "FAKE": str(self.tmp),
                                   "TMPDIR": f"{self.tmp}/scratch", "SHELL": "/bin/bash", **dict(env)})
        self.assertEqual(list((self.tmp / "scratch").iterdir()), [])
        return done.returncode, done.stdout, (self.tmp / "log").read_text().splitlines()

    def mode(self, path):
        return f"{path.stat().st_mode & 0o777:o}"

    TO_FILE = 'while [[ $1 != -o ]]; do shift; done; printf "$BODY" >"$2"; exit "$STATUS"'

    def test_the_source_of_github_changes_all_or_nothing(self):
        text = (STICK / "root/usr/local/lib/t3os/packages.sh").read_text().replace("/etc/apt", f"{self.tmp}/etc/apt")
        key = self.tmp / "etc/apt/keyrings/githubcli-archive-keyring.gpg"
        source = self.tmp / "etc/apt/sources.list.d/github-cli.list"

        def add(body, status, umask="077"):
            code, out, _ = self.run_script(f"set -euo pipefail\n{text}\nadd_github_source", umask, {"BODY": body, "STATUS": str(status)}, curl=self.TO_FILE)
            self.assertEqual(code, 0, out)  # Ubuntu has a gh too, so setup goes on
            self.assertEqual([path for path in key.parent.iterdir() if path != key], [])
        add("half", 18)
        self.assertFalse(key.exists() or source.exists())
        for umask in ("022", "077"):
            add(f"key {umask}", 0, umask)
            self.assertEqual((key.read_text(), self.mode(key), self.mode(source), self.mode(key.parent)), (f"key {umask}", "644", "644", "755"))
            self.assertIn(f"signed-by={key}]", source.read_text())
        for body, status in (("half", 18), ("", 35), ("", 0)):
            add(body, status)
            self.assertEqual((key.read_text(), self.mode(key), source.exists()), ("key 077", "644", True))


if __name__ == "__main__":
    unittest.main()
