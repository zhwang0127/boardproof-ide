"""Child process killed by the parent in the physical-side-effect uncertainty window."""
import json
import os
import time

from boardproof.engine import Engine
from boardproof.project import Project
from boardproof.simulator import VirtualBench


def run_until_killed(project_path, state, effect_recorded):
    project = Project(project_path)

    def power_effect():
        with (state / "fixture-power-counter").open("ab", buffering=0) as counter:
            counter.write(b"1\n")
            os.fsync(counter.fileno())
        effect_recorded.set()
        time.sleep(60)

    bench = VirtualBench(json.loads(project.path("sim/rig.json").read_text("utf-8")), power_effect)
    engine = Engine(project, state, bench)
    engine.submit(project.request("baseline", "none", "crash-test"))
    engine.close()
