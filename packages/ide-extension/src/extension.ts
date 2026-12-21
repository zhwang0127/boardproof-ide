import * as vscode from "vscode";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { tmpdir } from "node:os";

const execute = promisify(execFile);
type Row = Record<string, unknown>;
interface Workspace { cwd: string; port: number; python: string; keilRoot: string }

function workspace(verifyFileOnly = false): Workspace {
    const folder = vscode.workspace.workspaceFolders?.[0];
    if ((!folder && !verifyFileOnly) || !vscode.workspace.isTrusted) {
        throw new Error("请打开并信任含 board-project.manifest.json 的工程目录。");
    }
    const config = vscode.workspace.getConfiguration("boardproof", folder?.uri);
    return {cwd: folder?.uri.fsPath ?? tmpdir(), port: config.get<number>("port", 43171),
        python: config.get<string>("python", "python"), keilRoot: config.get<string>("keilRoot", "")};
}

async function call(w: Workspace, command: string, ...args: string[]): Promise<Row> {
    const project = ["verify-evidence", "devices", "identify"].includes(command) ? [] : ["--project", w.cwd];
    const flags = ["health", "result", "run", "export-run"].includes(command) ? ["--port", String(w.port)] : [];
    try {
        const reply = await execute(w.python, ["-m", "boardproof.cli", command, ...project, ...flags, ...args],
            {cwd: w.cwd, env: {...process.env, PYTHONUTF8: "1"}, timeout: ["build", "check-arm"].includes(command) ? 0 : ["pcb", "drc"].includes(command) ? 135000 : 20000,
                maxBuffer: 2 * 1024 * 1024});
        return JSON.parse(reply.stdout);
    } catch (error) {
        const err = error as Error & {stderr?: string; code?: number; stdout?: string};
        if (command === "check-arm" && (err.code === 2 || err.code === 3) && err.stdout) {
            return JSON.parse(err.stdout);
        }
        throw new Error(err.stderr?.trim() || err.message);
    }
}

function escapeHtml(value: unknown): string {
    const text = typeof value === "object" ? JSON.stringify(value) : String(value ?? "—");
    return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function table(labels: string[], rows: unknown[][]): string {
    const heading = labels.map(x => "<th>" + escapeHtml(x) + "</th>").join("");
    const body = rows.map(row => "<tr>" + row.map(x => "<td>" + escapeHtml(x) + "</td>").join("") + "</tr>").join("");
    return "<table><thead><tr>" + heading + "</tr></thead><tbody>" + body + "</tbody></table>";
}

function show(title: string, data: Row): void {
    const buildDir = typeof data.build_directory === "string" ? vscode.Uri.file(data.build_directory) : undefined;
    const panel = vscode.window.createWebviewPanel("boardproof.bench", title, vscode.ViewColumn.Active,
        {enableScripts: false, localResourceRoots: [], enableCommandUris: buildDir ? ["vscode.open"] : false});
    const events = Array.isArray(data.events) ? data.events as Row[] : [];
    const summary = Object.entries(data).filter(([key]) => !["events", "regions", "artifacts", "runs", "prediction_checks", "observation", "facts", "serial_ports", "stlink", "report"].includes(key));
    let extra = "";
    if (Array.isArray(data.facts)) {
        extra += "<h2>焊盘与网络</h2><div>" + escapeHtml(data.coordinates) + "</div>" +
            table(["位号", "焊盘", "网络", "X", "Y", "来源"], data.facts.map(
                p => [p.ref, p.pad, p.net, p.x, p.y, p.sources]));
    }
    if (Array.isArray(data.stlink) && Array.isArray(data.serial_ports)) {
        extra += "<h2>ST-Link</h2>" + table(["序列号", "设备"], data.stlink.map(p => [p.probe_serial, p.description])) +
            "<h2>串口</h2>" + table(["端口", "设备", "USB 序列号"], data.serial_ports.map(p => [p.device, p.description, p.serial_number]));
    }
    if (data.report) {
        const report = data.report as Row;
        extra += "<h2>KiCad DRC</h2>" + table(["分组", "记录"], Object.entries(report));
    }
    const runs = Array.isArray(data.runs) ? data.runs as Row[] : [];
    const evidence = runs.length ? "<h2>实验复核</h2>" +
        table(["实验 ID", "实验判定", "复核结果"], runs.map(r => [r.run_id, r.verdict, r.check])) : "";
    const isArm = data.execution === "arm_instruction";
    const observation = data.observation as Row | undefined;
    const scope = isArm
        ? "<div>ARM 指令仿真 · 仅检查重连后的订阅状态。串口上报、8 秒期限和实板稳定性仍待验证。</div>"
        : data.execution === "scenario_model" || data.domain === "simulation"
        ? "<div>场景模型 · 仅验证模拟事件，未运行 Keil 镜像或实板。</div>"
        : data.artifact_kind === "keil_elf_bin" ? "<div>Keil 构建 · 已校验 ELF 和 BIN，板端运行身份待核对。</div>" : "";
    const checks = Array.isArray(data.prediction_checks) ? data.prediction_checks as Row[] : [];
    const predictions = checks.length ? "<h2>基线观测与假设</h2>" +
        table(["基线 ID", "假设", "观测项", "预测值", "实际值", "是否符合"], checks.map(p =>
            [p.run_id, p.hypothesis, p.observable, p.predicted, p.actual, p.matches ? "符合" : "不符"])) +
        "<div>观测与预测一致仍需进一步测量才能确认根因。</div>" : "";
    let buildDetails = "";
    if (isArm && observation) {
        buildDetails = "<h2>复位入口与观测结果</h2>" +
            table(["构建编号", "复位入口", "观测变量", "写入次数", "最终值", "停止原因", "指令数"],
                [[data.build_id, data.reset_pc, data.symbol, observation.writes, observation.value, observation.stop, observation.steps]]) +
            "<p>" + escapeHtml(data.reason_code) + "</p>";
        if (buildDir && typeof data.evidence_file === "string") {
            const args = encodeURIComponent(JSON.stringify([vscode.Uri.file(data.evidence_file)]));
            buildDetails += `<a href="command:vscode.open?${args}">打开验证记录</a>`;
        }
    } else if (buildDir) {
        const regions = (data.regions ?? []) as Row[];
        const artifacts = (data.artifacts ?? {}) as Record<string, Row>;
        const links = ["build.json", "build.log", "firmware.map"].map(name => {
            const args = encodeURIComponent(JSON.stringify([vscode.Uri.joinPath(buildDir, name)]));
            return `<a href="command:vscode.open?${args}">${escapeHtml(name)}</a>`;
        });
        buildDetails = "<p>" + links.join(" &nbsp; ") + "</p><h2>链接区域</h2>" +
            table(["区域", "类型", "起始地址", "已用 / B", "容量 / B"], regions.map(
                r => [r.name, r.kind, r.base, r.used_bytes, r.capacity_bytes])) +
            "<h2>构建产物</h2>" + table(["文件", "字节", "SHA-256"], Object.entries(artifacts).map(
                ([name, a]) => [name, a.bytes, a.sha256]));
    }
    const timeline = events.length ? "<h2>事件记录</h2>" +
        table(["事件", "通道", "台架时间 / ms", "类型", "值"], events.map(e => [e.id, e.channel, e.at_ms, e.kind, e.value])) : "";
    panel.webview.html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
      <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
      <style>body{font:14px var(--vscode-font-family);max-width:940px;margin:32px auto;padding:0 20px}
      h1{font-size:26px;font-weight:600}h2{font-size:18px;margin-top:26px}table{border-collapse:collapse;width:100%}
      th,td{text-align:left;vertical-align:top;padding:8px;border-bottom:1px solid var(--vscode-panel-border);overflow-wrap:anywhere}
      th{color:var(--vscode-descriptionForeground)}p{font:16px var(--vscode-editor-font-family)}</style></head>
      <body><h1>${escapeHtml(title)}</h1><p>${escapeHtml(data.verification ?? data.verdict ?? data.rig_disposition ?? data.target ?? data.source ?? data.device_id ?? data.domain)}</p>
      ${scope}${extra}${buildDetails}${timeline}${evidence}${predictions}<h2>详细信息</h2>${table(["字段", "值"], summary)}</body></html>`;
}

export function activate(context: vscode.ExtensionContext): void {
    function register(name: string, action: (w: Workspace, file?: vscode.Uri) => Promise<void>) {
        context.subscriptions.push(vscode.commands.registerCommand("boardproof." + name, async (file?: vscode.Uri) => {
            try { await action(workspace(name === "verifyEvidence"), file); }
            catch (error) { await vscode.window.showErrorMessage("BoardProof · " + (error as Error).message); }
        }));
    }
    register("devices", async w => show("已发现的设备", await call(w, "devices")));
    register("identify", async w => {
        const found = await call(w, "devices");
        const probes = found.stlink as Row[];
        if (!probes.length) { show("未发现可访问的 ST-Link", found); return; }
        const probe = await vscode.window.showQuickPick(probes.map(p => String(p.probe_serial)),
            {title: "选择 ST-Link，连接并读取身份"});
        if (probe) { show("芯片身份", await call(w, "identify", "--probe", probe)); }
    });
    register("pcb", async w => {
        const mode = await vscode.window.showQuickPick(["工程清单", "工程内的板图文件", "嘉立创 EDA 当前窗口"],
            {title: "选择 PCB 资料来源"});
        if (!mode) { return; }
        const args: string[] = [];
        if (mode === "工程内的板图文件") {
            const files = await vscode.window.showOpenDialog({canSelectMany: false, defaultUri: vscode.Uri.file(w.cwd),
                filters: {"PCB": ["kicad_pcb", "epro2", "epru"]}});
            if (!files?.length) { return; }
            args.push("--file", files[0].fsPath);
        } else if (mode === "嘉立创 EDA 当前窗口") {
            args.push("--easyeda-live");
        }
        const query = await vscode.window.showInputBox({prompt: "输入网络名、@位号或 #焊盘，例如 I2C1_SCL、@TP5、#U3.1。留空查看全部"});
        if (query === undefined) { return; }
        if (query.trim()) { args.push(query.startsWith("@") ? "--ref" : query.startsWith("#") ? "--trace" : "--net",
            query.trim().replace(/^[@#]/, "")); }
        show("PCB 网络查询", await call(w, "pcb", ...args));
    });
    register("drc", async w => show("KiCad 规则检查", await call(w, "drc")));
    register("health", async w => show("模拟台架状态", await call(w, "health")));
    register("importKeil", async w => show("Keil 导入结果", await call(w, "import-keil")));
    register("checkArm", async w => {
        const dirty = vscode.workspace.textDocuments.find(doc => doc.isDirty && doc.uri.scheme === "file" &&
            vscode.workspace.getWorkspaceFolder(doc.uri)?.uri.fsPath === w.cwd);
        if (dirty) { throw new Error("请先保存工程内的修改，ARM 验证使用磁盘上的文件。"); }
        const args = w.keilRoot ? ["--keil-root", w.keilRoot] : [];
        const report = await vscode.window.withProgress(
            {location: vscode.ProgressLocation.Notification, title: "BoardProof · 正在编译并运行 Cortex-M4 镜像"},
            () => call(w, "check-arm", ...args));
        show("ARM 重连逻辑验证", report);
    });
    register("build", async w => {
        const args = w.keilRoot ? ["--keil-root", w.keilRoot] : [];
        const report = await vscode.window.withProgress(
            {location: vscode.ProgressLocation.Notification, title: "BoardProof · 正在构建 Keil 固件"},
            () => call(w, "build", ...args));
        show("Keil 固件构建结果", report);
    });
    register("result", async w => {
        const id = await vscode.window.showInputBox({prompt: "输入实验 run_id", value: context.workspaceState.get("lastRun")});
        if (id?.trim()) { show("模拟实验证据", await call(w, "result", id.trim())); }
    });
    register("exportEvidence", async w => {
        const id = await vscode.window.showInputBox({prompt: "要导出的实验 run_id",
            value: context.workspaceState.get("lastRun"),
            validateInput: value => /^[0-9a-f]{32}$/.test(value.trim()) ? undefined : "请输入 32 位实验 ID"});
        if (!id) { return; }
        const runId = id.trim();
        const target = await vscode.window.showSaveDialog({saveLabel: "导出证据",
            defaultUri: vscode.Uri.joinPath(vscode.Uri.file(w.cwd), runId + ".boardproof.json")});
        if (target) { show("实验导出结果", await call(w, "export-run", runId, "--output", target.fsPath)); }
    });
    register("verifyEvidence", async (w, file) => {
        const target = file ?? (await vscode.window.showOpenDialog({canSelectMany: false,
            openLabel: "离线复核", filters: {"实验证据": ["json"]}}))?.[0];
        if (target) { show("实验证据复核结果", await call(w, "verify-evidence", target.fsPath)); }
    });
    register("run", async w => {
        const choice = await vscode.window.showQuickPick([
            {label: "复现旧固件掉线", build: "baseline", fault: "none"},
            {label: "验证候选修复", build: "candidate", fault: "none"},
            {label: "负向对照 · 辅助通道回放", build: "candidate", fault: "aux_replay"}
        ], {title: "Rev.B 模拟重连实验"});
        if (!choice) { return; }
        const args = ["--build", choice.build, "--fault", choice.fault];
        if (choice.build === "candidate") {
            const id = await vscode.window.showInputBox({prompt: "输入重连超时基线的 run_id",
                value: context.workspaceState.get("baseline")});
            if (!id?.trim()) { return; }
            args.push("--evidence", id.trim());
        }
        const result = await call(w, "run", ...args);
        await context.workspaceState.update("lastRun", result.run_id);
        if (choice.build === "baseline" && result.reason_code === "RECONNECT_TIMEOUT" && result.fault === "none") {
            await context.workspaceState.update("baseline", result.run_id);
        }
        show("模拟实验证据", result);
    });
}
