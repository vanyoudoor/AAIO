#!/usr/bin/env python3
"""uninstall.py [--home <global dir>] [--bin <entry dir>] [--purge [--yes]] — remove what `init` installed.

`init` installs the **global dir** and six entries in `--bin` (default `~/.local/bin`). By default this removes those
entries (only the ones `init` generated for this global dir; same-named files of others are left alone) and keeps the
global dir, so rerunning `init.py` brings everything back. `--purge` also deletes the global dir (registry, config,
lock pool, pushed files — gone for good); it asks for the full path, automation passes `--purge --yes`, and only a dir
carrying this install's marker is accepted. Instance dirs (`<workspace>/.aaio/`) are never touched: delete them yourself.
Stop the observer and `watch.py --stop` first. An autostart unit left by very old versions is removed in passing.

    uninstall.py                 # remove the entries, keep the global dir
    uninstall.py --purge         # also delete the global dir
"""
import sys
if sys.version_info < (3, 11):   # run straight from the repo with a too-old system python3: say so plainly
    sys.exit("needs Python 3.11+ (it uses tomllib): use the entry init installed (e.g. `uninstall.py`), or `python3.11+ <this script>`.")
import os
import shutil
import subprocess
import sys
from pathlib import Path

# ── knobs ─────────────────────────────────────────────────────────────

HOME_ENV = "AAIO_HOME"      # overrides the global dir: takes precedence over the pointer below
HOME_POINTER = Path(__file__).resolve().parent.parent / ".aaio-home-path"
                                # repo root: one line = the global dir init chose (written only on automatic choice)


def default_home() -> Path:
    """Default global dir: `AAIO_HOME` → the repo-root pointer file → `~/.aaio-home`."""
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env).expanduser()
    try:
        text = HOME_POINTER.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return Path(text).expanduser() if text else Path.home() / ".aaio-home"


DEFAULT_HOME = default_home()
DEFAULT_BIN = Path(os.environ.get("AAIO_BIN") or (Path.home() / ".local" / "bin"))
UNIT_NAME = "newagent-watch.service"    # autostart unit installed by old init versions; now only removed if left over
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
# same names as init.py's BIN_ENTRIES (only remove those carrying our mark; never touch others' files)
BIN_NAMES = ("init.py", "recruit.py", "uninstall.py", "watch.py", "observer.py", "serve.py")
# Second line of an entry we wrote.
OURS_MARKS = ("AAIO entry",)


def is_ours(path: Path, home: Path) -> bool:
    """Remove only entries pointing at this install; leave another home's or foreign same-named files alone."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    return (len(lines) >= 3 and lines[0] == "#!/bin/sh" and lines[1].startswith(tuple("# " + m for m in OURS_MARKS))
            and (f"# AAIO home: {home}" in lines
                 or lines[2].startswith(f'exec "{home / "bin/python"}" ')))


def confirm_purge(home: Path, yes: bool) -> None:
    marker = home / ".aaio-install"
    if (home in (Path(home.anchor), Path.home().resolve()) or Path(__file__).resolve().is_relative_to(home)
            or marker.is_symlink() or not marker.is_file()
            or marker.read_text(encoding="utf-8") != str(home) + "\n"):
        sys.exit(f"refusing to purge: {home} is not a confirmed dedicated install dir. For old versions, check the path and rerun init first.")
    print(f"about to delete the whole dir: {home} (config, registry, all subdirs and other files included)")
    if not yes and (not sys.stdin.isatty() or input("type the full path to confirm, anything else cancels: ") != str(home)):
        sys.exit("cancelled. Non-interactive use must pass --purge --yes explicitly.")


def remove_bins(bin_dir: Path, home: Path) -> None:
    removed = []
    for name in BIN_NAMES:
        path = bin_dir / name
        if is_ours(path, home):
            path.unlink()
            removed.append(name)
    if removed:
        print(f"  · removed entries: {bin_dir} ({', '.join(removed)})")
    else:
        print(f"  · no entries of this install in {bin_dir}")


def remove_pointer(home: Path) -> None:
    """If the repo-root pointer points at this home, remove it too (otherwise other scripts would still follow it)."""
    try:
        text = HOME_POINTER.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if text and Path(text).expanduser().resolve() == home.resolve():
        try:
            HOME_POINTER.unlink()
            print(f"  · removed pointer: {HOME_POINTER}")
        except OSError as e:
            print(f"  ! cannot remove pointer {HOME_POINTER}: {e}")


# ── command line ───────────────────────────────────────────────────────────

USAGE = "uninstall.py [--home <dir>] [--bin <entry dir>] [--purge [--yes]]"

HELP = f"""usage: {USAGE}

Remove what init.py installed. Stop the observer and run `watch.py --stop` first.

  (default)         remove this install's six entries from --bin; keep the global directory
                    (config, registry, pushed files), so rerunning init.py brings everything back
  --purge           also delete the whole global directory; asks you to type its full path
  --yes             with --purge: do not ask (for scripts)
  --home <dir>      the global directory of the install (default: the same one init.py would pick)
  --bin <dir>       where its entries are (default ~/.local/bin)
  -h, --help        show this help

Instance directories (<workspace>/.aaio/) are never touched: deregister them with `recruit.py --remove <path>`
and delete them yourself if wanted.
"""


def _die(msg: str) -> int:
    """One line of reason + one line of usage; exit 2."""
    print(msg, file=sys.stderr)
    print(f"usage: {USAGE}", file=sys.stderr)
    return 2


def parse_args(argv: list, value_opts=(), flag_opts=()):
    """Shared parsing (argv without the program name): returns (options, positional args).
    Accepts -h/--help (print USAGE, exit 0); unknown options / missing values / repeats all give one usage line and exit 2."""
    opts, pos, i = {}, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(HELP)
            sys.exit(0)
        elif a in flag_opts:
            if a in opts:
                sys.exit(_die(f"{a} given more than once"))
            opts[a] = True
            i += 1
        elif a in value_opts:
            if a in opts:
                sys.exit(_die(f"{a} given more than once"))
            if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
                sys.exit(_die(f"{a} needs a value"))
            opts[a] = argv[i + 1]
            i += 2
        elif a.startswith("-") and a != "-":
            sys.exit(_die(f"unknown option: {a}"))
        else:
            pos.append(a)
            i += 1
    return opts, pos


def main(argv: list) -> int:
    opts, pos = parse_args(argv[1:], value_opts=("--home", "--bin"), flag_opts=("--purge", "--yes"))
    if pos:
        sys.exit(_die(f"extra arguments: {' '.join(pos)}"))
    home = Path(opts["--home"]).expanduser().resolve() if "--home" in opts else DEFAULT_HOME
    bin_dir = Path(opts["--bin"]).expanduser().resolve() if "--bin" in opts else DEFAULT_BIN

    if "--yes" in opts and "--purge" not in opts:
        sys.exit("--yes only goes with --purge")
    if "--purge" in opts:
        home = home.resolve()
        confirm_purge(home, "--yes" in opts)

    have_systemctl = bool(shutil.which("systemctl"))
    unit = UNIT_DIR / UNIT_NAME
    if unit.is_file():                      # installed by old init versions; no longer installed, just removed in passing
        if have_systemctl:
            subprocess.run(["systemctl", "--user", "disable", "--now", UNIT_NAME],
                           capture_output=True, text=True)
            print(f"  · stopped the leftover autostart unit: {UNIT_NAME}")
        try:
            unit.unlink()
            print(f"  · deleted: {unit}")
        except OSError as e:                # failing to delete must not crash: this is not its main job
            print(f"  ! cannot delete {unit}: {e} (delete it yourself, then `systemctl --user daemon-reload`)")
        else:
            if have_systemctl:
                subprocess.run(["systemctl", "--user", "daemon-reload"],
                               capture_output=True, text=True)

    remove_bins(bin_dir, home)
    if "--purge" in opts:
        if home.is_dir():
            shutil.rmtree(home)
            print(f"  · deleted the global dir: {home}")
        else:
            print(f"  · the global dir was already gone: {home}")
        remove_pointer(home)
    else:
        print(f"  · kept the global dir: {home} (rerun init.py to reinstall; uninstall.py --purge deletes it)")
    print("Instance dirs (<workspace>/.aaio/) are not touched; delete them yourself if wanted.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
