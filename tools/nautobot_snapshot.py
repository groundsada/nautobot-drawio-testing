#!/usr/bin/env python3
"""
nautobot_snapshot.py -- a picture of what Nautobot holds, beside the drawing.

    nautobot_snapshot.py /tmp/result.json -o /tmp/snap.drawio [--model /tmp/model.json]

Input is the RESULT sync_nautobot.py --apply --result writes: a `state` block
read back from the database AFTER the write. The picture is drawn from that
and nothing else, with the same renderer and look as the drawing, so the two
can be compared by eye: a device or line that is on one and not the other is a
real difference, not a rendering one.

With --model (sync_nautobot.py --json: what the DRAWING says) it also prints a
Markdown table comparing the two, counted independently. The picture is for
looking; the table is the check.
"""
import argparse
import json
import pathlib
import re
import sys
from collections import Counter, defaultdict

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import llm_edit  # noqa: E402
import make_blank_diagram  # noqa: E402
import sync_nautobot  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402

BY_TYPE = {v: k for k, v in sync_nautobot.IFACE_TYPE.items()}


def plan_from_state(st):
    """Ops that redraw Nautobot's read-back, and what could not be drawn."""
    edits, notes = [], []
    locs = {l["name"]: l for l in st.get("locations", [])}

    def add_loc(name, seen=()):
        l = locs.get(name)
        if l is None or any(e.get("name") == name and e["op"] == "add_location" for e in edits):
            return
        parent = l.get("parent")
        if parent in locs and parent not in seen:
            add_loc(parent, seen + (name,))
        e = {"op": "add_location", "name": name}
        if parent in locs:
            e["in"] = parent
        if l.get("address"):
            e["address"] = l["address"]
        if "cloud" in (l.get("description") or "") and "provider" in (l.get("description") or ""):
            e["shape"] = "cloud"
        elif "device group" in (l.get("description") or ""):
            e["shape"] = "group"
        edits.append(e)

    for name in sorted(locs):
        add_loc(name)
    for d in st.get("devices", []):
        edits.append({"op": "add_device", "name": d["name"], "role": d["role"].lower(),
                      "in": d["location"]})
    tags = defaultdict(list)
    for d in st.get("devices", []):
        for t in d.get("tags", []):
            tags[t].append(d["name"])
    for t, names in sorted(tags.items()):
        edits.append({"op": "tag", "target": names, "tag": t, "color": "blue", "badge": True})

    bundles, skipped = Counter(), 0
    for c in st.get("cables", []):
        a, b = c.get("A", ""), c.get("B", "")
        if ":" not in a or ":" not in b:
            continue                      # a circuit termination, drawn below
        cap = BY_TYPE.get(c.get("type"))
        if cap is None:
            skipped += 1
            continue
        key = (tuple(sorted((a.split(":")[0], b.split(":")[0]))), cap, c.get("vrf"),
               tuple(c.get("vlans") or []))
        bundles[key] += 1
    for ((a, b), cap, vrf, vlans), n in sorted(bundles.items()):
        e = {"op": "add_link", "from": a, "to": b, "capacity": cap}
        if n > 1:
            e["count"] = n
        if vlans:
            e["vlans"] = ",".join(str(v) for v in vlans)
        if vrf:
            e["vrf"] = vrf
        edits.append(e)
    if skipped:
        notes.append("%d cable(s) have an interface type with no speed mapping; not drawn" % skipped)

    for c in st.get("circuits", []):
        ends = c.get("ends") or {}
        a, z = ends.get("A"), ends.get("Z")
        cap = c.get("capacity")
        if a and z and a != z and cap:
            edits.append({"op": "add_circuit", "circuit": c["cid"], "capacity": cap,
                          "from": a, "to": z})
        else:
            notes.append("circuit %s is not drawn (ends or speed missing in Nautobot)" % c["cid"])

    boxes = defaultdict(list)
    for p in st.get("prefixes", []):
        title = re.sub(r"\s*managed-by=\S+.*$", "", p.get("description") or "").strip() or "Prefixes"
        boxes[(title, (p.get("vrfs") or [None])[0])].append(p["prefix"])
    for (title, vrf), items in sorted(boxes.items(), key=lambda kv: str(kv[0])):
        e = {"op": "add_prefixes", "title": title[:80], "prefixes": items}
        if vrf:
            e["vrf"] = vrf
        edits.append(e)
    return edits, notes


def build(result, out):
    st = result.get("state") or {}
    scope = st.get("scope") or "nautobot"
    blank = pathlib.Path(out).with_suffix(".blank.drawio")
    blank.write_bytes(ET.tostring(
        make_blank_diagram.build(scope, "Nautobot, read back: %s" % scope, True),
        encoding="UTF-8", xml_declaration=True))
    edits, notes = plan_from_state(st)
    if not edits:
        notes.append("Nautobot holds nothing for this scope")
        pathlib.Path(out).write_bytes(blank.read_bytes())
        blank.unlink()
        return notes
    llm_edit.ALLOW.clear()
    llm_edit.LOG.clear()
    _, failed = llm_edit.apply_edits(str(blank), {"edits": edits},
                                           llm_edit.diagram_facts(str(blank)), out, partial=True)
    blank.unlink()
    notes += ["not drawn: %s" % f[:160] for f in failed]
    return notes


def compare(model, state):
    """Rows: what the drawing says vs what Nautobot holds, counted apart."""
    drawn_cables = sum(len(l["cables"]) for l in model.get("links", []))
    rows = [
        ("blocks", len(model.get("locations", [])), len(state.get("locations", []))),
        ("devices", len(model.get("devices", [])), len(state.get("devices", []))),
        ("cables", drawn_cables, sum(1 for c in state.get("cables", [])
                                     if ":" in c.get("A", "") and ":" in c.get("B", ""))),
        ("circuits", len(model.get("circuits", {})), len(state.get("circuits", []))),
        # unique: two boxes may announce one prefix, which is one Nautobot row
        ("prefixes", len({x for p in model.get("prefixes", []) for x in p["prefixes"]}),
         len(state.get("prefixes", []))),
        ("VLANs", len({v for l in model.get("links", []) for v in l.get("vlans", [])}),
         len(state.get("vlans", []))),
    ]
    want = {d["name"]: sorted(d.get("tags") or []) for d in model.get("devices", [])}
    have = {d["name"]: d.get("tags", []) for d in state.get("devices", [])}
    tag_diff = sum(1 for n in want if n in have and want[n] != have[n])
    out = ["| | drawing | Nautobot | |", "|---|---:|---:|---|"]
    for name, a, b in rows:
        out.append("| %s | %d | %d | %s |" % (name, a, b, "ok" if a == b else "**differs**"))
    out.append("| tagged devices | %d | %d | %s |" % (
        sum(1 for t in want.values() if t), sum(1 for t in have.values() if t),
        "ok" if not tag_diff else "**%d differ**" % tag_diff))
    missing = sorted(set(want) - set(have))
    extra = sorted(set(have) - set(want))
    if missing:
        out.append("\nIn the drawing but not in Nautobot: %s" % ", ".join(missing[:12]))
    if extra:
        out.append("\nIn Nautobot but not in the drawing: %s" % ", ".join(extra[:12]))
    ok = all(a == b for _, a, b in rows) and not tag_diff and not missing and not extra
    return "\n".join(out), ok


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("result", help="sync_nautobot.py --result output")
    ap.add_argument("-o", "--out", required=True, help="the snapshot drawing")
    ap.add_argument("--model", help="sync_nautobot.py --json output (the drawing's model)")
    ap.add_argument("--table", help="write the drawing-vs-Nautobot table here")
    a = ap.parse_args(argv)
    result = json.load(open(a.result))
    notes = build(result, a.out)
    for n in notes:
        print("  ! %s" % n, file=sys.stderr)
    if a.model:
        table, ok = compare(json.load(open(a.model)), result.get("state") or {})
        body = ("**Drawing and Nautobot agree.**\n\n" if ok else
                "**Drawing and Nautobot differ.**\n\n") + table
        if notes:
            body += "\n\n" + "\n".join("- %s" % n for n in notes)
        if a.table:
            pathlib.Path(a.table).write_text(body)
        print(body)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
