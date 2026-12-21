"""Dedicated loopback-only gRPC endpoint, independent of the model and MCP service."""
import os
import secrets
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import grpc

from .engine import Conflict
from .hardware import registry
from .rpc import pack, unpack

SERVICE = "boardproof.v1.PhysicalRig"


@contextmanager
def serve_hardware(rig, port):
    token = secrets.token_hex(32)

    def dispatch(payload, ctx):
        supplied = dict(ctx.invocation_metadata()).get("x-boardproof-session", "")
        if not secrets.compare_digest(token, supplied):
            ctx.abort(grpc.StatusCode.UNAUTHENTICATED, "Invalid local hardware session")
        try:
            if not isinstance(payload, dict):
                raise ValueError("Expected a hardware request")
            return rig.request(payload)
        except Conflict as exc:
            ctx.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
        except (KeyError, TypeError, ValueError, OSError) as exc:
            ctx.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))

    handler = grpc.unary_unary_rpc_method_handler(dispatch, request_deserializer=unpack, response_serializer=pack)
    with ThreadPoolExecutor(4) as pool:
        server = grpc.server(pool, options=[("grpc.so_reuseport", 0)])
        server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(SERVICE, {"Perform": handler}),))
        try:
            bound = server.add_secure_port(f"127.0.0.1:{port}", grpc.local_server_credentials())
        except RuntimeError as exc:
            raise Conflict("Cannot bind the local hardware endpoint") from exc
        session = rig.root / f"session-{bound}"
        with tempfile.NamedTemporaryFile(dir=rig.root, delete=False) as f:
            f.write(token.encode("ascii"))
        os.replace(f.name, session)
        try:
            server.start()
            yield bound
        finally:
            session.unlink(missing_ok=True)
            server.stop(0).wait()


def perform(project, port, operation, root=None, **params):
    token_file = (root or registry()) / f"session-{port}"
    if not token_file.exists():
        raise ValueError("No hardware service on this port. Start rig-serve first.")
    request = {"manifest_sha256": project.fingerprint, "operation": operation, **params}
    with grpc.secure_channel(f"127.0.0.1:{port}", grpc.local_channel_credentials()) as channel:
        invoke = channel.unary_unary(f"/{SERVICE}/Perform", request_serializer=pack, response_deserializer=unpack)
        return invoke(request, metadata=(("x-boardproof-session", token_file.read_text("ascii")),), timeout=180)
