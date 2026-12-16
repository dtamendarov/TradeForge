import json
import socket
from datetime import datetime
from decimal import Decimal
from time import monotonic
from uuid import UUID

CAP = 8 * 1024 * 1024


def encode(x):
    if isinstance(x, (UUID, Decimal)):
        return str(x)
    if isinstance(x, datetime):
        return x.isoformat()
    return x.model_dump(mode="json")


def connect():
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(3)
    try:
        sock.connect("/ipc/v1.sock")
    except OSError:
        sock.close()
        raise
    return sock


class Channel:
    def __init__(self, source, name, run, generation, factory=connect):
        self.socket = factory()
        self.reader = self.socket.makefile("rb")
        self.run = str(run)
        self.generation = generation
        try:
            self.deadline = monotonic() + 10
            self.send({"source": source, "name": name, "run": self.run, "generation": generation})
            if self.read() != {"ready": True}:
                raise ValueError("LOAD_FAILED")
        except Exception:
            self.close()
            raise

    def close(self):
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.socket.close()
        self.reader.close()

    def limit(self):
        left = self.deadline - monotonic()
        if left <= 0:
            raise TimeoutError
        self.socket.settimeout(left)

    def send(self, x):
        data = json.dumps(x, default=encode, allow_nan=False).encode() + b"\n"
        if len(data) > CAP:
            raise ValueError("FRAME_LIMIT")
        self.limit()
        self.socket.sendall(data)

    def read(self):
        self.limit()
        data = self.reader.readline(CAP + 1)
        if not data or len(data) > CAP:
            raise ValueError("WORKER_LOST")
        msg = json.loads(data)
        if (
            not isinstance(msg, dict)
            or msg.pop("run", None) != self.run
            or msg.pop("generation", None) != self.generation
        ):
            raise ValueError("INVALID_FRAME")
        if "error" in msg:
            raise ValueError("HANDLER_ERROR")
        return msg

    def call(self, request, rpc, timeout):
        self.deadline = monotonic() + timeout
        self.send(request)
        for _ in range(64):
            msg = self.read()
            self.limit()
            if msg.keys() == {"state"}:
                return msg["state"]
            if msg.keys() != {"method", "args"} or not isinstance(msg["args"], dict):
                raise ValueError("INVALID_FRAME")
            self.send({"reply": rpc(msg["method"], msg["args"])})
        raise ValueError("CALL_LIMIT")
