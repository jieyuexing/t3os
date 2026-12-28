#!/usr/bin/python3
"""Checks that only matter in WSL, for t3os-wsl and t3os-display.service.

Before the start:
  wsl_check.py port N       nothing else has this port of localhost
  wsl_check.py display      nothing else has display :99 or its VNC port
  wsl_check.py settings     the T3 Code settings of this user do not open it to other networks
  wsl_check.py localhost    the same, and they say localhost. A service that is there needs that
At any time:
  wsl_check.py registered claude|codex   it has the desktop MCP server. Status 3: it has none
  wsl_check.py register claude|codex     the same, but adds the server if it has none. If the check
                            fails after that, or setup is stopped, this takes it out again
  wsl_check.py tools        all dev tools are in the PATH. It starts none of them
After the start. These wait up to a minute:
  wsl_check.py server N     the T3 Code service has this port, on localhost only, and answers
  wsl_check.py screens      the services of the main screen run, and VNC is on localhost only
  wsl_check.py sessions     two callers of the desktop MCP server get two separate screens.
                            It starts the server itself, so this is no test of Claude Code or Codex

All WSL2 distributions share one network, so another one can have a port or an X display.
This never stops or takes over anything. It cannot see the ports of Windows, unless WSL uses
mirrored networking.

What a program says counts only if it ended with status 0. Its errors and the settings of the user
can hold keys, so this never prints them: only what is wrong, and where.
"""
import base64
import contextlib
import errno
import http.client
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zlib
from pathlib import Path

X_SOCKET = "/tmp/.X11-unix/X99"
VNC_PORT = 5999
MCP = "/usr/local/lib/t3os/desktop_mcp.py"
TOOLS = "/usr/local/share/t3os/install-linux-user.sh"
SCREEN = (1440, 900)
LOCALHOST = ("127.0.0.1", "::1")


def check_port(port):
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        with socket.socket(family) as probe:
            # The server sets this too. Without it, a port that was just closed looks taken.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((address, port))
                probe.listen(1)
            except OSError as error:
                if family == socket.AF_INET:
                    raise SystemExit(f"t3os: port {port} is in use, maybe by another WSL distribution ({error})")
                # Many WSL networks have no IPv6. Then nothing can listen there.
                if error.errno == errno.EADDRINUSE:
                    raise SystemExit(f"t3os: port {port} is in use on ::1, maybe by another WSL distribution")


def check_display(path=X_SOCKET, port=VNC_PORT):
    folder = os.path.dirname(path)
    if os.path.ismount(folder):
        raise SystemExit(f"t3os: {folder} belongs to WSLg. Set guiApplications=false in /etc/wsl.conf, then run "
                         "`wsl --terminate <name>` on Windows")
    if os.path.isdir(folder) and not os.access(folder, os.W_OK):
        raise SystemExit(f"t3os: cannot write to {folder}")
    with socket.socket(socket.AF_UNIX) as probe:
        # A killed X server leaves the file, and then nothing answers.
        with contextlib.suppress(OSError):
            probe.connect(path)
            raise SystemExit("t3os: another program here has display :99")
    if sys.platform == "linux":
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind("\0" + path)
            except OSError:
                raise SystemExit("t3os: another WSL distribution has display :99") from None
    check_port(port)


def check_settings(path, explicit=False):
    """T3CODE_HOST wins over T3CODE_LAN. The service is on all networks if the file has neither:
    `t3 service install` adds T3CODE_LAN=false only for a new service."""
    allowed = {"HOST": {"localhost", *LOCALHOST}, "LAN": {"false", "no", "off", "0"}}
    try:
        lines = path.read_text(errors="replace").splitlines() if path.exists() else []
    except OSError as error:
        raise SystemExit(f"t3os: cannot read {path} ({error.strerror})") from None
    for number, line in enumerate(lines, 1):
        found = re.match(r"\s*(?:export\s+)?T3CODE_(HOST|LAN)\s*=\s*(.*)", line)
        explicit = explicit and not found
        if found and re.sub(r"\s+#.*", "", found[2]).strip().strip("\"'`").lower() not in allowed[found[1]]:
            raise SystemExit(f"t3os: {path} opens T3 Code to other networks: T3CODE_{found[1]} in line {number}. "
                             "Remove that line, or use T3CODE_LAN=false")
    if explicit:
        raise SystemExit(f"t3os: {path} does not say that T3 Code listens on localhost only. Add T3CODE_LAN=false")


def ask(*command):
    """(exit status, stdout, stderr). From the home folder: another folder can have its own servers."""
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, errors="replace", timeout=60, cwd=Path.home())
    except subprocess.TimeoutExpired:
        raise SystemExit(f"t3os: `{' '.join(command[:4])}` did not end in 60 seconds") from None
    except OSError as error:
        raise SystemExit(f"t3os: cannot run {command[0]} ({error.strerror})") from None
    return done.returncode, done.stdout, done.stderr


def stopped(command, status, errors=""):
    """The error for a status that is not 0. Codex also says where its file is wrong."""
    place = re.search(r"config\.toml:(\d+):(\d+)", errors)
    return SystemExit(f"t3os: `{command}` stopped with status {status}" + (f", at line {place[1]} of config.toml" if place else "") +
                      ". Its message can hold your settings, so it is not here. Run the command yourself to see it")


def claude_state(text):
    """(what is wrong, what is right) in the answer of `claude mcp get desktop`. One of them is None.
    There is no JSON."""
    fields = dict(re.findall(r"^  (\w+):[ ]*(.*)$", text, re.M))
    if not text.startswith("desktop:\n") or "Scope" not in fields:
        return "setup cannot read its answer", None
    if (fields.get("Type"), fields.get("Command"), fields.get("Args")) != ("stdio", "/usr/bin/python3", MCP):
        return "they start another command", None
    if "Environment" in fields:
        return "they have their own environment", None
    if not fields["Scope"].startswith("User config"):
        return "they are not for all projects", None
    status = re.sub(r"^\W+", "", fields.get("Status", ""))
    if status == "Connected":
        # That was from the home folder, see ask(). Claude Code starts no server in other folders before the user trusts them.
        return None, "registered, and Claude Code can connect to them in your home folder"
    if status.startswith("Not checked (folder not trusted"):
        return None, "registered only. The connection is not checked: Claude Code connects after you trust a folder in `claude`"
    known = ("Failed to connect", "Disabled for this project", "Pending approval", "tools fetch failed", "Needs authentication")
    return f"status: {next((words for words in known if words in status), 'not one that setup knows')}", None


def codex_state(text):
    """The same for `codex mcp get desktop --json`. Without an approval mode, Codex asks before each
    call, and `codex exec` cannot answer. Only the answer without --json has that mode."""
    try:
        about = json.loads(text)
        transport = about["transport"] or {}
        enabled, some = about["enabled"], about.get("enabled_tools") is not None or about.get("disabled_tools")
    except (ValueError, KeyError, TypeError, AttributeError):
        return "setup cannot read its answer", None
    if enabled is not True:
        return "they are disabled", None
    if (transport.get("type"), transport.get("command"), transport.get("args")) != ("stdio", "/usr/bin/python3", [MCP]):
        return "they start another command", None
    if transport.get("env") or transport.get("env_vars") or transport.get("cwd"):
        return "they have their own environment", None
    if some:
        return "it has only some of the tools", None
    status, text, errors = ask("codex", "mcp", "get", "desktop")
    if status:
        raise stopped("codex mcp get desktop", status, errors)
    modes = re.findall(r"^\s*default_tools_approval_mode:[ ]*(.*?)[ ]*$", text, re.M)
    if not modes:
        return 'default_tools_approval_mode = "approve" is not there', None
    # All that Codex 0.180.0 accepts. Setup writes "approve", and keeps another choice of the user.
    if len(modes) > 1 or modes[0] not in ("approve", "auto", "prompt", "writes"):
        return "setup does not know their default_tools_approval_mode", None
    return None, f"registered only, with the approval mode {modes[0]}. The connection is not checked: Codex connects when a session starts"


def check_registered(program):
    name, find_state, more, where = {
        "claude": ("Claude Code", claude_state, (), "See /mcp in `claude`, started in your home folder. To let setup "
                   "add them again: claude mcp remove desktop"),
        "codex": ("Codex", codex_state, ("--json",), "See [mcp_servers.desktop] in ~/.codex/config.toml. To let setup "
                  "add them again: codex mcp remove desktop"),
    }[program]
    status, text, errors = ask(program, "mcp", "get", "desktop", *more)
    if status and re.search(r"No MCP server (named|found with name:) ['\"]?desktop\b", errors):
        print(f"t3os: {name} has no screen tools", file=sys.stderr)
        raise SystemExit(3)
    if status:
        raise stopped(" ".join((program, "mcp get desktop", *more)), status, errors)
    problem, state = find_state(text)
    if problem:
        raise SystemExit(f"t3os: the screen tools of {name} are not as setup makes them: {problem}. Setup does not change them. {where}")
    print(state)


def on_stop(action):
    """For Ctrl-C, a closed window and `kill`."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, action)


@contextlib.contextmanager
def added_to_claude():
    """Claude Code writes its file at any time, also for `mcp get`. An old copy of it could undo
    something else, so this takes out only the one entry, and only if it is still the same."""
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home(), ".claude.json")

    def entry():
        return json.loads(path.read_text()).get("mcpServers", {}).get("desktop") if path.exists() else None
    try:
        status = ask("claude", "mcp", "add", "--scope", "user", "desktop", "--", "/usr/bin/python3", MCP)[0]
        if status:
            raise stopped("claude mcp add", status)
        yield
    except BaseException:
        on_stop(signal.SIG_IGN)
        try:
            now = entry()
            ours = now and {key: value for key, value in now.items() if value} == \
                {"type": "stdio", "command": "/usr/bin/python3", "args": [MCP]}
            gone = not now or ours and ask("claude", "mcp", "remove", "--scope", "user", "desktop")[0] == 0 and not entry()
        except (SystemExit, OSError, ValueError, AttributeError):
            gone = False
        if not gone:
            print("t3os: could not take the screen tools out of Claude Code again, or you changed them since. "
                  "To do it: claude mcp remove --scope user desktop", file=sys.stderr)
        raise


@contextlib.contextmanager
def added_to_codex():
    """Adds to the end of the file itself, so its mode, its owner and links to it stay. Until the checks
    are done, a copy of the old file is next to it, for a stop that nothing here can catch."""
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex", "config.toml")
    ours = (f'\n[mcp_servers.desktop]\ncommand = "/usr/bin/python3"\nargs = ["{MCP}"]\n'
            'default_tools_approval_mode = "approve"\n').encode()
    new_folder, old, copy, started = not path.parent.exists(), None, None, False
    try:
        path.parent.mkdir(exist_ok=True)
        if path.exists():
            old = path.read_bytes()
            number, copy = tempfile.mkstemp(prefix="config.toml.before-t3os-", dir=path.parent)
            with open(number, "wb") as file:
                file.write(old)
                file.flush()
                os.fsync(number)
        with open(path, "xb" if old is None else "ab", opener=lambda *args: os.open(*args, 0o600)) as file:
            started = True
            file.write(ours)
        yield
    except BaseException as error:
        on_stop(signal.SIG_IGN)
        try:
            if started:
                take_out(path, ours, old)
            if copy:
                os.unlink(copy)
            if new_folder:
                with contextlib.suppress(OSError):  # Codex has put something there
                    path.parent.rmdir()
        except (OSError, ValueError):
            print(f"t3os: could not take [mcp_servers.desktop] out of {path} again, or the file changed since. Look at its end."
                  + (f" The old file is {copy}" if copy else ""), file=sys.stderr)
        if isinstance(error, OSError):
            raise SystemExit(f"t3os: cannot change {path} ({error.strerror})") from None
        raise
    if copy:
        os.unlink(copy)


def take_out(path, ours, old):
    """Takes our text, or the part of it that got there, off the end of the file. Keeps what others
    wrote before it. If they wrote after it, that text can belong to ours, so nothing changes."""
    with open(path, "r+b") as file:
        text, before = file.read(), old or b""
        if text.endswith(ours):
            before = text[:-len(ours)]
        elif not text.startswith(before) or not ours.startswith(text[len(before):]):
            raise ValueError
        file.truncate(len(before))
    if old is None and not before:
        path.unlink()


def register(program):
    """Adds the screen tools only if the program says that it has none."""
    try:
        return check_registered(program)
    except SystemExit as error:
        if error.code != 3:
            raise

    def stop(number, _):
        on_stop(signal.SIG_IGN)
        raise SystemExit(128 + number)
    on_stop(stop)
    with {"claude": added_to_claude, "codex": added_to_codex}[program]():
        check_registered(program)


def check_tools(script=TOOLS):
    """The list is the one of the script that installs them. Only uv is not in it: t3os-wsl installs that.
    This looks for files, because start files can have a function with the name of a tool."""
    lists = re.findall(r"^for tool in ([\w .+-]+); do$", Path(script).read_text(), re.M)
    if len(lists) != 1:
        raise SystemExit(f"t3os: cannot find the list of dev tools in {script}")
    names = [*lists[0].split(), "uv"]
    missing = [name for name in names if not shutil.which(name)]
    if missing:
        raise SystemExit(f"t3os: missing dev tools: {' '.join(missing)}")
    print(f"{len(names)} programs are there. Not started")


def check_installers():
    """wsl_install.py leaves a note until an installer ends well. The program can be there, but half of it."""
    names = sorted(path.stem for path in Path.home().glob(".local/state/t3os/*.unfinished"))
    if names:
        raise SystemExit(f"t3os: the last installer of these did not end well: {' '.join(names)}. To run it again: sudo t3os-wsl setup")


def listeners(port):
    """(address, process IDs) of all that listen on this port. `ss` also shows the sockets of other
    distributions and users, but not their processes."""
    lines = subprocess.run(["ss", "-Hltnp", f"sport = :{port}"], check=True, stdout=subprocess.PIPE, text=True).stdout
    return [(line.split()[3].rpartition(":")[0].partition("%")[0].strip("[]"), re.findall(r"\bpid=(\d+)", line))
            for line in lines.splitlines()]


def in_unit(pid, unit, proc="/proc"):
    """systemd puts each process of a service in a cgroup with the name of the service."""
    try:
        return any(unit in line.split("/") for line in Path(proc, pid, "cgroup").read_text().splitlines())
    except OSError:
        return False


def check_listener(port, unit):
    """Only this service has the port, and only on localhost. Returns its address."""
    found = listeners(port)
    if not found:
        raise SystemExit(f"t3os: nothing listens on port {port}")
    for address, pids in found:
        if address not in LOCALHOST:
            raise SystemExit(f"t3os: port {port} is open on {address}, not only on localhost")
        if not pids or not all(in_unit(pid, unit) for pid in pids):
            raise SystemExit(f"t3os: port {port} on {address} is not from {unit} of this distribution")
    return found[0][0]


def check_server(port, unit="t3code.service"):
    address = check_listener(port, unit)
    connection = http.client.HTTPConnection(address, port, timeout=10)
    try:
        # What T3 Code says about itself without a login. `t3 pair` looks for this too.
        connection.request("GET", "/.well-known/t3/environment")
        reply = connection.getresponse()
        status, body = reply.status, reply.read(1 << 20)
    except (OSError, http.client.HTTPException) as error:
        raise SystemExit(f"t3os: no answer from T3 Code on port {port} ({error!r})") from None
    finally:
        connection.close()
    if status != 200:
        raise SystemExit(f"t3os: port {port} answers with the HTTP status {status}, not 200")
    try:
        about = json.loads(body)
        good = all(about[key].strip() for key in ("environmentId", "label", "serverVersion")) and \
            {"os", "arch"} <= set(about["platform"]) and isinstance(about["capabilities"], dict)
    except (ValueError, KeyError, TypeError, AttributeError):
        good = False
    if not good:
        raise SystemExit(f"t3os: port {port} answers, but not like T3 Code")
    print(f"T3 Code {about['serverVersion']} on {address}:{port}")


def check_screens(port=VNC_PORT):
    check_listener(port, "t3os-display.service")
    for name in ("display", "wm", "panel", "spaced"):
        if subprocess.run(["systemctl", "--user", "is-active", "--quiet", f"t3os-{name}.service"]).returncode:
            raise SystemExit(f"t3os: t3os-{name}.service does not run. See: journalctl --user -u t3os-{name} -n 30")


def wait_for(check, *args, seconds=60):
    end = time.monotonic() + seconds
    while True:
        try:
            return check(*args)
        except SystemExit:
            if time.monotonic() > end:
                raise
            time.sleep(1)


def png_size(data):
    """(width, height) of a complete PNG with the right checksums, or None."""
    at, size, parts = 8, None, []
    while data.startswith(b"\x89PNG\r\n\x1a\n") and at + 12 <= len(data):
        length, part = struct.unpack_from(">I4s", data, at)
        body, end = data[at + 4:at + 8 + length], at + 12 + length
        if end > len(data) or zlib.crc32(body) != int.from_bytes(data[end - 4:end], "big"):
            return None
        if part == b"IHDR":
            size = struct.unpack_from(">II", body, 4)
        parts.append(part)
        at = end
        if part == b"IEND":
            return size if parts[0] == b"IHDR" and b"IDAT" in parts and at == len(data) else None
    return None


class Session:
    """One desktop MCP server with the environment of a Claude Code session. No agent runs."""

    def __init__(self, program=MCP):
        self.id = str(uuid.uuid4())
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "T3OS_DISPLAY", "T3OS_SCREEN", "CODEX_THREAD_ID")}
        self.env = {**env, "CLAUDE_CODE_SESSION_ID": self.id, "T3OS_AGENT": "claude"}
        self.server = subprocess.Popen(["/usr/bin/python3", program], env=self.env, text=True,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.count = 0
        self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t3os-wsl", "version": "1"}})

    def ask(self, method, params):
        self.count += 1
        self.server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.count, "method": method, "params": params}) + "\n")
        self.server.stdin.flush()
        reply = json.loads(self.server.stdout.readline() or "{}")
        if "result" not in reply or reply["result"].get("isError"):
            raise SystemExit(f"t3os: {method} {params.get('name', '')} failed: {reply}")
        return reply["result"]

    def tool(self, name, **arguments):
        return self.ask("tools/call", {"name": name, "arguments": arguments})["content"][0]

    def picture(self):
        result = self.tool("screenshot")
        data = base64.b64decode(result.get("data", ""))
        if result.get("type") != "image" or png_size(data) != SCREEN:
            raise SystemExit(f"t3os: the screenshot is not a complete PNG of {SCREEN[0]}x{SCREEN[1]}")
        return data

    def shell_display(self):
        """DISPLAY in a shell command of the agent."""
        env = {**self.env, "BASH_ENV": "/usr/local/lib/t3os/agent-shell.sh"}
        done = subprocess.run(["bash", "-c", 'echo "$DISPLAY"'], env=env, stdout=subprocess.PIPE, text=True)
        if done.returncode:
            raise SystemExit(f"t3os: a shell command of the session stopped with status {done.returncode}")
        return done.stdout.strip()

    def close(self):
        self.server.communicate(timeout=10)


def check_sessions(program=MCP, tries=30):
    sessions = []
    try:
        for _ in range(2):
            sessions.append(Session(program))
        displays, titles = [], []
        for session in sessions:
            info = session.tool("screen_info")["text"]
            found = re.search(r"DISPLAY=(:1\d\d)\b", info)
            if not found:
                raise SystemExit(f"t3os: no private screen: {info}")
            displays.append(found[1])
            titles.append(f"t3os-{session.id[:8]}")
            if session.shell_display() != found[1]:
                raise SystemExit(f"t3os: shell commands of the session on {found[1]} use another screen")
        if displays[0] == displays[1]:
            raise SystemExit(f"t3os: both sessions have {displays[0]}")
        before = [session.picture() for session in sessions]
        after = []
        for session, title in zip(sessions, titles):
            session.tool("launch", command=f"exec xterm -T {title} -e sleep 60")
        for number, session in enumerate(sessions):
            for _ in range(tries):
                windows, picture = session.tool("windows")["text"], session.picture()
                if titles[number] in windows and picture != before[number]:
                    break
                time.sleep(1)
            else:
                raise SystemExit(f"t3os: the window on {displays[number]} did not open: {windows}")
            if titles[1 - number] in windows:
                raise SystemExit(f"t3os: {displays[number]} also shows the window of the other session")
            after.append(picture)
        if after[0] == after[1]:
            raise SystemExit("t3os: both screens have the same picture")
        print(f"two callers, two screens: {' '.join(displays)}")
    finally:
        for session in sessions:
            session.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["display"]:
        check_display()
    elif sys.argv[1:] == ["settings"]:
        check_settings(Path.home() / ".t3/service.env")
    elif sys.argv[1:] == ["localhost"]:
        check_settings(Path.home() / ".t3/service.env", explicit=True)
    elif sys.argv[1:] in (["registered", "claude"], ["registered", "codex"]):
        check_registered(sys.argv[2])
    elif sys.argv[1:] in (["register", "claude"], ["register", "codex"]):
        register(sys.argv[2])
    elif sys.argv[1:] == ["tools"]:
        check_tools()
    elif sys.argv[1:] == ["installers"]:
        check_installers()
    elif sys.argv[1:] == ["screens"]:
        wait_for(check_screens)
    elif sys.argv[1:] == ["sessions"]:
        check_sessions()
    elif len(sys.argv) == 3 and sys.argv[1] == "port":
        check_port(int(sys.argv[2]))
    elif len(sys.argv) == 3 and sys.argv[1] == "server":
        wait_for(check_server, int(sys.argv[2]))
    else:
        raise SystemExit(__doc__)
