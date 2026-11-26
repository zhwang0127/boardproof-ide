import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import grpc
from google.protobuf.wrappers_pb2 import StringValue

from .engine import Conflict

SERVICE = "boardproof.v1.Bench"


def pack(value):
    return StringValue(value=json.dumps(value)).SerializeToString()


def unpack(raw):
    return json.loads(StringValue.FromString(raw).value)


@contextmanager
def serve(engine, port):
    def wrap(fn):
        def handle(payload, ctx):
            try:
                if not isinstance(payload, dict):
                    raise ValueError("Expected a JSON object")
                return fn(payload)
            except Conflict as exc:
                ctx.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
            except KeyError as exc:
                ctx.abort(grpc.StatusCode.NOT_FOUND, str(exc))
            except (ValueError, TypeError, OSError) as exc:
                ctx.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        return grpc.unary_unary_rpc_method_handler(handle, request_deserializer=unpack, response_serializer=pack)

    pool = ThreadPoolExecutor(4)
    server = grpc.server(pool, options=[("grpc.so_reuseport", 0)])
    routes = {"SubmitScenario": wrap(engine.submit), "GetRunResult": wrap(lambda p: engine.get(p["run_id"])),
              "GetRunEvidence": wrap(lambda p: engine.evidence(p["run_id"], p["project_id"])),
              "InspectRigHealth": wrap(lambda _: engine.health())}
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(SERVICE, routes),))
    try:
        bound = server.add_insecure_port(f"127.0.0.1:{port}")
        if not bound:
            raise OSError("Failed to bind the local bench port")
        server.start()
        yield bound
    finally:
        server.stop(0).wait()
        pool.shutdown()


class Client:
    def __init__(self, port):
        if not 1 <= port <= 65535:
            raise ValueError("Invalid daemon port")
        self.port = port

    def call(self, method, payload=None):
        with grpc.insecure_channel(f"127.0.0.1:{self.port}") as channel:
            invoke = channel.unary_unary(f"/{SERVICE}/{method}", request_serializer=pack, response_deserializer=unpack)
            return invoke(payload or {}, timeout=5)

    def wait(self, run_id, timeout=12):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            result = self.call("GetRunResult", {"run_id": run_id})
            if result["phase"] == "DONE":
                return result
            time.sleep(0.025)
        raise TimeoutError(f"Run still active: {run_id}")

    def project_health(self, project):
        health = self.call("InspectRigHealth")
        if health["manifest_sha256"] != project.fingerprint:
            raise ValueError("Daemon is serving a different project manifest")
        return health
