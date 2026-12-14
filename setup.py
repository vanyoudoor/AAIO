#!/usr/bin/env python3
"""Guided setup for AAIO.

For people who have an API key but no agent CLI yet. In one run it:

  1. checks Python and pi (offers to install pi with npm),
  2. asks for a model provider and API key and hands them to pi's own login store,
  3. sends one tiny request to check the key,
  4. runs instance/init.py,
  5. creates a first instance (a manager) in a new, empty folder and leaves it a welcome message,
  6. starts watch and the observer, and opens the browser.

    python3 setup.py                       # interactive
    python3 setup.py --home /tmp/h --bin /tmp/b --workspace /tmp/demo --no-start   # tests / dry runs

Nothing is written before you confirm the plan. Run it again any time: finished steps are skipped.
"""
import sys

if sys.version_info < (3, 11):
    sys.exit(f"AAIO needs Python 3.11 or newer (this is {sys.version.split()[0]}).")

import argparse
import getpass
import importlib.util
import json
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
import tomllib
import webbrowser
from pathlib import Path

REPO = Path(__file__).resolve().parent
PI_PACKAGE = "@earendil-works/pi-coding-agent"
PORT = 8765
# provider id in pi, label, where to get a key
PROVIDERS = [
    ("anthropic", "Anthropic (Claude)", "https://console.anthropic.com/settings/keys"),
    ("openai", "OpenAI (GPT)", "https://platform.openai.com/api-keys"),
    ("google", "Google (Gemini)", "https://aistudio.google.com/apikey"),
    ("deepseek", "DeepSeek", "https://platform.deepseek.com/api_keys"),
    ("openrouter", "OpenRouter (many models)", "https://openrouter.ai/keys"),
]
# Suggestions from the bundled pi catalog, not a claim that every account has access.
DEFAULT_MODELS = {
    "anthropic": "claude-haiku-4-5",
    "openai": "gpt-4.1-mini",
    "google": "gemini-2.5-flash",
    "deepseek": "deepseek-flash",
    "openrouter": "openai/gpt-4.1-mini",
}
CHECK_PROMPT = "Reply with the single word OK."


def say(text: str = "") -> None:
    print(text, flush=True)


def step(n: int, text: str) -> None:
    say(f"\n[{n}/6] {text}")


def ask(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    try:
        answer = input(f"  {question}{hint}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def yes(question: str, default: bool = True) -> bool:
    answer = ask(question + (" (Y/n)" if default else " (y/N)")).lower()
    return default if not answer else answer.startswith("y")


def fail(text: str) -> None:
    sys.exit(f"\n  ✗ {text}")


# ── pi ────────────────────────────────────────────────────────────────

def pi_dir() -> Path:
    """pi's own config folder (models, logins, sessions)."""
    for name in ("PI_CODING_AGENT_DIR", "PI_AGENT_DIR"):
        if os.environ.get(name):
            return Path(os.environ[name]).expanduser()
    return Path.home() / ".pi" / "agent"


def pi_logins() -> dict:
    path = pi_dir() / "auth.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not path.is_symlink():
            return {}
    except (OSError, ValueError):
        pass
    else:
        if isinstance(data, dict):
            return data
    fail("Cannot read pi's existing login store. Repair it in pi before running setup again.")


def save_login(provider: str, key: str) -> None:
    """Merge one API key into pi's auth.json (the same file `/login` writes), private to you."""
    folder = pi_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = pi_logins()
    data[provider] = {"type": "api_key", "key": key}
    path = folder / "auth.json"
    if path.is_symlink():
        fail("The pi login store is a symbolic link. Log in with pi directly, then rerun setup.")
    stream = tempfile.NamedTemporaryFile(mode="w", dir=folder, encoding="utf-8", delete=False)
    try:
        with stream:
            json.dump(data, stream, indent=2)
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def ensure_pi() -> None:
    if shutil.which("pi"):
        say("  ✓ pi is installed")
        return
    npm = shutil.which("npm")
    if not npm:
        fail("pi needs Node.js. Install Node.js 22.19.0 or newer (https://nodejs.org), then run python3 setup.py again.")
    say(f"  pi is not installed. It can be installed with:\n    npm install -g {PI_PACKAGE}")
    if not yes("Install it now?"):
        fail("Install pi, then run python3 setup.py again.")
    if subprocess.run([npm, "install", "-g", PI_PACKAGE]).returncode != 0 or not shutil.which("pi"):
        fail("Installing pi failed. Fix the npm error above (or install pi another way), then run python3 setup.py again.")
    say("  ✓ pi installed")


def check_pi(model: str) -> str:
    """One tiny request through pi. Returns "" on success, otherwise what went wrong."""
    cmd = ["pi", "-p", "--mode", "json", "--no-session", "--model", model, "--", CHECK_PROMPT]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "no answer within 2 minutes"
    last = None
    for line in r.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if isinstance(message, dict) and event.get("type") == "message_end" and message.get("role") == "assistant":
            last = message
    if last is None or r.returncode:
        return (r.stderr.strip().splitlines() or [f"pi exited with code {r.returncode}"])[-1]
    if last.get("stopReason") in ("error", "aborted"):
        return str(last.get("errorMessage") or "the provider returned an error")
    return ""


def choose_login(args) -> str:
    """Pick a provider and make sure pi has a key for it. Returns the provider id."""
    known = [p for p in PROVIDERS if p[0] in pi_logins()]
    if known and not args.provider:
        say("  pi already has a login for: " + ", ".join(label for _, label, _ in known))
        if yes(f"Use {known[0][1]}?"):
            return known[0][0]
    if args.provider:
        chosen = next((p for p in PROVIDERS if p[0] == args.provider), None)
        if not chosen:
            fail(f"Unknown provider {args.provider!r}. Choose one of: " + ", ".join(p[0] for p in PROVIDERS))
    else:
        for i, (_, label, _) in enumerate(PROVIDERS, 1):
            say(f"    {i}. {label}")
        say("    0. Something else (log in from pi yourself)")
        pick = ask("Which provider?", "1")
        if pick == "0":
            fail("Run `pi`, type /login and choose your provider, then run python3 setup.py again.")
        if not pick.isdigit() or not 1 <= int(pick) <= len(PROVIDERS):
            fail("Please run python3 setup.py again and pick a number from the list.")
        chosen = PROVIDERS[int(pick) - 1]
    provider, label, url = chosen
    if provider in pi_logins() and yes(f"pi already has a {label} key. Keep it?"):
        return provider
    say(f"  Get a key at {url}")
    key = getpass.getpass("  Paste your API key (input is hidden): ").strip()
    if not key:
        fail("No key entered.")
    save_login(provider, key)
    say(f"  ✓ Key saved to pi's login store for {label}")
    return provider


# ── AAIO ──────────────────────────────────────────────────────────

def home_of(args) -> Path:
    if args.home:
        return Path(args.home).expanduser().resolve()
    if os.environ.get("AAIO_HOME"):
        return Path(os.environ["AAIO_HOME"]).expanduser().resolve()
    return Path.home() / ".aaio-home"


def guided_block(home: Path, model: str, fresh: bool) -> str:
    """Use the model we tested. Never repoint other instances or inherit a private wrapper."""
    config = home / "config.toml"
    text = config.read_text(encoding="utf-8")
    value = json.dumps(model, ensure_ascii=False)
    if fresh and text == (REPO / "config.toml").read_text(encoding="utf-8"):
        text = text.replace('model = ""', f'model = {value}', 1)
        if tomllib.loads(text)["config1"]["model"] == model:
            config.write_text(text, encoding="utf-8")
            return "config1"
    blocks = tomllib.loads(config.read_text(encoding="utf-8"))
    index = 1
    while (name := f"config-setup-{index}") in blocks:
        if blocks[name] == {"adapter": "pi", "model": model}:
            return name
        index += 1
    with config.open("a", encoding="utf-8") as f:
        f.write(f'\n[{name}]\nadapter = "pi"\nmodel = {value}\n')
    return name


WELCOME = """from: @user

Hi! I just set up AAIO with python3 setup.py, and you are my first instance.

AAIO runs long-lived coding agents on this machine. Each instance is a folder with a `.aaio/`
directory: its identity, notes, inbox and logs. A message is a file in an instance's inbox, and a new
message wakes the instance. I watch you and send you messages from the observer, a web page at
http://127.0.0.1:{port}.

The AAIO source is in {repo}. Its README.md and DEPLOY.md explain how it works, and
`{home}/recruit.py --help` shows how to add more instances.

Please:
1. Read your .aaio/IDENTITY.md.
2. Introduce yourself to me in a few sentences, in plain words: what you are and what you can do here.
3. Suggest two or three small things we could try next, for example adding a worker instance.

Keep it short. Answer in the language I use when I write to you; this first message is in English.
"""


def make_agent(args, home: Path, workspace: Path, block: str) -> None:
    run([sys.executable, str(REPO / "instance" / "recruit.py"), str(workspace), "--role", "manager",
         "--adapter", "pi", "--config", block, "--home", str(home)], "Creating the instance failed")
    inbox = workspace / ".aaio" / "inbox"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (inbox / f"{stamp}-welcome.md").write_text(
        WELCOME.format(port=args.port, repo=REPO, home=home), encoding="utf-8")


def run(cmd: list, error: str) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        fail(f"{error}:\n{(r.stderr or r.stdout).strip()[-1500:]}")


def watch_running(watch: Path, table: Path) -> bool:
    spec = importlib.util.spec_from_file_location("aaio_watch", watch)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return bool(module.alive(module.read_pid(table)))


def check_port(port: int) -> None:
    """Catch an existing listener before login, model requests or starting watch."""
    if not 1 <= port <= 65535:
        fail("Choose a port from 1 to 65535 with --port.")
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
            probe.listen()
        except OSError as error:
            fail(f"Cannot start the observer on port {port}: {error}. "
                 "Choose another port with --port or use --no-start.")


def start(args, home: Path) -> None:
    check_port(args.port)  # setup may have taken several minutes
    watch, table = home / "watch.py", home / "registry.toml"
    if not watch_running(watch, table):                 # one watch per global folder
        run([sys.executable, str(watch), str(table), "--daemon"], "Starting watch failed")
    say("  ✓ watch is running (it wakes instances when messages arrive)")
    url = f"http://127.0.0.1:{args.port}"
    say(f"  Observer: {url}   (Ctrl+C here stops the observer; instances keep working)")
    if not args.no_browser:
        webbrowser.open(url)
    os.execv(sys.executable, [sys.executable, str(REPO / "observer" / "ui" / "serve.py"),
                              "--home", str(home), "--port", str(args.port)])


def main() -> None:
    parser = argparse.ArgumentParser(description="Guided setup: API key → AAIO → first instance.")
    parser.add_argument("--home", help="global folder (default ~/.aaio-home)")
    parser.add_argument("--bin", help="where to put the commands (default ~/.local/bin)")
    parser.add_argument("--workspace", help="folder for the first instance (default ~/aaio-demo)")
    parser.add_argument("--provider", help="pi provider id: " + ", ".join(p[0] for p in PROVIDERS))
    parser.add_argument("--model", help="pi model ID for the selected provider")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-start", action="store_true", help="don't start watch or the observer")
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser")
    parser.add_argument("--skip-check", action="store_true", help="don't send the test request")
    args = parser.parse_args()

    home = home_of(args)
    workspace = Path(args.workspace or "~/aaio-demo").expanduser().resolve()
    bin_dir = Path(args.bin).expanduser() if args.bin else Path.home() / ".local" / "bin"
    have_home = (home / "registry.toml").is_file()
    have_agent = (workspace / ".aaio").is_dir()

    say("AAIO guided setup\n")
    say("This will:")
    say("  • use pi (a small open-source agent CLI) with your API key")
    say(f"  • install AAIO into {home}" + (" (already installed)" if have_home else "")
        + f", with commands in {bin_dir}")
    say(f"  • create your first instance in {workspace}" + (" (already exists)" if have_agent else ""))
    if not args.no_start:
        say(f"  • start it and open the observer at http://127.0.0.1:{args.port}")
    say("\nAgents can run commands and edit files with your permissions, even outside their folder.")
    say("Runs can spend API credits. Starting watch can wake other enabled instances in this installation.")
    if workspace.exists() and not workspace.is_dir():
        fail(f"{workspace} is not a folder. Choose another folder with --workspace.")
    if not have_agent and workspace.exists() and any(workspace.iterdir()):
        fail(f"{workspace} is not empty. Choose another folder with --workspace.")
    if not yes("\nContinue?", default=False):
        fail("Nothing was changed.")

    if not args.no_start:
        check_port(args.port)

    # Reuse the installer's read-only checks before changing pi or spending credits.
    spec = importlib.util.spec_from_file_location("aaio_init", REPO / "instance" / "init.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    try:
        installer.preflight(home.resolve(), bin_dir.resolve())
    except OSError as exc:
        fail(f"Cannot check installation paths: {exc}")

    step(1, "pi")
    ensure_pi()

    step(2, "Model provider and API key")
    provider = choose_login(args)

    selected = args.model or ask(f"Model ID for {provider} (Enter for the suggested model)", DEFAULT_MODELS[provider])
    model = provider + "/" + selected.removeprefix(provider + "/")
    if model == provider + "/" or any(c.isspace() or not c.isprintable() for c in model):
        fail("Use a model ID from pi --list-models.")
    step(3, f"Checking {model}")
    if args.skip_check:
        say("  (skipped)")
    else:
        problem = check_pi(model)
        while problem:
            say(f"  ✗ The test request failed: {problem}")
            if not yes("Enter the key again?", default=False):
                fail("Check access or pick another model with python3 setup.py --model ID.")
            args.provider = provider
            provider = choose_login(args)
            problem = check_pi(model)
        say("  ✓ The model answered")

    step(4, "Installing AAIO")
    init = [sys.executable, str(REPO / "instance" / "init.py"), "--home", str(home)]
    if args.bin:
        init += ["--bin", str(bin_dir)]
    fresh_config = not (home / "config.toml").exists()
    run(init, "instance/init.py failed")
    say(f"  ✓ Installed in {home}")

    step(5, "Creating your first instance")
    if have_agent:
        say(f"  ✓ {workspace} is already an instance; its existing model and adapter were not changed")
    else:
        workspace.mkdir(parents=True, exist_ok=True)
        make_agent(args, home, workspace, guided_block(home, model, fresh_config))
        say(f"  ✓ {workspace.name} is ready, with a welcome message in its inbox")

    step(6, "Starting")
    if args.no_start:
        say("  (skipped) Start later with:")
        say(f"    {home / 'watch.py'} {home / 'registry.toml'} --daemon")
        say("    " + shlex.join([str(bin_dir / "serve.py"), "--home", str(home), "--port", str(args.port)]))
        return
    start(args, home)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
