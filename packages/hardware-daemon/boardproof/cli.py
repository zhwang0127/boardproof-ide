import argparse
import json
import sys
import tempfile
import threading
import uuid
from contextlib import closing
from pathlib import Path

import grpc

from boardproof_harness.policy import example_gate
from boardproof_knowledge.readers import import_keil, query_svd, stack_report
from .build import build_firmware
from .engine import Conflict, Engine
from .project import Project
from .rpc import Client, serve


def run_build(project, client, build, fault, key, evidence=None):
    client.project_health(project)
    gate = example_gate(client.wait(evidence)) if evidence else None
    request = project.request(build, fault, key, gate)
    run = client.call("SubmitScenario", request)
    return client.wait(run["run_id"])


def run(args):
    if args.command == "stack":
        return stack_report(args.file)
    project = Project(args.project)
    if args.command == "build":
        return build_firmware(project, args.keil_root)
    if args.command == "import-keil":
        toolchain = project.manifest["toolchain"]
        return import_keil(project.path(toolchain["entry_file"]), toolchain["compiler"],
                           project.path("compile_commands.json"), toolchain.get("target"))
    if args.command == "svd":
        return query_svd(project, args.peripheral, args.register)
    if args.command == "demo":
        with tempfile.TemporaryDirectory() as directory, closing(Engine(project, directory)) as engine, serve(engine, 0) as port:
            client = Client(port)
            old = run_build(project, client, "baseline", "none", "demo-baseline")
            fixed = run_build(project, client, "candidate", "none", "demo-candidate", old["run_id"])
            return {"domain": "simulation", "baseline": old, "candidate": fixed}
    if args.command == "serve":
        state = Path(args.state) if args.state else project.path(".boardproof")
        with closing(Engine(project, state)) as engine, serve(engine, args.port) as port:
            print(f"BoardProof simulation listening at 127.0.0.1:{port}", file=sys.stderr, flush=True)
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                pass
        return
    client = Client(args.port)
    if args.command == "mcp":
        from .mcp_server import start
        return start(project, client)
    health = client.project_health(project)
    if args.command == "health":
        return health
    if args.command == "result":
        return client.call("GetRunResult", {"run_id": args.run_id})
    return run_build(project, client, args.build, args.fault, args.key or uuid.uuid4().hex, args.evidence)


def main():
    parser = argparse.ArgumentParser(prog="boardproof")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("demo", "serve", "mcp", "health", "run", "result", "import-keil", "build", "svd", "stack"):
        p = sub.add_parser(name)
        if name == "stack":
            p.add_argument("file")
            continue
        p.add_argument("--project", default=".")
        if name == "build":
            p.add_argument("--keil-root", help="MDK installation containing UV4/ and ARM/")
        if name in {"serve", "mcp", "health", "run", "result"}:
            p.add_argument("--port", default=43171, type=int)
        if name == "serve":
            p.add_argument("--state")
        if name == "result":
            p.add_argument("run_id")
        if name == "svd":
            p.add_argument("peripheral")
            p.add_argument("register")
        if name == "run":
            p.add_argument("--build", choices=["baseline", "candidate"], default="baseline")
            p.add_argument("--fault", default="none")
            p.add_argument("--key")
            p.add_argument("--evidence", help="Baseline run ID for the sample gate")
    try:
        result = run(parser.parse_args())
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except grpc.RpcError as exc:
        parser.exit(1, f"{exc.code().name}: {exc.details()}\n")
    except (ValueError, OSError, Conflict, KeyError, StopIteration) as exc:
        parser.exit(1, f"BoardProof: {exc}\n")


if __name__ == "__main__":
    main()
