#!/usr/bin/python3
"""How `t3os-wsl setup` downloads and starts installers, and what it does with their messages.

  wsl_install.py install [--private] [--program PROGRAM --url URL] NAME COMMAND...
      runs COMMAND, the installer of NAME. With --url, its stdin is the file from there, and it
      runs only if PROGRAM is missing, or if its last installer did not end well. The messages of
      a private installer can hold the settings of the user, so nobody sees them
  wsl_install.py curl ARGUMENTS... URL
      runs curl with these for a script that asks it for a file or an answer, with the same new tries
  wsl_install.py redact     copies stdin to stdout, without passwords, keys and home folders

COMMAND starts once, and only when the file is complete and its shell can read all of it. The file has no name on the disk and only
this user can open it, so nothing is left after a stop.

Only the download of the file is tried again, because that changes nothing on the PC. An installer
can stop halfway, so it starts only once in a setup. It can also leave a PROGRAM that does not work,
so a note in ~/.local/state/t3os stays until an installer ends well. What it downloads is its own
business, with one exception: see FIRST_FOLDERS.

"This can be temporary" at the end of a message is for t3os-wsl: that step gets one more round, with one try for each download.
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# A failed download gets a new try after these pauses, but not after BUDGET seconds. No limit is for
# the length of a download: a slow one goes on for as long as something arrives.
PAUSES = (2, 5, 15)
BUDGET = 300
CONNECT = 30
SILENCE = 60
EVERY = 30  # seconds between two lines of progress

# The network, or a server that has a problem right now. All other errors stay the same.
TRANSIENT = {5, 6, 7, 16, 18, 28, 35, 52, 55, 56, 92}
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
CERTIFICATE = {51, 58, 60, 77, 80, 83, 90, 91}

# Installers that first download, and then make one of these folders in the home folder. If theirs is not there,
# and the message of their curl says that the network failed, nothing has changed. For Vite+, see print_curl_error
# and acquire_and_handoff in its packages/cli/install.sh.
FIRST_FOLDERS = {"vp": (".local/share/vite-plus", ".vite-plus")}
CURL_SAID = re.compile(rb"\(curl exit code (\d+)\)")

running = None  # what a signal has to stop
stopped = 0


def stop(number, _):
    global stopped
    stopped = number
    if running is None:
        raise SystemExit(128 + number)
    if running != "starts":
        running.terminate()


def run(command, report, **files):
    """The status of the command. While it runs, report(process ID, seconds) can say how far it is."""
    global running
    running = "starts"
    try:
        child = running = subprocess.Popen(command, **files)
    except OSError as error:
        raise SystemExit(f"t3os: cannot run {command[0]} ({error.strerror})") from None
    if stopped:
        child.terminate()
    start = time.monotonic()
    while True:
        try:
            status = child.wait(EVERY)
            break
        except subprocess.TimeoutExpired:
            report(child.pid, time.monotonic() - start)
    running = None
    if stopped:
        raise SystemExit(128 + stopped)
    return status


def say(text):
    print(text, file=sys.stderr, flush=True)


def duration(seconds):
    return f"{int(seconds) // 60} min {int(seconds) % 60} s" if seconds >= 60 else f"{int(seconds)} s"


def size(count):
    for unit, factor in (("MB", 1e6), ("KB", 1e3)):
        if count >= factor:
            return f"{count / factor:.1f} {unit}"
    return f"{int(count)} bytes"


def ended(status):
    return f"stopped with status {status}" if status >= 0 else f"was stopped by signal {-status}"


def why_not_again(status, connect):
    if connect >= 400:
        return "the proxy refuses it. Check the proxy"
    if status in CERTIFICATE:
        return "curl does not trust the certificate. Check the clock of this PC and the proxy, but do not turn this check off"
    if status == 1:
        return "this address, or the one that it leads to, does not start with https"
    if status == 22:
        return "the server refuses this address. It can be out of date, so look for a newer t3os"
    return "this does not look temporary"


class Failed(SystemExit):
    """A download that failed, with the status of curl."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def download(what, url, file, arguments=()):
    """Puts all of it into the file, or ends with the reason. arguments: what a script wants from curl for this URL.
    It then looks at the answer itself."""
    start, nothing_ran = time.monotonic(), "" if arguments else " Nothing of it ran."
    address = re.sub(r"^\w+://|[/?#].*", "", url).rpartition("@")[2]
    pauses = () if os.environ.get("T3OS_ONE_TRY") else PAUSES  # the second round of setup
    for number, pause in enumerate((*pauses, None), 1):
        file.seek(0)
        file.truncate()
        before = [0, 0]

        def report(_, seconds):
            count = os.fstat(file.fileno()).st_size
            say(f"  {what}: {size(count)}, {size((count - before[0]) / (seconds - before[1]))}/s, {duration(seconds)}")
            before[:] = count, seconds

        with tempfile.TemporaryFile() as errors:
            # -q: not the ~/.curlrc of the user. It could add headers to the file that the shell runs, turn
            # off the check of the certificate, or multiply the tries. curl takes -q only in the first place.
            # --proto is also for the addresses that the server sends curl to.
            status = run(["curl", "-q", "--proto", "=https", "--connect-timeout", str(CONNECT), "--speed-limit", "1", "--speed-time", str(SILENCE),
                          *(arguments or ("-fsSL", "-w", r"%{stderr}\n%{http_code} %{http_connect}\n", url))],
                         (lambda *_: None) if arguments else report, stdin=subprocess.DEVNULL, stdout=file, stderr=errors)
            errors.seek(0)
            said = errors.read().decode(errors="replace")
        answer = re.search(r"^(\d{3}) (\d{3})$", said, re.M)
        if not answer:  # not our own -w, so only the message of curl can have one of the two
            answer = re.search(r"^curl: .*(?:returned error: (\d{3})|tunnel failed, response (\d{3}))", said, re.M)
        http, connect = (int(code or 0) for code in answer.groups()) if answer else (0, 0)
        count, seconds = os.fstat(file.fileno()).st_size, time.monotonic() - start
        if arguments and status == 0:
            return
        if status == 0 and http == 200 and count:
            return say(f"  {what} is complete: {size(count)}, {duration(seconds)}")
        for line in re.findall(r"^curl: .*", said, re.M):
            say(f"  {line}")
        problem = f"curl {ended(status)}" + (f", HTTP status {http}" if http not in (0, 200) else "") + \
            (f", HTTP status {connect} from the proxy" if connect >= 400 else "") + ("" if count or status else ", but the file is empty")
        transient = http in TRANSIENT_HTTP if status == 22 else status in TRANSIENT and (connect < 400 or connect in TRANSIENT_HTTP)
        if not transient:
            raise Failed(f"t3os: {what} failed: {problem}. Not tried again: {why_not_again(status, connect)}.{nothing_ran}", status)
        if pause is None or seconds + pause > BUDGET:
            raise Failed(f"t3os: {what} failed: {problem}, {f'{number} tries' if pauses else 'one more try'} in {duration(seconds)}, from {address}.{nothing_ran} This can be temporary", status)
        say(f"  {what}, try {number} of {len(pauses) + 1}: {problem}. Again in {pause} s")
        time.sleep(pause)


def curls(parent, proc="/proc"):
    """{process ID: bytes} of each curl that this process started, also through others. The bytes are what it wrote,
    so this is only near to what it got: its messages count too, and one curl can get many files."""
    parents, found = {}, {}
    for path in Path(proc).glob("[0-9]*"):
        try:
            name, fields = (path / "stat").read_text(errors="replace").split("(", 1)[1].rsplit(")", 1)
            parents[int(path.name)] = int(fields.split()[1])
            if name == "curl":
                found[int(path.name)] = int(re.search(r"^wchar: (\d+)$", (path / "io").read_text(), re.M)[1])
        except (OSError, ValueError, IndexError, TypeError):
            continue  # it ended, or belongs to another user

    def ours(process):
        for _ in parents:
            if process == parent:
                return True
            process = parents.get(process)
        return False
    return {process: count for process, count in found.items() if ours(process)}


def copy(source, kept):
    """What the installer says goes on to the log at once, and its end stays here."""
    while True:
        data = os.read(source, 65536)
        if not data:
            return
        kept[0] = (kept[0] + data)[-10000:]
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def check_script(what, command, url, file):
    """The shell of the command reads all of the file, and runs nothing. Without this, it runs each line before the one
    that it cannot read. This finds a page instead of a script, but not each file that is incomplete."""
    shell = next(word for word in command if word in ("sh", "bash"))
    file.seek(0)
    with tempfile.TemporaryFile() as errors:
        status = run([shell, "-n"], lambda *_: None, stdin=file, stdout=subprocess.DEVNULL, stderr=errors)
        errors.seek(0)
        said = errors.readline(300).decode(errors="replace").strip()
    if status:
        raise SystemExit(f"t3os: {what} did not start: {shell} cannot read all of the file from {url}. "
                         f"It can be a page of a server or proxy, or incomplete. Nothing of it ran: {said}")


def install(name, command, url=None, private=False, program=None):
    unfinished, this_setup = Path.home() / f".local/state/t3os/{program}.unfinished", os.environ.get("T3OS_RUN", "")
    what = f"the installer of {name}"
    if program and unfinished.exists():
        if this_setup and unfinished.read_text() == this_setup:
            raise SystemExit(f"t3os: {what} already failed in this setup, so it does not start again now. Its messages are above")
    elif program and shutil.which(program):
        return
    before = [{}, 0]

    def report(process, seconds):
        now = curls(process)
        speed = sum(count - before[0].get(one, 0) for one, count in now.items()) / (seconds - before[1])
        say(f"  {what} runs: {duration(seconds)}" + (f". Its curl wrote about {size(sum(now.values()))}, {size(speed)}/s" if now else ""))
        before[:] = now, seconds

    with tempfile.TemporaryFile(buffering=0) as file:
        if url:
            download(f"the download of {what}", url, file)
            check_script(what, command, url, file)
            file.seek(0)
        if program:
            unfinished.parent.mkdir(parents=True, exist_ok=True)
            unfinished.write_text(this_setup)
        output, end, folders = subprocess.DEVNULL if private else None, [b""], FIRST_FOLDERS.get(program)
        if folders:
            source, output = os.pipe()
            reader = threading.Thread(target=copy, args=(source, end), daemon=True)
            reader.start()
        status = run(command, report, stdin=file, stdout=output, stderr=output)
        if folders:
            os.close(output)
            reader.join(5)  # a program that the installer left running can still have it open
    lost = CURL_SAID.findall(end[0])
    if status and lost and int(lost[-1]) in TRANSIENT and not any((Path.home() / folder).exists() for folder in folders):
        unfinished.unlink()
        raise SystemExit(f"t3os: {what} {ended(status)}: its curl stopped with status {int(lost[-1])}, before it installed anything. This can be temporary")
    if status:
        raise SystemExit(f"t3os: {what} {ended(status)}." + (" Its own download was complete." if url else "") +
                         (" Its messages can hold your settings, so they are not here, and the reason is not known." if private
                          else " Its messages are above.") + " Setup does not start it again by itself")
    if program:
        unfinished.unlink()


# One value as a shell or JSON writes it. A comma or bracket after the last quote stays, but only if no more of
# the value can follow. If a quote does not end, or ends in the middle of a word, the rest of the line goes too.
# A quote at the end of a word can belong to a longer text, so the words after it stay.
QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'[^']*')"""
WORD = r"""(?:""" + QUOTED + r"""(?=[,;)\]}]*(?:\s|$)|[)\]}]*,"[\w.-]+":)|(?:""" + QUOTED + r"""|\\.|[^\s"'\\])+(?:["'][^\s"',;)\]}].*)?|["'\\].*)"""
# After a comma, the same word can have the name of the next one: --proxy-user a:b,--proxy-user c:d
VALUE = WORD + r"(?:(?:(?<=user)|(?<=-u)|(?<==))\s+" + WORD + ")*"
# What can be between the name of an option and its value, also in a list of JSON or Python.
SPACE = r"""["']?(?:\s*[=,]\s*|\s+)"""


def with_password(match):
    """-U and -u mean something else for other programs. For curl, the value has a colon. Other programs can have an
    address after -u, but a password can start with // too, so only the usual schemes count."""
    value = match[2].lstrip("\"'=")
    address = re.match(r"(?:https?|ssh|git|ftp|file)://", value) and not re.search(r"proxy|U", match[1])
    return match[1] + "(hidden)" if ":" in value and not address else match[0]


# The value goes, and the words before it stay.
RULES = [(re.compile(rule, re.I), text) for rule, text in (
    (r"((?:proxy-)?authorization|(?:set-)?cookie)([\"']?\s*[:=]).*", r"\1\2 (hidden)"),
    (r"(://)(?:[^\s/?#]*@|[^\s/?#:@]*:(?!\d+(?:[/?#]|$))[^\s@]{0,500}@)", r"\1(hidden)@"),
    (r"(proxy[-_]?user" + SPACE + ")" + VALUE, r"\1(hidden)"),
    (r"(proxy[-_]?user[\"']?\s*:\s*)(" + VALUE + ")", with_password),
    (r"((?<![\w-])(?:--user" + SPACE + r"|-[a-z]*u" + SPACE + r"|-[a-z]*?(?-i:U)|-u))(" + VALUE + ")", with_password),
    (r"(?<![\w/])[^\s:@/\"'=]{1,100}:[^\s@/\"']{1,200}@(?=[\w.\[\]:-]+:\d)", "(hidden)@"),
    (r"(://(?:(?!://)[^\s?#\"'<>])*[?#])[^\s\"'<>]+", r"\1(hidden)"),
    (r"(_proxy[\"']?\s*[=:]\s*)" + VALUE, r"\1(hidden)"),
    (r"(token|secret|password|passwd|passphrase|signature|credential|(?:api|access|private)[-_]?key)([\"']?\s*[=:]\s*)" + VALUE,
     r"\1\2(hidden)"),
    (r"\b(bearer\s+)\S+", r"\1(hidden)"),
    (r"/home/[^\s/\"':]+", "~"))]


def redact(line, proxy=()):
    """proxy: how messages can name the proxy of this run."""
    if proxy:  # apt: [IP: 192.0.2.1 3128]
        line = re.sub(r"\[IP: .*", "[IP: not shown]", line)
        if any(part in line for part in proxy):
            return "(a message about your proxy, not shown)\n"
    for rule, text in RULES:
        line = rule.sub(text, line)
    return line


def main(arguments):
    if arguments == ["redact"]:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        proxy = [part for part in os.environ.get("T3OS_HIDE", "").split("\n") if part]
        for line in iter(sys.stdin.buffer.readline, b""):
            sys.stdout.buffer.write(redact(line.decode(errors="surrogateescape"), proxy).encode(errors="surrogateescape"))
            sys.stdout.buffer.flush()
        return
    if arguments[:1] not in (["install"], ["curl"]):
        raise SystemExit(__doc__)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, stop)
    if arguments.pop(0) == "curl":
        with tempfile.TemporaryFile() as file:
            try:
                download(f"the download from {arguments[-1]}", arguments[-1], file, arguments)
                status = 0
            except Failed as error:
                say(error)
                status = error.status
            file.seek(0)
            shutil.copyfileobj(file, sys.stdout.buffer)
        raise SystemExit(status)
    private, url, program = arguments[:1] == ["--private"], None, None
    del arguments[:private]
    if arguments[:1] == ["--program"]:
        program, url = arguments[1], arguments[3]
        del arguments[:4]
    try:
        install(arguments[0], arguments[1:], url, private, program)
    except OSError as error:
        raise SystemExit(f"t3os: cannot install {arguments[0]} ({error.strerror})") from None


if __name__ == "__main__":
    main(sys.argv[1:])
