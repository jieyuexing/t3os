"""Run the scripts that first boot and the WSL package share, with stand-ins for all programs that change something.
Run: python3 -m unittest discover tests"""

import re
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

    def test_the_desktop_setup_trusts_no_file_of_other_users(self):
        text = (STICK / "root/usr/local/sbin/t3os-desktop-setup").read_text()
        text = text.replace("/usr/local/lib/t3os/packages.sh", str(STICK / "root/usr/local/lib/t3os/packages.sh")).replace("/etc/", f"{self.tmp}/etc/")
        (self.tmp / "etc/xdg/openbox/rc.xml").touch()
        (self.tmp / "etc/t3os/settings").touch()
        (self.tmp / "etc/t3os/AGENTS.md").write_text("notes")
        (self.tmp / "json.py").write_text(f"open('{self.tmp}/loaded', 'w')\ndumps = repr\n")
        apt = '[[ $* != *.deb ]] || { file=${!#}; cat "$file" >"$FAKE/deb"; ls -ld "$file" "${file%/*}" >"$FAKE/modes"; }; [[ $* != *.deb ]] || exit "$APT"'
        programs = dict(curl=self.TO_FILE, apt_get=apt, usermod="", glib_compile_schemas="", cargo="")
        for status, apt_status, body in ((0, 0, "chrome"), (0, 100, "chrome"), (18, 0, "half")):
            with self.subTest(status=status, apt=apt_status):
                (self.tmp / "deb").unlink(missing_ok=True)
                code, out, log = self.run_script(text, "077", {"T3OS_USER": "me", "BODY": body, "STATUS": str(status), "APT": str(apt_status)}, **programs)
                self.assertEqual(code, status or apt_status, out)
                self.assertFalse((self.tmp / "loaded").exists())
                self.assertIn("notes", (self.tmp / "etc/codex/managed_config.toml").read_text())
                self.assertEqual((self.tmp / "deb").exists(), not status)
                if not status:
                    folder, file = (self.tmp / "modes").read_text().splitlines()
                    self.assertRegex(file, rf"^-rw-r--r--.* {self.tmp}/scratch/[^/]+/chrome\.deb$")
                    self.assertRegex(folder, "^drwxr-xr-x")

    # What install-linux-user.sh looks for, without those that come from an installer of their own.
    OTHERS = "git gh delta lazygit tig rg fd jq btop tmux ffmpeg yt-dlp cloc tokei just hyperfine go ccusage npx".split()
    INSTALLERS = {"fnm": "https://fnm.vercel.app/install", "bun": "https://bun.sh/install", "vp": "https://vite.plus",
                  "pnpm": "https://get.pnpm.io/install.sh", "opencode": "https://opencode.ai/install"}

    def dev_tools(self, env=(), gone=(), **programs):
        """Runs install-linux-user.sh without the programs of INSTALLERS. The tools that it says are missing, the output and the log."""
        programs = {**dict.fromkeys(set(self.OTHERS) - set(gone), ""), "uname": "[[ $1 == -m ]] && echo x86_64 || echo Linux", **programs}
        code, out, log = self.run_script((STICK / "install-linux-user.sh").read_text(), env=env, **programs)
        missing = [line.split()[1] for line in out.splitlines() if line.startswith("  MISS ")]
        self.assertEqual(code, int(bool(missing)), out)
        return missing, out, log

    def test_half_of_an_installer_does_not_run(self):
        ran = f"""printf 'echo "%s ran $# $1" >>"{self.tmp}/log"; read -r next; echo "read $next" >>"{self.tmp}/log"\nmore\n' "${{!#}}\""""
        for status in (18, 35, 56):
            missing, out, log = self.dev_tools(curl=f"{ran}; exit {status}")
            self.assertEqual((missing, [line for line in log if " ran " in line]), (["fnm", "bun", "vp", "pnpm", "opencode"], []), out)
        out, log = self.dev_tools(curl=ran)[1:]
        self.assertEqual([line for line in log if " ran " in line], [f"{url} ran {'3 --install-dir' if name == 'fnm' else '0 '}" for name, url in self.INSTALLERS.items()], out)
        self.assertIn("read more", log)  # the rest of the file is its stdin, as in a pipe

    def test_the_wsl_package_can_bring_its_own_installs(self):
        tag = "[[ $* != *redirect_url* ]] || printf '302 https://github.com/a/b/releases/tag/v1'"
        plain = [re.sub("tmp[.]\\w+/", "", line) for line in self.dev_tools(gone=["cloc"], curl=tag)[2] if line.startswith("curl ")]
        self.assertEqual([line.split()[-1] for line in plain if "github" not in line], list(self.INSTALLERS.values()))
        missing, out, log = self.dev_tools({"T3OS_INSTALL": "own -I"}, gone=["cloc"], own=tag)
        self.assertFalse([line for line in log if line.startswith("curl ")], log)
        asked = [re.sub("tmp[.]\\w+/", "", line) for line in log if line.startswith("own ")]
        # The same downloads, with the same arguments. Vite+ has a step of its own there.
        self.assertEqual([line for line in asked if "own -I curl " in line], [line.replace("curl ", "own -I curl ", 1) for line in plain if "github" in line])
        self.assertEqual([line for line in asked if "own -I curl " not in line], [f"own -I install --program {name} --url {url} {name} {command}" for (name, url), command in zip(
            ((name, url) for name, url in self.INSTALLERS.items() if name != "vp"),
            (f"bash -s -- --install-dir {self.tmp}/home/.local/bin --skip-shell", "bash", f"env SHELL=/bin/bash ENV={self.tmp}/home/.bashrc sh -", "bash"))])
        self.assertIn("vp", missing)
        # What an installer left when it failed does not count there.
        state = self.tmp / "home/.local/state/t3os"
        state.mkdir(parents=True)
        (state / "bun.unfinished").touch()
        for env, counts in (({"T3OS_INSTALL": "own"}, False), ({}, True)):
            missing, out, log = self.dev_tools(env, own="", curl="", bun="", vp="", pnpm="", fnm="", opencode="")
            self.assertEqual((missing, any("bun.sh" in line for line in log)), ([] if counts else ["bun"], not counts), out)


if __name__ == "__main__":
    unittest.main()
