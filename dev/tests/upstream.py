"""Opt-in smoke test: unmodified npm CLIs, a loopback model, no account required.

Run with python3 dev/tests/upstream.py /path/to/node_modules/.bin
Use a clean npm prefix containing only the two official packages (see dev/README.md).
The real CLI is asked to run one fixed printf in a temporary workspace.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import regress


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never print prompts or request headers.

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        codex = self.path == "/v1/responses"
        if not codex and self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        messages = request["input" if codex else "messages"]
        resumed = any("FIRST_SUCCESS" in str(m) for m in messages)
        ran = any(m.get("role", m.get("type")) in ("tool", "function_call_output")
                  and "TOOL_WORKED" in str(m.get("content", m.get("output"))) for m in messages)
        check = "Reply with the single word OK" in str(messages)
        text = "OK" if check else "SECOND_SUCCESS" if resumed else "FIRST_SUCCESS"
        tool = not (check or resumed or ran)
        self.server.requests.append((check, resumed, ran))
        if len(self.server.requests) > 5:
            self.send_error(400, "unexpected loop")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        if codex:
            self.respond_codex(tool, text)
        else:
            self.chat(tool, text, request["model"])

    def send_event(self, event):
        label = "event: " + event["type"] + "\n" if "type" in event else ""
        self.wfile.write((label + "data: " + json.dumps(event) + "\n\n").encode())

    def respond_codex(self, tool, text):
        rid = f"resp_{len(self.server.requests)}"
        self.send_event(dict(type="response.created", response=dict(id=rid, status="in_progress")))
        if tool:
            item = dict(type="function_call", name="exec_command", call_id="call_123456",
                        arguments=json.dumps({"cmd": "printf TOOL_WORKED"}))
        else:
            item = dict(id="msg_" + rid, type="message", role="assistant",
                        content=[dict(type="output_text", text=text)])
        self.send_event(dict(type="response.output_item.done", item=item, output_index=0))
        usage = dict(input_tokens=301, output_tokens=5, total_tokens=306)
        self.send_event(dict(type="response.completed", response=dict(
            id=rid, status="completed", output=[item], usage=usage)))

    def chat(self, tool, text, model):
        delta = dict(role="assistant", content=text)
        if tool:
            function = dict(name="bash", arguments=json.dumps({"command": "printf TOOL_WORKED"}))
            delta = dict(role="assistant", tool_calls=[
                dict(index=0, id="call_123456", type="function", function=function)])
        for data, end in [(delta, None), ({}, "tool_calls" if tool else "stop")]:
            self.send_event(dict(id="chatcmpl-local", model=model, object="chat.completion.chunk",
                                 choices=[dict(index=0, delta=data, finish_reason=end)],
                                 usage=dict(prompt_tokens=301, completion_tokens=5, total_tokens=306)))
        self.wfile.write(b"data: [DONE]\n\n")


def exercise(cli, binaries, tmp, server):
    url = f"http://127.0.0.1:{server.server_port}/v1"
    user = tmp / "user"
    user.mkdir()
    node = Path(shutil.which("node")).resolve().parent
    env = dict(HOME=str(user), PATH=os.pathsep.join(map(str, [binaries, node, "/usr/bin", "/bin"])),
               PI_OFFLINE="1", AAIO_TEST_NO_POKE="1", LANG="C.UTF-8")
    print(cli, subprocess.check_output([str(binaries / cli), "--version"], env=env, cwd=user,
                                       timeout=10, text=True).strip())
    if cli == "pi":
        pi = user / ".pi/agent"
        pi.mkdir(parents=True, exist_ok=True)
        (pi / "models.json").write_text(json.dumps({"providers": {"deepseek": {"baseUrl": url}}}))
        # Exercise the wizard too. Use a dummy login and never start a watcher.
        result = subprocess.run([sys.executable, str(regress.REPO / "setup.py"), "--no-start",
                                 "--home", str(tmp / "home"), "--bin", str(tmp / "bin"),
                                 "--workspace", str(tmp / "demo"), "--provider", "deepseek"],
                                cwd=user, env=env, input="y\noffline\n\n", capture_output=True,
                                text=True, timeout=25, start_new_session=True)
        assert result.returncode == 0, result.stdout[-500:]
        inst = tmp / "demo/.aaio"
    else:
        cx = user / ".codex"
        cx.mkdir(exist_ok=True)
        (cx / "config.toml").write_text(
            'model_provider="fixture"\nmodel="gpt-5"\n[model_providers.fixture]\nname="Fixture"\n'
            f'base_url="{url}"\nwire_api="responses"\nrequest_max_retries=0\nstream_max_retries=0\n')
        ctx = regress.setup(tmp, [dict(name="demo", adapter=cli)])
        (ctx["home"] / "config.toml").write_text('[config1]\nadapter="codex"\nmodel="gpt-5"\n')
        inst = ctx["insts"]["demo"]
        (inst / "inbox/first.md").write_text("Check the deployment.")
    for turn in (1, 2):
        if turn == 2:
            (inst / "inbox/second.md").write_text("Continue the check.")
        subprocess.run([sys.executable, str(inst / "runtime/run.py"), str(inst)], env=env,
                       cwd=inst.parent, timeout=30, check=True, capture_output=True)
        events = regress.events(inst)
        assert not regress.of_type(events, "error"), f"{cli}: error on turn {turn}"
        replies = regress.of_type(events, "assistant_message")
        assert ("FIRST_SUCCESS" if turn == 1 else "SECOND_SUCCESS") in regress.texts_of(replies[-1])
        result, = regress.of_type(events, "tool_result")
        assert not result["payload"]["is_error"] and "TOOL_WORKED" in result["payload"]["inline"]
        total = sum(e["payload"].get("usage", {}).get("total_tokens", 0) for e in replies)
        assert total == (turn + 1) * 306, f"{cli}: wrong cumulative usage: {total}"
    assert any(ran for _, _, ran in server.requests) and server.requests[-1][1]
    print("  PASS: command + output, resume, cumulative usage 612 → 918")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bin", type=Path)
    binaries = parser.parse_args().bin.resolve()
    for cli in ("pi", "codex"):
        with TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as srv:
            srv.requests = []
            Thread(target=srv.serve_forever, daemon=True).start()
            try:
                exercise(cli, binaries, Path(tmp).resolve(), srv)
            finally:
                srv.shutdown()
