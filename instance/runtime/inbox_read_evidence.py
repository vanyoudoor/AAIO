"""Evidence that inbox message bodies were read, shared by the runtime and the observer; parses no commands, moves no files."""
from collections import defaultdict
from dataclasses import dataclass
import json
import os
import re
from pathlib import Path

HEAD_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*:(\s|$)")
FROM_JOBS = re.compile(r"^from:\s*@jobs\s*$")
JOB_TERMINAL = frozenset(("done", "failed", "cancelled", "interrupted"))
JOB_TERMINAL_LABEL = r"(?:done|failed(?:\(-?\d+\))?|cancelled|interrupted)"
LINE_NUMBER = re.compile(r"^\s*(\d{1,9})(?:\t|[│|→:]\s?)")
SPACE = re.compile(r"\s+")
READ_MAX = 1024 * 1024           # only this many leading bytes of one message are compared (the rest relies on fragment evidence)
LINE_MAX = 2000                  # only the first this many characters of each line are compared (Claude's Read truncates long lines)
OUTPUT_MAX = 2 * 1024 * 1024     # only this many leading characters of one tool result are looked at
ALIGN_MAX = 100_000              # keeps repeated lines from making fragment alignment quadratic
SECOND = 10**9


def head_size(lines: list | tuple) -> int:
    """The header is only the consecutive `key: value` lines at the start."""
    n = 0
    while n < len(lines) and HEAD_FIELD.match(lines[n]):
        n += 1
    return n


def last_wake(events: list[dict]) -> dict | None:
    """The latest wake (a user_message with files)."""
    return next((e for e in reversed(events)
                 if e["type"] == "user_message" and "files" in e["payload"]), None)


def file_version(stat: os.stat_result) -> tuple:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def still_version(path: Path, version: tuple) -> bool:
    try:
        return file_version(path.stat()) == version
    except OSError:
        return False


def framed(lines: tuple) -> str:
    """Only matches consecutive whole lines, so the middle / tail of a line cannot pass for another letter."""
    return "\n" + "\n".join(lines) + "\n" if lines else ""


def char_count(line: str) -> int:
    return len(SPACE.sub("", line))


def norm(line: str) -> str:
    return line.rstrip(" \t")[:LINE_MAX].rstrip(" \t")


@dataclass(frozen=True)
class JobReceipt:
    job_id: str
    log_name: str


@dataclass(frozen=True)
class Message:
    version: tuple
    envelope: str
    body: str
    lines: tuple
    lengths: tuple
    empty: bool = False             # empty file: nothing to compare; archived after a normal finish
    job: JobReceipt | None = None   # job receipt from: @jobs


def _parse_job_receipt(header: tuple, body: tuple) -> JobReceipt | None:
    if not any(FROM_JOBS.match(line) for line in header):
        return None
    job_id = log_path = ""
    for line in body:
        if line.startswith("Job: "):
            job_id = line[5:].strip()
        elif line.startswith("Log: "):
            log_path = line[5:].strip()
        elif line.startswith("任务号："):             # receipts from before the English localization may still sit in an inbox
            job_id = line[4:].strip()
        elif line.startswith("日志："):
            log_path = line[3:].strip()
    if not job_id:
        return None
    log_name = Path(log_path).name if log_path else f"{job_id}.log"
    return JobReceipt(job_id, log_name)


def _saw_job_terminal_status(text: str, job_id: str) -> bool:
    """A terminal state of the job was seen in tool output: JSON from `ops.py jobs status <id>`, or a text line / JSON array from `ops.py jobs list --all`."""
    if job_id not in text:
        return False
    # 1) compact line of `ops.py jobs list --all`: `<id>  done/failed(N)/cancelled/interrupted  ...`
    if re.search(rf"(?m)(?:^|\s){re.escape(job_id)}\s+{JOB_TERMINAL_LABEL}(?:\s|$)", text):
        return True
    # 2) a single JSON object from `ops.py jobs status <id>`, or the array from `ops.py jobs list --all --json`
    s = text.strip()
    arr_start, arr_end = s.find("["), s.rfind("]")
    if arr_start >= 0 and arr_end > arr_start:
        try:
            arr = json.loads(s[arr_start:arr_end + 1])
        except (ValueError, RecursionError):
            arr = None
        if isinstance(arr, list) and any(
                isinstance(x, dict) and x.get("id") == job_id and x.get("state") in JOB_TERMINAL for x in arr):
            return True
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return False
    try:
        obj = json.loads(s[start:end + 1])
    except (ValueError, RecursionError):
        return False
    return isinstance(obj, dict) and obj.get("id") == job_id and obj.get("state") in JOB_TERMINAL


def snapshot(path: Path) -> Message | None:
    try:
        with path.open("rb") as f:
            version = file_version(os.fstat(f.fileno()))
            raw = f.read(READ_MAX + 1)
            if version != file_version(os.fstat(f.fileno())):
                return None
    except OSError:
        return None
    if len(raw) > READ_MAX:             # oversized letters: only leading whole lines; reading any part of it counts
        raw = raw[:READ_MAX].rsplit(b"\n", 1)[0]
    ls = tuple(norm(line) for line in raw.decode("utf-8", "replace").splitlines())
    n, end = head_size(ls), len(ls)
    start = n
    while start < end and not ls[start].strip():
        start += 1
    while end > start and not ls[end - 1].strip():
        end -= 1
    if end == start:                    # no body: only the header is left (or body lines look like header lines); accept the whole letter
        while n and not ls[n - 1].strip():
            n -= 1
        if not n:
            return Message(version, "", "", (), (), empty=True)
        return Message(version, framed(ls[:n]), "", (), ())
    body = ls[start:end]
    return Message(version, framed(ls[:end]) if n else "", framed(body), body,
                   tuple(char_count(line) for line in body),
                   job=_parse_job_receipt(ls[:n], body) if n else None)


def _raw_chunks(payload: dict):
    """Yield the raw text segments of one unpacked tool result (MCP text blocks are not concatenated)."""
    name = payload.get("name") or ""
    inline = payload.get("inline")
    if not isinstance(inline, str) or not inline:
        return
    if name.startswith("mcp:") and inline.lstrip().startswith("{") and len(inline) <= 4 * OUTPUT_MAX:
        try:
            data = json.loads(inline)
        except (ValueError, RecursionError):
            return
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            return
        for b in data["content"]:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                yield b["text"][:OUTPUT_MAX]
        return
    yield inline[:OUTPUT_MAX]


def output_lines(payload: dict):
    """Yield the text segments of one tool result; MCP text blocks are not concatenated, line numbers are only normalized.

    Failed results are looked at too: a non-zero shell often comes from a wildcard cat printing the body while
    complaining that read/ is a directory, and adapters report exit codes differently; the exit code line never matches a whole line of a letter, so no stripping is needed.
    """
    for chunk in _raw_chunks(payload):
        raw = chunk.splitlines()   # oversized results: only the start is looked at; what was read still counts
        yield tuple(norm(line) for line in raw)
        # Strip prefixes only when consecutive numbering is seen; keep the verbatim version so numbering in the body itself survives.
        marks = {}
        numbered = set()
        prev = None
        for i, line in enumerate(raw):
            if not line.strip():
                continue                    # nl may not number blank lines
            if not (mark := LINE_NUMBER.match(line)):
                prev = None
                continue
            marks[i] = mark
            if prev is not None and int(marks[prev][1]) + 1 == int(mark[1]):
                numbered.update((prev, i))
            prev = i
        if numbered:
            yield tuple(norm(line[marks[i].end():] if i in numbered else line)
                        for i, line in enumerate(raw))


def long_spans(msg: Message, output: tuple, positions: dict):
    """The longest run of consecutive whole lines in one result that aligns with the letter; too short does not count as fragment evidence."""
    budget = ALIGN_MAX
    for i, line in enumerate(msg.lines):
        if not msg.lengths[i]:
            continue
        for j in positions.get(line, ()):
            budget -= 1
            if budget <= 0:
                return
            if i and j and msg.lengths[i - 1] and msg.lines[i - 1] == output[j - 1]:
                continue                    # already aligned starting from an earlier line
            count, nonblank, end = msg.lengths[i], 1, i + 1
            for k in range(1, min(len(msg.lines) - i, len(output) - j)):
                budget -= 1
                if budget <= 0:
                    return
                if msg.lines[i + k] != output[j + k]:
                    break
                if length := msg.lengths[i + k]:
                    count += length
                    nonblank += 1
                    end = i + k + 1          # drop trailing blank lines but keep blank lines inside the fragment
            if count >= (80 if nonblank >= 2 else 120):
                yield framed(msg.lines[i:end])


def read_versions(paths: list[Path], events: list[dict]) -> dict[str, tuple]:
    """Only look at what tools returned this turn; letters with identical content count as one copy and are archived together once read."""
    wake = last_wake(events)
    if not wake or not paths:
        return {}
    files = {p.name: msg for p in paths if (msg := snapshot(p)) is not None}
    found = {name: msg.version for name, msg in files.items() if msg.empty}
    files = {name: msg for name, msg in files.items() if not msg.empty}
    if not files:
        return found
    sizes = {name: sum(msg.lengths) for name, msg in files.items()}
    tool_inputs: dict[str, str] = {}
    if any(msg.job for msg in files.values()):
        for event in events:
            if event["seq"] <= wake["seq"] or event["type"] != "assistant_message":
                continue
            for block in event["payload"].get("blocks") or ():
                if isinstance(block, dict) and block.get("kind") == "tool_use" and block.get("id"):
                    tool_inputs[str(block["id"])] = json.dumps(block.get("input") or {}, ensure_ascii=False)
    for event in events:
        if event["seq"] <= wake["seq"] or event["type"] != "tool_result":
            continue
        ts = event.get("ts", 0)
        if not ts:
            continue
        payload = event["payload"]
        if tool_inputs or any(msg.job for name, msg in files.items() if name not in found):
            args_text = tool_inputs.get(str(payload.get("tool_use_id") or ""), "")
            raw_chunks = None
            for name, msg in files.items():
                if name in found or not msg.job:
                    continue
                sec = max(msg.version[-2:]) // SECOND
                if sec > ts:
                    continue
                # once the job has ended, reading its log or getting a terminal state from status counts as reading the receipt
                if ts > sec and not payload.get("is_error") and msg.job.log_name in args_text:
                    found[name] = msg.version
                    continue
                if raw_chunks is None:
                    raw_chunks = list(_raw_chunks(payload))
                if any(_saw_job_terminal_status(c, msg.job.job_id) for c in raw_chunks):
                    found[name] = msg.version
            if all(name in found for name in files):
                return found
        for lines in output_lines(payload):
            if not lines:
                continue
            output, positions = framed(lines), None
            for name, msg in files.items():
                sec = max(msg.version[-2:]) // SECOND
                if name in found or sec > ts:
                    continue
                # Ambiguous only if another letter contains this content and itself appears in full in this output
                if msg.envelope and msg.envelope in output and all(
                        msg.envelope not in whole or whole not in output
                        for key, other in files.items()
                        if key != name and (whole := other.envelope or other.body) != msg.envelope):
                    found[name] = msg.version
                    continue
                # Same second, order unknown; an ERROR file that can be appended to in place cannot be archived on an old fragment.
                if sec == ts or name == "ERROR.md" or sizes[name] < 24:
                    continue
                others = [other.body for key, other in files.items()
                          if key != name and other.body != msg.body]
                if msg.body in output and all(msg.body not in other or other not in output
                                              for other in others):
                    found[name] = msg.version
                    continue
                if sizes[name] >= 80:
                    if positions is None:
                        positions = defaultdict(list)
                        for i, line in enumerate(lines):
                            positions[line].append(i)
                    if any(all(span not in other for other in others)
                           for span in long_spans(msg, lines, positions)):
                        found[name] = msg.version
            if all(name in found for name in files):
                return found
    return found
