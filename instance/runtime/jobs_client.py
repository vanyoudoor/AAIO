"""Short requests between an instance and the background executor the user started. Linux abstract sockets leave no stale "online" marker."""
import hashlib
import json
import socket
import sys
from pathlib import Path

MAX_PACKET = 256 * 1024
OFF = 'The user has not started the background executor (the "Jobs" button on the left of the observer).'


def address(home: Path) -> str:
    if not sys.platform.startswith('linux'):
        return str(home.resolve() / 'jobs.sock')    # no abstract sockets (macOS): a file instead
    digest = hashlib.sha256(str(home.resolve()).encode()).hexdigest()
    return '\0aaio-jobs-' + digest


def request(home: Path, inst: Path, action: str, **fields) -> dict:
    payload = json.dumps({'instance': str(inst.resolve()), 'action': action, **fields}, ensure_ascii=False).encode() + b'\n'
    if len(payload) > MAX_PACKET:
        return {'ok': False, 'error': 'job request too long'}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(8)
        try:
            sock.connect(address(home))
        except (ConnectionRefusedError, FileNotFoundError):   # the latter: the socket file is missing outside Linux
            return {'ok': False, 'error': OFF}
        except OSError as e:
            return {'ok': False, 'error': f'cannot connect to the background executor: {e}'}
        try:
            sock.sendall(payload)
            with sock.makefile('rb') as stream:
                result = json.loads(stream.readline(MAX_PACKET + 1))
            return result
        except (OSError, ValueError):
            return {'ok': False, 'error': 'the background executor sent no acknowledgement; do not resubmit blindly, check with jobs list first.'}
