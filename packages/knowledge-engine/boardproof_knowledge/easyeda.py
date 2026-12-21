"""Read-only EasyEDA PCB data via an existing API gateway or a V3 source export."""
import http.client
import json
import io
import zipfile


# A fixed operation only. No caller-supplied JavaScript, document switching, or edits.
READ_PCB = """
const project = await eda.dmt_Project.getCurrentProjectInfo();
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (!project || !doc || doc.documentType !== EDMT_EditorDocumentType.PCB) throw new Error("Select a PCB document");
const components = await eda.pcb_PrimitiveComponent.getAll();
const pads = [];
for (const part of components) {
  const ref = part.getState_Designator();
  if (!ref) continue;
  const pins = await part.getAllPins();
  for (const pin of pins) {
    pads.push({ref, pad:pin.getState_PadNumber(), net:pin.getState_Net() || "",
               x:pin.getState_X(), y:pin.getState_Y(), id:pin.getState_PrimitiveId()});
  }
}
const end = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (!end || end.tabId !== doc.tabId || end.uuid !== doc.uuid) throw new Error("PCB changed during capture");
return {project:project.name, document:doc.uuid, pads};
"""


def call(port, route, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30 if body else 1)
    try:
        conn.request("POST" if body else "GET", route, json.dumps(body) if body else None,
                     {"Content-Type": "application/json"})
        reply = conn.getresponse()
        value = json.loads(reply.read())
        if reply.status != 200 or not isinstance(value, dict):
            raise ValueError(f"EasyEDA gateway returned HTTP {reply.status}")
        return value
    finally:
        conn.close()


def live(window=None):
    for port in range(49620, 49630):
        try:
            if call(port, "/health").get("service") == "easyeda-bridge":
                break
        except (OSError, http.client.HTTPException, ValueError):
            continue
    else:
        raise ValueError("EasyEDA bridge is offline. Connect the API gateway or select a V3 PCB source export.")
    windows = [w["windowId"] for w in call(port, "/eda-windows")["windows"] if w.get("connected")]
    if window is None and len(windows) == 1:
        window = windows[0]
    if window not in windows:
        raise ValueError(f"Select one connected EasyEDA window with --window. Connected windows: {windows}")
    reply = call(port, "/execute", {"windowId": window, "code": READ_PCB})
    if not reply.get("success") or reply.get("windowId") != window:
        raise ValueError(reply.get("error", "Could not read the selected EasyEDA window"))
    result = reply["result"]
    return {**result, "window": window}


def unpack(raw):
    if not raw.startswith(b"PK"):
        return raw.decode("utf-8-sig")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = [item for item in archive.infolist() if item.filename.lower().endswith(".epru")]
            if len(entries) != 1 or entries[0].file_size > 128 * 1024**2:
                raise ValueError("Expected one EasyEDA .epru under 128 MiB")
            return archive.read(entries[0]).decode("utf-8-sig")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid EasyEDA project archive") from exc


def source(text, document=None):
    """Resolve DOCHEAD sections, updates and tombstones in an exported V3 text log."""
    docs, active, client = {}, None, ""
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip().removesuffix("|")
        if not line:
            continue
        left, sep, right = line.partition("||")
        if not sep:
            raise ValueError(f"Expected EasyEDA V3 text records at line {number}")
        header = json.loads(left)
        kind = header["type"]
        if kind == "DOCHEAD":
            info = json.loads(right)
            active = docs.setdefault(info["uuid"], {}) if info["docType"] == "PCB" else None
            client = str(info.get("client", ""))
            continue
        if active is None or kind not in {"COMPONENT", "ATTR", "PAD_NET", "DELETE_DOC"}:
            continue
        obj = json.loads(right)
        ident = header.get("id", "")
        if kind == "PAD_NET" and ident.startswith("["):
            key_parts = json.loads(ident)
            if len(key_parts) != 4 or key_parts[0] != "PAD_NET":
                raise ValueError(f"Unsupported PAD_NET key at line {number}")
            ident = tuple(key_parts[1:])
            if obj:
                obj["padNum"] = ident[1]
        elif kind == "PAD_NET" and obj:
            # Some exporters encode the component, pad and pin together in the ID.
            component = obj.get("parentId", ident)
            ident = (component, str(obj.get("padNum", "")), obj.get("padId", ""))
        elif kind == "PAD_NET":
            raise ValueError("Ambiguous PAD_NET tombstone. Use the live PCB or a compacted export.")
        key, ticket = (kind, ident), int(header.get("ticket", 0))
        previous = active.get(key)
        if previous is None or ticket > previous[0] or (ticket == previous[0] and client < previous[1]):
            active[key] = ticket, client, obj, number
    boards = {key: items for key, items in docs.items()
              if not any(k[0] == "DELETE_DOC" and entry[2] and entry[2].get("isDelete")
                         for k, entry in items.items())}
    if document is None and len(boards) == 1:
        document = next(iter(boards))
    if document not in boards:
        raise ValueError(f"Select a live PCB UUID with --document. Available: {list(boards)}")
    parts, names, pins = {}, {}, []
    for (kind, ident), (_, _, data, line) in boards[document].items():
        if not data:
            continue
        if kind == "COMPONENT":
            parts[ident] = data
        elif kind == "ATTR" and data["key"].casefold() == "designator":
            names[data["parentId"]] = data["value"]
        elif kind == "PAD_NET":
            pins.append((ident[0], data, line))
    pads = []
    for parent, pin, line in pins:
        part = parts.get(parent)
        if not part:
            continue
        ref = names.get(parent) or part.get("attrs", {}).get("Designator")
        if ref:
            pads.append({"ref": ref, "pad": str(pin["padNum"]), "net": pin.get("padNet") or "",
                         "id": f"{parent}@line{line}", "x": part.get("positionX", part.get("x")),
                         "y": part.get("positionY", part.get("y"))})
    return {"document": document, "pads": pads}
