"""Build a small WSL package, break it, and run its setup scripts with simulated commands.
Run: python3 -m unittest discover tests"""

import contextlib
import gzip
import http.server
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "wsl/root"
# Not the PATH of this user: a real t3, claude or codex could change the real settings.
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
# All that the scripts get from this computer. Without a stand-in, any other command is an error.
SYSTEM_TOOLS = ("awk basename bash cat chmod cp cut date dirname env find grep head ln ls mkdir mktemp mv printf readlink rm "
                "sed sh sleep tail tee touch tr").split()


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build = load("wsl_build", REPO / "wsl/build.py")
wsl_check = load("wsl_check", ROOT / "usr/local/lib/t3os/wsl_check.py")
wsl_install = load("wsl_install", ROOT / "usr/local/lib/t3os/wsl_install.py")
RELEASE = dict(line.split("=", 1) for line in (REPO / "VERSION").read_text().splitlines())
HISTORY = {"time": "", "kind": "install", "version": RELEASE["version"], "stage": RELEASE["stage"], "commit": "a" * 40,
           "modified": False, "build": "wsl", "by": "installer"}


def entry(name, data=b"", kind=tarfile.REGTYPE, mode=0o644, **fields):
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.mtime, info.size = kind, mode, 1700000000, len(data)
    for key, value in fields.items():
        setattr(info, key, value)
    return info, data


def base_entries():
    folder = {"kind": tarfile.DIRTYPE, "mode": 0o755}
    return [
        entry("dev", **folder), entry("dev/null", kind=tarfile.CHRTYPE, mode=0o666, devmajor=1, devminor=3),
        entry("etc", **folder), entry("etc/machine-id"), entry("etc/sudoers", b"%sudo ALL=(ALL:ALL) ALL\n", mode=0o440),
        entry("etc/passwd", b"root:x:0:0:root:/root:/bin/bash\nnobody:x:65534:65534::/:/bin/false\n"),
        entry("etc/shadow", b"root:*:1::::::\nnobody:!:1::::::\n", mode=0o640, gid=42),
        entry("etc/resolv.conf", kind=tarfile.SYMTYPE, linkname="../run/resolv.conf"),
        entry("etc/wsl.conf", b"[boot]\nsystemd=true\n"), entry("etc/wsl-distribution.conf", b"[oobe]\ndefaultName=Ubuntu\n"),
        entry("usr", **folder), entry("usr/ping", b"ping", mode=0o755, mtime=1700000000.25,
                                      pax_headers={"SCHILY.xattr.security.capability": "\x01\x02", "atime": "1700000001.5"}),
        entry("usr/ping2", kind=tarfile.LNKTYPE, linkname="usr/ping"),
    ]


def write_tar(path, entries):
    with gzip.open(path, "wb") as packed, tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data))


def read_tar(path):
    with tarfile.open(path) as tar:
        return [(info, tar.extractfile(info).read() if info.isreg() else b"") for info in tar]


class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.tmp = Path(folder.name)
        write_tar(cls.tmp / "base", base_entries())
        cls.sha = build.build(cls.tmp / "base", cls.tmp / "good", build.overlay(HISTORY))
        cls.good = read_tar(cls.tmp / "good")
        cls.files = {info.name: (info, data) for info, data in cls.good}

    def errors(self, change):
        """What the check says after change(entries by name) broke the package."""
        entries = dict(self.files)
        extra = change(entries) or []
        write_tar(self.tmp / "bad", [*entries.values(), *extra])
        return build.check(self.tmp / "bad")

    def test_the_package_passes_and_is_the_same_each_time(self):
        self.assertEqual(build.check(self.tmp / "good"), [])
        self.assertEqual(self.errors(lambda entries: None), [])  # the bad samples below differ only in what they break
        self.assertEqual(build.build(self.tmp / "base", self.tmp / "again", build.overlay(HISTORY)), self.sha)
        self.assertEqual((self.tmp / "good").read_bytes(), (self.tmp / "again").read_bytes())

    def test_ubuntus_files_keep_their_headers(self):
        kept = [info for info, _ in self.good if info.name in {i.name for i, _ in base_entries()} - build.REPLACED]
        with tarfile.open(self.tmp / "base") as tar:
            for old, new in zip([info for info in tar if info.name not in build.REPLACED], kept):
                with self.subTest(old.name):
                    self.assertEqual({**old.get_info(), "pax": old.pax_headers}, {**new.get_info(), "pax": new.pax_headers})
        self.assertIn("SCHILY.xattr.security.capability", self.files["usr/ping"][0].pax_headers)
        self.assertEqual(self.files["usr/ping"][1], b"ping")
        self.assertNotIn("etc/resolv.conf", self.files)

    def test_agents_get_their_screen_but_no_update_notice(self):
        settings = self.files["etc/claude-code/managed-settings.json"][1].decode()
        self.assertIn("agent-shell.sh", settings)
        self.assertNotIn("t3os update", settings)
        self.assertIn("t3os update --notice", (REPO / "stick/root/etc/claude-code/managed-settings.json").read_text())

    def test_the_screens_never_use_the_display_of_another_distribution(self):
        def drop_in(name):
            return self.files[f"etc/systemd/user/t3os-{name}.service.d/wsl.conf"][1].decode()
        self.assertIn("ExecStartPre=/usr/bin/python3 -I /usr/local/lib/t3os/wsl_check.py display\n", drop_in("display"))
        for name in ("wm", "panel", "spaced"):
            self.assertIn("Requires=t3os-display.service\n", drop_in(name))

    def test_no_event_of_a_network_card_runs_a_program(self):
        rules = [line for line in self.files["etc/udev/rules.d/00-t3os-wsl.rules"][1].decode().splitlines()
                 if line and not line.startswith("#")]
        self.assertEqual(rules, ['SUBSYSTEM=="net", RUN:="/usr/bin/true"'])  # := also stops the RUN+= of later files
        for name in ("systemd/system/systemd-sysctl.service", "systemd/system/netplan-configure.service",
                     "systemd/system/apparmor.service", "udev/rules.d/80-net-setup-link.rules"):
            self.assertEqual(self.files[f"etc/{name}"][0].linkname, "/dev/null")

    def test_nothing_updates_the_agents_or_other_sources_by_itself(self):
        for name in self.files:
            self.assertNotRegex(name, r"apt\.conf\.d/|preferences\.d/|\.wants/")

    def test_a_bad_package_never_replaces_a_good_one(self):
        out = self.tmp / "out"
        build.package(self.tmp / "base", out, HISTORY)
        good = out.read_bytes()
        with self.assertRaisesRegex(SystemExit, "not one line about this release"):
            build.package(self.tmp / "base", out, {**HISTORY, "version": "9"})
        with self.assertRaises((OSError, EOFError)):
            (self.tmp / "short").write_bytes((self.tmp / "base").read_bytes()[:-200])
            build.package(self.tmp / "short", out, HISTORY)
        self.assertEqual(out.read_bytes(), good)
        self.assertFalse(Path(f"{out}.part").exists())

    def test_no_package_without_the_fixes_of_the_shared_scripts(self):
        shutil.copytree(REPO / "stick/root", self.tmp / "stick/root")
        for name, old in (("install-linux-user.sh", "T3OS_INSTALL"), ("install-linux-user.sh", "no release tag in the answer"),
                          ("root/usr/local/lib/t3os/packages.sh", 'chmod 644 "$new/key"'), ("root/usr/local/sbin/t3os-desktop-setup", "mktemp -d")):
            text = (REPO / "stick" / name).read_text()
            for change in (old, None):
                shutil.copy(REPO / "stick/install-linux-user.sh", self.tmp / "stick")
                (self.tmp / "stick" / name).write_text(text.replace(change, "x") if change else text)
                with mock.patch.object(build, "STICK", self.tmp / "stick"), mock.patch.object(build, "REPO", self.tmp):
                    if change:
                        with self.assertRaisesRegex(SystemExit, f"stick/{name} does not have what this package needs: {re.escape(old)}"):
                            build.overlay(HISTORY)
                    else:
                        build.overlay(HISTORY)

    def test_check_finds_what_must_not_be_there(self):
        for name in ("etc/sysctl.d/90-t3os.conf", "etc/t3os/firewall.nft", "etc/systemd/system/t3os-firewall.service",
                     "usr/local/sbin/t3os-firstboot", "usr/local/bin/t3os", "usr/local/share/t3os/desktop.sh",
                     "usr/local/share/t3os/UPDATING.md", "etc/codex/hooks.json", "etc/resolv.conf", "boot/vmlinuz",
                     "etc/ssh/ssh_host_ed25519_key", "root/.ssh/authorized_keys", "home/tester/.bashrc",
                     "etc/sudoers.d/90-t3os", "etc/udev/rules.d/90-t3os.rules", "etc/t3os/settings", "var/lib/t3os/packages.done", "root/.codex/auth.json"):
            with self.subTest(name):
                self.assertEqual(self.errors(lambda entries: [entry(name, b"x")]), [f"{name}: must not be in the package"])

    def test_check_finds_bad_paths_links_and_devices(self):
        symlink = {"kind": tarfile.SYMTYPE, "mode": 0o777}
        for extra, message in (
                ([entry("/etc/x")], "not a plain relative path"), ([entry("usr/../etc/x")], "not a plain relative path"),
                ([entry("./x")], "not a plain relative path"), ([entry("etc/passwd2"), entry("etc/passwd2")], "twice in the tar"),
                ([entry("out", linkname="/etc", **symlink), entry("out/x")], "goes through a symlink"),
                ([entry("x", kind=tarfile.LNKTYPE, linkname="etc/gone")], "not an earlier file"),
                ([entry("etc/disk", kind=tarfile.BLKTYPE)], "a device"),
                ([entry("usr/lib/udev/rules.d/00-first.rules")], "udev reads it before 00-t3os-wsl.rules"),
                ([entry("opt/key", b"-----BEGIN " + b"OPENSSH PRIVATE KEY-----\n")], "a private key")):
            with self.subTest(message=message, name=extra[-1][0].name):
                found = self.errors(lambda entries: extra)
                self.assertEqual(len(found), 1, found)
                self.assertIn(message, found[0])

    def test_check_finds_wrong_content(self):
        def replace(name, old, new):
            def change(entries):
                data = entries[name][1]
                self.assertIn(old, data)
                entries[name] = entry(name, data.replace(old, new, 1), mode=entries[name][0].mode)
            return change
        end = b"\nexit 0\n"
        oobe, tool = "usr/lib/wsl/t3os-oobe", "usr/local/bin/t3os-wsl"
        for name, old, new, message in (
                ("etc/passwd", b"nobody", b"tester:x:1000:1000::/home/tester:/bin/bash\nnobody", "tester has the uid 1000"),
                ("etc/shadow", b"root:*:", b"root:$y$abc:", "root has a password"),
                ("etc/shadow", b"root:*:", b"root::", "root has a password or needs none"),
                ("etc/machine-id", b"", b"abc", "not empty"),
                ("etc/sudoers", b") ALL", b") NOPASSWD: ALL", "NOPASSWD"),
                ("etc/wsl.conf", b"[interop]\nenabled=false", b"[interop]\nenabled=true", "etc/wsl.conf: has"),
                ("etc/wsl.conf", b"systemd=true", b"systemd=true\nprotectBinfmt=false", "etc/wsl.conf: has"),
                ("etc/wsl-distribution.conf", b"=T3OS", b"=Ubuntu", "etc/wsl-distribution.conf: has"),
                (oobe, b"\necho\n", b"\nsysctl --system\n" + end, "sysctl --system"),
                (oobe, b"\necho\n", b"\npowershell.exe x\n" + end, "powershell.exe"),
                (tool, b"\nset -euo pipefail\n", b"\nstick/desktop.sh t3os\n", "stick/desktop.sh"),
                (tool, b"\nset -euo pipefail\n", b"\nt3 up --lan --yes\n", "up --lan"),
                ("etc/claude-code/managed-settings.json", b"{", b'{"x": "/usr/local/bin/t3os update --notice",', "t3os update"),
                ("usr/local/bin/google-chrome", b'exec ', b"exec chrome --no-sandbox ", "--no-sandbox")):
            with self.subTest(name=name, new=new[:40]):
                found = self.errors(replace(name, old, new))
                self.assertTrue(any(message in error for error in found), found)
                ours = name in build.overlay({})
                self.assertEqual(f"{name}: not the content that this clone gives it" in found, ours, found)
                self.assertEqual(len(found), 1 + ours, found)

    def test_check_finds_missing_files_masks_and_modes(self):
        for name in build.overlay({}):
            with self.subTest(name):
                self.assertIn(f"{name}: missing", self.errors(lambda entries: entries.pop(name) and None))
        for name in build.MASKED:
            with self.subTest(name):
                self.assertEqual(self.errors(lambda entries: entries.update({name: entry(name, b"[Service]\n")})),
                                 [f"{name}: not a link to /dev/null"])
        for name in ("usr/local/sbin/t3os-desktop-setup", "etc/udev/rules.d/00-t3os-wsl.rules", "usr/local/lib/t3os/wsl_check.py"):
            with self.subTest(name):
                self.assertEqual(self.errors(lambda entries: entries.update({name: entry(name, mode=entries[name][0].mode)})),
                                 [f"{name}: not the content that this clone gives it"])

        def mode(name, value, **fields):
            def change(entries):
                entries[name] = entry(name, entries[name][1], mode=value, **fields)
            return change
        for name, value, fields in (("etc/wsl.conf", 0o600, {}), ("usr/lib/wsl/t3os-oobe", 0o644, {}),
                                    ("usr/local/bin/t3os-wsl", 0o644, {}), ("usr/local/bin/t3os-wsl", 0o755, {"uid": 501}),
                                    ("usr/local/bin/t3os-wsl", 0o4755, {})):
            self.assertIn("not a root file with the mode", " ".join(self.errors(mode(name, value, **fields))))
        self.assertEqual(self.errors(mode("etc/shadow", 0o644)), ["etc/shadow: other users can read it"])


class ScriptTests(unittest.TestCase):
    """The scripts run for real. Paths go to a temporary folder, and shell functions replace
    the commands that change a system."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        for name in ("etc/t3os", "var/lib/t3os", "home/tester", "run/user/1000", "bin", "system", "root", "etc/apt/sources.list.d", "etc/apt/keyrings", "var/lib/apt"):
            (self.tmp / name).mkdir(parents=True)
        for name in SYSTEM_TOOLS:
            (self.tmp / "system" / name).symlink_to(shutil.which(name, path=SYSTEM_PATH))
        # The start of an installer. $TMP is not there when it runs.
        self.HALF = f'echo "HALF RAN" >>"{self.tmp}/log"\n'
        # No home, start file, proxy or program of this computer.
        self.env = {"PATH": f"{self.tmp}/system", "HOME": f"{self.tmp}/root", "TMP": str(self.tmp)}
        (self.tmp / "var/lib/t3os/history.jsonl").write_text('{"time":"","kind":"install"}\n')
        # As in Ubuntu, where clear_console fails without a terminal.
        (self.tmp / "home/tester/.bash_logout").write_text(f"""if [ "$SHLVL" = 1 ]; then
    echo "bash_logout" >>"{self.tmp}/log"; false
fi
""")

    def command(self, text, stubs, *args):
        for path in ("/etc/t3os", "/var/lib/t3os", "/home/", "/run/user", "/run/t3os-wsl.lock", "/var/lib/apt/"):
            text = text.replace(path, f"{self.tmp}{path}")
        isolated = '[[ $HOME == "$TMP"/* && $PATH == "$TMP"/* && -z ${BASH_ENV-}${ENV-} ]] || exit 99'
        return ["bash", "--noprofile", "--norc", "-c", f"{isolated}\n{stubs}\n{text}", "script", *args]

    def script(self, *args, stdin="", proxy=None):
        done = subprocess.run(self.command(*args), input=stdin, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=60, cwd=self.tmp, env={**self.env, **(proxy or {})})
        return done.returncode, done.stdout

    def log(self):
        path = self.tmp / "log"
        return path.read_text().splitlines() if path.exists() else []

    OOBE = r"""
id() { [[ -e $TMP/user ]] && cat "$TMP/user"; }
adduser() { echo "adduser $*" >>"$TMP/log"; [[ ${!#} != taken ]] && echo "${!#}" >"$TMP/user"; }
usermod() { echo "usermod $*" >>"$TMP/log"; }
passwd() {
  if [[ $1 == -S ]]; then [[ -e $TMP/password ]] && echo "$2 P" || echo "$2 L"
  else read -r word && [[ $word == good ]] && touch "$TMP/password"; fi
}
sed() { [[ $1 == -i ]] && shift; command sed "$1" "$2" >"$2.x" && mv "$2.x" "$2"; }
for name in curl apt-get systemctl wget powershell.exe; do eval "$name() { echo \"$name\" >>\"$TMP/log\"; }"; done
"""

    def oobe(self, stdin=""):
        return self.script((ROOT / "usr/lib/wsl/t3os-oobe").read_text(), self.OOBE, stdin=stdin)

    def test_first_start_makes_the_user_without_a_network(self):
        code, out = self.oobe(stdin="Bad Name\ntaken\ntester\nwrong\n\ngood\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.log(), [
            "adduser --quiet --gecos  --disabled-password --uid 1000 taken",
            "adduser --quiet --gecos  --disabled-password --uid 1000 tester",
            "usermod -aG sudo,render,video,kvm tester"])
        self.assertEqual((self.tmp / "etc/t3os/settings").read_text(), "T3OS_USER=tester\nT3CODE_CHANNEL=stable\n")
        self.assertRegex((self.tmp / "var/lib/t3os/history.jsonl").read_text(), r'"time":"20\d\d-')
        self.assertIn("sudo t3os-wsl setup", out)

    def test_first_start_continues_after_a_stop(self):
        code, out = self.oobe()
        self.assertEqual((code, self.log()), (1, []), out)
        # The window closes at the password. WSL runs it again, and nobody gets a shell before that.
        code, out = self.oobe(stdin="tester\n")
        self.assertEqual(code, 1, out)
        self.assertFalse((self.tmp / "etc/t3os/settings").exists())
        code, out = self.oobe(stdin="good\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(sum(line.startswith("adduser") for line in self.log()), 1)
        (self.tmp / "etc/t3os/settings").write_text("T3OS_USER=tester\nT3CODE_CHANNEL=nightly\n")
        code, out = self.oobe()
        self.assertEqual(code, 0, out)
        self.assertIn("nightly", (self.tmp / "etc/t3os/settings").read_text())

    # The real `env -i` runs the commands of as_user, with stub programs in $TMP/bin.
    SETUP = r"""
export PATH=$TMP/bin:$PATH
declare -p TMP BROKEN ACTIVE CURL T3_FAILS SAYS >"$TMP/stub-settings"
note() { echo "$*" >>"$TMP/log"; }
proxied() { [[ -z $(compgen -e | grep -i _proxy) ]] || echo "$*" >>"$TMP/proxied"; }
systemd-detect-virt() { echo wsl; }
id() { echo 1000; }
flock() { note "flock $*"; [[ " $BROKEN " != *" lock "* || $1 != -n || $2 != 9 ]]; }
# $TMP/half: an install that was stopped. "deps": a package waits for one that is not there. "script": its own script fails.
dpkg() { note "dpkg $*"; [[ ! -e $TMP/half ]] || { echo "dpkg: error processing package x (--configure)"; return 1; }; }
loginctl() { note "loginctl $*"; }
ln() { :; }
install() { :; }
python3() { [[ $2 != *wsl_install.py ]] || { command python3 "$@"; return; }; proxied "check ${*:3}"; note "check ${*:3}"; [[ $BROKEN != "${*:3}" ]]; }
"""
    # Programs, also for the real t3os-desktop-setup. The settings check is the real one.
    PROGRAMS = {
        "apt-get": r"""[[ " $* " == *" -o APT::Get::Remove=false "* ]] || echo "apt can remove packages: $*" >>"$TMP/log"
          [[ $(umask) == 0022 ]] || echo "apt makes files with umask $(umask)" >>"$TMP/log"
          if [[ $* == *--fix-broken* ]]; then
            echo "apt fix-broken" >>"$TMP/log"
            [[ $BROKEN != fix ]] || { echo "E: Packages need to be removed but remove is disabled."; exit 100; }
            [[ $(cat "$TMP/half" 2>/dev/null) != deps ]] || rm "$TMP/half"
            exit 0
          fi
          echo "apt $(printf '%s\n' "$@" | grep -Ev '^-|^Dpkg::|^DPkg::|^APT::' | tr '\n' ' ')" >>"$TMP/log"
          [[ $BROKEN != apt || $* != *" install "* ]] || exit 100
          if [[ $BROKEN == remove:* && $* == *"${BROKEN#remove:}"* ]]; then
            [[ $* != *Remove=false* ]] || { echo "E: Packages need to be removed but remove is disabled."; exit 100; }
            echo "apt removed a package of the user" >>"$TMP/log"
          fi
          for name in "$@"; do [[ ! $name =~ ^(git|gh|btop|tmux|curl)$ ]] || cp "$TMP/bin/usermod" "$TMP/bin/$name-stub"; done
          [[ $* != *" tigervnc-standalone-server "* ]] || cp "$TMP/bin/usermod" "$TMP/bin/Xvnc"
          [[ $* != *"/chrome.deb" ]] || { file=${!#}; ls -ld "$file" "${file%/*}" >"$TMP/chrome-modes"; cp "$TMP/bin/usermod" "$TMP/bin/chrome-stub"; } """,
        # The program of $CURL, or one that does nothing.
        "curl": """if [[ $* == *" -o "* ]]; then while [[ $1 != -o ]]; do shift; done; echo file >"$2"
          else cat "${CURL:-/dev/stdin}" <<<true; echo "200 000" >&2; fi""",
        "claude": """case "$*" in
          "mcp get desktop") cat "$TMP/claude-mcp" 2>/dev/null || { echo 'No MCP server named "desktop". Run `claude mcp add` to add one.' >&2; exit 1; };;
          "mcp add "*) [[ ! -e $TMP/claude-mcp ]] || exit 1; cp "$TMP/claude-good" "$TMP/claude-mcp";;
        esac""",
        # Reads the few lines that these tests write to config.toml.
        "codex": """config=$HOME/.codex/config.toml
          grep -q broken "$config" 2>/dev/null && { echo "Error: failed to load $config:1:8"; cat "$config"; exit 1; } >&2
          grep -Fqs "[mcp_servers.desktop]" "$config" && grep -q "^mcp_servers = {" "$config" && { echo "Error: $config:3:14: cannot extend value of type inline table" >&2; exit 1; }
          grep -Fqs "[mcp_servers.desktop]" "$config" || { echo "Error: No MCP server named 'desktop' found." >&2; exit 1; }
          if [[ $* == *--json ]]; then
            grep -q "enabled = false" "$config" && sed s/true/false/ "$TMP/codex-good" || cat "$TMP/codex-good"
          else sed -n "s/^default_tools_approval_mode = \\"\\(.*\\)\\"/  default_tools_approval_mode: \\1/p" "$config"; fi""",
        "systemctl": 'case "$*" in *is-active*) [[ " $ACTIVE " == *" ${!#} "* ]];; esac',
        "vncpasswd": "cat",
        # What gets to this one is what env -i lets through. The shell is a login shell, as in WSL, but without the
        # start files: they would use the PATH of this computer.
        "runuser": """[[ $* != *DUMMY* ]] || echo "arguments of runuser" >>"$TMP/proxied"
          shift 3; [[ $1 != bash ]] || set -- bash --noprofile --norc -lc "[ ! -e ~/.profile ] || . ~/.profile
          $3"; exec "$@" """,
        "python3": f"""case "$1:$3" in
          -I:settings|-I:localhost|-I:registered|-I:register|-I:tools) exec "{sys.executable}" -I "$TMP/wsl_check.py" "${{@:3}}";;
          -I:) exec "{sys.executable}" "$@";;
          -I:install|-I:redact|-I:curl) exec "{sys.executable}" -I "$TMP/wsl_install.py" "${{@:3}}";;
          -I:*) [[ $BROKEN != "${{*:3}}" ]];;
          *) exec "{sys.executable}" "$@";;
        esac""",
        "t3": '[[ -z $T3_FAILS ]] || { echo "$T3_FAILS" >&2; exit 1; }',
        **dict.fromkeys(("vp", "uv", "bash-tools", "usermod", "glib-compile-schemas"), ""),
    }
    # The dev tools of install-linux-user.sh. The computer that runs the tests can have the real ones, so the tests
    # look for lazygit-stub and so on.
    TOOLS = re.search(r"^for tool in (.*); do$", (REPO / "stick/install-linux-user.sh").read_text(), re.M)[1].split()
    STUBS = [tool if tool == "vp" else f"{tool}-stub" for tool in TOOLS]
    PROGRAMS.update((name, "") for name in STUBS)

    def check_with_stubs(self):
        """wsl_check.py with a list of the stubs."""
        script = (REPO / "stick/install-linux-user.sh").read_text()
        (self.tmp / "install-linux-user.sh").write_text(script.replace(" ".join(self.TOOLS), " ".join(self.STUBS)))
        text = (ROOT / "usr/local/lib/t3os/wsl_check.py").read_text()
        (self.tmp / "wsl_check.py").write_text(text.replace("/usr/local/share/t3os/install-linux-user.sh", f"{self.tmp}/install-linux-user.sh"))

    # Instead of seconds. The numbers of the real ones are in InstallTests.
    PAUSES, EVERY = (0.01, 0.02, 0.03), 30

    def install_with_stubs(self):
        text = (ROOT / "usr/local/lib/t3os/wsl_install.py").read_text()
        for old, new in (("PAUSES = (2, 5, 15)\n", f"PAUSES = {self.PAUSES}\n"), ("EVERY = 30 ", f"EVERY = {self.EVERY} ")):
            self.assertIn(old, text)
            text = text.replace(old, new)
        (self.tmp / "wsl_install.py").write_text(text)

    def setup_wsl(self, *args, proxy=None, **options):
        return self.script(*self.prepare(*args, **options), proxy=proxy)

    def prepare(self, *args, broken="", active="", gone=(), curl="", t3_fails="", says=""):
        """broken: a program (it fails with the message `says`), "apt", "remove:PACKAGE", "lock", or the arguments of a check. active: services that run."""
        (self.tmp / "etc/t3os/settings").write_text("T3OS_USER=tester\nT3CODE_CHANNEL=stable\n")
        for name in self.PROGRAMS:
            path = self.tmp / "bin" / name
            start = f'. "{self.tmp}/stub-settings"; export TMP\n[[ $HOME == "$TMP"/* && $PATH == *"$TMP"/system ]] || exit 99\n'
            if name != "runuser":
                start += f'echo "{name} $*" >>"$TMP/log"\n[[ $BROKEN != {name} ]] || {{ echo "$SAYS" >&2; exit 1; }}\n'
            path.write_text(f"""#!/bin/bash
[[ -z $(compgen -e | grep -i _proxy) ]] || echo "{name} $*" >>"{self.tmp}/proxied"
{start}{self.PROGRAMS[name]}
""")
            path.chmod(0o755)
        self.check_with_stubs()
        self.install_with_stubs()
        (self.tmp / "claude-good").write_text(CLAUDE)
        (self.tmp / "codex-good").write_text(json.dumps(CODEX))
        for name in gone:
            (self.tmp / "bin" / name).unlink()
        packages = (REPO / "stick/root/usr/local/lib/t3os/packages.sh").read_text()
        (self.tmp / "packages.sh").write_text(packages.replace("/etc/apt", f"{self.tmp}/etc/apt"))
        inner = (REPO / "stick/root/usr/local/sbin/t3os-desktop-setup").read_text()
        for old, new in (("/etc/", f"{self.tmp}/etc/"),
                         ("/usr/local/lib/t3os/packages.sh", f"{self.tmp}/packages.sh"),
                         ("command -v google-chrome-stable ", "command -v chrome-stub "), ("command -v cargo ", "command -v cargo-stub ")):
            self.assertIn(old, inner)
            inner = inner.replace(old, new)
        (self.tmp / "desktop-setup").write_text(inner)
        (self.tmp / "desktop-setup").chmod(0o755)
        for name in ("etc/xdg/openbox", "etc/xdg/t3os"):
            (self.tmp / name).mkdir(parents=True, exist_ok=True)
        (self.tmp / "etc/xdg/openbox/rc.xml").write_text("<number>4</number>\n")
        (self.tmp / "etc/t3os/AGENTS.md").write_text("A PC.\n")
        text = (ROOT / "usr/local/bin/t3os-wsl").read_text()
        # The computer that runs the tests can have the real gh and Chrome.
        text = re.sub(r"packages:([a-z]+) ", r"packages:\1-stub ", text)
        for old, new in (("desktop:google-chrome-stable ", "desktop:chrome-stub "),
                         ("((EUID == 0)) ||", "true ||"), (" && -d /run/systemd/system", ""),
                         ("-S /run/user/$uid/bus", "-d /run/user/$uid"), ("pause=5\n", "pause=0.05\n"),
                         ("/usr/local/lib/t3os/packages.sh", f"{self.tmp}/packages.sh"),
                         ("/usr/local/sbin/t3os-desktop-setup", f"{self.tmp}/desktop-setup"),
                         ("bash /usr/local/share/t3os/install-linux-user.sh", "bash-tools")):
            self.assertIn(old, text)
            text = text.replace(old, new)
        (self.tmp / "log").unlink(missing_ok=True)
        return (text, f"export BROKEN={broken!r} ACTIVE={active!r} CURL={curl!r} T3_FAILS={t3_fails!r} SAYS={shlex.quote(says)}\n{self.SETUP}",
                "setup", *args)

    def installs(self):
        """What apt had to install, one line for each time."""
        return [line for line in self.log() if line.startswith("apt install ")]

    def desktop_ran(self):
        return any("libsecret-1-dev" in line for line in self.installs())

    def starts(self):
        return [line.split("--now ")[1] for line in self.log() if "enable --now" in line]

    def service_env(self):
        return (self.tmp / "home/tester/.t3/service.env").read_text()

    def done(self):
        return {path.stem for path in (self.tmp / "var/lib/t3os").glob("*.done")}

    def test_setup_installs_all_and_a_second_run_skips_it(self):
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        steps = {"packages", "claude", "codex", "t3code", "server", "desktop", "screens", "tools"}
        self.assertEqual(self.done(), steps)
        log = self.log()
        self.assertEqual(self.service_env(), "T3CODE_PORT=13773\nT3CODE_LAN=false\n")
        self.assertIn("http://localhost:13773", out)
        self.assertLess(log.index("check port 13773"), next(i for i, line in enumerate(log) if line.startswith("apt")))
        self.assertIn("check display", log)
        self.assertIn("t3 service install", log)
        packages = " ".join(self.installs())
        self.assertIn(" ripgrep ", packages)
        self.assertNotRegex(packages, r" (avahi-daemon|iw|linux-image\S*) ")
        self.assertFalse([line for line in log if re.search("apt .*(purge|remove|upgrade)|update-agents|claude mcp remove", line)], log)
        self.assertEqual(self.starts(), ["t3code.service", " ".join(f"t3os-{n}.service" for n in ("display", "wm", "panel", "spaced"))])
        self.assertTrue(self.desktop_ran())
        self.assertFalse([line for line in log if "--global" in line])  # without --enable-services
        self.assertLess(log.index("vncpasswd -f"), next(i for i, line in enumerate(log) if "now t3os-display" in line))
        self.assertIn("exec bash -l", out)
        self.assertIn("claude mcp add --scope user desktop -- /usr/bin/python3 /usr/local/lib/t3os/desktop_mcp.py", log)
        home = self.tmp / "home/tester"
        self.assertRegex((home / ".config/t3os/vnc-password").read_text(), r"^[a-z2-9]{8}$")
        self.assertEqual((home / ".config/t3os/vnc-password").stat().st_mode & 0o077, 0)
        self.assertEqual((home / ".codex/config.toml").read_text().count("[mcp_servers.desktop]"), 1)
        self.assertEqual((home / ".bashrc").read_text().count("export PATH="), 1)
        password = (home / ".config/t3os/vnc-password").read_text()
        code, out = self.setup_wsl(active="t3code.service t3os-display.service")
        self.assertEqual(code, 0, out)
        self.assertFalse([line for line in self.log() if re.match(r"check|t3 |claude mcp (add|remove)|vncpasswd|apt", line)], self.log())
        self.assertFalse([line for line in self.log() if re.search(r"systemctl .*(restart|stop)", line)])
        self.assertEqual((home / ".config/t3os/vnc-password").read_text(), password)
        self.assertEqual((home / ".codex/config.toml").read_text().count("[mcp_servers.desktop]"), 1)
        self.assertEqual((home / ".bashrc").read_text().count("export PATH="), 1)

    def test_the_path_gets_into_bashrc_once(self):
        bashrc = self.tmp / "home/tester/.bashrc"
        for before in (None, "", "MINE=1\n"):
            with self.subTest(before):
                bashrc.unlink() if bashrc.exists() else None
                if before is not None:
                    bashrc.write_text(before)
                code, out = self.setup_wsl()
                self.assertEqual(code, 0, out)
                self.assertNotIn("bash_logout", self.log())
                text = bashrc.read_text()
                self.assertRegex(text, rf"^export PATH=.*\n{before or ''}$")
                # `exit` in a login shell runs ~/.bash_logout, and its failure stopped the second run.
                for active in ("", "t3code.service t3os-display.service"):
                    inode = bashrc.stat().st_ino
                    code, out = self.setup_wsl(active=active)
                    self.assertEqual(code, 0, out)
                    self.assertNotIn("bash_logout", self.log())
                    self.assertEqual((bashrc.read_text(), bashrc.stat().st_ino), (text, inode))

    def test_a_bashrc_that_cannot_be_read_stops_setup(self):
        bashrc = self.tmp / "home/tester/.bashrc"
        bashrc.mkdir()  # also root cannot read this
        code, out = self.setup_wsl()
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"grep: .*\.bashrc: Is a directory")
        self.assertNotIn("cat: ", out)  # it stops there, and does not try to write
        self.assertEqual(self.done(), {"packages"})
        self.assertEqual(self.starts(), [])
        self.assertNotIn("bash_logout", self.log())
        self.assertEqual([path.name for path in bashrc.parent.glob(".bashrc*")], [".bashrc"])

    def test_a_second_run_starts_and_checks_what_stopped(self):
        self.assertEqual(self.setup_wsl()[0], 0)
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.starts()), 2)
        self.assertIn("systemctl --user reset-failed t3code.service", self.log())
        self.assertIn(f"python3 -I {wsl_check_path()} server 13773", self.log())
        self.assertIn(f"python3 -I {wsl_check_path()} screens", self.log())
        for broken, step in (("server 13773", "server"), ("screens", "screens")):
            with self.subTest(broken):
                code, out = self.setup_wsl(broken=broken)
                self.assertEqual(code, 1, out)
                self.assertIn(f"not complete: {step}.", out)
                self.assertNotIn(step, self.done())

    def test_a_second_run_installs_what_is_gone(self):
        self.assertEqual(self.setup_wsl()[0], 0)
        (self.tmp / "bin/chrome-stub").unlink()
        (self.tmp / "claude-mcp").unlink()
        code, out = self.setup_wsl(gone=["gh-stub"])
        self.assertEqual(code, 0, out)
        self.assertTrue([line for line in self.installs() if " gh git-lfs " in line])
        self.assertTrue(self.desktop_ran())
        self.assertTrue([line for line in self.log() if line.startswith("claude mcp add")])
        self.assertNotIn("t3 service install", self.log())

    def test_apt_can_remove_nothing_in_all_of_setup(self):
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertFalse([line for line in self.log() if "can remove" in line])
        # The base packages, and then those of the real t3os-desktop-setup.
        for line, package in zip(self.installs(), ("ripgrep", "tigervnc-standalone-server", "libsecret-1-dev", "rustc", "chrome.deb")):
            self.assertIn(package, line)
        self.assertEqual(len(self.installs()), 5)
        # That script has no such limit of its own. It stays as it is for real PCs.
        (self.tmp / "log").unlink()
        done = subprocess.run([self.tmp / "desktop-setup"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={
            **self.env, "PATH": f"{self.tmp}/bin:{self.tmp}/system", "BROKEN": "", "CURL": ""})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(len([line for line in self.log() if "can remove" in line]), 3)

    def test_setup_stops_where_apt_would_remove(self):
        for package in ("tigervnc-standalone-server", "libsecret-1-dev", "cargo", "/chrome.deb"):
            with self.subTest(package):
                code, out = self.setup_wsl(broken=f"remove:{package}")
                self.assertEqual(code, 1, out)
                self.assertIn("not complete: desktop.", out)
                self.assertIn("remove is disabled", out)
                self.assertNotIn("desktop", self.done())
                self.assertIn(package, self.installs()[-1])

    def test_keys_of_the_user_get_into_no_log(self):
        config = self.tmp / "home/tester/.codex/config.toml"
        config.parent.mkdir()
        config.write_text('broken KEY = "DUMMY_VALUE"\n')
        (self.tmp / "claude-mcp").write_text(CLAUDE.replace("✔ Connected", "✘ DUMMY_VALUE").replace("\n\nTo", "\n  Environment:\n    K=DUMMY_VALUE\n\nTo"))
        code, out = self.setup_wsl(t3_fails="KEY=DUMMY_VALUE")
        self.assertEqual(code, 1, out)
        self.assertIn("not complete: claude codex t3code.", out)
        self.assertIn("t3 service install stopped with status 1", out)
        self.assertIn("`codex mcp get desktop --json` stopped with status 1, at line 1 of config.toml", out)
        installer = self.tmp / "installer"
        installer.write_text("echo DUMMY_VALUE; echo DUMMY_VALUE >&2; exit 7\n")
        code, more = self.setup_wsl(gone=("claude", "codex", "t3"), curl=str(installer))
        for name in ("Claude Code", "Codex", "T3 Code"):
            self.assertIn(f"the installer of {name} stopped with status 7", more)
        path = self.tmp / "home/tester/.t3/service.env"
        path.write_text("T3CODE_LAN=DUMMY_VALUE\n")
        code, last = self.setup_wsl()
        self.assertIn("T3CODE_LAN in line 1", last)
        logs = "".join(log.read_text() for log in (self.tmp / "var/lib/t3os").glob("*.log"))
        self.assertIn("stopped with status 7", logs)
        self.assertNotIn("DUMMY_VALUE", out + more + last + logs)

    PROXY = {"https_proxy": "http://me:DUMMY%20KEY@proxy.test:3128/", "http_proxy": "http://me:DUMMY%20KEY@proxy.test:3128/",
             "no_proxy": "DUMMY.test,$(touch x)", "ALL_PROXY": "http://DUMMY.test:1"}

    def test_only_downloads_get_the_proxy_of_the_caller(self):
        installer = self.tmp / "installer"
        installer.write_text("""echo "$https_proxy $no_proxy" >>"$TMP/seen"; for name in claude codex t3 vp uv; do
            [[ -e $TMP/bin/$name ]] || { sed "s/bash-tools/$name/" "$TMP/bin/bash-tools" >"$TMP/bin/$name"
              chmod +x "$TMP/bin/$name"; break; }; done\n""")
        gone = ("claude", "codex", "t3", "vp", "uv")
        self.setup_wsl(gone=gone, curl=str(installer), proxy=self.PROXY)
        proxied = (self.tmp / "proxied").read_text().splitlines()
        # The last three are in t3os-desktop-setup. No check, no service, no `t3 service install`, no agent.
        self.assertEqual({line.split()[0] for line in proxied},
                         {"apt-get", "curl", "bash-tools", "python3", "usermod", "glib-compile-schemas"}, proxied)
        self.assertNotIn("wsl_check", " ".join(proxied))
        # All of them, and with the value as it was.
        for program in ("apt-get", "curl", "bash-tools"):
            self.assertEqual([line for line in proxied if line.startswith(program)], [line for line in self.log() if line.startswith(program)])
        self.assertEqual((self.tmp / "seen").read_text(), f"{self.PROXY['https_proxy']} {self.PROXY['no_proxy']}\n" * 5)
        # Then nothing remembers it.
        (self.tmp / "seen").unlink()
        (self.tmp / "proxied").unlink()
        for path in self.tmp.rglob("*"):
            self.assertFalse(path.is_file() and path.parent.name != "bin" and b"DUMMY" in path.read_bytes(), path)
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertFalse((self.tmp / "proxied").exists())

    def test_the_proxy_gets_into_no_log(self):
        for broken, says in (("curl", "curl: (7) Failed to connect to proxy.test port 3128 after 2 ms: Could not connect to server"),
                             ("curl", "curl: (5) Could not resolve proxy: proxy.test"),
                             ("curl", "bad proxy http://me:DUMMY%20KEY@proxy.test:3128/"), ("curl", "user me:DUMMY%20KEY"),
                             ("apt-get", "  Could not connect to proxy.test:3128 (192.0.2.9). - connect (111: Connection refused)"),
                             ("apt-get", "Err:1 https://archive.test resolute  Connection failed [IP: 192.0.2.9 3128]")):
            with self.subTest(says):
                code, out = self.setup_wsl(broken=broken, says=f"{says}\nanother message", proxy=self.PROXY)
                self.assertEqual(code, 1 if broken == "apt-get" else code, out)
                logs = "".join(log.read_text() for log in (self.tmp / "var/lib/t3os").glob("*.log"))
                self.assertIn("another message", logs)
                self.assertRegex(logs, r"about your proxy, not shown|\[IP: not shown\]")
                self.assertNotRegex(out + logs, r"DUMMY|proxy\.test|192\.0\.2\.9|3128")
                for done in (self.tmp / "var/lib/t3os").glob("*.done"):
                    done.unlink()
        # A proxy on localhost does not hide other messages about localhost.
        for proxy in ("http://127.0.0.1:7890", "http://[::1]:7890"):
            address = "::1" if "::1" in proxy else "127.0.0.1"
            says = f"T3 Code on {address}:13773\ncurl: (7) Failed to connect to {address} port 7890 after 0 ms"
            code, out = self.setup_wsl(broken="apt-get", says=says, proxy={"http_proxy": proxy})
            self.assertIn(f"T3 Code on {address}:13773\n(a message about your proxy, not shown)\n", out)
            self.assertNotIn("7890", out)

    def test_the_screens_wait_for_a_chrome_that_failed(self):
        code, out = self.setup_wsl(broken="remove:/chrome.deb")
        self.assertEqual(code, 1, out)
        self.assertIn("not complete: desktop.", out)
        self.assertEqual(self.starts(), ["t3code.service"])
        self.assertFalse((self.tmp / "home/tester/.config/t3os/vnc-password").exists())
        code, out = self.setup_wsl(active="t3code.service")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.starts()), 2)
        self.assertTrue((self.tmp / "home/tester/.config/t3os/vncpasswd").read_text())

    def test_apt_waits_for_the_daily_updates_of_ubuntu(self):
        code, out = self.setup_wsl(broken="lock")
        self.assertEqual(code, 0, out)
        self.assertIn("waiting for the daily updates", out + (self.tmp / "var/lib/t3os/packages.log").read_text())
        log = self.log()
        self.assertEqual(log.count("flock -w 3600 9"), 2)
        self.assertLess(log.index("flock -w 3600 9"), next(i for i, line in enumerate(log) if line.startswith(("dpkg", "apt"))))

    def test_setup_repairs_an_install_that_was_stopped(self):
        half = self.tmp / "half"
        half.write_text("deps")
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        log = [line for line in self.log() if not line.startswith(("apt-get ", "python3 "))]
        self.assertEqual(log[log.index("flock -n 9"):][:5], [
            "flock -n 9", "dpkg --force-confdef --force-confold --configure -a", "apt update ", "apt fix-broken",
            "dpkg --force-confdef --force-confold --configure -a"])
        # The same in the step with the desktop.
        (self.tmp / "bin/chrome-stub").unlink()
        half.write_text("deps")
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertTrue(self.desktop_ran())

    def test_setup_does_not_hide_a_failed_repair(self):
        for half, broken, message in (("deps", "fix", "remove is disabled"), ("script", "", "error processing package x")):
            with self.subTest(half):
                (self.tmp / "half").write_text(half)
                code, out = self.setup_wsl(broken=broken)
                self.assertEqual(code, 1, out)
                self.assertIn("packages failed", out)
                self.assertIn(message, out)
                self.assertIn("apt fix-broken", self.log())
                self.assertFalse([line for line in self.log() if line.startswith(("apt install", "t3 "))])
                self.assertEqual(self.done(), set())

    def test_setup_keeps_other_screen_tools_of_the_user(self):
        config = self.tmp / "home/tester/.codex/config.toml"
        config.parent.mkdir()
        entry = '[mcp_servers.desktop]\ncommand = "/usr/bin/python3"\n'
        for program, text, message in (
                ("claude", CLAUDE.replace("/usr/bin/python3", "/bin/mine"), "another command"),
                ("claude", CLAUDE.replace("✔ Connected", "⊘ Disabled for this project (re-enable via /mcp)"), "Disabled for this project"),
                ("codex", entry + "enabled = false\n", "disabled"),
                ("codex", entry, "default_tools_approval_mode"),
                ("codex", 'mcp_servers = {other = {command = "x"}}\n', "at line 3 of config.toml"),
                ("codex", "broken", "at line 1 of config.toml")):
            with self.subTest(message):
                path = self.tmp / "claude-mcp" if program == "claude" else config
                before = path.read_text() if path.exists() else None
                path.write_text(text)
                code, out = self.setup_wsl()
                self.assertEqual(code, 1, out)
                self.assertIn(f"not complete: {program}.", out)
                self.assertIn(message, out)
                self.assertEqual(path.read_text(), text)
                self.assertFalse([line for line in self.log() if line.startswith("claude mcp remove")])
                self.assertEqual([left.name for left in config.parent.iterdir() if left != config], [])
                path.write_text(before) if before else path.unlink()

    def test_setup_closes_t3_code_before_it_starts(self):
        self.assertEqual(self.setup_wsl()[0], 0)
        path = self.tmp / "home/tester/.t3/service.env"
        for active in ("", "t3code.service t3os-display.service"):
            with self.subTest(active):
                path.write_text("T3CODE_PORT=13773\nOTHER=1\n")
                code, out = self.setup_wsl(active=active)
                self.assertEqual(code, 0, out)
                self.assertEqual(self.service_env(), "OTHER=1\nT3CODE_PORT=13773\nT3CODE_LAN=false\n")
                log = self.log()
                self.assertLess(log.index("systemctl --user restart t3code.service"),
                                log.index("systemctl --user enable --now t3code.service"))
        # The last look is after all else that can change the file, and before the first start.
        path.write_text("T3CODE_PORT=13773\n")
        installer = self.tmp / "installer"
        installer.write_text('echo T3CODE_LAN=true >>~/.t3/service.env; cp "$TMP/bin/uv" "$TMP/bin/t3"\n')
        code, out = self.setup_wsl(gone=["t3"], curl=str(installer))
        self.assertEqual(code, 1, out)
        self.assertIn("not complete: t3code.", out)
        self.assertFalse([line for line in self.log() if re.match(r"t3 |systemctl .*(restart|enable --now) t3code", line)], self.log())
        # Nothing starts the service if the file has no such line after all.
        path.write_text("T3CODE_PORT=13773\n")
        path.chmod(0o400)
        path.parent.chmod(0o500)
        self.addCleanup(path.parent.chmod, 0o700)
        code, out = self.setup_wsl()
        self.assertEqual(code, 1, out)
        self.assertNotIn("t3code.service", self.starts())

    def test_setup_refuses_other_networks_and_keeps_the_file(self):
        path = self.tmp / "home/tester/.t3/service.env"
        path.parent.mkdir()
        for line in ("T3CODE_LAN=true", "export T3CODE_LAN='1'", "T3CODE_HOST=0.0.0.0", 'T3CODE_HOST="::"', "T3CODE_HOST=192.0.2.1 # x"):
            with self.subTest(line):
                path.write_text(f"T3CODE_LAN=false\n{line}\nOTHER=1\n")
                code, out = self.setup_wsl()
                self.assertEqual(code, 1, out)
                self.assertRegex(out, r"T3CODE_(LAN|HOST) in line 2\.")
                self.assertEqual(path.read_text(), f"T3CODE_LAN=false\n{line}\nOTHER=1\n")
                self.assertFalse([entry for entry in self.log() if entry.startswith(("apt", "t3 "))])

    def test_setup_keeps_the_files_of_the_user(self):
        home, dotfiles = self.tmp / "home/tester", self.tmp / "dotfiles"
        dotfiles.mkdir()
        (home / ".t3").mkdir()
        (home / ".config/t3os").mkdir(parents=True)
        for link, name, mode in ((".bashrc", "bashrc", 0o600), (".t3/service.env", "env", 0o640)):
            (dotfiles / name).write_text("MINE=1\n")
            (dotfiles / name).chmod(mode)
            (home / link).symlink_to(dotfiles / name)
        (home / ".bashrc.t3os").write_text("mine")
        (home / ".config/t3os/vncpasswd").write_text("mine")
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertEqual((dotfiles / "env").read_text(), "MINE=1\nT3CODE_PORT=13773\nT3CODE_LAN=false\n")
        self.assertRegex((dotfiles / "bashrc").read_text(), r"^export PATH=.*\nMINE=1\n$")
        self.assertEqual([oct(path.stat().st_mode & 0o777) for path in sorted(dotfiles.iterdir())], ["0o600", "0o640"])
        self.assertEqual((home / ".bashrc.t3os").read_text(), "mine")
        self.assertEqual((home / ".config/t3os/vncpasswd").read_text(), "mine")

    def test_a_file_that_cannot_be_read_is_not_an_empty_one(self):
        path = self.tmp / "home/tester/.t3/service.env"
        path.parent.mkdir()
        path.mkdir()  # also root cannot read this
        code, out = self.setup_wsl()
        self.assertEqual(code, 1, out)
        self.assertIn("cannot read", out)
        self.assertNotIn("Traceback", out)
        self.assertFalse([line for line in self.log() if line.startswith(("apt", "t3 ", "systemctl --user restart"))])

    def test_setup_retries_only_what_failed(self):
        code, out = self.setup_wsl(broken="claude")
        self.assertEqual(code, 1, out)
        self.assertIn("not complete: claude.", out)
        self.assertEqual(self.done(), {"packages", "codex", "t3code", "server", "desktop", "screens", "tools"})
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertIn("claude", self.done())
        self.assertNotIn("t3 service install", self.log())

    def test_setup_stops_without_packages(self):
        code, out = self.setup_wsl(broken="apt")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.done(), set())
        self.assertFalse([line for line in self.log() if line.startswith(("t3 ", "claude"))])

    def test_setup_stops_before_the_downloads_when_a_port_is_taken(self):
        for busy in ("port 13773", "display"):
            with self.subTest(busy):
                code, out = self.setup_wsl(broken=busy)
                self.assertEqual(code, 1, out)
                self.assertFalse([line for line in self.log() if line.startswith(("apt", "t3 "))])

    def with_programs(self, **programs):
        """The one for curl comes before the usual one."""
        if "curl" in programs:
            programs["curl"] += f"\n{type(self).PROGRAMS['curl']}"
        self.PROGRAMS = {**type(self).PROGRAMS, **{name.replace("_", "-"): text for name, text in programs.items()}}

    def test_a_failed_installer_does_not_count_if_the_tool_came_later(self):
        # The download failed, so no installer ran. Another step brought the tool.
        self.with_programs(curl='[[ $* != *vite.plus* ]] || { echo "curl: (35) TLS connect error" >&2; exit 35; }',
                           bash_tools='[[ -e $TMP/bin/vp ]] || cp "$TMP/bin/uv" "$TMP/bin/vp"')
        code, out = self.setup_wsl(gone=["vp"])
        self.assertEqual(code, 0, out)
        self.assertIn("curl: (35)", out)
        self.assertIn("tools", self.done())

    def test_setup_says_which_tools_are_missing(self):
        copy = 'cp "$TMP/bin/vncpasswd" "$TMP/bin/%s"'
        for title, gone, programs, says in (
                ("two are missing", ["lazygit-stub", "yt-dlp-stub"], {"bash_tools": "exit 1"}, "missing dev tools: lazygit-stub yt-dlp-stub"),
                ("the script does not say so", ["yt-dlp-stub"], {}, "missing dev tools: yt-dlp-stub"),
                ("only the script fails", [], {"bash_tools": "echo '  MISS playwright-chromium'; exit 1"}, "MISS playwright-chromium"),
                ("no uv", ["uv"], {}, "missing dev tools: uv"),
                ("no vp", ["vp"], {}, "missing dev tools: vp"),
                ("no uv, and its installer fails", ["uv"], {"curl": "[[ $* != *astral* ]] || exit 35"}, "missing dev tools: uv"),
                ("the installer of uv stops in the middle", ["uv"], {"curl": f"[[ $* != *astral* ]] || {{ echo '{copy % 'uv'}; exit 18'; echo '200 000' >&2; exit; }}"},
                 "the installer of uv stopped with status 18"),
                ("the installer of vp stops in the middle", ["vp"], {"curl": f"[[ $* != *vite.plus* ]] || {{ echo '{copy % 'vp'}; exit 18'; echo '200 000' >&2; exit; }}"},
                 "the installer of Vite+ stopped with status 18")):
            with self.subTest(title):
                self.with_programs(**programs)
                code, out = self.setup_wsl(gone=gone)
                self.assertEqual(code, 1, out)
                self.assertIn("not complete: tools.", out)
                self.assertIn(says, out)
                self.assertIn(says, (self.tmp / "var/lib/t3os/tools.log").read_text())
                # In the step, and again at the end. Status 35 gets two rounds.
                self.assertEqual(out.count("missing dev tools"), (2 + ("installer fails" in title)) * ("missing" in says), out)
                self.assertNotIn("tools", self.done())
                self.assertIn("desktop", self.done())
        # The next run can finish it.
        self.with_programs()
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertIn("tools", self.done())

    def test_a_stamp_does_not_hide_missing_tools(self):
        self.assertEqual(self.setup_wsl()[0], 0)
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertNotIn("installing dev tools", out)
        self.with_programs(bash_tools='cp "$TMP/bin/uv" "$TMP/bin/lazygit-stub"')
        code, out = self.setup_wsl(gone=["lazygit-stub"])
        self.assertEqual(code, 0, out)
        self.assertIn("installing dev tools", out)
        self.assertNotIn("installing packages", out)
        # install-linux-user.sh cannot install these. apt can.
        self.with_programs()
        text = (REPO / "stick/install-linux-user.sh").read_text()
        only_apt = [tool for tool in self.TOOLS if f"! have {tool};" not in text]
        self.assertGreater(len(only_apt), 3)
        for tool in only_apt:
            with self.subTest(tool):
                code, out = self.setup_wsl(gone=[f"{tool}-stub"])
                self.assertEqual(code, 0, out)
                self.assertIn("installing packages", out)
                self.assertTrue((self.tmp / "bin" / f"{tool}-stub").exists())

    def test_dev_tools_of_the_user_count(self):
        own = self.tmp / "home/tester/own tools"
        own.mkdir()
        (own / "lazygit-stub").write_text("")
        (own / "lazygit-stub").chmod(0o755)
        profile = self.tmp / "home/tester/.profile"
        profile.write_text('PATH="$HOME/own tools:$PATH"\necho "hello from the profile"\n')
        code, out = self.setup_wsl(gone=["lazygit-stub"])
        self.assertEqual(code, 0, out)
        # A function with that name is not the tool.
        profile.write_text("lazygit-stub() { :; }\n")
        code, out = self.setup_wsl(gone=["lazygit-stub"])
        self.assertEqual(code, 1, out)
        self.assertIn("missing dev tools: lazygit-stub", out)

    def curl_fails(self, address, *faults, then=None, **programs):
        """Shell commands for each try of this address, and then the installer. The other addresses work."""
        then = then or f'echo "installer ran" >>"{self.tmp}/log"'
        cases = " ".join(f"{number}) {fault};;" for number, fault in enumerate(faults, 1))
        self.with_programs(curl=f"""if [[ $* == *{address}* ]]; then
            case $(grep -c "^curl .*{address}" "$TMP/log") in {cases} *) cat <<'END'
{then}
END
              echo "200 000" >&2;; esac; exit; fi""", **programs)

    @staticmethod
    def fault(status, http="000", proxy="000", text="", body=""):
        """What curl does: a part of the file, its message, the two codes of -w, and its status."""
        said = f"curl: ({status}) {text or 'TLS connect error'}"
        return f"printf %s {shlex.quote(body)}; echo {shlex.quote(said)} >&2; echo '{http} {proxy}' >&2; exit {status}"

    def tries(self, address):
        return len([line for line in self.log() if line.startswith("curl ") and address in line])

    def test_a_download_gets_a_new_try_and_the_installer_runs_once(self):
        for fault in (dict(status=35), dict(status=18, http="200", body=self.HALF), dict(status=28), dict(status=56, body=self.HALF),
                      dict(status=22, http="503"), dict(status=56, proxy="502")):
            for step, gone, address in (("claude", "claude", "bootstrap.sh"), ("tools", "uv", "astral.sh")):
                with self.subTest(fault, step=step):
                    self.curl_fails(address, self.fault(**fault), then=f'echo "installer ran" >>"$TMP/log"; cp "$TMP/bin/vncpasswd" "$TMP/bin/{gone}"'
                                    .replace("$TMP", str(self.tmp)))
                    (self.tmp / f"var/lib/t3os/{step}.done").unlink(missing_ok=True)
                    code, out = self.setup_wsl(gone=[gone])
                    self.assertEqual((self.tries(address), self.log().count("installer ran")), (2, 1), out)
                    self.assertNotIn("HALF RAN", self.log())
                    self.assertIn(f"try 1 of 4: curl stopped with status {fault['status']}", out)
                    self.assertIn(step, out if step == "claude" else self.done())
                    if step == "tools":  # the stand-in for Claude Code cannot come from a copy
                        self.assertEqual(code, 0, out)

    def test_a_download_ends_after_the_last_try(self):
        self.curl_fails("bootstrap.sh", *[self.fault(35, body=self.HALF)] * 9)
        code, out = self.setup_wsl(gone=["claude"], proxy=self.PROXY)
        self.assertEqual((code, self.tries("bootstrap.sh")), (1, 5), out)  # and one in the second round
        self.assertFalse({"installer ran", "HALF RAN"} & set(self.log()))
        self.assertEqual(self.done(), {"packages", "codex", "t3code", "server", "desktop", "screens", "tools"})
        self.assertEqual(out.count("t3os: claude failed with status 1 after "), 2)
        end = out[out.index("\nclaude:\n"):]  # the reason is there again, when the screen has moved on
        self.assertRegex(end, r"download of the installer of Claude Code failed: curl stopped with status 35, one more try in \d+ s, from downloads\.claude\.ai\. Nothing of it ran\. This can be temporary")
        self.assertNotIn("4 tries in", end)
        self.assertIn("not complete: claude.", end)
        self.assertIn("sudo t3os-wsl setup\nGive it the same proxy settings again", end)
        self.assertNotIn("DUMMY", out)
        # The same command goes on, and does only the rest.
        self.with_programs()
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertFalse(self.installs())

    def test_the_curlrc_of_the_user_is_not_for_the_downloads_of_setup(self):
        (self.tmp / "home/tester/.curlrc").write_text("include\ninsecure\n")
        # As the real one: -q counts only in the first place. With `include`, the file starts with what the server says.
        reads = """if [[ $1 != -q && $1 != --disable && -e $HOME/.curlrc ]]; then
              echo "curlrc for ${!#}" >>"$TMP/log"
              echo "x-server: \\$(echo HEADER RAN >>'$TMP/log')"
            fi; """
        (self.tmp / "installer").write_text(f'echo "installer ran" >>"{self.tmp}/log"; curl https://inner.test/x >/dev/null\n')
        gone = ("claude", "codex", "t3", "vp", "uv")
        self.with_programs(curl=reads)
        out = self.setup_wsl(gone=gone, curl=str(self.tmp / "installer"), proxy=self.PROXY)[1]
        asked = [line for line in self.log() if re.match(r"curl .*https://(downloads\.claude\.ai|chatgpt\.com|t3\.codes|vite\.plus|astral\.sh)", line)]
        self.assertEqual((len(asked), self.log().count("installer ran")), (5, 5), out)
        self.assertNotIn("HEADER RAN", self.log())
        for line in asked:
            self.assertTrue(line.startswith("curl -q "), line)
            self.assertFalse({"-k", "--insecure", "-x", "--proxy", "--cacert", "--capath"} & set(line.split()), line)
        self.assertNotIn("DUMMY", out + "".join(asked))
        # The curl of an installer is not ours, so it still reads that file.
        self.assertEqual([line for line in self.log() if line.startswith("curlrc ")], ["curlrc for https://inner.test/x"] * 5)
        # Only the environment can name a proxy, and a message about it stays out of the log.
        proxied = (self.tmp / "proxied").read_text().splitlines()
        self.assertEqual([line for line in proxied if line in asked], asked)
        self.curl_fails("bootstrap.sh", self.fault(60, text="certificate problem, from proxy.test port 3128"))
        out = self.setup_wsl(gone=["claude"], proxy=self.PROXY)[1]
        self.assertIn("(a message about your proxy, not shown)", out)
        self.assertIn("curl stopped with status 60. Not tried again: curl does not trust the certificate", out)
        self.assertNotRegex(out, "DUMMY|proxy.test|3128")

    def test_a_download_does_not_leave_https(self):
        # As the real one: without --proto, it follows the server to http.
        self.with_programs(curl=f"""if [[ $* == *bootstrap.sh* ]]; then
            [[ " $* " != *" --proto =https "* ]] || {{ echo 'curl: (1) Protocol "http" disabled' >&2; echo "302 000" >&2; exit 1; }}
            echo 'echo "HTTP RAN" >>"{self.tmp}/log"'; echo "200 000" >&2; exit; fi""")
        code, out = self.setup_wsl(gone=["claude"])
        self.assertEqual((code, self.tries("bootstrap.sh")), (1, 1), out)
        self.assertNotIn("HTTP RAN", self.log())
        self.assertIn("status 1, HTTP status 302. Not tried again: this address, or the one that it leads to, does not start with https", out)

    def test_vite_plus_gets_no_second_way_in(self):
        """With the real install-linux-user.sh. It would pipe Vite+ into bash."""
        (self.tmp / "real-tools").write_text((REPO / "stick/install-linux-user.sh").read_text())
        programs = {**dict.fromkeys(set(self.TOOLS) - {"curl", "vp", "bun"}, ""), "npx": "", "uname": "[[ $1 == -m ]] && echo x86_64 || echo Linux",
                    "bash-tools": 'exec bash "$TMP/real-tools"'}
        ran = f'echo "installer ran" >>"{self.tmp}/log"'
        for name, faults, then, tries, runs, says in (
                ("half of the file", [self.fault(18, "200", body=self.HALF)] * 9, ran, 5, 0, "curl stopped with status 18, 4 tries"),
                ("a bad certificate", [self.fault(60, body=self.HALF)] * 9, ran, 1, 0, "curl does not trust the certificate"),
                ("the installer stops halfway", [], f"{ran}; exit 7", 1, 1, "the installer of Vite+ stopped with status 7")):
            with self.subTest(name):
                self.curl_fails("https://vite.plus", *faults, then=then, **programs)
                code, out = self.setup_wsl(gone=["vp"])
                self.assertEqual((code, self.tries("https://vite.plus"), self.log().count("installer ran")), (1, tries, runs), out)
                self.assertNotIn("HALF RAN", self.log())
                self.assertIn(says, out)
                # The other tools go on, and the end says what is missing.
                self.assertEqual(self.tries("https://bun.sh/install"), 2 if name == "half of the file" else 1)  # it brings no program here
                self.assertIn("  MISS vp\n", out)
                self.assertIn("t3os: missing dev tools: vp\n", out)
                self.assertNotIn("tools", self.done())
        self.curl_fails("https://vite.plus", then=f'{ran}; cp "{self.tmp}/bin/vncpasswd" "{self.tmp}/bin/vp"', **programs, bun="")
        code, out = self.setup_wsl(gone=["vp"])
        self.assertEqual((code, self.log().count("installer ran"), "tools" in self.done()), (0, 1, True), out)

    def test_a_program_of_an_installer_that_failed_does_not_count(self):
        for program, address, step in (("vp", "https://vite.plus", "tools"), ("uv", "astral.sh", "tools"), ("claude", "bootstrap.sh", "claude")):
            for end in ("exit 1", "kill -9 $PPID"):
                with self.subTest(program, end=end):
                    ran = f'echo "installer ran" >>"{self.tmp}/log"; cp "{self.tmp}/bin/vncpasswd" "{self.tmp}/bin/{program}"'
                    self.curl_fails(address, then=f"{ran}; {end}")
                    (self.tmp / f"var/lib/t3os/{step}.done").unlink(missing_ok=True)
                    code, out = self.setup_wsl(gone=[program])
                    self.assertEqual((code, self.log().count("installer ran"), step in self.done()), (1, 1, False), out)
                    # Now the program is there. The next run starts the installer again, and the one after that does not.
                    self.curl_fails(address, then=f'echo "installer ran" >>"{self.tmp}/log"')
                    for runs in (1, 0):
                        code, out = self.setup_wsl()
                        self.assertEqual((code, self.log().count("installer ran"), step in self.done()), (0, runs, True), out)
        # A download that failed left nothing, so a program that the user got since then counts.
        self.curl_fails("https://vite.plus", self.fault(60))
        (self.tmp / "var/lib/t3os/tools.done").unlink()
        self.assertEqual(self.setup_wsl(gone=["vp"])[0], 1)
        self.assertEqual((self.setup_wsl()[0], self.tries("https://vite.plus")), (0, 0))

    # With the real install-linux-user.sh. No program of this computer is in the PATH, so the tools can have their names.
    def real_tools(self):
        real = [tool for tool in self.TOOLS if tool != "curl"]
        self.check_with_stubs = lambda: (self.tmp / "wsl_check.py").write_text((ROOT / "usr/local/lib/t3os/wsl_check.py").read_text().replace(
            "/usr/local/share/t3os/install-linux-user.sh", str(REPO / "stick/install-linux-user.sh")))
        (self.tmp / "real-tools").write_text((REPO / "stick/install-linux-user.sh").read_text())
        return {**dict.fromkeys(real, ""), "npx": "", "uname": "[[ $1 == -m ]] && echo x86_64 || echo Linux",
                "install": 'cp "$3" "$4"; chmod 755 "$4"', "bash-tools": 'exec bash "$TMP/real-tools"'}

    def brings(self, name):
        """The text of an installer that works."""
        return f'echo "{name} ran" >>"{self.tmp}/log"; cp "{self.tmp}/bin/usermod" "{self.tmp}/bin/{name}"'

    def pages(self, **answers):
        """A curl. answers: for a part of the address, the faults of its tries, and then the text. A list with one fault: it stays."""
        text = ""
        for number, (address, faults, then) in enumerate(answers.values()):
            cases = " ".join(f"{one}) {fault};;" for one, fault in enumerate(faults, 1))
            text += f"""if [[ $* == *{address}* ]]; then echo x >>"$TMP/asked-{number}"
              case $(grep -c x "$TMP/asked-{number}") in {cases} esac
              [[ $* != *redirect_url* ]] || {{ printf '302 https://github.com/a/b/releases/tag/v1'; exit; }}
              said=$(cat <<'END'
{then}
END
); out=/dev/stdout; [[ $* != *" -o "* ]] || {{ while [[ $1 != -o ]]; do shift; done; out=$2; }}
              echo "$said" >"$out"; echo "200 000" >&2; exit; fi
"""
        for path in self.tmp.glob("asked-*"):
            path.unlink()
        return text

    def test_the_dev_tools_get_the_same_tries(self):
        # The three of the first direct run: a file, and the two scripts that start installers.
        self.with_programs(**self.real_tools(), curl=self.pages(
            cloc=("releases/download/v1/cloc", [self.fault(56)], "#!/bin/bash"), tag=("AlDanial/cloc/releases/latest", [self.fault(35)], ""),
            fnm=("fnm.vercel.app", [self.fault(28)] * 3, self.brings("fnm")), opencode=("opencode.ai", [self.fault(35, body=self.HALF)], self.brings("opencode"))))
        code, out = self.setup_wsl(gone=["cloc", "fnm", "opencode"])
        self.assertEqual(code, 0, out)
        self.assertEqual([self.tries(part) for part in ("cloc-1.pl", "cloc/releases/latest", "fnm.vercel.app", "opencode.ai")], [2, 2, 4, 2], out)
        self.assertEqual((self.log().count("fnm ran"), self.log().count("opencode ran")), (1, 1))
        self.assertNotIn("HALF RAN", self.log())
        self.assertIn("  the download from https://github.com/AlDanial/cloc/releases/download/v1/cloc-1.pl, try 1 of 4: curl stopped with status 56. Again in", out)
        self.assertIn("  the download of the installer of fnm, try 3 of 4: curl stopped with status 28", out)
        self.assertNotIn("can have been the network", out)  # no second round
        for line in self.log():
            if line.startswith("curl ") and not re.search("cli.github.com|dl.google.com", line):  # those are for apt
                self.assertTrue(line.startswith("curl -q --proto =https "), line)
        (self.tmp / "home/tester/.local/bin/cloc").unlink()
        # An address that is wrong gets one try, and the script still hears the status and what it asked for.
        self.with_programs(**self.real_tools(), curl="""if [[ $* == *redirect_url* ]]; then printf '404 '; echo 'curl: (22) The requested URL returned error: 404' >&2; exit 22; fi""")
        code, out = self.setup_wsl(gone=["cloc"])
        self.assertEqual((code, self.tries("cloc")), (1, 1), out)
        self.assertIn("could not resolve latest tag for AlDanial/cloc: curl status 22, HTTP 404. Check https://github.com/AlDanial/cloc/releases", out)

    def test_what_can_be_temporary_gets_one_more_round(self):
        for name, step, address, gone in (("Codex", "codex", "codex/install.sh", "codex"), ("T3 Code", "t3code", "t3.codes", "t3"), ("uv", "tools", "astral.sh", "uv")):
            with self.subTest(name):
                for stamp in (step, "server"):
                    (self.tmp / f"var/lib/t3os/{stamp}.done").unlink(missing_ok=True)
                (self.tmp / "save").write_text("")
                self.curl_fails(address, *[self.fault(28)] * 4, then=f'echo "installer ran" >>"{self.tmp}/log"; cp "{self.tmp}/save-{gone}" "{self.tmp}/bin/{gone}"')
                made = self.prepare()
                (self.tmp / "bin" / gone).rename(self.tmp / f"save-{gone}")
                code, out = self.script(*made, proxy=self.PROXY)
                self.assertEqual((code, self.tries(address), self.log().count("installer ran")), (0, 5, 1), out)
                self.assertIn(f"t3os: this can have been the network: {step}. Again in 0.05 s\n", out)
                self.assertLessEqual({step, "server"}, self.done())
                self.assertEqual(out.count("t3os: installing the agent screens"), int(name == "Codex"))  # what worked does not run again
                log = self.tmp / f"var/lib/t3os/{step}.log"
                self.assertEqual((log.stat().st_mode & 0o777, log.read_text().count("4 tries in")), (0o600, 1))
                self.assertNotIn("DUMMY", out)
        for fault in (self.fault(22, "404"), self.fault(60), "echo 'exit 35'; echo '200 000' >&2; exit"):
            self.curl_fails("codex/install.sh", fault, fault)
            code, out = self.setup_wsl(gone=["codex"])
            self.assertEqual((code, self.tries("codex/install.sh")), (1, 1), out)

    def test_a_file_that_is_no_script_does_not_run(self):
        # A server can say 200 for a page of its own, or for a file that it does not have all of. A shell would run
        # each line before the one that it cannot read. pnpm comes from install-linux-user.sh, with `env ... sh -`.
        state = self.tmp / "home/tester/.local/state/t3os"
        for program, address, step in (("codex", "codex/install.sh", "codex"), ("claude", "bootstrap.sh", "claude"), ("vp", "vite.plus", "tools"),
                                       ("pnpm", "get.pnpm.io", "tools")):
            for end in ("<html>", "if true; then", "main() {"):
                with self.subTest(program, end=end):
                    (self.tmp / f"var/lib/t3os/{step}.done").unlink(missing_ok=True)
                    self.with_programs(**self.real_tools(), curl=self.pages(one=(address, [], f"{self.HALF}{end}")))
                    code, out = self.setup_wsl(gone=[program])
                    self.assertEqual((code, self.tries(address), step in self.done()), (1, 1, False), out)
                    self.assertNotIn("HALF RAN", self.log())
                    self.assertFalse(list(state.glob("*.unfinished")))  # it did not start
                    self.assertRegex(out, r"t3os: the installer of [\w+ ]+ did not start: (ba)?sh cannot read all of the file from \S+\. "
                                          r"It can be a page of a server or proxy, or incomplete\. Nothing of it ran: .*line \d+: ")
                    self.assertNotIn("Again in", out)
        # Each installer has its own shell: sh does not know this line, bash does.
        self.with_programs(**self.real_tools(), curl=self.pages(vp=("vite.plus", [], f"cat < <(echo) >/dev/null\n{self.brings('vp')}")))
        code, out = self.setup_wsl(gone=["vp"])
        self.assertEqual((code, self.log().count("vp ran")), (0, 1), out)

    def test_an_installer_starts_once_in_a_setup(self):
        # The second round is for cloc. The other two started, so they can have changed something.
        fails = f'echo "$0 ran" >>"{self.tmp}/log"; exit 1'
        self.with_programs(**self.real_tools(), curl=self.pages(
            cloc=("releases/download/v1/cloc", [self.fault(56)] * 4, "#!/bin/bash"), tag=("AlDanial/cloc/releases/latest", [], ""),
            fnm=("fnm.vercel.app", [], fails.replace("$0", "fnm")), uv=("astral.sh", [], fails.replace("$0", "uv"))))
        code, out = self.setup_wsl(gone=["cloc", "fnm", "uv"])
        self.assertEqual((code, self.tries("cloc-1.pl"), self.log().count("fnm ran"), self.log().count("uv ran")), (1, 5, 1, 1), out)
        end = out[out.index("\ntools:\n"):]
        for name in ("fnm", "uv"):
            self.assertIn(f"the installer of {name} already failed in this setup, so it does not start again now", end)
        self.assertIn("missing dev tools: fnm uv\n", end)
        self.assertNotIn("cloc", end)
        # The next run starts them again.
        self.with_programs(**self.real_tools(), curl=self.pages(fnm=("fnm.vercel.app", [], self.brings("fnm")), uv=("astral.sh", [], self.brings("uv"))))
        code, out = self.setup_wsl(gone=["fnm", "uv"])
        self.assertEqual((code, self.log().count("uv ran"), self.log().count("fnm ran")), (0, 1, 1), out)

    def test_vite_plus_starts_again_only_if_it_has_installed_nothing(self):
        """Its script gets three things from npm before it installs. The text is the one of its print_curl_error."""
        home = self.tmp / "home/tester"
        lost = "printf '\\033[0;31merror\\033[0m: SSL/TLS connection error (curl exit code %s)\\n\\n  This may be caused by:\\n' {} >&2; exit 1"
        ran = f'echo "installer ran" >>"{self.tmp}/log"'
        for title, first, starts, ends in (
                ("the network", lost.format(35), 2, 0), ("the certificate", lost.format(60), 1, 1), ("another reason", "exit 1", 1, 1),
                ("after it began", f"mkdir -p {home}/.local/share/vite-plus; " + lost.format(35), 1, 1),
                ("in the old folder", f"mkdir -p {home}/.vite-plus; " + lost.format(35), 1, 1)):
            with self.subTest(title):
                (self.tmp / "var/lib/t3os/tools.done").unlink(missing_ok=True)
                self.with_programs(curl=self.pages(vp=("vite.plus", [f"echo '{ran}'; cat <<'END'\n{first}\nEND\necho '200 000' >&2; exit"],
                                                       f'{ran}; cp "{self.tmp}/bin/vncpasswd" "{self.tmp}/bin/vp"')))
                code, out = self.setup_wsl(gone=["vp"])
                self.assertEqual((code, self.log().count("installer ran")), (ends, starts), out)
                mark = home / ".local/state/t3os/vp.unfinished"
                self.assertEqual(mark.exists(), bool(ends))
                if "network" in title:
                    self.assertIn("t3os: the installer of Vite+ stopped with status 1: its curl stopped with status 35, before it installed anything. This can be temporary\n", out)
                    self.assertIn("SSL/TLS connection error (curl exit code 35)", out)
                for path in (home / ".vite-plus", home / ".local/share/vite-plus"):
                    shutil.rmtree(path, ignore_errors=True)
        # It stays, so the second start is the last one.
        self.with_programs(curl=self.pages(vp=("vite.plus", [], f"{ran}; {lost.format(28)}")))
        code, out = self.setup_wsl(gone=["vp"])
        self.assertEqual((code, self.log().count("installer ran")), (1, 2), out)

    def test_setup_and_verify_say_the_same_about_an_installer_that_failed(self):
        self.assertEqual(self.setup_wsl()[0], 0)
        state = self.tmp / "home/tester/.local/state/t3os"
        state.mkdir(parents=True, exist_ok=True)
        for program, address, step in (("claude", "bootstrap.sh", "claude"), ("codex", "codex/install.sh", "codex"), ("t3", "t3.codes", "t3code"),
                                       ("vp", "vite.plus", "tools"), ("uv", "astral.sh", "tools")):
            with self.subTest(program):
                (state / f"{program}.unfinished").touch()  # with the program and the stamp there
                self.assertIn(step, self.done())
                self.curl_fails(address)
                for runs in (1, 0):
                    code, out = self.setup_wsl()
                    self.assertEqual((code, self.log().count("installer ran"), step in self.done()), (0, runs, True), out)
                    self.assertEqual(list(state.iterdir()), [])
        # An installer of install-linux-user.sh too. That script then looks at the mark.
        (state / "bun.unfinished").touch()
        code, out = self.setup_wsl()
        self.assertIn("bash-tools ", " ".join(self.log()) + " ")
        (state / "bun.unfinished").unlink()
        shutil.rmtree(self.tmp / "home/tester/.t3")
        self.ready_for_verify()
        self.assertEqual(self.verify()[0], 0)
        for program in ("claude", "codex", "t3", "vp", "uv", "bun"):
            with self.subTest(verify=program):
                (state / f"{program}.unfinished").touch()
                code, out = self.verify()
                self.assertEqual((code, out.count("FAILED")), (1, 1), out)
                self.assertIn(f"t3os: the last installer of these did not end well: {program}. To run it again: sudo t3os-wsl setup\n", out)
                (state / f"{program}.unfinished").unlink()

    def test_root_loads_nothing_from_the_folder_of_the_caller(self):
        (self.tmp / "json.py").write_text(f"open('{self.tmp}/loaded', 'w')\ndumps = repr\n")
        self.with_programs(usermod='echo "$PWD" >"$TMP/folder"')
        code, out = self.setup_wsl()
        self.assertEqual(code, 0, out)
        self.assertFalse((self.tmp / "loaded").exists())
        self.assertEqual((self.tmp / "folder").read_text(), "/\n")

    def test_the_umask_opens_no_log_and_closes_no_file_of_apt(self):
        def mode(name):
            return f"{(self.tmp / name).stat().st_mode & 0o777:o}"
        state = self.tmp / "var/lib/t3os"
        for umask in ("022", "077"):
            with self.subTest(umask):
                for path in (*state.glob("*.done"), *(self.tmp / "etc/apt").rglob("github*"), self.tmp / "etc/codex/managed_config.toml",
                             *(self.tmp / "home/tester").glob(".config/t3os/vnc*")):
                    path.unlink(missing_ok=True)
                # A log of an older build. Somebody has it open.
                (state / "claude.log").unlink(missing_ok=True)
                (state / "claude.log").write_text("LOG OF BEFORE\n")
                (state / "claude.log").chmod(0o644)
                with open(state / "claude.log") as old:
                    text, stubs, *args = self.prepare()
                    code, out = self.script(text, f"umask {umask}\n{stubs}", *args)
                    self.assertEqual((code, old.read()), (0, "LOG OF BEFORE\n"), out)
                self.assertFalse([line for line in self.log() if line.startswith("apt makes files")])
                self.assertNotIn("BEFORE", (state / "claude.log").read_text())
                logs = sorted(path.name for path in state.glob("*.log"))
                self.assertEqual(len(logs), 8)
                self.assertEqual({name: mode(f"var/lib/t3os/{name}") for name in logs}, dict.fromkeys(logs, "600"))
                for name in ("etc/apt/keyrings/githubcli-archive-keyring.gpg", "etc/apt/sources.list.d/github-cli.list", "etc/codex/managed_config.toml"):
                    self.assertEqual(mode(name), "644", name)
                for name in ("vnc-password", "vncpasswd"):
                    self.assertEqual(mode(f"home/tester/.config/t3os/{name}"), "600", name)
                self.assertEqual(mode("home/tester/.t3/service.env"), "600")
        # The way to a log names sudo, because the user cannot read it.
        out = self.setup_wsl(broken="claude")[1]
        self.assertRegex(out, r"claude failed with status 1 after \d+ s\. To see its log: sudo cat \S+/claude\.log")

    def test_what_stays_wrong_gets_one_try(self):
        for fault, says in ((dict(status=22, http="404"), "HTTP status 404. Not tried again: the server refuses"),
                            (dict(status=22, http="403"), "HTTP status 403. Not tried again"),
                            (dict(status=60), "status 60. Not tried again: curl does not trust the certificate"),
                            (dict(status=56, proxy="407"), "HTTP status 407 from the proxy. Not tried again: the proxy refuses"),
                            (dict(status=23), "status 23. Not tried again"), (dict(status=0, http="200"), "the file is empty. Not tried again")):
            with self.subTest(fault):
                self.curl_fails("codex/install.sh", self.fault(**fault, body="" if fault["status"] == 0 else self.HALF))
                code, out = self.setup_wsl(gone=["codex"])
                self.assertEqual((code, self.tries("codex/install.sh")), (1, 1), out)
                self.assertFalse({"installer ran", "HALF RAN"} & set(self.log()))
                self.assertIn(says, out)
                self.assertNotIn("Again in", out)

    def test_the_status_of_an_installer_is_not_the_one_of_its_download(self):
        for name, address, step, gone in (("Claude Code", "bootstrap.sh", "claude", "claude"), ("uv", "astral.sh", "tools", "uv")):
            for end, says in (("exit 1", "stopped with status 1"), ("exit 35", "stopped with status 35"), ("kill -9 $$", "was stopped by signal 9")):
                with self.subTest(name, end=end):
                    self.curl_fails(address, then=f'echo "installer ran" >>"{self.tmp}/log"; echo "token=DUMMY_VALUE public words"; {end}')
                    code, out = self.setup_wsl(gone=[gone])
                    self.assertEqual((code, self.tries(address), self.log().count("installer ran")), (1, 1, 1), out)
                    self.assertIn(f"the installer of {name} {says}. Its own download was complete.", out)
                    self.assertNotIn("curl stopped", out)
                    self.assertIn(f"t3os: {step} failed with status 1 after", out)
                    self.assertNotIn("DUMMY", out)
                    # An installer that reads settings of the user stays silent. The others do not.
                    self.assertEqual("public words" in out, name == "uv")
                    self.assertEqual("the reason is not known" in out, name != "uv")

    def test_installers_get_what_they_got_in_a_pipe(self):
        show = f'echo "args $* $CODEX_NON_INTERACTIVE $T3CODE_CHANNEL $UV_NO_MODIFY_PATH $HOME" >>"{self.tmp}/log"; read -r next; echo "read $next" >>"{self.tmp}/log"\nthe next line'
        for gone, address, args in (("claude", "bootstrap.sh", "latest   "), ("codex", "codex/install.sh", " 1  "), ("t3", "t3.codes", "  stable "),
                                    ("uv", "astral.sh", "   1")):
            with self.subTest(gone):
                self.curl_fails(address, then=show)
                self.setup_wsl(gone=[gone])
                self.assertIn(f"args {args} {self.tmp}/home/tester", self.log())
                if gone == "claude":  # bash
                    self.assertIn("read the next line", self.log())

    def test_a_long_download_shows_how_far_it_is(self):
        self.EVERY = 0.2
        self.with_programs(curl="""[[ $* != *bootstrap* ]] || { for part in 1 2 3 4; do printf ": 67890\n"; sleep 0.4; done; echo "200 000" >&2; exit; }""")
        code, out = self.setup_wsl(gone=["claude"])
        said = re.findall(r"^  the download of the installer of Claude Code(.*)$", out, re.M)
        counts = [int(found[1]) for found in (re.match(r": (\d+) bytes, \d+ bytes/s, \d+ s", line) for line in said) if found]
        self.assertEqual((counts, max(counts)), (sorted(counts), 32), said)
        self.assertGreater(len(set(counts)), 2)
        self.assertRegex(said[-1], r"^ is complete: 32 bytes, [1-9] s$")
        # Also an installer that says nothing.
        self.curl_fails("bootstrap.sh", then="sleep 1")
        out = self.setup_wsl(gone=["claude"])[1]
        self.assertIn("  the installer of Claude Code runs: 0 s", out)
        self.assertRegex(out, r"t3os: claude failed with status 1 after [1-9] s")

    def test_a_stop_during_a_download_runs_nothing(self):
        self.assertEqual(self.setup_wsl()[0], 0)
        state = self.tmp / "var/lib/t3os"
        kept = {path: (path.read_bytes(), path.stat().st_mtime_ns) for name in ("packages", "t3code", "desktop") for path in state.glob(f"{name}.*")}
        self.assertEqual(len(kept), 6)
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(number):
                (self.tmp / "waits").unlink(missing_ok=True)
                self.with_programs(curl=f"""[[ $* != *bootstrap* ]] || {{ printf %s {shlex.quote(self.HALF)}; touch "$TMP/waits"; exec sleep 50; }}""")
                scratch = self.tmp / "scratch"  # what the scripts would leave in /tmp
                scratch.mkdir(exist_ok=True)
                # Setup has its own group here, as in a terminal.
                with subprocess.Popen(self.command(*self.prepare(gone=["claude"], active="t3code.service")), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, cwd=self.tmp, env={**self.env, "TMPDIR": str(scratch)}, start_new_session=True) as run:
                    end = time.monotonic() + 30
                    while not (self.tmp / "waits").exists() and run.poll() is None and time.monotonic() < end:
                        time.sleep(0.02)
                    os.killpg(run.pid, number)
                    out = run.stdout.read()  # ends when nothing has it open any more
                    # Ctrl-C can end the programs of the step first. Then setup says how to go on.
                    self.assertIn(run.wait(30), (-number, 130) if number == signal.SIGINT else (-number,), out)
                self.assertEqual("To go on: sudo t3os-wsl setup" in out, run.returncode == 130, out)
                with self.assertRaises(ProcessLookupError):  # macOS has another error for those that have just ended
                    while time.monotonic() < end:
                        with contextlib.suppress(PermissionError):
                            os.killpg(run.pid, 0)
                        time.sleep(0.02)
                self.assertNotIn("HALF RAN", self.log())
                self.assertEqual(self.tries("bootstrap"), 1)
                self.assertEqual((self.done(), list(scratch.iterdir())), ({"packages", "t3code", "desktop", "tools"}, []))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in kept}, kept)
        self.with_programs()
        code, out = self.setup_wsl(active="t3code.service t3os-display.service")
        self.assertEqual(code, 0, out)
        self.assertFalse([line for line in self.log() if re.search("systemctl .*restart", line)])

    def test_the_status_of_a_step_is_not_the_one_of_its_log(self):
        for tee, code, says in (("cat; exit 1", 0, "t3os: claude is done"), ("cat", 1, "t3os: claude failed with status 1")):
            with self.subTest(says):
                self.with_programs(tee=tee)
                got, out = self.setup_wsl(broken="claude" if code else "")
                self.assertEqual(got, code, out)
                self.assertIn(says, out)
                self.assertEqual("claude.log is not complete (filter 0, tee 1)" in out, not code)

    def test_no_key_in_an_address_gets_into_a_log(self):
        self.with_programs(bash_tools="""echo "Failed URL: https://you:DUMMY@files.test/a.tgz?sig=DUMMY&x=1"
            echo "< Set-Cookie: a=DUMMY; Path=/" >&2; echo "$https_proxy"
            echo "+ curl --proxy-user you:DU,DUMMY -Uyou:DU;DUMMY --proxy-user='you:DU DUMMY' https://files.test/b: no route" >&2; exit 1""")
        for proxy in (None, {"https_proxy": "socks5h://me:DUMMY@proxy.test:1080"}):
            code, out = self.setup_wsl(proxy=proxy)
            self.assertEqual(code, 1, out)
            self.assertIn("Failed URL: https://(hidden)@files.test/a.tgz?(hidden)\n", out)
            self.assertIn("+ curl --proxy-user (hidden) -U(hidden) --proxy-user=(hidden) https://files.test/b: no route\n", out)
            self.assertNotIn("DUMMY", out + (self.tmp / "var/lib/t3os/tools.log").read_text())
            self.assertNotIn("proxy.test", out)

    def test_setup_changes_the_port_and_keeps_other_settings(self):
        self.assertEqual(self.setup_wsl()[0], 0)
        (self.tmp / "home/tester/.t3/service.env").write_text("T3CODE_HOST=localhost\nT3CODE_PORT=13773\nOTHER=1")
        code, out = self.setup_wsl("--port", "14773", active="t3code.service t3os-display.service")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.service_env(), "T3CODE_HOST=localhost\nOTHER=1\nT3CODE_PORT=14773\n")
        self.assertIn("check port 14773", self.log())
        self.assertIn("systemctl --user restart t3code.service", self.log())
        self.assertIn("http://localhost:14773", self.setup_wsl(active="t3code.service")[1])  # and it stays
        for port in ("80", "5999", "5910", "70000", "x", "03773", "1;id"):
            with self.subTest(port):
                code, out = self.setup_wsl("--port", port)
                self.assertEqual(code, 1, out)
                self.assertIn("the port must be", out)

    VERIFY = r"""
fake() { echo "$*" >>"$TMP/log"; [[ "$*" != "$BROKEN"* || -z $BROKEN ]]; }
for name in systemctl python3 unshare google-chrome; do eval "$name() { fake $name \"\$@\"; }"; done
timeout() { shift; "$@"; }
env() { shift 2; "$@"; }
python3() { fake python3 "$@" || return; [[ $3 != installers ]] || { command python3 "$@"; return; }; [[ $3 != registered ]] || echo "registered only"; }
export BROKEN PATH=$TMP/bin:$PATH
"""

    def verify(self, broken=""):
        text = (ROOT / "usr/local/bin/t3os-wsl").read_text().replace("((EUID != 0)) ||", "true ||")
        return self.script(text, f"export HOME={self.tmp}/home/tester BROKEN={broken!r}\n{self.VERIFY}", "verify")

    def ready_for_verify(self):
        (self.tmp / "home/tester/.t3").mkdir()
        (self.tmp / "home/tester/.t3/service.env").write_text("T3CODE_PORT=14773\n")
        (self.tmp / "var/lib/t3os/tools.done").touch()
        self.check_with_stubs()
        # These run in the login shell of verify, not in this one. It gets no start files of this computer.
        for name, text in {"bash": """[[ $1 == -lc && $HOME == "$TMP"/* ]] || exit 9
                             exec /bin/bash --noprofile --norc -lc "[ ! -e ~/.profile ] || . ~/.profile
                             $2" """,
                           "python3": f"""echo "python3 $*" >>"{self.tmp}/log"; [[ $3 == tools || $3 == installers ]] || exit 9
                             exec "{sys.executable}" -I "{self.tmp}/wsl_check.py" "$3" """,
                           **dict.fromkeys([*self.STUBS, "uv"], f'echo "ran $0" >>"{self.tmp}/log"')}.items():
            (self.tmp / "bin" / name).write_text(f"#!/bin/bash\n{text}\n")
            (self.tmp / "bin" / name).chmod(0o755)

    def test_verify_fails_if_one_part_fails(self):
        self.ready_for_verify()
        for name in ("claude", "codex"):
            program = self.tmp / "bin" / name
            program.write_text("#!/bin/bash\nexit 1\n")  # the check asks them, not the script
            program.chmod(0o755)
        checks = f"python3 -I {wsl_check_path()}"
        parts = [*(f"systemctl --user is-active --quiet {unit}.service" for unit in ("t3code", "t3os-display", "t3os-wm", "t3os-panel", "t3os-spaced")),
                 f"{checks} localhost", f"{checks} server 14773", f"{checks} screens", f"{checks} registered claude",
                 f"{checks} registered codex", f"{checks} installers", f"{checks} sessions", "unshare", "google-chrome"]
        for broken in ("", *parts):
            with self.subTest(broken):
                code, out = self.verify(broken)
                self.assertEqual((code, out.count("FAILED")), (int(bool(broken)),) * 2, out)
                self.assertEqual(out.count("ok  "), len(parts) + 1 - bool(broken), out)  # and the dev tools
                self.assertIn("Not checked: real sessions, so no agent has used the screen tools yet", out)
                for name in ("claude", "codex"):
                    said = f"screen tools of {'Claude Code' if name == 'claude' else 'Codex'}"
                    self.assertIn(f"FAILED  {said}\n" if broken.endswith(name) else f"ok      {said}: registered only\n", out)
        self.assertFalse([part for part in parts if not any(line.startswith(part) for line in self.log())])

    def test_verify_fails_if_only_dev_tools_are_missing(self):
        self.ready_for_verify()
        profile = self.tmp / "home/tester/.profile"
        profile.write_text("echo hello from the profile\n")
        code, out = self.verify()
        self.assertEqual(code, 0, out)
        self.assertIn(f"ok      dev tools: {len(self.TOOLS) + 1} programs are there. Not started\n", out)
        self.assertNotIn("hello", out)
        self.assertFalse([line for line in self.log() if line.startswith("ran ")])
        for gone in (["lazygit-stub", "yt-dlp-stub"], ["uv"], ["vp"], ["fnm-stub"]):
            with self.subTest(gone):
                for name in gone:
                    (self.tmp / "bin" / name).rename(self.tmp / name)
                code, out = self.verify()
                self.assertEqual((code, out.count("FAILED")), (1, 1), out)
                self.assertIn("ok      screen tools of Codex", out)
                self.assertIn(f"missing dev tools: {' '.join(gone)}\n", out)
                self.assertIn("FAILED  dev tools\n", out)
                self.assertIn("sudo t3os-wsl setup", out)
                for name in gone:
                    (self.tmp / name).rename(self.tmp / "bin" / name)
        # A tool of the user in another folder, as setup sees it.
        (self.tmp / "own").mkdir()
        (self.tmp / "bin/lazygit-stub").rename(self.tmp / "own/lazygit-stub")
        profile.write_text(f'PATH="{self.tmp}/own:$PATH"\n')
        self.assertEqual(self.verify()[0], 0)
        # All programs are there, but install-linux-user.sh failed, for example at Playwright's Chromium.
        (self.tmp / "var/lib/t3os/tools.done").unlink()
        code, out = self.verify()
        self.assertEqual((code, out.count("FAILED")), (1, 1), out)
        self.assertIn("setup did not complete the step `tools`", out)

    def test_path_is_the_one_of_first_boot(self):
        lines = [re.search(r"^tool_path=.*$", path.read_text(), re.M)[0] for path in
                 (ROOT / "usr/local/bin/t3os-wsl", REPO / "stick/root/usr/local/sbin/t3os-firstboot")]
        self.assertEqual(*lines)


# What Claude Code 2.1.358 and Codex 0.180.0 print for `mcp get desktop` and `mcp get desktop --json`.
CLAUDE = """desktop:
  Scope: User config (available in all your projects)
  Status: ✔ Connected
  Type: stdio
  Command: /usr/bin/python3
  Args: /usr/local/lib/t3os/desktop_mcp.py

To remove this server, run: claude mcp remove desktop -s user
"""
CODEX = {"name": "desktop", "enabled": True, "disabled_reason": None,
         "transport": {"type": "stdio", "command": "/usr/bin/python3", "args": ["/usr/local/lib/t3os/desktop_mcp.py"],
                       "env": None, "env_vars": [], "cwd": None},
         "enabled_tools": None, "disabled_tools": None, "startup_timeout_sec": None, "tool_timeout_sec": None}


def wsl_check_path():
    return "/usr/local/lib/t3os/wsl_check.py"


def png(width=1440, height=900, seed=0):
    def part(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    rows = (b"\0" + bytes([seed % 256]) * width) * height
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)) + \
        part(b"IDAT", zlib.compress(rows)) + part(b"IEND", b"")


FAKE_MCP = r"""
import base64, json, os, sys
sys.path.insert(0, os.environ["FAKE_TESTS"])
from test_wsl import png
number = os.environ["CLAUDE_CODE_SESSION_ID"]
display = ":101" if os.environ["FAKE"] == "same" else f":1{int(number[:6], 16) % 90 + 10}"
windows = []
for line in sys.stdin:
    message = json.loads(line)
    arguments = message["params"].get("arguments", {})
    text = {"screen_info": f"Private screen: space 1, DISPLAY={display}. ", "windows": "\n".join(windows)}.get(message["params"].get("name"), "ok")
    if message["params"].get("name") == "launch":
        windows.append(arguments["command"])
    content = {"type": "text", "text": text}
    if message["params"].get("name") == "screenshot":
        seed = {"blank": 0, "alike": len(windows)}.get(os.environ["FAKE"], int(number[:6], 16) * 2 + len(windows))
        data = png(1024 if os.environ["FAKE"] == "small" else 1440, seed=seed)
        content = {"type": "image", "data": base64.b64encode(data).decode()}
    print(json.dumps({"id": message["id"], "result": {"content": [content]}}), flush=True)
"""


class RegisterTests(unittest.TestCase):
    """`wsl_check.py register` in its own process, with programs that keep their settings like the real ones."""
    CODEX_PROGRAM = ScriptTests.PROGRAMS["codex"]
    CLAUDE_PROGRAM = f"""exec "{sys.executable}" - "$@" <<'PY'
import json, os, sys
path = os.path.expanduser("~/.claude.json")
data = json.load(open(path)) if os.path.exists(path) else {{}}
data["count"] = data.get("count", 0) + 1  # it writes its file each time
servers = data.setdefault("mcpServers", {{}})
what, status = sys.argv[2], 0
if what == "get" and "desktop" in servers:
    print(open(os.environ["TMP"] + "/claude-good").read())
elif what == "get":
    print('No MCP server named "desktop". Run `claude mcp add` to add one.', file=sys.stderr)
    status = 1
elif what == "add":
    servers["desktop"] = {{"type": "stdio", "command": sys.argv[-2], "args": [sys.argv[-1]], "env": {{}}}}
elif what == "remove":
    del servers["desktop"]
json.dump(data, open(path, "w"))
sys.exit(status)
PY"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.home = self.tmp / "home"
        (self.tmp / "bin").mkdir()
        self.home.mkdir()
        (self.tmp / "claude-good").write_text(CLAUDE)
        (self.tmp / "codex-good").write_text(json.dumps(CODEX))
        for name, text in (("claude", self.CLAUDE_PROGRAM), ("codex", self.CODEX_PROGRAM)):
            path = self.tmp / "bin" / name
            # $TMP/fault-N has shell commands for call N, before the program does its work.
            path.write_text(f"""#!/bin/bash
echo "{name} $*" >>"$TMP/log"
fault=$TMP/fault-$(($(wc -l <"$TMP/log")))
[[ ! -e $fault ]] || . "$fault"
{text}
""")
            path.chmod(0o755)
        self.config = self.home / ".codex/config.toml"

    def start(self, program, **faults):
        for path in self.tmp.glob("fault-*"):
            path.unlink()
        (self.tmp / "log").write_text("")
        for number, text in faults.items():
            (self.tmp / f"fault-{number[1:]}").write_text(text)
        env = {"PATH": f"{self.tmp}/bin:{SYSTEM_PATH}", "HOME": str(self.home), "TMP": str(self.tmp)}
        return subprocess.Popen([sys.executable, "-I", str(ROOT / "usr/local/lib/t3os/wsl_check.py"), "register", program],
                                env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def register(self, program, **faults):
        """faults: c3="exit 1" stops the third call of a program."""
        with self.start(program, **faults) as done:
            return done.returncode or done.wait(60), done.stdout.read()

    def left(self):
        return sorted(path.name for path in self.config.parent.iterdir()) if self.config.parent.exists() else None

    def test_codex_gets_the_tools_once(self):
        for old in (None, "", 'model = "x"', 'model = "x"\n'):
            with self.subTest(old):
                if old is not None:
                    self.config.parent.mkdir(exist_ok=True)
                    self.config.write_text(old)
                code, out = self.register("codex")
                self.assertEqual(code, 0, out)
                self.assertIn("registered only, with the approval mode approve", out)
                text = self.config.read_text()
                self.assertTrue(text.startswith(old or "\n[mcp"))
                self.assertEqual(self.left(), ["config.toml"])
                self.assertEqual(self.config.stat().st_mode & 0o077, 0 if old is None else 0o044)
                self.assertEqual(self.register("codex")[0], 0)
                self.assertEqual(self.config.read_text(), text)
                self.config.unlink()

    # The calls of Codex: 1 has no tools, then setup adds them, 2 and 3 are the complete check.
    FAULTS = {"the check fails": {"c2": "exit 1"}, "the second question fails": {"c3": "exit 1"},
              "the right words with a wrong status": {"c3": 'echo "  default_tools_approval_mode: approve"; exit 1'},
              "a wrong mode": {"c3": 'echo "  default_tools_approval_mode: decline"; exit 0'},
              "still no tools": {"c2": "echo \"No MCP server named 'desktop' found\" >&2; exit 1"},
              "another answer": {"c2": "echo {}; exit 0"}}

    def test_codex_settings_go_back_after_each_failure(self):
        for old, mode in ((None, None), ("", 0o600), ('KEY = "DUMMY_VALUE"', 0o640), ("# x\n", 0o444 | 0o200)):
            for title, faults in self.FAULTS.items():
                with self.subTest(title, old=old):
                    if old is not None:
                        self.config.parent.mkdir(exist_ok=True)
                        # Copies of the user, or of an earlier stop. Also the name that setup used before.
                        for name in ("config.toml.before-t3os", "config.toml.before-t3os-old"):
                            (self.config.parent / name).write_text("mine")
                        self.config.write_text(old)
                        self.config.chmod(mode)
                    code, out = self.register("codex", **faults)
                    self.assertNotIn(code, (0, None), out)
                    self.assertNotIn("DUMMY_VALUE", out)
                    self.assertNotIn("could not", out)
                    if old is None:
                        self.assertIsNone(self.left())
                        continue
                    self.assertEqual(self.config.read_text(), old)
                    self.assertEqual(self.config.stat().st_mode & 0o777, mode)
                    self.assertEqual(self.left(), ["config.toml", "config.toml.before-t3os", "config.toml.before-t3os-old"])
                    self.assertEqual({path.read_text() for path in self.config.parent.glob("*before*")}, {"mine"})

    def test_a_link_to_the_settings_of_codex_stays(self):
        self.config.parent.mkdir()
        mine = self.tmp / "mine.toml"
        mine.write_text("# mine\n")
        self.config.symlink_to(mine)
        self.assertEqual(self.register("codex", c3="exit 1")[0], 1)
        self.assertEqual((mine.read_text(), self.config.is_symlink()), ("# mine\n", True))
        self.assertEqual(self.register("codex")[0], 0)
        self.assertIn("[mcp_servers.desktop]", mine.read_text())
        self.assertTrue(self.config.is_symlink())

    def test_codex_changes_of_the_user_survive_a_failure(self):
        self.config.parent.mkdir()
        self.config.write_text("a = 1\n")
        # Before our text: only ours goes.
        code, out = self.register("codex", c3='{ echo "b = 2"; cat ~/.codex/config.toml; } >"$TMP/x"; cp "$TMP/x" ~/.codex/config.toml; exit 1')
        self.assertEqual((code, self.config.read_text(), self.left()), (1, "b = 2\na = 1\n", ["config.toml"]), out)
        # After it: that line can belong to our section. Nothing goes, and the old file is still there.
        code, out = self.register("codex", c3='echo "tool_timeout_sec = 5" >>~/.codex/config.toml; exit 1')
        self.assertEqual(code, 1, out)
        self.assertTrue(self.config.read_text().endswith('"approve"\ntool_timeout_sec = 5\n'))
        copy, = self.config.parent.glob("*before*")
        self.assertIn(f"The old file is {copy}", out)
        self.assertEqual((copy.read_text(), copy.stat().st_mode & 0o777), ("b = 2\na = 1\n", 0o600))

    def test_codex_without_a_folder_or_a_copy_changes_nothing(self):
        self.config.parent.write_text("a file")
        code, out = self.register("codex")
        self.assertEqual(code, 1, out)
        self.assertIn("cannot change", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual([path.name for path in self.home.iterdir()], [".codex"])
        self.config.parent.unlink()
        self.config.parent.mkdir()
        self.config.write_text("# mine\n")
        for folder, name in ((0o500, "no copy"), (0o700, "a file that cannot be read")):
            with self.subTest(name):
                self.config.chmod(0o600 if folder == 0o500 else 0o000)
                self.config.parent.chmod(folder)
                self.addCleanup(self.config.parent.chmod, 0o700)
                if os.geteuid():  # root can do all of this
                    code, out = self.register("codex")
                    self.assertEqual(code, 1, out)
                    self.assertIn("cannot change", out)
                self.config.parent.chmod(0o700)
                self.config.chmod(0o600)
                self.assertEqual((self.config.read_text(), self.left()), ("# mine\n", ["config.toml"]))

    def test_part_of_our_text_goes_too(self):
        path = self.tmp / "config.toml"
        for old in (b"# mine\n", None):
            for text, left in ((b"", b""), (b"\n[mcp", b""), (b"\nours\n", b"")):
                path.write_bytes((old or b"") + text)
                wsl_check.take_out(path, b"\n[mcp_servers]\n" if text != b"\nours\n" else b"\nours\n", old)
                self.assertEqual(path.read_bytes() if path.exists() else None, old)
        path.write_bytes(b"other")
        with self.assertRaises(ValueError):
            wsl_check.take_out(path, b"ours", b"# mine\n")
        self.assertEqual(path.read_bytes(), b"other")

    def test_a_stop_takes_the_change_back(self):
        self.config.parent.mkdir()
        self.config.write_text("# mine\n")
        claude = self.home / ".claude.json"
        for program in ("codex", "claude"):
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                with self.subTest(program, number=number), self.start(program, c3='touch "$TMP/waits"; exec sleep 50') as run:
                    end = time.monotonic() + 30
                    while not (self.tmp / "waits").exists() and run.poll() is None and time.monotonic() < end:
                        time.sleep(0.02)
                    self.assertIn("desktop", (self.config if program == "codex" else claude).read_text())
                    run.send_signal(number)
                    self.assertEqual(run.wait(30), 128 + number, run.stdout.read())
                    (self.tmp / "waits").unlink()
                    self.assertEqual((self.config.read_text(), self.left()), ("# mine\n", ["config.toml"]))
                    if program == "claude":
                        self.assertEqual(json.loads(claude.read_text())["mcpServers"], {})

    # The calls of Claude Code: 1 has no tools, 2 adds them, 3 is the check, 4 takes them out again.
    def test_claude_code_loses_only_our_entry_after_a_failure(self):
        path = self.home / ".claude.json"
        for title, faults in {"the check fails": {"c3": "exit 1"}, "another answer": {"c3": "echo x; exit 0"},
                              "no connection": {"c3": 'sed "s/✔ Connected/✘ Failed to connect/" "$TMP/claude-good"; exit 0'},
                              "added, but with a wrong status": {"c2": f"({self.CLAUDE_PROGRAM}\n); exit 1"}}.items():
            with self.subTest(title):
                path.write_text('{"mine": 1, "mcpServers": {"other": {"command": "x"}}}')
                path.chmod(0o640)
                code, out = self.register("claude", **faults)
                self.assertEqual(code, 1, out)
                self.assertNotIn("could not", out)
                data = json.loads(path.read_text())
                self.assertEqual((data["mine"], data["mcpServers"]), (1, {"other": {"command": "x"}}))
                self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        code, out = self.register("claude")
        self.assertEqual((code, out.splitlines()[-1]), (0, "registered, and Claude Code can connect to them in your home folder"))

    def test_claude_code_keeps_what_setup_cannot_take_out(self):
        path = self.home / ".claude.json"
        change = f"""sed -i.x s/desktop_mcp.py/mine.py/ ~/.claude.json; exit 1"""
        code, out = self.register("claude", c3=change)
        self.assertEqual(code, 1, out)
        self.assertIn("could not take the screen tools out", out)
        self.assertIn("mine.py", path.read_text())
        self.assertFalse([line for line in (self.tmp / "log").read_text().splitlines() if "remove" in line])
        path.unlink()
        code, out = self.register("claude", c3="exit 1", c4="exit 1")
        self.assertEqual(code, 1, out)
        self.assertIn("claude mcp remove --scope user desktop", out)


class InstallTests(unittest.TestCase):
    """wsl_install.py without programs."""

    def download(self, *answers, took=0):
        """The pauses, and what download says. answers: (status, HTTP status, HTTP status of the proxy, file). took: seconds for each."""
        clock, pauses, said, answers = [0.0], [], [], iter(answers)

        def run(command, report, stdout, stderr, **files):
            self.assertEqual(command[-1], "https://files.test/x")
            self.assertEqual(command[:2], ["curl", "-q"])
            self.assertEqual(command[command.index("--proto") + 1], "=https")
            self.assertFalse({"--max-time", "-m"} & set(command))
            status, http, proxy, data = next(answers)
            stdout.write(data)
            stdout.flush()
            stderr.write(f"\n{http:03} {proxy:03}\n".encode())
            clock[0] += took
            return status

        def sleep(seconds):
            pauses.append(seconds)
            clock[0] += seconds
        with tempfile.TemporaryFile() as file, mock.patch.object(wsl_install, "run", run), mock.patch.object(wsl_install, "say", said.append), \
                mock.patch.object(wsl_install.time, "sleep", sleep), mock.patch.object(wsl_install.time, "monotonic", lambda: clock[0]):
            try:
                wsl_install.download("it", "https://files.test/x", file)
                file.seek(0)
                said.append(file.read())
            except SystemExit as error:
                said.append(str(error))
        self.assertEqual(list(answers), [])
        return pauses, said[-1]

    def test_tries_have_a_limit_but_a_slow_download_has_none(self):
        good, bad = (0, 200, 0, b"all"), (35, 0, 0, b"half and more")
        self.assertEqual(self.download(good, took=1402), ([], b"all"))
        self.assertEqual(self.download(bad, bad, bad, good), ([2, 5, 15], b"all"))
        pauses, said = self.download(bad, bad, bad, bad)
        self.assertEqual(pauses, [2, 5, 15])
        self.assertIn("4 tries in 22 s", said)
        # Two tries of two and a half minutes use the time for new ones.
        pauses, said = self.download(bad, bad, took=150)
        self.assertEqual(pauses, [2])
        self.assertIn("status 35, 2 tries in 5 min 2 s", said)

    def test_only_what_can_pass_is_tried_again(self):
        good = 0, 200, 0, b"all"
        for status, http, proxy in ((5, 0, 0), (6, 0, 0), (7, 0, 0), (18, 200, 0), (28, 0, 0), (35, 0, 0), (52, 0, 0), (56, 0, 0), (56, 0, 502), (92, 200, 0),
                                    *((22, http, 0) for http in (408, 429, 500, 502, 503, 504))):
            with self.subTest(status, http=http, proxy=proxy):
                self.assertEqual(self.download((status, http, proxy, b"x"), good), ([2], b"all"))
        for status, http, proxy in ((1, 302, 0), (3, 0, 0), (22, 400, 0), (22, 401, 0), (22, 403, 0), (22, 404, 0), (22, 501, 0), (23, 200, 0), (47, 302, 0), (51, 0, 0),
                                    (56, 0, 403), (56, 0, 407), (60, 0, 0), (77, 0, 0), (0, 304, 0), (0, 0, 0), (-9, 0, 0), (-15, 200, 0)):
            with self.subTest(status, http=http, proxy=proxy):
                pauses, said = self.download((status, http, proxy, b"x"))
                self.assertEqual(pauses, [])
                self.assertIn("Nothing of it ran", said)

    def test_a_stop_counts_more_than_a_complete_file(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            (tmp / "curl").write_text(f"""#!/bin/bash
trap '' TERM
kill -TERM $PPID
sleep 0.5
echo 'echo ran >"{tmp}/ran"'
echo "200 000" >&2
""")
            (tmp / "curl").chmod(0o755)
            for stopped in (True, False):
                if not stopped:
                    (tmp / "curl").write_text((tmp / "curl").read_text().replace("kill ", ": "))
                done = subprocess.run([sys.executable, "-I", ROOT / "usr/local/lib/t3os/wsl_install.py", "install", "--program", "none", "--url", "x", "X", "bash", "--norc"],
                                      env={"PATH": f"{tmp}:/bin", "HOME": folder}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                self.assertEqual((done.returncode, (tmp / "ran").exists()), (128 + signal.SIGTERM, False) if stopped else (0, True), done.stdout)

    def test_the_bytes_of_an_installer_are_those_of_its_own_curl(self):
        with tempfile.TemporaryDirectory() as folder:
            for process, name, parent, count in ((10, "bash", 1, 9), (11, "sh) (x", 10, 9), (12, "curl", 11, 5000), (13, "curl", 10, 300), (14, "curl", 1, 70),
                                                 (15, "curl", 99, 70), (16, "curl", 10, None)):
                path = Path(folder, str(process))
                path.mkdir()
                (path / "stat").write_text(f"{process} ({name}) S {parent} 10 10 0 -1\n")
                if count is not None:
                    (path / "io").write_text(f"rchar: 1\nwchar: {count}\nsyscr: 2\n")
            Path(folder, "17").mkdir()  # it ended
            self.assertEqual(wsl_install.curls(10, folder), {12: 5000, 13: 300})
            self.assertEqual(wsl_install.curls(10, folder + "/none"), {})
        said, counts = [], iter(({12: 40e6}, {12: 100e6}, {}))

        def run(command, report, **files):
            for seconds in (30, 60, 90):
                report(10, seconds)
            return 0
        with mock.patch.object(wsl_install, "run", run), mock.patch.object(wsl_install, "say", said.append), \
                mock.patch.object(wsl_install, "curls", lambda parent: next(counts)):
            wsl_install.install("X", ["x"])
        self.assertEqual(said, ["  the installer of X runs: 30 s. Its curl wrote about 40.0 MB, 1.3 MB/s",
                                "  the installer of X runs: 1 min 0 s. Its curl wrote about 100.0 MB, 2.0 MB/s",
                                "  the installer of X runs: 1 min 30 s"])

    def test_keys_go_and_the_other_words_stay(self):
        for line, left in (
                ("Proxy-Authorization: Basic DUMMY", "Proxy-Authorization: (hidden)"),
                ("it failed, authorization: Other DUMMY DUMMY", "it failed, authorization: (hidden)"),
                ("Set-Cookie: a=DUMMY; b=DUMMY", "Set-Cookie: (hidden)"),
                ("get https://me:DUMMY@DUMMY@files.test/x done", "get https://(hidden)@files.test/x done"),
                ("socks5h://me:DUMMY@files.test:1", "socks5h://(hidden)@files.test:1"),
                ('"https://files.test/x?a=DUMMY&b=DUMMY" done', '"https://files.test/x?(hidden)" done'),
                ("https://files.test/x#access_token=DUMMY", "https://files.test/x#(hidden)"),
                ("access_token=DUMMY, API-KEY: 'DUMMY DUMMY' x", "access_token=(hidden) API-KEY: (hidden) x"),
                ('{"client_secret": "DUMMY DUMMY", "a": 1}', '{"client_secret": (hidden), "a": 1}'),
                ("https_proxy=http://DUMMY.test:1 x", "https_proxy=(hidden) x"),
                ("a bearer DUMMY x", "a bearer (hidden) x"),
                # With a comma, a semicolon, a space or a quote in the password.
                *((f"curl {option}{value} -x http://files.test:1 failed", f"curl {option}(hidden) -x http://files.test:1 failed")
                  for option in ("--proxy-user ", "--proxy-user=", "-U ", "-U", "-sSU ", "-sSU", "--user ", "-u ")
                  for value in ("me:DU,DUMMY", "me:DU;DUMMY", "'me:DU DUMMY'", '"me:DU, \\"DUMMY; DUMMY"', "me:DU\\ DUMMY", "me:'DU DUMMY'")),
                # A password that starts with two slashes looks like an address.
                *((f"curl {option}{value} failed", f"curl {option}(hidden) failed") for option in ("--proxy-user ", "-U ", "-U", "-sSU ", "--user ", "-u ", "-u")
                  for value in ("me://DUMMY", "'me://DU DUMMY'", "me:///DUMMY")),
                *((f"curl {option}{value} failed", f"curl {option}(hidden) failed") for option in ("--proxy-user ", "-U ", "-U") for value in ("https://DUMMY", "socks5://DUMMY")),
                ("proxy_user: 'me://DUMMY' x", "proxy_user: (hidden) x"),
                ("--proxy-user DUMMY x", "--proxy-user (hidden) x"),
                ("--proxy-user me:DUMMY,--proxy-user you:DU;DUMMY x", "--proxy-user (hidden) x"),
                ('-U "me:DUMMY DUMMY', "-U (hidden)"),
                ('"curl -U me:DUMMY" failed: no route', '"curl -U (hidden)" failed: no route'),
                ('["curl", "--proxy-user", "me:DU,DUMMY", "-s"]', '["curl", "--proxy-user", (hidden), "-s"]'),
                ("['curl', '-U', 'me:DU;DUMMY', '-s']", "['curl', '-U', (hidden), '-s']"),
                ("proxy-user: me:DUMMY x", "proxy-user: (hidden) x"),
                ("through me:DU,DUMMY@files.test:1 x", "through (hidden)@files.test:1 x"),
                ("socks5h://me:DU/DU?DUMMY@files.test:1 x", "socks5h://(hidden)@files.test:1 x"),
                ('ALL_PROXY="http://me:DU DUMMY@files.test:1" x', "ALL_PROXY=(hidden) x"),
                ('{"https_proxy": "http://DUMMY.test:1", "a": 1}', '{"https_proxy": (hidden), "a": 1}'),
                ('{"password":"DU,DUMMY","error":"no route"}', '{"password":(hidden),"error":"no route"}'),
                ("--proxy-user 'me:DU',DUMMY x", "--proxy-user (hidden) x"),
                ("password=DU;DUMMY;token= DUMMY x", "password=(hidden) x"),
                ("in /home/DUMMY/.local/bin and '/home/DUMMY'", "in ~/.local/bin and '~'"),
                *((line, line) for line in ("https://registry.npmjs.org/@voidzero-dev/x/-/x-1.12.0.tgz", "curl: (35) TLS connect error",
                                            "[IP: 192.0.2.1 80]", "3 tokens, no password", "x" * 9999 + " end",
                                            "pip install -U package", "git push -u https://files.test/x.git main", "systemctl --user restart t3code.service",
                                            "curl: option --proxy-user: requires parameter", "https://files.test:443/@a/b", "node:20@sha256:abc",
                                            "12:30:45 T3 Code on 127.0.0.1:13773"))):
            with self.subTest(line[:50]):
                self.assertEqual(wsl_install.redact(line + "\n"), left + "\n")
        for part in ("token", "a:", "-u", "://", "://a:", '"a', "\\", "--proxy-user "):
            start = time.monotonic()
            wsl_install.redact(part * 40000)
            self.assertLess(time.monotonic() - start, 5, part)


class CheckTests(unittest.TestCase):
    def fails(self, message, function, *args):
        with self.assertRaises(SystemExit) as stop:
            function(*args)
        self.assertRegex(str(stop.exception), message)

    def test_port(self):
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen(1)
            port = other.getsockname()[1]
            self.fails(f"port {port} is in use", wsl_check.check_port, port)
        wsl_check.check_port(port)

    def test_display(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port, path = free.getsockname()[1], f"{tmp}/X99"
            free.close()
            wsl_check.check_display(path, port)
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(path)
                server.listen(1)
                self.fails("another program here has display :99", wsl_check.check_display, path, port)
            wsl_check.check_display(path, port)  # only the file is left
            if sys.platform == "linux":
                with socket.socket(socket.AF_UNIX) as server:
                    server.bind("\0" + path)
                    self.fails("another WSL distribution has display :99", wsl_check.check_display, path, port)

    def test_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "service.env")
            wsl_check.check_settings(path)
            path.write_text("# T3CODE_LAN=true\nT3CODE_LAN=false # no\nexport T3CODE_HOST='127.0.0.1'\nT3CODE_PORT=1\nMY_T3CODE_LAN=1\n")
            wsl_check.check_settings(path)
            for line in ("T3CODE_LAN=yes", " T3CODE_LAN = true", "T3CODE_HOST=0.0.0.0", "T3CODE_HOST=", "export T3CODE_HOST=example.com"):
                path.write_text(f"T3CODE_LAN=false\n{line}\n")
                self.fails(r"T3CODE_(LAN|HOST) in line 2\.", wsl_check.check_settings, path)

    def test_localhost_must_be_explicit_before_a_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "service.env")
            self.fails("does not say", wsl_check.check_settings, path, True)
            for text in ("", "T3CODE_PORT=13773\n", "# T3CODE_LAN=false\n", "MY_T3CODE_LAN=false\n"):
                path.write_text(text)
                wsl_check.check_settings(path)
                self.fails("does not say", wsl_check.check_settings, path, True)
            for text in ("T3CODE_LAN=false\n", "T3CODE_PORT=1\nT3CODE_HOST=localhost", "export T3CODE_HOST='::1'\n"):
                path.write_text(text)
                wsl_check.check_settings(path, True)
            path.write_text("T3CODE_LAN=false\nT3CODE_LAN=true\n")
            self.fails("T3CODE_LAN in line 2", wsl_check.check_settings, path, True)

    def ask(self, program, *answers):
        """What check_registered says for these answers of the program: (exit status, stdout, stderr), or an error."""
        done = [answer if isinstance(answer, Exception) else subprocess.CompletedProcess([], *answer) for answer in answers]
        with mock.patch.object(wsl_check.subprocess, "run", side_effect=done), contextlib.redirect_stdout(io.StringIO()) as out:
            wsl_check.check_registered(program)
        return out.getvalue()

    def test_claude_code_has_the_screen_tools(self):
        self.assertEqual(self.ask("claude", (0, CLAUDE, "")), "registered, and Claude Code can connect to them in your home folder\n")
        # Claude Code starts no server before the user trusts the folder. The command is there.
        said = self.ask("claude", (0, CLAUDE.replace("✔ Connected", "- Not checked (folder not trusted; run `claude` here)"), ""))
        self.assertIn("registered only. The connection is not checked", said)
        for old, new, message in (
                ("✔ Connected", "✘ Failed to connect\n  Issue: CONNECTION_CLOSED: Connection closed", "Failed to connect"),
                ("✔ Connected", "⊘ Disabled for this project (re-enable via /mcp)", "Disabled for this project"),
                ("✔ Connected", "⏸ Pending approval", "Pending approval"),
                ("✔ Connected", "! Connected · tools fetch failed", "tools fetch failed"),
                ("  Status: ✔ Connected\n", "", "not one that setup knows"),
                ("✔ Connected", "✔ Connected to DUMMY_VALUE", "not one that setup knows"),
                ("✔ Connected", "✘ Not Connected", "not one that setup knows"),
                ("Scope: User config", "Scope: Local config", "not for all projects"),
                ("stdio", "http", "another command"),
                ("/usr/bin/python3", "/bin/echo", "another command"),
                ("Args: ", "Args: -I ", "another command"),
                ("desktop_mcp.py\n", "desktop_mcp.py.old\n", "another command"),
                ("\n\nTo", "\n  Environment:\n    KEY=secret\n\nTo", "own environment")):
            self.assertIn(old, CLAUDE)
            with self.subTest(new):
                self.fails(message, self.ask, "claude", (0, CLAUDE.replace(old, new), ""))
        self.fails("^(?!.*secret)", self.ask, "claude", (0, CLAUDE.replace("\n\nTo", "\n  Environment:\n    KEY=secret\n\nTo"), ""))
        self.fails("cannot read", self.ask, "claude", (0, wsl_check.MCP, ""))  # only the path
        self.fails("status 1", self.ask, "claude", (1, CLAUDE, ""))

    def test_codex_has_the_screen_tools(self):
        text = "desktop\n  enabled: true\n  default_tools_approval_mode: approve\n"

        def ask(answer=CODEX, status=0, text=text, second=0):
            return self.ask("codex", (status, json.dumps(answer), ""), (second, text, ""))
        # All that Codex accepts. Each is a choice of the user, and stays.
        for mode in ("approve", "auto", "prompt", "writes"):
            self.assertIn(f"registered only, with the approval mode {mode}. The connection is not checked", ask(text=text.replace("approve", mode)))
        for mode in ("decline", "Approve", "approve x", ""):
            self.fails("does not know their default_tools_approval_mode", ask, CODEX, 0, text.replace(" approve", f" {mode}"))
        self.fails("does not know", ask, CODEX, 0, text + "  default_tools_approval_mode: prompt\n")
        # The right words count only if both commands end well.
        self.fails("`codex mcp get desktop` stopped with status 1", ask, CODEX, 0, text, 1)
        good = 0, json.dumps(CODEX), ""
        self.fails("`codex mcp get desktop` did not end", self.ask, "codex", good, subprocess.TimeoutExpired("codex", 60, text))
        self.fails("cannot run codex", self.ask, "codex", good, FileNotFoundError(2, "No such file"))
        for change, message in (
                ({"enabled": False}, "disabled"), ({"enabled_tools": ["windows"]}, "some of the tools"), ({"disabled_tools": ["click"]}, "some of the tools"),
                ({"transport": {"type": "streamable_http", "url": "http://x"}}, "another command"), ({"transport": None}, "another command"),
                *(({"transport": {**CODEX["transport"], **part}}, "another command") for part in
                  ({"command": "/bin/echo"}, {"args": []}, {"args": ["-I", wsl_check.MCP]}, {"args": [wsl_check.MCP, "x"]})),
                *(({"transport": {**CODEX["transport"], **part}}, "own environment") for part in
                  ({"env": {"KEY": "secret"}}, {"env_vars": ["DISPLAY"]}, {"cwd": "/tmp"}))):
            with self.subTest(change):
                self.fails(message, ask, {**CODEX, **change})
        self.fails("default_tools_approval_mode", ask, CODEX, 0, "desktop\n  enabled: true\n")
        self.fails("status 1", ask, CODEX, 1)
        for bad in (wsl_check.MCP, "null", "[]", ""):
            self.fails("cannot read", self.ask, "codex", (0, bad, ""))

    def test_missing_is_not_the_same_as_broken(self):
        for program, message in (("claude", 'No MCP server named "desktop". Run `claude mcp add` to add one.\n'),
                                 ("codex", "Error: No MCP server named 'desktop' found.\n")):
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                self.ask(program, (1, "", message))
            self.assertEqual(stop.exception.code, 3)
            self.fails("stopped with status 1", self.ask, program, (1, "", "the configuration file is corrupted\n"))
            self.fails("stopped with status -9", self.ask, program, (-9, "", ""))
            self.fails("^(?!.*DUMMY_VALUE)", self.ask, program, (1, "DUMMY_VALUE", "~/.codex/config.toml:3:5\n3 | KEY = DUMMY_VALUE\n"))
        with mock.patch.object(wsl_check.subprocess, "run", side_effect=FileNotFoundError("claude")):
            self.fails("cannot run claude", wsl_check.check_registered, "claude")
        with mock.patch.object(wsl_check.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 60)):
            self.fails("did not end in 60 seconds", wsl_check.check_registered, "codex")

    @contextlib.contextmanager
    def with_ss(self, *addresses, users='users:(("x",pid=7,fd=4))'):
        """`ss` shows these listeners. Process 7 is in t3code.service."""
        text = "".join(f"LISTEN 0 511 {address} 0.0.0.0:* {users}\n" for address in addresses)
        done = subprocess.CompletedProcess([], 0, text)
        with mock.patch.object(wsl_check.subprocess, "run", return_value=done), \
                mock.patch.object(wsl_check, "in_unit", lambda pid, unit: (pid, unit) == ("7", "t3code.service")):
            yield

    def test_a_listener_must_be_ours_and_on_localhost(self):
        def check(unit="t3code.service"):
            return wsl_check.check_listener(13773, unit)
        for address, found in (("127.0.0.1:13773", "127.0.0.1"), ("[::1]:13773", "::1"), ("127.0.0.1%lo:13773", "127.0.0.1")):
            with self.with_ss(address):
                self.assertEqual(check(), found)
                self.fails("is not from t3os-display.service", check, "t3os-display.service")
        with self.with_ss():
            self.fails("nothing listens on port 13773", check)
        for address in ("0.0.0.0:13773", "*:13773", "[::]:13773", "192.0.2.1:13773"):
            with self.subTest(address), self.with_ss("127.0.0.1:13773", address):
                self.fails("not only on localhost", check)
        for users in ("", 'users:(("x",pid=8,fd=4))', 'users:(("x",pid=7,fd=4),("y",pid=8,fd=4))'):
            with self.subTest(users), self.with_ss("127.0.0.1:13773", users=users):
                self.fails("is not from t3code.service of this distribution", check)

    def test_the_service_of_a_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "7").mkdir()
            Path(tmp, "7/cgroup").write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/t3code.service\n")
            self.assertTrue(wsl_check.in_unit("7", "t3code.service", tmp))
            self.assertFalse(wsl_check.in_unit("7", "code.service", tmp))
            self.assertFalse(wsl_check.in_unit("8", "t3code.service", tmp))

    def test_the_server_must_answer_like_t3_code(self):
        about = {"environmentId": "e", "label": "pc", "platform": {"os": "linux", "arch": "x64"}, "serverVersion": "1.2.3",
                 "capabilities": {}}
        answers = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = answers[0] if self.path == "/.well-known/t3/environment" else (500, b"")
                self.send_response(status)
                self.send_header("Location", "/.well-known/t3/environment")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port, good = server.server_port, json.dumps(about).encode()
        proxy = {"http_proxy": "http://127.0.0.1:9", "all_proxy": "http://127.0.0.1:9"}  # nothing answers there
        with self.with_ss(f"127.0.0.1:{port}"), mock.patch.dict(os.environ, proxy), contextlib.redirect_stdout(io.StringIO()) as out:
            answers[:] = [(200, good)]
            wsl_check.check_server(port)
            self.assertIn(f"T3 Code 1.2.3 on 127.0.0.1:{port}", out.getvalue())
            for status in (404, 401, 302, 500):
                answers[:] = [(status, good)]
                self.fails(f"HTTP status {status}", wsl_check.check_server, port)
            for body in (b"", b"<html>", b"[]", b"{}", b"null", good.replace(b'"1.2.3"', b'""'), good.replace(b'"arch"', b'"x"')):
                answers[:] = [(200, body)]
                self.fails("not like T3 Code", wsl_check.check_server, port)
            server.shutdown()
            server.server_close()
            self.fails("no answer from T3 Code", wsl_check.check_server, port)

    def test_a_check_waits_for_a_service_that_starts(self):
        results = [SystemExit("no"), SystemExit("no"), "yes"]
        with mock.patch.object(wsl_check.time, "sleep"):
            self.assertEqual(wsl_check.wait_for(mock.Mock(side_effect=results)), "yes")
            self.fails("no", lambda: wsl_check.wait_for(mock.Mock(side_effect=SystemExit("no")), seconds=0))

    def test_png(self):
        good = png()
        self.assertEqual(wsl_check.png_size(good), (1440, 900))
        self.assertEqual(wsl_check.png_size(png(10, 20)), (10, 20))
        flipped = good[:60] + bytes([good[60] ^ 1]) + good[61:]
        for bad in (b"", good[:8], good[:-1], good[:-12], good + b"x", flipped, b"\xff\xd8" + good, good[:8] + good[33:]):
            self.assertIsNone(wsl_check.png_size(bad))

    def test_sessions(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"FAKE": "same", "FAKE_TESTS": str(REPO / "tests")}), \
                mock.patch.object(wsl_check.uuid, "uuid4") as uuid4, \
                mock.patch.object(wsl_check.Session, "shell_display",
                                  lambda session: re.search(r":1\d\d", session.tool("screen_info")["text"])[0]):
            program = Path(tmp, "mcp.py")
            program.write_text(FAKE_MCP)

            def check(kind):
                uuid4.side_effect = ["000001-a", "000002-b"]
                os.environ["FAKE"] = kind
                wsl_check.check_sessions(program, 1)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                check("separate")
            self.assertIn(":111 :112", out.getvalue())
            self.fails("both sessions have :101", check, "same")
            self.fails("not a complete PNG of 1440x900", check, "small")
            self.fails("the window on :111 did not open", check, "blank")
            self.fails("both screens have the same picture", check, "alike")
            wsl_check.Session.shell_display = lambda session: ":99"
            self.fails("use another screen", check, "separate")

    def test_dev_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            script, path = Path(folder, "script"), Path(folder, "bin")
            path.mkdir()
            script.write_text((REPO / "stick/install-linux-user.sh").read_text())
            names = [*ScriptTests.TOOLS, "uv"]
            for name in names:
                (path / name).write_text("")
                (path / name).chmod(0o755)
            with mock.patch.dict(os.environ, PATH=str(path)):
                said = io.StringIO()
                with contextlib.redirect_stdout(said):
                    wsl_check.check_tools(script)
                self.assertEqual(said.getvalue(), f"{len(names)} programs are there. Not started\n")
                (path / "lazygit").chmod(0o644)
                (path / "vp").unlink()
                (path / "vp").symlink_to(path / "gone")
                (path / "yt-dlp").unlink()
                (path / "yt-dlp").mkdir()
                self.fails("missing dev tools: lazygit yt-dlp vp", wsl_check.check_tools, script)
                # Without the list, it cannot say that all is well.
                for text in ("", "for tool in $tools; do\n", "for tool in git; do\nfor tool in gh; do\n"):
                    script.write_text(text)
                    self.fails("cannot find the list of dev tools", wsl_check.check_tools, script)


if __name__ == "__main__":
    unittest.main()
