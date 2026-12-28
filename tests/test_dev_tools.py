"""Run stick/install-linux-user.sh with stand-ins for all programs: nothing here gets a real download.
Run: python3 -m unittest discover tests"""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "stick/install-linux-user.sh"
TOOLS = re.search(r"^for tool in (.*); do$", SCRIPT.read_text(), re.M)[1].split()
# All that the script gets from this computer.
SYSTEM_TOOLS = ("bash", "cat", "chmod", "head", "mkdir", "mktemp", "rm")
# The tools that need the newest tag: the project, a tag as it writes them, and the file that belongs to it.
TAGGED = {
    "delta": ("dandavison/delta", "0.18.2", "delta-0.18.2-x86_64-unknown-linux-musl.tar.gz"),
    "lazygit": ("jesseduffield/lazygit", "v0.44.1", "lazygit_0.44.1_Linux_x86_64.tar.gz"),
    "fd": ("sharkdp/fd", "v10.2.0", "fd-v10.2.0-x86_64-unknown-linux-musl.tar.gz"),
    "rg": ("BurntSushi/ripgrep", "14.1.1", "ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz"),
    "just": ("casey/just", "1.36.0", "just-1.36.0-x86_64-unknown-linux-musl.tar.gz"),
    "cloc": ("AlDanial/cloc", "v2.02", "cloc-2.02.pl"),
    "hyperfine": ("sharkdp/hyperfine", "v1.19.0", "hyperfine-v1.19.0-x86_64-unknown-linux-musl.tar.gz"),
}
CURL = r"""echo "${!#}" >>"$FAKE/asked"
[[ $* == *"-w "* ]] || exit 0
project=${!#} project=${project#https://github.com/} project=${project%/releases/latest}
. "$FAKE/answers/${project/\//+}"
while [[ $1 != -w ]]; do shift; done
said=${2//'%{http_code}'/$http}
printf '%s' "${said//'%{redirect_url}'/$redirect}"
((status == 0)) || echo "curl: ($status) the message of curl" >&2
exit "$status"
"""


class DevToolsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        for name in ("home", "bin", "system", "answers"):
            (self.tmp / name).mkdir()
        for name in SYSTEM_TOOLS:
            (self.tmp / "system" / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))
        self.programs = {**dict.fromkeys([*TOOLS, "npx", "tar"], ""), "curl": CURL,
                         "uname": "[[ $1 == -m ]] && echo x86_64 || echo Linux",
                         "install": 'echo "#!/bin/bash" >"$4"; chmod 755 "$4"; echo "${4##*/}" >>"$FAKE/installed"'}
        for name, text in self.programs.items():
            (self.tmp / "bin" / name).write_text(f"#!/bin/bash\n{text}\n")
            (self.tmp / "bin" / name).chmod(0o755)
        for tool, (project, tag, _) in TAGGED.items():
            self.answer(tool, 0, 302, f"https://github.com/{project}/releases/tag/{tag}")

    def answer(self, tool, status, http, redirect=""):
        """The status of curl, and what it has for -w."""
        (self.tmp / "answers" / TAGGED[tool][0].replace("/", "+")).write_text(f"status={status} http={http:03} redirect='{redirect}'\n")

    def install(self, *missing):
        """The status, the output, the addresses without those of the lookups, and what is installed."""
        for name in missing:
            (self.tmp / "bin" / name).unlink()
        for name in ("asked", "installed"):
            (self.tmp / name).write_text("")
        done = subprocess.run(["bash", "--noprofile", "--norc", SCRIPT], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=60, cwd=self.tmp,
                              env={"PATH": f"{self.tmp}/bin:{self.tmp}/system", "HOME": f"{self.tmp}/home", "FAKE": str(self.tmp)})
        asked = (self.tmp / "asked").read_text().split()
        self.lookups = [url for url in asked if url.endswith("/releases/latest")]
        for name in missing:
            shutil.copy(self.tmp / "bin/npx", self.tmp / "bin" / name)
        shutil.rmtree(self.tmp / "home")
        (self.tmp / "home").mkdir()
        return done.returncode, done.stdout, [url for url in asked if url not in self.lookups], (self.tmp / "installed").read_text().split()

    def test_the_newest_tag_gives_the_file(self):
        code, out, urls, installed = self.install(*TAGGED)
        self.assertEqual((code, installed), (0, list(TAGGED)), out)
        self.assertEqual(urls, [f"https://github.com/{project}/releases/download/{tag}/{file}" for project, tag, file in TAGGED.values()])
        self.assertNotIn("WARN", out)

    def test_no_lookup_for_a_tool_that_is_there(self):
        code, out, urls, installed = self.install()
        self.assertEqual((code, self.lookups, urls, installed), (0, [], [], []), out)

    def test_without_a_tag_there_is_no_download(self):
        good = "https://github.com/x/y/releases/tag/v1"
        for status, http, redirect, says, source in (
                (22, 404, "", "curl status 22, HTTP 404", True),
                (22, 503, "", "curl status 22, HTTP 503", False),
                (35, 0, "", "curl status 35", False),
                (28, 0, "", "curl status 28", False),
                (56, 302, good, "curl status 56, HTTP 302", False),  # it failed, also if it has something to say
                (0, 200, "", "no release tag in the answer, HTTP 200", True),
                (0, 302, "https://github.com/x/y/releases", "no release tag in the answer, HTTP 302", True),
                (0, 302, "https://login.test/tag/v1", "no release tag in the answer, HTTP 302", True),
                (0, 302, "https://github.com/login?to=/releases/tag/v1", "no release tag in the answer, HTTP 302", True),
                (0, 302, good + "?key=DUMMY", "no release tag in the answer, HTTP 302", True),
                (0, 302, "https://github.com/x/y/releases/tag/", "no release tag in the answer, HTTP 302", True)):
            with self.subTest(status=status, http=http, redirect=redirect):
                for tool in TAGGED:
                    self.answer(tool, status, http, redirect)
                code, out, urls, installed = self.install(*TAGGED, "yt-dlp")
                self.assertEqual(len(self.lookups), len(TAGGED))
                # The other tools go on, and the end says what is missing.
                self.assertEqual((urls, installed), (["https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux"], ["yt-dlp"]), out)
                self.assertEqual((code, re.findall(r"^  MISS (.*)$", out, re.M)), (1, [tool for tool in TOOLS if tool in TAGGED]), out)
                self.assertIn(f"\n{len(TAGGED)} tool(s) missing", out)
                for project, _, _ in TAGGED.values():
                    check = f". Check https://github.com/{project}/releases" if source else ""
                    self.assertIn(f"WARN: could not resolve latest tag for {project}: {says}{check}\n", out)
                self.assertNotIn("DUMMY", out)

    def test_one_failed_lookup_stops_no_other_tool(self):
        for tool in TAGGED:
            with self.subTest(tool):
                self.answer(tool, 35, 0)
                code, out, urls, installed = self.install(*TAGGED)
                self.assertEqual((code, installed), (1, [other for other in TAGGED if other != tool]), out)
                self.assertEqual(len(urls), len(TAGGED) - 1)
                self.answer(tool, 0, 302, f"https://github.com/{TAGGED[tool][0]}/releases/tag/{TAGGED[tool][1]}")


if __name__ == "__main__":
    unittest.main()
