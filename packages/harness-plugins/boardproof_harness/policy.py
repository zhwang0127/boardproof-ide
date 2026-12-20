from importlib.resources import files

from boardproof_core.gate import example_gate  # Backwards-compatible helper for sample clients.


RULES = ("写驱动前查 SVD，寄存器和引脚结论标注来源。"
         "先用可区分的测量排除故障假设，再验证补丁。"
         "保留栈、DMA 与中断分析的证据缺口。模拟结果仅适用于夹具。")


def context(manifest, health, symptom=""):
    playbook = {"i2c_recovery": "i2c_recovery.md", "hardfault": "hardfault.md"}.get(symptom)
    return {"rules": RULES, "project": manifest["project_id"], "mcu": manifest["mcu"],
            "revision": manifest["eda_design"]["design_revision"], "rig": health,
            "playbook": files("boardproof_playbooks").joinpath(playbook).read_text("utf-8") if playbook else None}
