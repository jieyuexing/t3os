# t3os in WSL2

Build a `.wsl` file and install t3os alongside your existing WSL distributions. The setup script
installs T3 Code, Claude Code, Codex and the desktop services for agent sessions.

**Unofficial Windows x64 prototype.** This branch has no guaranteed maintenance. You can fork it
under the [t3os license](../LICENSE).

On one Windows PC, a fresh distro booted, the T3 Code pairing page opened, services came back
after a distro restart, and uninstall removed the distro. **Setup still exited 1 because
`fnm` was missing.** See [Windows results](#windows-results) and [known limitations](#known-limitations).

Start with [Build](#build) on Linux or macOS, then [Install](#install) on Windows.
See [Remove](#remove) for how to uninstall this distribution.

## Build

On Linux or macOS, including ARM, use Python 3.9 or newer and allow 1 GB of free space.
From the root of this branch, run the following command as a regular user.

```sh
wsl/build.py
```

It downloads Ubuntu's WSL image (400 MB), checks its SHA-256, and writes
`stick/.cache/t3os-<version>-amd64.wsl`. The `tar sha256` that it prints is the same on each
computer for the same commit. The `sha256` of the file can differ with another zlib. A file that
fails the check does not replace an older one. `wsl/build.py --check <file>` compares a package
with this clone, so use the commit that built it. The package also needs the fixes that this branch has
in the scripts of `stick/`. In a clone without them, `wsl/build.py` stops and names what is missing.

Microsoft's `validate-modern.py` reports one error: it does not know `general.guiApplications`. WSL
does: its source reads that key from `/etc/wsl.conf`. Here it keeps the screens apart from those of
Windows, so it stays.

The package has Ubuntu's files, so do not publish it before you have read
[Ubuntu's rules for changed images](https://canonical.com/legal/intellectual-property-policy).

## Install

Copy the resulting `.wsl` file to Windows. Replace `<version>` below with the version string
from the filename printed by the build.

Use an x86_64 PC with WSL 2.6 or newer (`wsl --version`), with WSL2 as the version for new
distributions (`wsl --status`). In PowerShell:

```powershell
wsl --list --verbose                 # note what is there. T3OS must not be in the list
netstat -ano | findstr ":13773 :5999"      # should print nothing
wsl --install --from-file .\t3os-<version>-amd64.wsl --name T3OS
```

It asks for the name and password of a new Linux user. This needs no internet. Then, in the same
window:

```sh
sudo t3os-wsl setup      # downloads a few GB. After a failure, run it again
exec bash -l             # this window does not know the new commands yet
t3os-wsl verify
t3 pair                  # the pairing code. It is a secret
```

Open <http://localhost:13773> on Windows and use that code. The code also proves that this is
the right server: another one does not take it.

**Another port.** T3 Code for Windows uses 3773, so this one uses 13773. If a program on Windows
or in another distribution has that port too, choose one: `sudo t3os-wsl setup --port 14773`.
Setup sees the other distributions. It cannot see the programs of Windows, so look with `netstat`
first. Port 443 is not used. The screens need 5999 and display `:99`. If those are taken, setup
stops and says so.

**Behind a proxy.** Only if this PC needs one. `sudo` drops the proxy of your shell, so name it for
this one run. `read` keeps it out of the history of the shell:

```sh
read -rsp 'Proxy, such as http://192.0.2.1:3128: ' https_proxy
export https_proxy http_proxy="$https_proxy" no_proxy=localhost,127.0.0.1,::1
sudo --preserve-env=https_proxy,http_proxy,no_proxy t3os-wsl setup
unset https_proxy http_proxy no_proxy
```

If the proxy has no password, PowerShell on Windows can do it in one command. Do not put a password
there: the history of PowerShell keeps the command, and other programs can see it.

```powershell
wsl.exe -d <name> -u root -- env https_proxy=http://192.0.2.1:3128 http_proxy=http://192.0.2.1:3128 "no_proxy=localhost,127.0.0.1,::1" /usr/local/bin/t3os-wsl setup
```

If only some addresses fail through the proxy, and they answer without it, name them in `no_proxy`.
Which ones depends on your network, so setup has no such list. In one test, a proxy gave the error
502 for some packages of Ubuntu, and this helped:

```powershell
wsl.exe -d <name> -u root -- env https_proxy=http://192.0.2.1:3128 "no_proxy=localhost,127.0.0.1,::1,archive.ubuntu.com,security.ubuntu.com" /usr/local/bin/t3os-wsl setup
```

Use the small letters: `apt` and `curl` do not read `HTTP_PROXY`. Only the steps that download
something get the proxy, with the installers that they start. The checks, T3 Code, the screens and
the agents do not. Setup saves it nowhere, so give it again for each run, and it leaves out the
messages that name it. `127.0.0.1` is this distribution: a proxy on Windows usually has another
address here. T3 Code, Claude Code and Codex need their own proxy settings later, if they cannot
reach the internet without one.

**Only localhost.** Setup stops if `~/.t3/service.env` opens T3 Code to other networks
(`T3CODE_LAN=true`, or another `T3CODE_HOST`), and does not change that file. After you correct it,
run `systemctl --user restart t3code.service` and then setup again. If the file says nothing about
networks, a T3 Code service that is already there would open the port to all of them. Then setup
adds `T3CODE_LAN=false`, looks at the file again, and only then restarts T3 Code. If such a service
runs already, its port stays open until that restart, which comes after the packages and the agents.
To close it at once, run `systemctl --user stop t3code.service` before setup.

**Your own agent settings.** Setup adds the screen tools to Claude Code and Codex as an MCP server
with the name `desktop`. If there is already a different server with that name, or it is disabled,
setup changes nothing. It says what is different, and how to let setup add its own. For Codex, setup
writes the approval mode `approve`: Codex does not ask before each call. If you choose `prompt`,
`writes` or `auto`, setup keeps that.

**If adding them fails,** or you stop setup with Ctrl-C, setup takes out what it added:

- `~/.codex/config.toml` gets its old text back and keeps its mode. If it was not there, it is gone
  again. Text that another program put before the new lines stays. If something comes after them,
  setup leaves the file as it is and says so.
- From `~/.claude.json`, setup takes out only the entry `desktop`, with `claude mcp remove`. Claude
  Code writes to that file all the time, so an old copy could undo something else.
- After a power cut or `kill -9`, nothing is taken out. The old Codex file is then next to the new
  one, as `config.toml.before-t3os-<random>`. Only you can read it. Delete it when all is well.
- The two network lines in `~/.t3/service.env`, the packages, and the programs stay. The next run
  goes on from there.

**What `verify` proves.** The services run, their ports belong to them and are open on localhost
only, T3 Code answers as T3 Code, two callers of the screen tools get separate screens, user
namespaces work, and Chrome starts with its default settings. It does not read the state of Chrome's
sandbox: open `chrome://sandbox` on a screen for that.

The dev tools are those in the list of `stick/install-linux-user.sh`, and `uv`. `verify` names each
one that is not in the `PATH` of a login shell. Your own copy counts too. It does not start them, so
it does not know if one is broken or empty. Of Playwright's Chromium it knows only that setup got it once. If
something is missing, `sudo t3os-wsl setup` installs that and looks for a new Chromium, no more.

For the agents, there are three levels:

1. *Registered:* the agent has the screen tools in its settings. For Codex, `verify` knows no more.
2. *Connected:* Claude Code started them from your home folder. In another folder, it does that only
   after you start `claude` there and trust the folder. If it says "The connection is not checked",
   you are at level 1.
3. *Used:* an agent made a screenshot. `verify` starts no agent, so test this yourself: log in to
   both, and ask them at the same time to open a different page on their screen and to send a
   screenshot.

**If a download fails.** Setup gets the installers of Claude Code, Codex, T3 Code, Vite+ and uv
itself, and it does the downloads of `stick/install-linux-user.sh` in the same way.

- In the first round, setup makes up to four attempts per file for temporary failures such as
  curl errors 18, 28, 35 and 56 or HTTP 408, 429, 500, 502, 503 and 504. It waits 2, 5 and 15 seconds
  between attempts. The five-minute retry budget applies only to this round. HTTP 404 and certificate
  errors stop retries for that request in the first round.
- After the other steps finish, setup can repeat a step that had a temporary failure. A download can
  get one more attempt, for up to five in total. Other requests and commands in the same step
  [can also run again](#known-limitations).
- No download has a time limit. Setup gives up on a connection that takes 30 seconds to start, or
  that brings nothing for 60 seconds.
- An installer runs only when its file is complete, and when its shell can read all of it (`sh -n` or
  `bash -n`). This finds a page of a proxy, or a file that ends in the middle of a command. It cannot
  find a file that ends between two commands.
- What an installer downloads is not in this, and neither are Chrome and the packages. That is most of
  the data. Such a download can fail where setup cannot try it again.
- A failed installer may have already made changes. Setup normally waits for you to rerun it.
  Vite+ is the exception. If its installer reports a temporary curl error and neither of its two
  default directories exists, setup assumes installation hasn't started and can try again.
  [That assumption can be wrong](#known-limitations).
- To go on, run `sudo t3os-wsl setup` again, with the same proxy if you gave one. It keeps what is there,
  and starts each installer again that failed or was stopped, also if its program is there already: that
  can be half of it. Until that worked, `verify` names it too. The notes about this are
  `~/.local/state/t3os/<program>.unfinished`. In the case of Vite+ above, there is no such note.
- **If the same address fails each time,** more runs do not help. The message names the address. Try it in
  a browser on Windows, then use another network or a proxy, or `no_proxy` if only the proxy cannot
  reach it.
- At the end, setup names each step that failed, and says its reason again.
- "The download of the installer" and "the installer" are two messages. An installer that stopped
  with status 35 can have the same problem as `curl` with 35, or another one: setup does not know.
- Every 30 seconds, setup says how long an installer runs, and about how much its `curl` wrote. That
  is an estimate: it can be more than one file, and it starts again with the next `curl`. Not all of
  them use `curl`. In one test, Vite+ took 17 minutes. Each step says how long it took.
- These downloads do not read your `~/.curlrc`: a line such as `include` would put other text
  into a file that a shell runs. If your proxy is only in there, give it as above. If your network
  needs its own certificate, add that to Ubuntu with `update-ca-certificates`. The installers and
  your own `curl` still read that file.
- Setup trusts these addresses, as the install commands of their makers do. They, and the ones
  that they lead to, must use `https`, and `curl` checks the certificate of the server. Nothing
  checks a signature of the file. The installers run as your user, not as root.

**Logs.** `/var/lib/t3os/<step>.log` has the output of each step. Only root can read it, so use
`sudo cat`. Messages of Claude Code, Codex and T3 Code, and of their installers, can hold your
settings. Setup leaves them out, and says which program stopped and with which status. To see the
message, run that command yourself. In all other messages, setup hides what looks like a key: the
user and the part after `?` in an address, `Authorization` and cookies, `token=` and such, the value
of `--proxy-user` and `-U`, and the name of your home folder. It cannot know every kind of key, so
read a log before you share it.

Keep a window of the distribution open. WSL stops it soon after the last one closes, with the
agents in it.

## Remove

**This deletes all data in the distribution, and there is no way back.** Copy what you need out of it
first. Then look up its exact name:

```powershell
wsl --list --verbose
```

If it is `T3OS`, and you want to delete that one, run these. With another name, change both lines:

```powershell
wsl --terminate T3OS
wsl --unregister T3OS
```

The `.wsl` file that you installed from stays. Delete it yourself.

If T3OS became the default distribution, set yours back with `wsl --set-default <name>`. Never
use `wsl --shutdown` for this: it stops the other distributions too.

## What is different from a real t3os PC

| Part | In WSL |
| --- | --- |
| `sudo` | needs the password |
| T3 Code | listens on localhost only, port 13773 |
| Windows drives and programs | off, in `/etc/wsl.conf` of this distribution |
| Kernel, `sysctl`, firewall, clock, DNS | from WSL. The package has none of t3os's files for them, and masks the services of Ubuntu that would change them for all distributions, such as netplan |
| AppArmor | the services that load its profiles are masked. That is not all: if the kernel has AppArmor on (`aa-enabled`), the install scripts of `snapd`, `apparmor` and `man-db` still load theirs when Ubuntu updates or reinstalls them, for all distributions. Nothing here stops that |
| Network cards | udev still handles them, but gives them no names, and its last step for a card is `/usr/bin/true`. In Ubuntu, that step sets the `sysctl` values of the card again |
| Snap | off. `snapd` is masked |
| Tailscale, SSH, Wi-Fi, avahi, swap, watchdogs | not there |
| `t3os` command and release notice | not there. They lead to an update for real PCs |
| Packages | setup removes none: it stops if apt would have to. That includes the scripts that it starts, such as `t3os-desktop-setup`, but not your own `apt-get`. It upgrades one of Ubuntu only if a new package needs that |
| Updates | Ubuntu installs its security updates each day, as in its own WSL image. The rest is by hand: `sudo apt-get update && sudo apt-get upgrade`. That includes Chrome, and `gh` if it comes from GitHub's own source: they get no security updates by themselves. This is a choice for the experiment only. For long use, turn them on for Chrome again. Claude Code updates itself. The hourly update of t3os for the agents is off. Turn it on with `systemctl --user enable --now t3os-update-agents.timer` |

This is not a sandbox. Distributions share the kernel and the network, and a person with access
to the Windows account can read all files in it.

`stick/desktop.sh`, `UPDATING.md` and the first boot of the USB stick are not for WSL: they set
`sysctl` values and a firewall. `wsl/build.py --check <file>` fails if a package has them.

## Change it

The files that only WSL gets are in `wsl/root`, and `wsl/build.py` lists those that it takes from
`stick/`. The tests need Python 3.9 or newer on Linux or macOS, and no Windows. They use stand-ins, so
they install nothing and need no network:

```sh
(cd tests && python3 -m unittest test_wsl test_dev_tools test_installs)
```

Never try the scripts themselves on the computer that you work on. After a change, build the package
again, import it under a new name, and run `setup` and `verify` there.

## Known limitations

Both `setup` and `verify` can succeed even when a developer tool is unusable. The checks look for
executables on `PATH` without running every tool. We observed the following in offline simulations.

- **Repeated requests.** When the tools step ran again, setup repeated a successful `cloc` version
  lookup, retried a request that had returned HTTP 404 and ran Playwright's install command twice.
  These calls were sequential. In a separate test, a request that failed certificate verification
  also ran twice.
  Certificate verification stayed enabled.
- **Partial Vite+ installation.** If the installer reports a temporary curl error after leaving an
  executable `vp` on `PATH` but neither default directory exists, setup can clear `vp.unfinished`
  and skip reinstallation. Both setup and verification can then accept the incomplete installation.
- **Empty executable.** If a single-file tool such as `cloc` downloads as an empty file without a
  transfer error, setup can mark it executable and verification can count it as installed.

## Windows results

We tested one fresh distribution on a Windows x64 PC running WSL 3.0.5.0.

- The file imported successfully and the first launch created a Linux user.
- A browser on macOS connected through an SSH tunnel to the Windows loopback address and
  displayed the T3 Code pairing page. A WebSocket connection failed during loading.
  We stopped at the pairing page without signing in.
- After terminating and reopening just this distribution, T3 Code and the four desktop
  services started automatically. The Windows loopback URL returned HTTP 200 again.
- After the [removal steps](#remove), the distribution, its registration, directory and virtual
  disk were gone. We found no remaining listeners or process references for it. The existing
  Ubuntu distribution and its services kept running.

The single `setup` run took 9 minutes 37 seconds and exited 1 because the `fnm` installer failed.
We did not rerun setup or run the full `verify` command. These results cover the prototype
lifecycle only. Two of three fresh installations of an earlier build also had download failures.

## Not tested

- A `setup` that has to start T3 Code again, and one with a `umask` of 077.
- That the shared `sysctl` values stay the same on your PC. Compare `sysctl -a -r '^net\.'` in
  another distribution before the import, after the first start, and after the setup.
- A kernel with AppArmor on, and which profiles an update then loads. Look at `aa-enabled` before
  you reinstall or upgrade `systemd`, `udev`, `snapd`, `apparmor` or `man-db`.
- The repair of an install that was stopped while `dpkg` ran.
- `--preserve-env` with the `sudo` of Ubuntu 26.04 (its manual has it).
- In WSL, taking the screen tools out of Claude Code again after a failure. On macOS, it works.
- The browser sandbox with another kernel. If `verify` fails there, do not turn the sandbox off.
- The screens with a GPU. `ls /dev/dri` can show a node that Xvnc cannot use, and then it does not
  start. Look at `journalctl --user -u t3os-display -n 30`.
- Real sessions of Claude Code and Codex, also at the same time.
