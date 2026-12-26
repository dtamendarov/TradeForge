"""Isolated image entrypoint. No application imports, database or credentials."""

import builtins
import ctypes
import datetime
import decimal
import json
import math
import os
import resource
import select
import signal
import socket
import sys
import types
from types import MappingProxyType

CAP = 8 * 1024 * 1024


def isolate():
    os.sched_setaffinity(
        0, {sorted(os.sched_getaffinity(0))[os.getpid() % len(os.sched_getaffinity(0))]}
    )
    size = int(os.environ.get("TF_WORKER_MB", "256")) << 20
    resource.setrlimit(resource.RLIMIT_AS, (size, size))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ.clear()
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0))
    if not ctx:
        raise RuntimeError
    for name in b"read write close exit exit_group brk mmap munmap mremap madvise clock_gettime futex rt_sigreturn rt_sigaction rt_sigprocmask getrandom getpid gettid sched_yield".split():
        nr = lib.seccomp_syscall_resolve_name(name)
        if nr < 0 or lib.seccomp_rule_add(ctx, 0x7FFF0000, nr, 0):
            raise RuntimeError
    if lib.seccomp_load(ctx):
        raise RuntimeError


class Mandate:
    pass


def allowed(name, *args):
    return {
        "decimal": decimal,
        "datetime": datetime,
        "math": math,
        "tradeforge": types.SimpleNamespace(Mandate=Mandate),
    }[name]


def encode(x):
    if isinstance(x, decimal.Decimal):
        return str(x)
    if isinstance(x, datetime.datetime):
        return x.isoformat()
    if isinstance(x, MappingProxyType):
        return dict(x)
    raise TypeError


def freeze(x, key=None):
    if isinstance(x, dict):
        return MappingProxyType({k: freeze(v, k) for k, v in x.items()})
    if isinstance(x, list):
        return tuple(freeze(v) for v in x)
    if isinstance(x, str):
        if key in {
            "price",
            "average_price",
            "limit_price",
            "stop_price",
            "open",
            "high",
            "low",
            "close",
            "amount",
            "available",
            "total",
            "commission",
            "min_price_increment",
            "tick_size",
            "price_step",
            "cost",
            "required_funds",
            "reserved_cash",
        }:
            return decimal.Decimal(x)
        if key in {
            "at",
            "time",
            "now",
            "start",
            "end",
            "event_time",
            "planned",
            "actual",
            "executed_at",
            "updated_at",
            "created_at",
            "received_at",
            "occurred_at",
        }:
            return datetime.datetime.fromisoformat(x)
    return x


def typed(values, schema):
    def convert(v, d):
        if v is None:
            return None
        match d["type"]:
            case "decimal" | "percent":
                return decimal.Decimal(v)
            case "datetime":
                return datetime.datetime.fromisoformat(v)
            case "list":
                return [
                    convert(i, d["items"]) for i in (json.loads(v) if isinstance(v, str) else v)
                ]
            case _:
                return v

    return {k: convert(v, schema[k]) for k, v in values.items()}


class Proxy:
    def __init__(self, rpc):
        self.rpc = rpc

    def __getattr__(self, name):
        return lambda **kwargs: freeze(self.rpc(name, kwargs))


def source_line(frame):
    while frame:
        if frame.f_code.co_filename == "<mandate>":
            return frame.f_lineno
        frame = frame.f_back
    return None


def serve(reader, writer):
    isolate()

    def read():
        data = reader.readline(CAP + 1)
        if not data or len(data) > CAP:
            raise EOFError
        return json.loads(data)

    init = read()

    def send(**fields):
        data = (
            json.dumps(
                dict(fields, run=init["run"], generation=init["generation"]),
                default=encode,
                allow_nan=False,
            ).encode()
            + b"\n"
        )
        if len(data) > CAP:
            raise ValueError
        writer.write(data)
        writer.flush()

    scope = {
        k: getattr(builtins, k)
        for k in [
            "__build_class__",
            "abs",
            "all",
            "any",
            "bool",
            "dict",
            "enumerate",
            "Exception",
            "int",
            "isinstance",
            "len",
            "list",
            "max",
            "min",
            "range",
            "round",
            "str",
            "sum",
            "tuple",
            "zip",
            "ValueError",
            "RuntimeError",
        ]
    }
    scope["__import__"] = allowed
    env = {"__name__": "mandate", "__builtins__": scope, "Mandate": Mandate}
    try:
        exec(compile(init["source"], "<mandate>", "exec", dont_inherit=True), env)  # noqa: S102 - confined worker only
        obj = env[init["name"]]()
        send(ready=True)
    except Exception as exc:  # noqa: BLE001 - isolate handler failures
        send(error=type(exc).__name__)
        return

    def rpc(method, args):
        send(method=method, args=args, line=source_line(sys._getframe()))
        return read()["reply"]

    while True:
        call = read()
        try:
            state = typed(call["state"], obj.state)
            params = typed(call["parameters"], obj.parameters)
            info = types.SimpleNamespace(**freeze(call["mandate"]))
            info.finish = lambda reason: rpc("finish", {"reason": reason})
            ctx = types.SimpleNamespace(
                state=state,
                parameters=MappingProxyType(
                    {k: tuple(v) if isinstance(v, list) else v for k, v in params.items()}
                ),
                mandate=info,
                sdk=Proxy(rpc),
                logger=types.SimpleNamespace(
                    log=lambda message, level="info": rpc(
                        "log", {"message": message, "level": level}
                    )
                ),
                **freeze(call["context"]),
            )
            fn = getattr(obj, call["method"], None)
            if fn:
                if call["method"] == "on_start":
                    fn(ctx)
                else:
                    event = call["event"]
                    if call["method"] == "on_parameters_changed":
                        for k in ["old", "new"]:
                            event[k] = typed(event[k], obj.parameters)
                    fn(ctx, freeze(event))
            send(state=state)
        except Exception as exc:  # noqa: BLE001 - isolate handler failures
            trace = exc.__traceback__
            line = None
            while trace:
                if trace.tb_frame.f_code.co_filename == "<mandate>":
                    line = trace.tb_lineno
                trace = trace.tb_next
            send(error=type(exc).__name__[:64], message=str(exc)[:2048], line=line)


def supervise():
    path = "/ipc/v1.sock"
    if os.path.exists(path):
        os.unlink(path)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    slots = int(os.environ.get("TF_WORKERS", "4"))
    poll = select.poll()
    poll.register(listener, select.POLLIN)
    children = {}
    while True:
        for fd, flags in poll.poll(200):
            if fd == listener.fileno():
                conn, _ = listener.accept()
                if len(children) >= slots:
                    conn.close()
                    continue
                pid = os.fork()
                if not pid:
                    listener.close()
                    for other, _ in children.values():
                        other.close()
                    try:
                        serve(
                            os.fdopen(os.dup(conn.fileno()), "rb"),
                            os.fdopen(os.dup(conn.fileno()), "wb"),
                        )
                    finally:
                        os._exit(0)
                children[conn.fileno()] = conn, pid
                poll.register(conn, select.POLLRDHUP)
            elif fd in children:
                os.kill(children[fd][1], signal.SIGKILL)
        for fd, (sock, pid) in list(children.items()):
            if os.waitpid(pid, os.WNOHANG)[0]:
                poll.unregister(fd)
                sock.close()
                del children[fd]


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        try:
            serve(sys.stdin.buffer, sys.stdout.buffer)
        except EOFError:
            pass
    else:
        supervise()
