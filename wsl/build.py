#!/usr/bin/env python3
"""Builds t3os as a WSL distribution: one .wsl file for `wsl --install --from-file`.

  wsl/build.py [--base FILE] [--out FILE]    build, then check the result
  wsl/build.py --check FILE                  only check a .wsl file

It copies Ubuntu's own WSL image byte for byte, without a few files (REPLACED), and adds
the t3os files that also work in WSL (SHARED) and the files in wsl/root. It runs nothing
from the image, so it needs no root and no Linux, and an ARM Mac can build it too.

Python standard library only. Also runs on Python 3.9 (macOS).
"""
import argparse
import configparser
import gzip
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
STICK = REPO / "stick"
CACHE = STICK / ".cache"

BASE = "https://releases.ubuntu.com/26.04.1/ubuntu-26.04.1-wsl-amd64.wsl"
BASE_SHA256 = "48d56724b5c8e60f24893e83e73bbb58c60b3ca22fba3da977075420acd54104"

# WSL writes its own resolv.conf. The other two have a new version in wsl/root.
REPLACED = {"etc/resolv.conf", "etc/wsl.conf", "etc/wsl-distribution.conf"}

# The files of stick/root that work in WSL. A list, so that a new file for real PCs (kernel,
# firewall, sysctl, storage, Wi-Fi, Tailscale) never gets into the package by itself.
SHARED = """
etc/claude-code/managed-settings.json
etc/gtk-3.0/settings.ini
etc/gtk-4.0/settings.ini
etc/security/limits.d/90-t3os.conf
etc/systemd/user.conf.d/90-t3os.conf
etc/systemd/user/t3os-display.service
etc/systemd/user/t3os-panel.service
etc/systemd/user/t3os-space-.slice.d/90-limit.conf
etc/systemd/user/t3os-spaced.service
etc/systemd/user/t3os-update-agents.service
etc/systemd/user/t3os-update-agents.timer
etc/systemd/user/t3os-wm.service
etc/tmpfiles.d/t3os-spaces.conf
etc/xdg/t3os/Xresources
etc/xdg/t3os/openbox-menu.xml
etc/xdg/t3os/tint2rc
usr/local/bin/google-chrome
usr/local/bin/t3os-space
usr/local/bin/t3os-update-agents
usr/local/lib/t3os/agent-shell.sh
usr/local/lib/t3os/desktop_mcp.py
usr/local/lib/t3os/packages.sh
usr/local/lib/t3os/panel
usr/local/lib/t3os/release
usr/local/lib/t3os/wait_button.py
usr/local/sbin/t3os-desktop-setup
usr/local/share/applications/com.google.Chrome.desktop
usr/local/share/applications/t3os-chrome.desktop
usr/local/share/fonts/t3os/IBMPlexSansCondensed-Medium.ttf
usr/local/share/fonts/t3os/OFL-IBMPlexSansCondensed.txt
usr/local/share/fonts/t3os/OFL-SpecialGothicExpandedOne.txt
usr/local/share/fonts/t3os/SpecialGothicExpandedOne-Regular.ttf
usr/local/share/t3os/desktop.png
usr/local/share/themes/t3os/openbox-3/close.xbm
usr/local/share/themes/t3os/openbox-3/iconify.xbm
usr/local/share/themes/t3os/openbox-3/max.xbm
usr/local/share/themes/t3os/openbox-3/max_toggled.xbm
usr/local/share/themes/t3os/openbox-3/themerc
usr/share/glib-2.0/schemas/90_t3os.gschema.override
""".split()

# All WSL2 distributions share one kernel and one network. These units and udev rules would change
# them for the other distributions too (sysctl, AppArmor, names and addresses of network cards),
# or call Ubuntu's services on Windows. A link in /etc stays when Ubuntu updates the package.
# This does not stop the install scripts of snapd, apparmor and man-db: if the kernel has AppArmor
# on, they load their profiles without these units.
MASKED = """
etc/udev/rules.d/80-net-setup-link.rules
etc/systemd/system/apparmor.service
etc/systemd/system/netplan-configure.service
etc/systemd/system/snapd.apparmor.service
etc/systemd/system/snapd.seeded.service
etc/systemd/system/snapd.service
etc/systemd/system/snapd.socket
etc/systemd/system/systemd-binfmt.service
etc/systemd/system/systemd-sysctl.service
etc/systemd/system/chrony.service
etc/systemd/system/systemd-resolved.service
etc/systemd/system/systemd-resolved-monitor.socket
etc/systemd/system/systemd-resolved-varlink.socket
etc/systemd/system/systemd-networkd.service
etc/systemd/system/systemd-networkd.socket
etc/systemd/system/systemd-networkd-varlink.socket
etc/systemd/system/systemd-networkd-resolve-hook.socket
etc/systemd/system/networkd-dispatcher.service
etc/systemd/system/avahi-daemon.service
etc/systemd/system/avahi-daemon.socket
etc/systemd/system/landscape-client.service
etc/systemd/system/wsl-pro.service
etc/systemd/user/ubuntu-insights-collect.timer
etc/systemd/user/ubuntu-insights-upload.timer
""".split()

# What setup needs from the scripts that it shares with first boot. An older one would build a package
# that installs Vite+ twice, or that loses a tool after one network error.
NEEDED = {"usr/local/share/t3os/install-linux-user.sh": ("T3OS_INSTALL", "no release tag in the answer"),
          "usr/local/lib/t3os/packages.sh": ('chmod 644 "$new/key"',),
          "usr/local/sbin/t3os-desktop-setup": ("python3 -I -", "mktemp -d")}

NOTICE = "/usr/local/bin/t3os update --notice"
HISTORY = "var/lib/t3os/history.jsonl"
UDEV_RULES = "00-t3os-wsl.rules"


def fail(message):
    sys.exit(f"wsl/build.py: {message}")


# ---------------------------------------------------------------- build


def managed_settings(text):
    """Without the notice of a new release. It sends agents to UPDATING.md, which installs all
    of stick/root, also the kernel settings and the firewall."""
    settings = json.loads(text)
    starts = settings["hooks"]["SessionStart"]
    for start in starts:
        start["hooks"] = [hook for hook in start["hooks"] if hook["command"] != NOTICE]
    return json.dumps(settings, indent=2) + "\n"


def release():
    return dict(line.split("=", 1) for line in (REPO / "VERSION").read_text().splitlines())


def version():
    """The first line of history.jsonl. The first start fills in the time."""
    fields = release()

    def git(*args):
        return subprocess.run(["git", "-C", str(REPO), *args], check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
    try:
        commit, changes = git("rev-parse", "HEAD"), git("status", "--porcelain", "--", "stick", "wsl", "VERSION")
    except (OSError, subprocess.CalledProcessError):
        fail("run this in a Git clone, so that the package can say where it came from")
    return {"time": "", "kind": "install", "version": fields["version"], "stage": fields["stage"],
            "commit": commit, "modified": bool(changes), "build": "wsl", "by": "installer"}


def own_files():
    """The files in wsl/root, without what macOS and the tests leave there."""
    return {str(path.relative_to(HERE / "root")): path for path in (HERE / "root").rglob("*")
            if path.is_file() and path.name != ".DS_Store" and "__pycache__" not in path.parts}


def overlay(history):
    """What t3os adds: {path: (mode, content)}. A str is the target of a symlink."""
    files = {name: STICK / "root" / name for name in SHARED}
    files["usr/local/share/t3os/install-linux-user.sh"] = STICK / "install-linux-user.sh"
    files.update(own_files())
    for name, texts in NEEDED.items():
        for text in texts:
            if text not in files[name].read_text():
                fail(f"{files[name].relative_to(REPO)} does not have what this package needs: {text}")
    added = {name: (0o755 if path.stat().st_mode & 0o100 else 0o644, path.read_bytes()) for name, path in files.items()}
    name = "etc/claude-code/managed-settings.json"
    added[name] = (0o644, managed_settings(added[name][1]).encode())
    added[HISTORY] = (0o644, (json.dumps(history, separators=(",", ":")) + "\n").encode())
    added.update((name, (0o777, "/dev/null")) for name in MASKED)
    return added


def member_end(member):
    return member.offset_data + (member.size + 511) // 512 * 512 if member.isfile() else member.offset_data


def read_index(base, dropped):
    """The byte ranges of the base to keep, the names in it, and one fixed date for our files."""
    keep, folders, mtime = [], set(), 0
    with tarfile.open(base, "r:gz") as tar:
        for member in tar:
            if member.isdir():
                folders.add(member.name)
            if member.name == "etc/wsl-distribution.conf":
                mtime = int(member.mtime)
            if member.name in dropped:
                continue
            if keep and keep[-1][1] == member.offset:
                keep[-1][1] = member_end(member)
            else:
                keep.append([member.offset, member_end(member)])
    return keep, folders, mtime


class Digest:
    """Writes to a file and hashes what it writes."""

    def __init__(self, file):
        self.file, self.sha, self.size = file, hashlib.sha256(), 0

    def write(self, data):
        self.file.write(data)
        self.sha.update(data)
        self.size += len(data)


def build(base, out, added):
    """Returns the SHA-256 of the tar inside. Compressed bytes depend on the zlib version, and
    this does not. The original headers stay, with owners, links, dates and capabilities."""
    keep, folders, mtime = read_index(base, REPLACED | set(added))
    with open(out, "wb") as raw, gzip.GzipFile("", "wb", 6, raw, mtime=0) as packed:
        tar = Digest(packed)
        with gzip.open(base) as source:
            for start, end in keep:
                source.seek(start)
                left = end - start
                while left:
                    data = source.read(min(left, 1 << 20))
                    if not data:
                        fail(f"{base} ends too early")
                    tar.write(data)
                    left -= len(data)

        def add(name, kind, mode, data=b"", link=""):
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.mtime, info.linkname, info.size = kind, mode, mtime, link, len(data)
            info.uname = info.gname = "root"
            tar.write(info.tobuf(tarfile.PAX_FORMAT) + data + bytes(-len(data) % 512))

        for name, (mode, content) in sorted(added.items()):
            for folder in reversed([str(path) for path in Path(name).parents][:-1]):
                if folder not in folders:
                    folders.add(folder)
                    add(folder, tarfile.DIRTYPE, 0o755)
            if isinstance(content, str):
                add(name, tarfile.SYMTYPE, mode, link=content)
            else:
                add(name, tarfile.REGTYPE, mode, content)
        tar.write(bytes(1024 + -(tar.size + 1024) % tarfile.RECORDSIZE))
    return tar.sha.hexdigest()


# ---------------------------------------------------------------- check


# Only for a real PC, or made once per install. None of these may be in the package.
FORBIDDEN = [re.compile(pattern) for pattern in (
    r"etc/resolv\.conf$", r"etc/sysctl\.d/.*t3os", r"etc/(modprobe|modules-load)\.d/.*t3os",
    r"etc/udev/rules\.d/(?!00-t3os-wsl\.rules$).*t3os",
    r"etc/t3os/(firewall\.nft|settings|wifi\.yaml|tailscale)", r"etc/systemd/system/(t3os|net-watchdog|hw-watchdog|cpu-perf)",
    r"etc/sudoers\.d/(?!README$).", r"etc/ssh/ssh_host_", r"etc/codex/", r"(root/\.ssh|home)/.",
    r"etc/systemd/user/[^/]+\.wants/t3os", r"usr/local/s?bin/(t3os|t3os-(firstboot|doctor|wifi|kernel-check|tailscale-join))$",
    r"usr/local/lib/t3os/(storage\.sh|console|clock\.py)$", r"var/lib/t3os/(?!history\.jsonl$).",
    r"boot/.", r"(.*/)?(__pycache__/.*t3os|\.DS_Store$|UPDATING\.md$|desktop\.sh$|auth\.json$|\.credentials\.json$)")]
# Commands that change the shared kernel, the firewall or the browser sandbox, or that install the
# files of a real PC. Comments and Markdown may name them.
COMMANDS = re.compile(r"\bsysctl\b|\bnft\b|update-grub|--no-sandbox|(/|sh )desktop\.sh|t3os-firstboot|\bt3os update\b|NOPASSWD|"
                      r"powershell|cmd\.exe|/mnt/c\b|\breboot\b|up --lan")
SECRET = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
WSL_CONF = {"boot.systemd": "true", "automount.enabled": "false", "automount.mountfstab": "false", "interop.enabled": "false",
            "interop.appendwindowspath": "false", "general.guiapplications": "false"}
DISTRIBUTION_CONF = {"oobe.command": "/usr/lib/wsl/t3os-oobe", "oobe.defaultuid": "1000", "oobe.defaultname": "T3OS"}


def config(text):
    parser = configparser.ConfigParser()
    parser.read_string(text)
    return {f"{section}.{key}".lower(): value for section in parser.sections() for key, value in parser[section].items()}


def check_accounts(text):
    """No login user and no password: the first start makes both."""
    errors = []
    for line in text["etc/passwd"].splitlines():
        name, _, uid = line.split(":")[:3]
        if 1000 <= int(uid) < 65534 or (int(uid) == 0) != (name == "root"):
            errors.append(f"etc/passwd: {name} has the uid {uid}")
    for line in text["etc/shadow"].splitlines():
        name, password = line.split(":")[:2]
        if password.strip("!*") or not password:
            errors.append(f"etc/shadow: {name} has a password or needs none")
    return errors


def check_ours(seen, data):
    """Each file of ours has the owner, mode and content that this clone gives it."""
    errors = []
    for name, (mode, content) in sorted(overlay({}).items()):
        member = seen.get(name)
        if not member:
            errors.append(f"{name}: missing")
        elif isinstance(content, str):
            if not member.issym() or member.linkname != content:
                errors.append(f"{name}: not a link to {content}")
        elif not member.isreg() or member.uid or member.gid or member.mode != mode:
            errors.append(f"{name}: not a root file with the mode {mode:o}")
        elif name != HISTORY and data[name] != content:
            errors.append(f"{name}: not the content that this clone gives it")
    # The first start fills in the time with sed, so the form matters too.
    wanted = '{"time":"","kind":"install","version":"%s","stage":"%s","commit":"' % (release()["version"], release()["stage"])
    if not re.fullmatch(re.escape(wanted) + r'[0-9a-f]{40}","modified":(true|false),"build":"wsl","by":"installer"}\n',
                        data.get(HISTORY, b"").decode(errors="replace")):
        errors.append(f"{HISTORY}: not one line about this release")
    return errors


def check(path):
    """Everything that is wrong with this .wsl file, if it was built from this clone."""
    errors, seen, links, data = [], {}, set(), {}
    needed = {"etc/passwd", "etc/shadow", "etc/wsl.conf", "etc/wsl-distribution.conf", "etc/machine-id", "etc/sudoers"}
    ours = set(overlay({})) - set(MASKED)
    with tarfile.open(path, "r:gz") as tar:
        for member in tar:
            name = member.name
            parts = name.split("/")
            if name.startswith("/") or {"", ".", ".."} & set(parts):
                errors.append(f"{name!r}: not a plain relative path")
            if name in seen:
                errors.append(f"{name}: twice in the tar")
            if any("/".join(parts[:n]) in links for n in range(1, len(parts))):
                errors.append(f"{name}: goes through a symlink")
            if member.issym():
                links.add(name)
            if member.islnk() and not (member.linkname in seen and seen[member.linkname].isreg()):
                errors.append(f"{name}: hard link to {member.linkname}, which is not an earlier file")
            if member.isdev() and parts[0] != "dev":
                errors.append(f"{name}: a device")
            if not member.isdir() and any(pattern.match(name) for pattern in FORBIDDEN):
                errors.append(f"{name}: must not be in the package")
            seen[name] = member
            if re.match(r"(etc|usr/lib)/udev/rules\.d/.", name) and parts[-1] < UDEV_RULES:
                errors.append(f"{name}: udev reads it before {UDEV_RULES}")
            private = parts[0] in ("etc", "root", "home", "opt") or name.startswith(("usr/local/", "var/lib/t3os"))
            if member.isreg() and (name in ours or private and member.size < 1 << 20):
                content = tar.extractfile(member).read()
                if SECRET.search(content):
                    errors.append(f"{name}: a private key")
                if name in needed or name in ours or name.startswith("etc/sudoers"):
                    data[name] = content

    errors += [f"{name}: missing" for name in sorted(needed - ours - set(data))]
    errors += check_ours(seen, data)
    text = {name: content.decode(errors="replace") for name, content in data.items()}
    for name, content in sorted(text.items()):
        for line in content.splitlines():
            if not name.endswith(".md") and not re.match(r"\s*(#|//)", line) and COMMANDS.search(line):
                errors.append(f"{name}: {line.strip()[:100]}")
    if needed <= set(text):
        errors += check_accounts(text)
        if text["etc/machine-id"].strip():
            errors.append("etc/machine-id: not empty")
        for name, wanted in (("etc/wsl.conf", WSL_CONF), ("etc/wsl-distribution.conf", DISTRIBUTION_CONF)):
            found = config(text[name])
            if found != wanted:
                errors.append(f"{name}: has {found}, not {wanted}")
        if seen["etc/shadow"].mode & 0o007:
            errors.append("etc/shadow: other users can read it")
    return errors


# ---------------------------------------------------------------- command line


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for data in iter(lambda: file.read(1 << 20), b""):
            digest.update(data)
    return digest.hexdigest()


def package(base, out, history):
    """The file gets its name only after the check, so a bad package never replaces a good one."""
    part = Path(f"{out}.part")
    try:
        tar_sha = build(base, part, overlay(history))
        stop_on_errors(part)
        part.replace(out)
    finally:
        if part.exists():
            part.unlink()
    return tar_sha


def stop_on_errors(path):
    errors = check(path)
    if errors:
        fail(f"{path} is not right:\n  " + "\n  ".join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", type=Path, help="Ubuntu's WSL image. Without this, it is downloaded (400 MB)")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", type=Path, metavar="FILE")
    args = parser.parse_args()
    if args.check:
        stop_on_errors(args.check)
        print("check: ok")
        return
    CACHE.mkdir(exist_ok=True)
    base = args.base or CACHE / BASE.rsplit("/", 1)[1]
    if not base.exists():
        subprocess.run(["curl", "-fL", "--proto", "=https", "-o", f"{base}.part", BASE], check=True)
        Path(f"{base}.part").rename(base)
    if sha256(base) != BASE_SHA256:
        fail(f"{base} is not the image that this script knows. Delete it and try again")
    history = version()
    name = f"t3os-{history['version']}-{history['stage']}-{history['commit'][:7]}{'-modified' if history['modified'] else ''}"
    out = args.out or CACHE / f"{name}-amd64.wsl"
    tar_sha = package(base, out, history)
    print(f"{out}\nsize        {out.stat().st_size}\nsha256      {sha256(out)}\ntar sha256  {tar_sha}\ncheck: ok")


if __name__ == "__main__":
    main()
