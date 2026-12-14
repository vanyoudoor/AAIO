# `dev/`: Test suites and verification tools

Running instances only requires the runtime modules (`adapters/`, `instance/`, `observer/`), `config.toml`, and optionally `setup.py`. This directory ships the test suites and verification scripts so you can run all checks locally from any clone or extracted ZIP archive.

```text
dev/
  tests/                              # unit tests, 49-case regression suite, and optional official-CLI smoke test
  adapters/contract/test_contract.py   # event storage and rendering contract test
  observer/ui/run.py                  # runner for the observer frontend self-tests
  observer/ui/selftest.mjs            # observer DOM self-test (headless, no browser)
  observer/ui/searchtest.mjs          # observer search self-test
```

## Running the tests

The test scripts locate the repository root automatically (by walking upward for `instance/init.py`), so they work from either the repository root or inside `dev/`. Invoke them with `python3` (3.11+, required for `tomllib`) so they work even if ZIP extraction removed execute bits:

```bash
python3 dev/tests/regress.py                      # full 49-case end-to-end regression (fake CLI stubs, no API calls)
python3 dev/tests/regress.py d1 c8                # run selected cases (run with --help to list all cases)
python3 -m unittest discover -s dev/tests         # unit tests
python3 dev/adapters/contract/test_contract.py     # event contract storage & rendering check
```

The observer frontend DOM and search self-tests require **Node.js** (tested with Node 24). The runner creates temporary instances, a simulated adapter, and a local observer server automatically:

```bash
python3 dev/observer/ui/run.py
```

**Platform and isolation notes:**
- **macOS:** run `export TMPDIR=$(cd "$TMPDIR" && pwd -P)` before running tests. The default macOS temp path goes through the `/var -> /private/var` symlink, which can cause false path-comparison failures against resolved paths recorded by the product. Linux PID-namespace test cases skip automatically on macOS (and on Linux hosts without unprivileged user namespaces).
- **Repository immutability:** neither `init.py` nor the test suites modify repository source files (guarded by `dev/tests/test_interpreter_link.py`). Tests create isolated temporary homes and workspaces and do not touch your real installation.
- **Python 3.11+:** repository test and manager scripts require Python 3.11+ directly (`instance/init.py` self-rescues to a 3.11+ interpreter if available, and installed global/instance scripts and `--bin` entries use `<global dir>/bin/python`).

## Optional: smoke-test the official CLIs

In a disposable environment with Python 3.11+, Node.js 22.19+, and npm:

```sh
prefix=$(mktemp -d)
npm install --prefix "$prefix" --ignore-scripts --no-audit --no-fund \
  @earendil-works/pi-coding-agent@1.10.0 @openai/codex@0.177.4
python3 dev/tests/upstream.py "$prefix/node_modules/.bin"
rm -rf "$prefix"
```

The npm install requires network access. `upstream.py` uses temporary homes and a local loopback model endpoint (no live account or API key needed). It verifies guided `pi` setup, tool execution (a fixed `printf`), tool result capture, conversation continuity, and token totals on resume for both `pi` and `codex`. It does not test live accounts, model quality, provider rate limits, or long-running background jobs.
