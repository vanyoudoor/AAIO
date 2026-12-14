"""Run the observer DOM self-tests in a throwaway global dir, without real instances or models."""
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(ROOT / "dev/tests"), str(ROOT / "observer")]
import regress
import observer_data


def fixture(root):
    tree = [{"name": name} for name in ("managerA", "managerB", "managerC", "fmtA")]
    tree.append({"name": "workerA1", "group": "managerA", "role": "worker"})
    ctx = regress.setup(root, tree)
    backend = observer_data.Backend(ctx["home"])
    for name, reply in {
        "managerA": {"thinking": "checking the scan", "text": "The registry scan is done. inbox test inbox."},
        "workerA1": {"text": "the registry scan: workerA1uniqueword"},
        "fmtA": {"text": "[12] 34:56:78 body text"},
    }.items():
        inst = ctx["insts"][name]
        regress.write_script(inst, [reply])
        backend.send(name, "scan test" if name == "managerA" else "test", wake=False)
        regress.run_step(inst)
        assert regress.of_type(regress.events(inst), "assistant_message"), name
    backend.send("managerA", "the unreadkeyword", wake=False)
    return ctx["home"]


def main():
    with TemporaryDirectory() as tmp:
        home = fixture(Path(tmp))
        with subprocess.Popen([sys.executable, str(ROOT / "observer/ui/serve.py"),
                               "--home", str(home), "--port", "0"],
                              env=dict(os.environ, AAIO_TEST_NO_POKE="1"),
                              stdout=subprocess.PIPE, text=True) as server:
            try:
                url = re.search(r"http://127\.0\.0\.1:\d+", server.stdout.readline())
                if not url:
                    sys.exit("observer failed to start")
                failed = []
                for script in ("selftest.mjs", "searchtest.mjs"):
                    if subprocess.run(["node", str(HERE / script), url[0]], timeout=100).returncode:
                        failed.append(script)
                if failed:
                    sys.exit("failed: " + ", ".join(failed))
            finally:
                server.terminate()


if __name__ == "__main__":
    main()
