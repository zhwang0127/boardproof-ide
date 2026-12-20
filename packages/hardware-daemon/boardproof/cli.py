import argparse
import json
import sys
import tempfile
import threading
import uuid
from contextlib import closing
from pathlib import Path

import grpc

from boardproof_core.application import ProjectCore
from boardproof_core.evidence import verify
from boardproof_core.project import Project
from boardproof_knowledge.readers import import_keil, query_svd, stack_report
from .build import build_firmware
from .engine import Conflict, Engine
from .rpc import Client, serve


def run(args):
    if args.command == "verify-evidence":
        return verify(json.loads(Path(args.file).read_text("utf-8")), args.expect_sha256)
    if args.command == "stack":
        return stack_report(args.file)
    project = Project(args.project)
    if args.command == "check-arm":
        from boardproof_core.arm import check_arm
        from .arm import execute
        return check_arm(project, execute, build_id=args.build_id, evidence_out=args.evidence_out,
                         builder=lambda p: build_firmware(p, args.keil_root))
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
            core = ProjectCore(project, Client(port))
            old = core.run("baseline", "none", "demo-baseline")
            fixed = core.run("candidate", "none", "demo-candidate", old["run_id"])
            result = {"domain": "simulation", "execution": fixed["execution"], "fix_status": "NOT_ASSESSED",
                      "baseline": old, "candidate": fixed}
            if args.evidence_out:
                result["evidence"] = core.export(fixed["run_id"], args.evidence_out)
            return result
    if args.command == "serve":
        state = Path(args.state) if args.state else project.path(".boardproof")
        with closing(Engine(project, state)) as engine, serve(engine, args.port) as port:
            print(f"BoardProof simulation listening at 127.0.0.1:{port}", file=sys.stderr, flush=True)
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                pass
        return
    core = ProjectCore(project, Client(args.port))
    if args.command == "export-run":
        return core.export(args.run_id, args.output)
    if args.command == "mcp":
        from .mcp_server import start
        return start(core)
    if args.command == "health":
        return core.health()
    if args.command == "result":
        return core.result(args.run_id)
    return core.run(args.build, args.fault, args.key or uuid.uuid4().hex, args.evidence)


def main():
    parser = argparse.ArgumentParser(prog="boardproof")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("demo", "serve", "mcp", "health", "run", "result", "import-keil", "build", "svd", "stack",
                 "export-run", "verify-evidence", "check-arm"):
        p = sub.add_parser(name)
        if name in {"stack", "verify-evidence"}:
            p.add_argument("file")
            if name == "verify-evidence":
                p.add_argument("--expect-sha256", help="Compare to a previously recorded evidence digest")
            continue
        p.add_argument("--project", default=".")
        if name == "check-arm":
            p.add_argument("--build-id", help="Run a pinned Rev.B build instead of rebuilding current sources")
            p.add_argument("--evidence-out", help="Write ARM evidence here instead of .boardproof/evidence/")
        if name in {"build", "check-arm"}:
            p.add_argument("--keil-root", help="MDK installation containing UV4/ and ARM/")
        if name == "demo":
            p.add_argument("--evidence-out", help="Export the candidate and referenced baseline to this JSON file")
        if name in {"serve", "mcp", "health", "run", "result", "export-run"}:
            p.add_argument("--port", default=43171, type=int)
        if name == "serve":
            p.add_argument("--state")
        if name in {"result", "export-run"}:
            p.add_argument("run_id")
        if name == "export-run":
            p.add_argument("--output", required=True, help="Destination JSON file")
        if name == "svd":
            p.add_argument("peripheral")
            p.add_argument("register")
        if name == "run":
            p.add_argument("--build", choices=["baseline", "candidate"], default="baseline")
            p.add_argument("--fault", default="none")
            p.add_argument("--key")
            p.add_argument("--evidence", help="Baseline run ID for the sample gate")
    try:
        args = parser.parse_args()
        result = run(args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if args.command == "check-arm":
                parser.exit({"PASS": 0, "FIRMWARE_FAIL": 2, "INCONCLUSIVE": 3}[result["verdict"]])
    except grpc.RpcError as exc:
        parser.exit(1, f"{exc.code().name}: {exc.details()}\n")
    except (ValueError, OSError, Conflict, KeyError, StopIteration) as exc:
        parser.exit(1, f"BoardProof: {exc}\n")


if __name__ == "__main__":
    main()
