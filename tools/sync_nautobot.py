#!/usr/bin/env python3
"""
sync_nautobot.py -- drawio tagged model -> Nautobot, idempotently.

    sync_nautobot.py --drawio diagrams/sc26.drawio --dry-run
    sync_nautobot.py --drawio diagrams/mit-t2.drawio --apply

Scope
-----
Each drawing owns its own rows. The scope is the drawing's <diagram name>
(sc26, mit-t2), stored on every row as custom field `drawio_diagram`; cables
of a non-SC26 drawing carry it as a label prefix ('mit-t2:link-3/1') and
circuits/prefixes as 'diagram=<scope>' in their description. A sync reads,
writes and prunes ONLY its own scope: before this, syncing a second drawing
would have pruned every SC26 device as "no longer in the drawing". SC26
predates scoping, so its rows are the ones with no scope marker at all.

How it talks to Nautobot
------------------------
It does NOT use the REST API. It renders a small Python program and pipes it
into `kubectl exec <nautobot-pod> -- nautobot-server shell`. Reasons, measured:

  * REST bulk upsert: ~2s per object, and 56 circuits took minutes.
  * Cable terminations cannot be set through the REST create shape at all --
    `a_terminations` is accepted and silently ignored, leaving cables with NULL
    endpoints. That bug made the topology render empty for hours.
  * The ORM path is one round trip and is idempotent by construction.

Idempotency contract
--------------------
Every object is `update_or_create`d on a natural key:
    circuit   -> cid
    device    -> serial (holds the drawio node id)
    cable     -> a deterministic label built from the circuit and hop index
Re-running with unchanged input reports `created 0, updated 0`. That is
asserted by CI (`--expect-noop` on the second run), because a pipeline that
silently duplicates is worse than one that fails.

Provenance
----------
Metadata comes from <object> attributes only. Anything absent is reported as
missing rather than guessed. The payload carries `_src` markers so a fabricated
value can never be presented as observed.
"""
import argparse
import json
import pathlib
import re
import subprocess
import sys
import textwrap

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import tag_drawio  # noqa: E402


# ----------------------------------------------------------------- extraction
LEGACY_SCOPE = "sc26"
SAFE_SCOPE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
# a circuit id the tool drew (attribute, not label text): same charset the
# editor accepts. Poster labels still only yield WCnn.
SAFE_CID = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{1,31}$")


def scope_of(path):
    """The drawing's scope: its first <diagram name>, or None if that is not
    a safe scope (main() then refuses to write without --scope)."""
    import xml.etree.ElementTree as ET
    d = ET.parse(path).getroot().find("diagram")
    name = d.get("name") if d is not None else None
    return name if SAFE_SCOPE.match(name or "") else None


def vids(spec):
    """'2018,2000' / '3000-3010' -> VLAN ids (None if malformed)."""
    out = []
    for part in re.split(r"\s*,\s*", str(spec or "").strip()):
        m = re.fullmatch(r"(\d{1,4})(?:\s*-\s*(\d{1,4}))?", part)
        if not m:
            return None
        out += range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1)
    return sorted(set(out))


def extract(path):
    """Tagged drawio -> a small, explicit model. No inference beyond labels."""
    model = tag_drawio.read(path)
    circuits = {}
    hosts = []
    locations = []
    prefixes = []
    notes = 0

    for t in model["tagged"]:
        meta = t["meta"]
        if meta.get("kind") == "circuit" or "circuit" in meta:
            # never index into a possibly-empty label: an edge tagged
            # kind=circuit with no circuit attribute and no label crashed the
            # whole run with IndexError
            parts = (t["label"] or "").split()
            cid = meta.get("circuit") or (parts[0] if parts else None)
            drawn = meta.get("kind") == "circuit" and meta.get("capacity") and \
                SAFE_CID.match(meta.get("circuit") or "")
            if not (re.fullmatch(r"WC\d{2}", cid or "") or drawn):
                continue
            c = circuits.setdefault(cid, {
                "cid": cid, "capacity": None, "provider": None,
                "subranges": [], "hops": [], "_src": {},
            })
            # A circuit usually has several edges and only ONE carries the
            # real capacity, plus thin host legs that would mislead. Taking the
            # last edge seen reported 100G for a 400G circuit. Rank sources
            # (drawing > inferred) and keep the WIDEST stroke within a source.
            rank = {"drawing": 2, "inferred-from-stroke": 1}
            cap_val = meta.get("capacity")
            cap_src = "drawing"
            if not cap_val and meta.get("capacity_inferred"):
                cap_val = meta["capacity_inferred"]
                cap_src = "inferred-from-stroke"
            if cap_val:
                cur_src = c["_src"].get("capacity")
                if rank.get(cap_src, 0) > rank.get(cur_src, 0):
                    c["capacity"] = cap_val
                    c["_src"]["capacity"] = cap_src
                elif cap_src == cur_src:
                    def gbps(v):
                        v = (v or "").upper().replace("G", "").replace("T", "")
                        try:
                            return float(v) * (1000 if "T" in (cap_val or "").upper() else 1)
                        except ValueError:
                            return 0.0
                    if gbps(cap_val) > gbps(c["capacity"]):
                        c["capacity"] = cap_val
            if meta.get("provider"):
                c["provider"] = meta["provider"]
                c["_src"]["provider"] = "drawing"
            # a circuit's own VLANs/VRF and a placeholder id were drawn in its
            # label but never reached Nautobot
            for k in ("vrf", "vlans", "cid_source"):
                if meta.get(k) and meta.get("kind") == "circuit":
                    c[k] = meta[k]
            if meta.get("vlans"):
                c["subranges"].append({
                    "sub": meta.get("sub") or cid,
                    "vlans": meta["vlans"],
                    "nres": [int(x) for x in re.findall(r"\d+", meta.get("nres", ""))],
                })
            # A self-loop is not a hop: cabling an interface to itself fails
            # inside Nautobot and would otherwise reach the database layer.
            # A circuit may be drawn as SEVERAL edges (WC55 is 4 separate hops
            # on 4 different node pairs). Appending only one silently dropped
            # the rest: extraction reported 55 hops for 56 tagged edges.
            if t.get("source") and t.get("target") and t["source"] != t["target"]:
                hop = [t["source"], t["target"]]
                if hop not in c["hops"]:
                    c["hops"].append(hop)
            elif t.get("source") == t.get("target") and t.get("source"):
                c["_src"]["self_loops"] = c["_src"].get("self_loops", 0) + 1
            elif t.get("source") or t.get("target"):
                # half-connected edge: count it, do not pretend it is a hop
                c["_src"]["incomplete_edges"] = c["_src"].get("incomplete_edges", 0) + 1
            continue

        if meta.get("kind") == "location":
            name = meta.get("site") or t["label"]
            if name:
                locations.append({"name": name.strip(),
                                  "node_id": t["id"],
                                  "parent": meta.get("parent_location"),
                                  "address": meta.get("address") or "",
                                  "description": meta.get("description") or (
                                      "provider network" if meta.get("shape") == "cloud" else
                                      "device group" if meta.get("shape") in ("group", "dashed")
                                      else "")})
            continue

        if meta.get("kind") == "prefixes":
            prefixes.append({"node_id": t["id"], "title": meta.get("title") or "",
                             "vrf": meta.get("vrf"),
                             "prefixes": [p for p in (meta.get("prefixes") or "").split(",") if p]})
            continue

        if meta.get("kind") == "note":
            notes += 1
            continue

        if meta.get("kind") == "subrange":
            for chunk in (meta.get("subs") or "").split(","):
                chunk = chunk.strip()
                if not chunk:
                    continue
                m = re.fullmatch(r"WC(\d{2})-(\d+)", chunk)
                if not m:
                    continue
                cid = "WC%s" % m.group(1)
                c = circuits.setdefault(cid, {
                    "cid": cid, "capacity": None, "provider": None,
                    "subranges": [], "hops": [], "_src": {},
                })
                parsed = tag_drawio.parse_subranges(t.get("label") or "")
                for ps in parsed:
                    if ps["sub"] != chunk:
                        continue
                    if ps["sub"] in {x["sub"] for x in c["subranges"]}:
                        c["_src"]["duplicate_subrange_boxes"] = \
                            c["_src"].get("duplicate_subrange_boxes", 0) + 1
                        continue
                    c["subranges"].append({
                        "sub": ps["sub"], "vlans": ps["vlans"], "nres": ps["nres"]})
                    c["_src"]["subrange_source"] = "drawing"
            continue

        if meta.get("kind") == "host":
            hosts.append({
                "name": meta.get("hostname") or t["label"],
                "node_id": t["id"],
                "circuit": meta.get("circuit"),
                "speed": meta.get("speed"),
                "role": meta.get("role") or "host",
            })

    # A circuit must be on the graph (>=1 hop) or carry VLAN data. Drawings
    # contain ids in prose (e.g. WC32) that are not circuits; they were being
    # emitted as empty records.
    keep = {k: v for k, v in circuits.items()
            if v["hops"] or v["subranges"]}
    # explain WHY each id was dropped instead of emitting a bare list: a
    # circuit present only as a self-loop or a half-edge is a drawing defect
    # someone should look at, not a silent omission
    dropped = []
    for k in sorted(set(circuits) - set(keep)):
        why = "no usable hop or VLAN"
        src = circuits[k]["_src"]
        if src.get("self_loops"):
            why = "only self-loop edges"
        elif src.get("incomplete_edges"):
            why = "only half-connected edges"
        elif src.get("incomplete_edges") is None and src.get("self_loops") is None:
            why = "appears in text but has no edge on the graph"
        dropped.append("%s (%s)" % (k, why))

    devices, links = extract_inventory(path)
    kinds = {l["node_id"]: "location" for l in locations}
    kinds.update({d["node_id"]: "device" for d in devices})
    for c in keep.values():
        # a single-hop circuit between drawn blocks/devices is modelled as a
        # Nautobot circuit with A/Z terminations; anything else (the poster's
        # multi-hop circuits between unlabelled nodes) keeps the hop cables
        if len(c["hops"]) == 1 and all(n in kinds for n in c["hops"][0]):
            c["ends"] = [{"node_id": n, "kind": kinds[n]} for n in c["hops"][0]]

    # parents before children: Nautobot needs a parent row to point at
    by_id = {l["node_id"]: l for l in locations}
    depth = lambda l: 0 if l["parent"] not in by_id else 1 + depth(by_id[l["parent"]])
    locations.sort(key=depth)
    return {"circuits": keep, "hosts": hosts, "locations": locations,
            "devices": devices, "links": links, "prefixes": prefixes,
            "notes": notes, "scope": scope_of(path),
            "dropped_ids": dropped,
            "untagged_edges": model["untagged_edges"]}


IFACE_TYPE = {"100M": "100base-tx", "2.5G": "2.5gbase-t", "5G": "5gbase-t",
              "1G": "1000base-t", "10G": "10gbase-x-sfpp", "25G": "25gbase-x-sfp28",
              "40G": "40gbase-x-qsfpp", "50G": "50gbase-x-sfp56", "200G": "200gbase-x-qsfp56",
              "100G": "100gbase-x-qsfp28", "400G": "400gbase-x-qsfpdd",
              "800G": "800gbase-x-osfp", "1.6T": "1600gbase-x-osfp"}
# attributes that become Device fields; everything else lands in comments
DEVICE_FIELDS = {"model", "manufacturer", "platform", "serial", "asset_tag", "status"}
OWNED = {"id", "label", "kind", "role", "location", "source", "target", "capacity",
         "count", "a_ports", "b_ports", "near", "port_sides", "icon",
         # drawing-only or synced through their own Nautobot fields
         "tags", "highlight", "tooltip", "weight", "line"}


def extract_inventory(path):
    """kind=device and kind=link objects -> devices and the cables they imply.

    Interface names are decided HERE, deterministically, so a re-run produces
    the same names and the sync converges instead of adding ports: an explicit
    a_ports/b_ports list wins, otherwise 'to <peer>' (+ ' #n' in a bundle).
    """
    import xml.etree.ElementTree as ET
    objs = list(ET.parse(path).getroot().iter("object"))
    devices = [{"node_id": o.get("id"), "name": (o.get("label") or "").strip(),
                "role": o.get("role") or "device", "location": o.get("location"),
                "tags": sorted(t for t in (o.get("tags") or "").split(",") if t),
                "attrs": {k: v for k, v in sorted(o.attrib.items()) if k not in OWNED}}
               for o in objs if o.get("kind") == "device"]
    names = {d["node_id"]: d["name"] for d in devices}
    used = {}
    links = []
    for o in objs:
        if o.get("kind") != "link":
            continue
        a, b = o.get("source"), o.get("target")
        if a not in names or b not in names:
            continue
        n = int(o.get("count") or 1)
        cap = o.get("capacity")
        given = {e: [x.strip() for x in (o.get(k) or "").split(",") if x.strip()]
                 for e, k in (("a", "a_ports"), ("b", "b_ports"))}
        cables = []
        for i in range(n):
            ends = []
            for e, dev, peer in (("a", a, b), ("b", b, a)):
                if len(given[e]) == n:
                    name = given[e][i]
                else:
                    name = ("to %s" % names[peer])[:56] + (" #%d" % (i + 1) if n > 1 else "")
                if name in used.setdefault(dev, set()):
                    name = "%s (%s)" % (name[:48], o.get("id"))
                used[dev].add(name)
                ends.append(name)
            cables.append({"label": "%s/%d" % (o.get("id"), i + 1),
                           "a_iface": ends[0], "b_iface": ends[1]})
        # addresses go on the first member of a bundle: that is the only
        # one the drawing can mean
        if o.get("a_ip"):
            cables[0]["a_ip"] = o.get("a_ip")
        if o.get("b_ip"):
            cables[0]["b_ip"] = o.get("b_ip")
        # "vrf": a name for the whole link, or "2018=LHCONE,2000=RE": a VRF
        # per VLAN, which a physical port cannot hold (it becomes one
        # sub-interface per VLAN, each in its own VRF)
        vrf, vlan_vrfs = o.get("vrf") or None, {}
        if vrf and "=" in vrf:
            vlan_vrfs = {int(k): v for k, v in (x.split("=", 1) for x in vrf.split(","))}
            vrf = None
        link_vids = vids(o.get("vlans")) if o.get("vlans") else []
        links.append({"link_id": o.get("id"), "a": a, "b": b, "capacity": cap,
                      "type": IFACE_TYPE.get(cap, "other"), "cables": cables,
                      "vlans": sorted(set(link_vids) | set(vlan_vrfs)),
                      "vrf": vrf, "vlan_vrfs": vlan_vrfs})
    # drawn ports are interfaces even with nothing plugged in. A port a link
    # uses takes the link's type, or the two writes would flip it every run
    # and the no-op check would never pass.
    cabled = {}
    for l in links:
        for c in l["cables"]:
            cabled[(l["a"], c["a_iface"])] = cabled[(l["b"], c["b_iface"])] = l["type"]
    for d in devices:
        d["ports"] = [{"name": (o.get("label") or "").strip(), "ip": o.get("ip"),
                       "type": cabled.get((d["node_id"], (o.get("label") or "").strip()),
                                          IFACE_TYPE.get(o.get("speed"), "other"))}
                      for o in objs if o.get("kind") == "port"
                      and o.get("device") == d["node_id"] and (o.get("label") or "").strip()]
    return devices, links


# ------------------------------------------------------------------- remote
REMOTE_TEMPLATE = """
import json, os, re, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nautobot_config")
django.setup()
from nautobot.dcim.models import Device, Cable, Interface, DeviceType, Location
from nautobot.extras.models import Status, Role
from nautobot.circuits.models import Circuit, Provider, CircuitType

PAYLOAD = json.loads(open(os.environ["SYNC_PAYLOAD"]).read())
DRY = PAYLOAD["dry_run"]
OUT = {"created": 0, "updated": 0, "skipped": 0, "errors": []}

def note(kind):
    OUT[kind] = OUT.get(kind, 0) + 1

st = Status.objects.get(name="Active")
ctype, _ = CircuitType.objects.get_or_create(name="WAN Wave")
dt = DeviceType.objects.first()
role_r = Role.objects.get(name="Router")
role_e = Role.objects.get(name="Endpoint")
# only the poster's multi-hop circuits use it; a drawing without the NOC
# must not fail here
loc = Location.objects.filter(name="SCinet NOC").first()

# ---- scope: this drawing's rows, and only those
from django.db.models import Q
SCOPE = PAYLOAD["scope"]
LEGACY = SCOPE == PAYLOAD["legacy_scope"]
CAB = "" if LEGACY else SCOPE + ":"
MARK = "managed-by=drawio-pipeline"
DMARK = MARK if LEGACY else "%s diagram=%s" % (MARK, SCOPE)

def mine(qs):
    # rows of this drawing: tagged with its scope, or (SC26, which predates
    # scoping) drawing-owned with no scope at all
    q = Q(_custom_field_data__drawio_diagram=SCOPE)
    if LEGACY:
        q |= Q(_custom_field_data__has_key="drawio_id") & ~Q(_custom_field_data__has_key="drawio_diagram")
    return qs.filter(q)

def ours(desc):
    # a description-marked row (circuit, prefix, IP) of this drawing
    desc = desc or ""
    if MARK not in desc:
        return False
    m = re.search(r"(?:^| )diagram=([a-z0-9-]+)", desc)
    return (m.group(1) == SCOPE) if m else LEGACY

prov_cache = {}
def provider(name):
    if not name:
        return None
    if name not in prov_cache:
        p, _ = Provider.objects.get_or_create(name=name)
        prov_cache[name] = p
    return prov_cache[name]

# ---- drawio_id: the natural key of every object the drawing owns
# Names are not keys: renaming a block or a device in the drawing must rename
# the Nautobot row, not create a second one and orphan the first.
from django.contrib.contenttypes.models import ContentType
from nautobot.extras.models import CustomField
from nautobot.dcim.models import LocationType, Manufacturer, Platform
from nautobot.dcim.models.cables import CableToCableTermination
from nautobot.circuits.models import CircuitTermination
if not DRY:
    for key, label, desc in (
            ("drawio_id", "drawio id", "id of the shape in its diagrams/*.drawio"),
            ("drawio_diagram", "drawio diagram", "which drawing owns this row (its scope)")):
        cf, _ = CustomField.objects.get_or_create(
            key=key, defaults={"label": label, "type": "text", "description": desc})
        for m in (Location, Device):
            cf.content_types.add(ContentType.objects.get_for_model(m))

def by_drawio(model, node_id):
    return mine(model.objects.filter(_custom_field_data__drawio_id=node_id)).first()

def cfd_of(obj, node_id):
    return dict(obj._custom_field_data or {}, drawio_id=node_id, drawio_diagram=SCOPE)

def save(obj, created, fields):
    # set fields, save only if something differs; count what happened
    changed = created or any(getattr(obj, k) != v for k, v in fields.items())
    if DRY:
        note("created" if created else ("updated" if changed else "unchanged"))
        return
    for k, v in fields.items():
        setattr(obj, k, v)
    if changed:
        obj.validated_save()
    note("created" if created else ("updated" if changed else "unchanged"))

# ---- locations (from kind=location blocks in the drawing)
site_t, _ = LocationType.objects.get_or_create(name="Site",
                                               defaults={"nestable": True})
if not DRY:
    # a location type lists what may live there; without CircuitTermination
    # every circuit end was refused ("may not associate to locations of type")
    for m in (Device, CircuitTermination):
        site_t.content_types.add(ContentType.objects.get_for_model(m))
# a block inside a block (a PoP in the ESnet cloud, a server group in a
# site) is an Area under its Site: Nautobot refuses a Site with a parent
area_t = LocationType.objects.filter(name="Area").first()
if area_t is None and not DRY:
    area_t = LocationType.objects.create(name="Area", parent=site_t, nestable=True,
                                         description=MARK)
if not DRY:
    for m in (Device, CircuitTermination):
        area_t.content_types.add(ContentType.objects.get_for_model(m))
locmap = {}
for L in PAYLOAD.get("locations") or []:
    try:
        if L.get("parent") and L["parent"] not in locmap:
            raise ValueError("its enclosing block did not sync")
        parent = locmap.get(L.get("parent"))
        # adopt a hand-made location of the same name only if no drawing owns it
        obj = by_drawio(Location, L["node_id"]) or Location.objects.filter(
            name=L["name"], parent=parent).exclude(_custom_field_data__has_key="drawio_id").first()
        want_type = area_t if parent is not None else site_t
        if obj is not None and obj.location_type_id != want_type.pk and not DRY:
            # Nautobot refuses to change a location's type, and a block that
            # moves in or out of another one changes it: delete a top-level
            # block, add the same name inside another, and the drawing reuses
            # its shape id. Retire the old row under a key the drawing never
            # uses; the device pass moves what it held, the prune removes it.
            obj._custom_field_data = dict(obj._custom_field_data or {}, drawio_id="retired:%s" % (
                (obj._custom_field_data or {}).get("drawio_id") or obj.pk))
            obj.validated_save()
            OUT.setdefault("notes", []).append(
                "block %s changed between top-level and nested; its old row is replaced" % L["name"])
            obj = None
        created = obj is None
        if created:
            obj = Location(status=st)
        name = L["name"]
        if parent is None:
            # Nautobot requires root-level location names to be unique across
            # the whole database, so a second drawing with its own "Internet2"
            # cloud failed to sync and everything inside it cascaded. Each
            # drawing keeps its own name on the page; the row is suffixed.
            # Checked on every sync, not just the first: keyed by drawio_id,
            # the second sync would have renamed the row back and failed again.
            clash = Location.objects.filter(name=name, parent=None).exclude(
                pk=obj.pk).first() if not created else Location.objects.filter(
                name=name, parent=None).first()
            if clash is not None:
                name = "%s (%s)" % (L["name"], SCOPE)
                OUT.setdefault("notes", []).append(
                    "location %r is taken by another drawing; stored as %r" % (L["name"], name))
        save(obj, created, {"name": name, "parent": parent,
                            "location_type": area_t if parent is not None else site_t,
                            "physical_address": L.get("address") or "",
                            "description": (L.get("description") or "")[:200],
                            "_custom_field_data": cfd_of(obj, L["node_id"])})
        locmap[L["node_id"]] = obj
    except Exception as e:
        OUT["errors"].append("location %s: %s" % (L["name"], str(e)[:160]))
OUT["locations"] = len(locmap)

# ---- devices (kind=device)
role_cache, dt_cache = {}, {}
def role_for(name):
    name = name[:1].upper() + name[1:]
    if name not in role_cache:
        r, _ = Role.objects.get_or_create(name=name)
        if not DRY:
            r.content_types.add(ContentType.objects.get_for_model(Device))
        role_cache[name] = r
    return role_cache[name]

def dtype_for(mfr_name, model):
    key = (mfr_name, model)
    if key not in dt_cache:
        mfr, _ = Manufacturer.objects.get_or_create(name=mfr_name)
        dt_cache[key], _ = DeviceType.objects.get_or_create(manufacturer=mfr, model=model)
    return dt_cache[key]

# ---- tags: what the drawing marks a device with (badges, highlights)
from nautobot.extras.models import Tag
tag_cache = {}
def tag_for(name):
    if name not in tag_cache:
        t = Tag.objects.filter(name=name).first()
        if t is None:
            if DRY:
                note("created")
                return None
            t = Tag.objects.create(name=name, description=MARK)
            note("created")
        if not DRY:
            t.content_types.add(ContentType.objects.get_for_model(Device))
        tag_cache[name] = t
    return tag_cache[name]

def set_tags(dev, names):
    # only tags this pipeline made are taken away; a hand-added tag stays
    want = [t for t in (tag_for(n) for n in names) if t is not None]
    if DRY or dev.pk is None:
        return
    have = set(dev.tags.all())
    add = [t for t in want if t not in have]
    drop = [t for t in have if MARK in (t.description or "") and t not in want]
    if add:
        dev.tags.add(*add)
    if drop:
        dev.tags.remove(*drop)
    if add or drop:
        note("updated")

devmap = {}
for d in PAYLOAD.get("devices") or []:
    try:
        L = locmap.get(d["location"])
        if L is None:
            raise ValueError("block %s is not in the drawing" % d["location"])
        a = d.get("attrs") or {}
        role = role_for(d["role"])
        status = Status.objects.get(name=a.get("status", "Active"))
        fields = {
            "name": d["name"], "role": role, "location": L, "status": status,
            "device_type": dtype_for(a.get("manufacturer") or "Generic",
                                     a.get("model") or role.name),
            "platform": (Platform.objects.get_or_create(name=a["platform"])[0]
                         if a.get("platform") else None),
            "serial": a.get("serial", ""),
            "asset_tag": a.get("asset_tag") or None,
            # attributes Nautobot has no field for stay visible, not dropped
            "comments": "\\n".join("%s: %s" % kv for kv in sorted(a.items())
                                  if kv[0] not in PAYLOAD["device_fields"]),
        }
        obj = by_drawio(Device, d["node_id"])
        created = obj is None
        if created:
            obj = Device()
        fields["_custom_field_data"] = cfd_of(obj, d["node_id"])
        save(obj, created, fields)
        devmap[d["node_id"]] = obj
        set_tags(obj, d.get("tags") or [])
    except Exception as e:
        OUT["errors"].append("device %s: %s" % (d["name"], str(e)[:160]))

# ---- interfaces + cables (kind=link)
cable_st = Status.objects.get(name="Connected")
def iface(dev, name, itype):
    i = Interface.objects.filter(device=dev, name=name).first()
    if i is None:
        if DRY:
            note("created")
            return None
        i = Interface(device=dev, name=name)
        save(i, True, {"type": itype, "status": st,
                       "description": "managed-by=drawio-pipeline"})
    elif i.type != itype:
        save(i, False, {"type": itype})
    return i

def ends(cab):
    return {t.cable_end: (t.interface_id or t.circuit_termination_id)
            for t in CableToCableTermination.objects.filter(cable=cab)}

def cable(label, a, b):
    # one cable, re-terminated only if its ends moved
    cab = Cable.objects.filter(label=label).first()
    if DRY:
        note("updated" if cab else "created")
        return
    if cab and ends(cab) == {"A": a.pk, "B": b.pk}:
        note("unchanged")
        return
    if cab:
        cab.delete()
    for t in (a, b):
        # a port can hold one cable: free it from any cable we used to own
        old = getattr(t, "cable", None)
        if old is not None:
            old.delete()
            t.refresh_from_db()
    cab = Cable(label=label, status=cable_st)
    cab.validated_save()
    cab.add_termination(a, "A")
    cab.add_termination(b, "B")
    cab.save()
    note("created")

# ---- VLANs a link trunks, the VRF it belongs to, addresses on its ends
from nautobot.ipam.models import VLAN, VLANGroup, VRF, Prefix, IPAddress, Namespace
ns = Namespace.objects.get(name="Global")
link_group = None
def link_vlan(vid):
    global link_group
    if link_group is None:
        link_group = VLANGroup.objects.filter(name="%s links" % SCOPE.upper()).first()
        if link_group is None:
            if DRY:
                note("created")
                return None
            link_group = VLANGroup.objects.create(name="%s links" % SCOPE.upper(),
                                                  description=DMARK)
            note("created")
    v = VLAN.objects.filter(vid=vid, vlan_group=link_group).first()
    if v is None and not DRY:
        v = VLAN.objects.create(vid=vid, vlan_group=link_group, name="VLAN %d" % vid,
                                status=st, description=DMARK)
        note("created")
    return v

vrf_cache = {}
def vrf_for(name):
    if not name:
        return None
    if name not in vrf_cache:
        v = VRF.objects.filter(name=name, namespace=ns).first()
        if v is None and not DRY:
            v = VRF.objects.create(name=name, namespace=ns, description=MARK)
            note("created")
        vrf_cache[name] = v
    return vrf_cache[name]

def trunk(i, vlans, vrf):
    # make an interface carry exactly the drawn VLANs (tagged) and VRF
    if DRY or i is None:
        return
    want = [v for v in (link_vlan(x) for x in vlans) if v is not None]
    mode = "tagged" if want else None
    v = vrf_for(vrf)
    changed = False
    if v is not None and not v.devices.filter(pk=i.device_id).exists():
        # NOTE: Nautobot 3 refuses a VRF on an interface ("VRF must be
        # assigned to same Device") until the VRF is assigned to the device
        v.add_device(i.device)
        note("updated")
    if (i.mode or None) != mode or (i.vrf_id != (v.pk if v else None)):
        i.mode = mode or ""
        i.vrf = v
        if not want:
            i.tagged_vlans.clear()
        i.validated_save()
        changed = True
    if want and set(i.tagged_vlans.all()) != set(want):
        i.tagged_vlans.set(want)
        changed = True
    if changed:
        note("updated")

def subif(parent, vid, vrf_name):
    # a VRF per VLAN: one virtual sub-interface "<port>.<vid>" in that VRF,
    # carrying that VLAN. Nautobot holds one VRF per interface, so the
    # physical port cannot do it.
    name = "%s.%d" % (parent.name, vid)
    want_ifaces.add((parent.device_id, name))
    vlan, v = link_vlan(vid), vrf_for(vrf_name)
    if DRY:
        return
    if v is not None and not v.devices.filter(pk=parent.device_id).exists():
        v.add_device(parent.device)
        note("updated")
    s = Interface.objects.filter(device=parent.device, name=name).first()
    created = s is None
    if created:
        s = Interface(device=parent.device, name=name)
    save(s, created, {"type": "virtual", "status": st, "parent_interface": parent,
                      "mode": "access", "untagged_vlan": vlan, "vrf": v,
                      "description": "managed-by=drawio-pipeline"})

want_ips, want_parents = set(), set()
def address(i, cidr):
    # put one address on an interface. Nautobot wants a parent prefix for
    # every address; the drawing's /len decides it (derived, marked so)
    import ipaddress as _ip
    net = _ip.ip_interface(cidr)
    want_ips.add(str(net))
    want_parents.add(str(net.network))
    if DRY or i is None:
        return
    if not Prefix.objects.filter(namespace=ns, network=str(net.network.network_address),
                                 prefix_length=net.network.prefixlen).exists() and \
            not Prefix.objects.net_contains_or_equals(str(net.network)).filter(namespace=ns).exists():
        Prefix.objects.create(prefix=str(net.network), namespace=ns, status=st, type="network",
                              description="derived from %s %s" % (cidr, DMARK))
        note("created")
    ip = IPAddress.objects.filter(host=str(net.ip), mask_length=net.network.prefixlen,
                                  parent__namespace=ns).first()
    if ip is not None and not ours(ip.description):
        # the same address in two drawings is two different facts; taking the
        # existing row would move another scope's IP onto this interface
        OUT.setdefault("notes", []).append(
            "IP %s belongs to another drawing or was made by hand; left as is" % cidr)
        return
    if ip is None:
        ip = IPAddress(address=str(net), namespace=ns, status=st, description=DMARK)
        ip.validated_save()
        note("created")
    if not i.ip_addresses.filter(pk=ip.pk).exists():
        i.add_ip_addresses(ip)
        note("updated")

want_cables, want_ifaces = set(), set()
for d in PAYLOAD.get("devices") or []:
    dev = devmap.get(d["node_id"])
    if dev is None:
        continue
    for p in d.get("ports") or []:
        want_ifaces.add((dev.pk, p["name"]))
        try:
            i = iface(dev, p["name"], p["type"])
            if p.get("ip"):
                address(i, p["ip"])
        except Exception as e:
            OUT["errors"].append("port %s:%s: %s" % (d["name"], p["name"], str(e)[:120]))
for l in PAYLOAD.get("links") or []:
    da, db = devmap.get(l["a"]), devmap.get(l["b"])
    if da is None or db is None:
        OUT["errors"].append("link %s: an end device was not synced" % l["link_id"])
        continue
    for c in l["cables"]:
        want_cables.add(CAB + c["label"])
        want_ifaces.update({(da.pk, c["a_iface"]), (db.pk, c["b_iface"])})
        try:
            ia, ib = iface(da, c["a_iface"], l["type"]), iface(db, c["b_iface"], l["type"])
            if ia is not None and ib is not None:
                cable(CAB + c["label"], ia, ib)
            elif DRY:
                note("created")
            for i in (ia, ib):
                trunk(i, l.get("vlans") or [], l.get("vrf"))
                if i is not None:
                    for vid, vn in sorted((l.get("vlan_vrfs") or {}).items(), key=lambda kv: int(kv[0])):
                        subif(i, int(vid), vn)
            if c.get("a_ip"):
                address(ia, c["a_ip"])
            if c.get("b_ip"):
                address(ib, c["b_ip"])
        except Exception as e:
            OUT["errors"].append("cable %s: %s" % (CAB + c["label"], str(e)[:160]))

# ---- prefixes a drawing announces (its callout boxes)
want_prefixes = set()
for box in PAYLOAD.get("prefixes") or []:
    v = vrf_for(box.get("vrf"))
    for pfx in box["prefixes"]:
        want_prefixes.add(pfx)
        try:
            import ipaddress as _ip
            net = _ip.ip_network(pfx)
            p = Prefix.objects.filter(namespace=ns, network=str(net.network_address),
                                      prefix_length=net.prefixlen).first()
            desc = ("%s %s" % (box.get("title") or "", DMARK)).strip()[:200]
            if p is None:
                if DRY:
                    note("created")
                    continue
                p = Prefix(prefix=pfx, namespace=ns, status=st, type="network", description=desc)
                p.validated_save()
                note("created")
            elif not ours(p.description):
                # someone else's row: a hand-made prefix, or another drawing's.
                # Checking only MARK, cloudramp relabelled campus-dmz's
                # 2001:db8:100::/48 as its own and left it in that drawing's VRF.
                whose = "another drawing" if MARK in (p.description or "") else "not managed"
                OUT.setdefault("notes", []).append(
                    "prefix %s belongs to %s; left as is" % (pfx, whose))
                continue
            elif p.description != desc and not DRY:
                p.description = desc
                p.validated_save()
                note("updated")
            if v is not None and not DRY and not p.vrfs.filter(pk=v.pk).exists():
                v.add_prefix(p) if hasattr(v, "add_prefix") else p.vrfs.add(v)
                note("updated")
        except Exception as e:
            OUT["errors"].append("prefix %s: %s" % (pfx, str(e)[:160]))

# ---- circuits
for c in PAYLOAD["circuits"]:
    try:
        # Nautobot requires a provider. The drawing does not carry one for any
        # circuit, so using a null fails the not-null constraint and using a
        # real provider would be an invention. Create an explicit sentinel
        # provider so "unknown" is visible in the UI rather than guessed, and
        # record it in the description so consumers can filter it out.
        pname = c.get("provider") or "UNKNOWN (not in drawing)"
        body = dict(
            cid=c["cid"],
            circuit_type=ctype,
            status=st,
            provider=provider(pname),
        )
        desc = []
        if c.get("capacity"):
            src = c["_src"].get("capacity", "unknown")
            desc.append("capacity=%s[%s]" % (c["capacity"], src))
        if not c.get("provider"):
            desc.append("provider=unknown")
        if c.get("subranges"):
            desc.append("vlans=" + ";".join(
                "%s:%s" % (s["sub"], s["vlans"]) for s in c["subranges"]))
        elif c.get("vlans"):
            desc.append("vlans=" + c["vlans"].replace(" ", ""))
        if c.get("vrf"):
            desc.append("vrf=" + c["vrf"])
        if c.get("cid_source") == "derived":
            desc.append("cid=placeholder")
        # ownership marker: the pruner must never delete a row it did not
        # create. Without this, deleting a circuit from the drawing removed
        # hand-made Nautobot rows that merely shared the WCnn naming shape.
        desc.append(DMARK)
        body["description"] = " ".join(desc)[:220]

        if DRY:
            exists = Circuit.objects.filter(cid=c["cid"]).exists()
            note("updated" if exists else "created")
            continue
        # save() writes only a field that differs. update_or_create saved
        # every circuit on every sync and counted it "updated", so a no-op
        # run reported changes (and filled Nautobot's change log)
        obj = Circuit.objects.filter(cid=c["cid"]).first()
        created = obj is None
        if created:
            obj = Circuit(cid=c["cid"])
        save(obj, created, {k: v for k, v in body.items() if k != "cid"})
    except Exception as e:
        OUT["errors"].append("%s: %s" % (c["cid"], str(e)[:120]))
        note("skipped")

# ---- circuit terminations (single-hop circuits between drawn blocks/devices)
for c in PAYLOAD["circuits"]:
    if not c.get("ends") or DRY:
        continue
    try:
        circ = Circuit.objects.get(cid=c["cid"])
        for side, end in zip("AZ", c["ends"]):
            dev = devmap.get(end["node_id"])
            L = dev.location if dev else locmap.get(end["node_id"])
            t = CircuitTermination.objects.filter(circuit=circ, term_side=side).first()
            created = t is None
            if created:
                t = CircuitTermination(circuit=circ, term_side=side)
            save(t, created, {"location": L})
            if dev is not None:
                # a circuit that ends on a device is cabled to a port on it
                want_cables.add("%s%s term%s" % (CAB, c["cid"], side))
                want_ifaces.add((dev.pk, c["cid"].lower()))
                i = iface(dev, c["cid"].lower(), PAYLOAD["iface_type"].get(c.get("capacity"), "other"))
                cable("%s%s term%s" % (CAB, c["cid"], side), i, t)
            elif t.cable_id if hasattr(t, "cable_id") else getattr(t, "cable", None):
                t.cable.delete()
    except Exception as e:
        OUT["errors"].append("%s terminations: %s" % (c["cid"], str(e)[:160]))

# ---- VLANs as first-class objects
# one group per circuit: drawio encodes a sub-range as a span, and Nautobot
# needs one row per VLAN id to be queryable
def vids(spec):
    # '3000-3010' (a poster sub-range) or '2018,2000' (a list the editor
    # validated); None for anything else, which is reported, not guessed
    out = []
    for part in re.split(r"\\s*,\\s*", str(spec or "").strip()):
        m = re.fullmatch(r"([0-9]+)(?:-([0-9]+))?", part)
        if not m:
            return None
        out += range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1)
    return sorted(set(out))

def gname_of(cid):
    return ("SC26 %s" if LEGACY else SCOPE.upper() + " %s") % cid

vgroup_cache = {}
created_vlans = 0
for c in PAYLOAD["circuits"]:
    for sr in (c.get("subranges") or []):
        spec = sr.get("vlans") or ""
        ids = vids(spec)
        if ids is None:
            OUT["errors"].append("%s: unreadable VLANs %r" % (sr.get("sub"), spec))
            continue
        if len(ids) > 201:      # sanity: refuse absurd spans from a bad parse
            OUT.setdefault("errors", []).append(
                "%s: refusing span %s (%d ids)" % (sr.get("sub"), spec, len(ids)))
            continue
        gname = gname_of(c["cid"])
        if gname not in vgroup_cache:
            g, _ = VLANGroup.objects.get_or_create(name=gname)
            vgroup_cache[gname] = g
        for vid in ids:
            if DRY:
                note("updated" if VLAN.objects.filter(vid=vid, vlan_group=vgroup_cache[gname]).exists() else "created")
                continue
            try:
                VLAN.objects.update_or_create(
                    vid=vid, vlan_group=vgroup_cache[gname],
                    defaults={"name": "%s %s" % (sr.get("sub"), vid), "status": st})
                created_vlans += 1
            except Exception as e:
                OUT["errors"].append("vlan %d/%s: %s" % (vid, gname, str(e)[:80]))
OUT["vlans_written"] = created_vlans

# ---- prune VLANs that no longer appear in the drawing
# A materialized view that only ever adds is not a view: remove a VLAN from the
# poster and the row would linger forever, so the DB and the source diverge
# silently. Prune per group, and report what went, because deleting rows is
# destructive and must be visible in the run output.
pruned_vlans = 0
if not DRY:
    wanted = {}
    for c in PAYLOAD["circuits"]:
        gname = gname_of(c["cid"])
        ids = set()
        for sr in (c.get("subranges") or []):
            got = vids(sr.get("vlans") or "")
            if got is None or len(got) > 201:
                continue
            ids.update(got)
        wanted[gname] = ids
    for gname, ids in wanted.items():
        g = VLANGroup.objects.filter(name=gname).first()
        if not g:
            continue
        stale = VLAN.objects.filter(vlan_group=g).exclude(vid__in=ids)
        n = stale.count()
        if n:
            stale.delete()
            pruned_vlans += n
OUT["vlans_pruned"] = pruned_vlans

# ---- prune circuits and cables that no longer appear in the drawing
# Same reasoning as the VLAN prune: the drawing is the source, so a circuit
# deleted from the poster must leave the database or the two diverge. Scoped to
# objects this pipeline owns -- only cids present in the model's WCnn shape and
# only cables labelled 'WCnn hopN' -- so nothing hand-made in Nautobot is
# touched.
pruned_circuits = pruned_cables = 0
if not DRY:
    want_cids = {c["cid"] for c in PAYLOAD["circuits"]}
    want_hops = {"%s hop%d" % (c["cid"], i)
                 for c in PAYLOAD["circuits"] if not c.get("ends")
                 for i in range(len(c.get("hops") or []))}
    # cable labels are already a precise ownership signal ('WCnn hopN' is a
    # pattern this pipeline defines and nothing else produces), so no extra
    # marker is needed here
    # hop cables are the SC26 poster's; another drawing has none and must
    # not read that as "all of them are stale"
    stale_cables = [cab for cab in Cable.objects.filter(label__contains=" hop")
                    if re.fullmatch(r"WC[0-9]{2} hop[0-9]+", cab.label or "")
                    and cab.label not in want_hops] if LEGACY else []
    for cab in stale_cables:
        cab.delete()
        pruned_cables += 1
    # only our own rows: never prune something a human made
    managed = [c for c in Circuit.objects.filter(description__contains=MARK)
               if ours(c.description)]
    stale_circuits = [c for c in managed if c.cid not in want_cids]
    total_managed = len(managed)
    if (stale_circuits and total_managed
            and len(stale_circuits) > max(3, total_managed * 0.1)
            and not PAYLOAD.get("allow_bulk_prune")):
        # Syncing a 3-circuit demo against a 52-circuit database would delete
        # 49 real rows. That is the tool working as designed and the design
        # being dangerous, so bulk deletion must be asked for explicitly.
        OUT["errors"].append(
            "refusing to prune %d of %d managed circuits; pass "
            "--allow-bulk-prune if this is intended"
            % (len(stale_circuits), total_managed))
        stale_circuits = []
    for c in stale_circuits:
        c.delete()
        pruned_circuits += 1
OUT["circuits_pruned"] = pruned_circuits
OUT["cables_pruned"] = pruned_cables

# ---- devices + cables from hops
def dev_for(node_id):
    d = Device.objects.filter(serial=node_id).first()
    if d:
        return d
    if DRY:
        return None
    return Device.objects.create(
        name=node_id[:60], serial=node_id, device_type=dt,
        role=(role_r if node_id.endswith("-cr6") else role_e),
        location=loc, status=st)

def iface_for(dev, idx, cid=""):
    # interface name must be unique per circuit: several circuits terminate on
    # the same device (e.g. star-cr6), and reusing eth1 made each new cable
    # collide with the previous one.
    tag = (cid or "").replace("WC", "wc")
    name = ("%s-eth%d" % (tag, idx + 1)) if tag else ("eth%d" % (idx + 1))
    i, _ = Interface.objects.get_or_create(
        device=dev, name=name,
        defaults={"type": "1000base-t", "status": st})
    return i

from nautobot.dcim.models.cables import CableToCableTermination

# purge cables whose hop index is out of range for their circuit -- the
# symptom of the global-index bug, which left WCnn hop1..hopN lying around
import re as _re
valid = {"%s hop%d" % (c["cid"], i)
         for c in PAYLOAD["circuits"] if not c.get("ends")
         for i in range(len(c.get("hops") or []))}
stale = [cab for cab in Cable.objects.filter(label__contains=" hop")
         if cab.label not in valid and _re.fullmatch(r"WC[0-9]{2} hop[0-9]+", cab.label or "")] \
    if LEGACY and not DRY else []
for cab in stale:
    cab.delete()
if stale:
    OUT["purged"] = len(stale)
for c in PAYLOAD["circuits"]:
    if c.get("ends"):
        continue
    if not LEGACY:
        # a circuit the editor draws has two ends; multi-hop circuits are a
        # poster construct with no scope-aware cable labels
        OUT["errors"].append("%s: multi-hop circuits are only supported on the SC26 poster"
                             % c["cid"])
        continue
    # per-circuit index: a global enumerate() made labels advance every run
    # (WC01 hop1, then hop2...) so re-runs created new cables instead of
    # converging on the same one.
    for idx, (a, b) in enumerate(c.get("hops") or []):
        label = "%s hop%d" % (c["cid"], idx)
        try:
            if DRY:
                note("updated" if Cable.objects.filter(label=label).exists() else "created")
                continue
            da, db = dev_for(a), dev_for(b)
            if not da or not db:
                note("skipped"); continue
            cab = Cable.objects.filter(label=label).first()
            if cab is None:
                cab = Cable.objects.create(label=label, status=st)
                created_cable = True
            else:
                created_cable = False
            ia, ib = iface_for(da, idx, c["cid"]), iface_for(db, idx, c["cid"])

            # Detach any existing terminations before re-adding. The concrete
            # join model is CableToCableTermination -- `CableTermination` is an
            # abstract base with no manager (that cost an hour earlier).
            existing = {t.interface_id for t in
                        CableToCableTermination.objects.filter(cable=cab)
                        .select_related("interface")} if False else set()
            CableToCableTermination.objects.filter(cable=cab).delete()
            # add_termination is the ONLY path that rebuilds cable_paths, so
            # Interface.connected_endpoint becomes non-null
            cab.add_termination(ia, "A")
            cab.add_termination(ib, "B")
            cab.save()
            note("created" if created_cable else "cables_reterminated")
        except Exception as e:
            OUT["errors"].append("%s: %s" % (label, str(e)[:120]))
            note("skipped")

# ---- prune what the drawing no longer has: link cables, ports, devices
# Scoped to rows this pipeline owns: cables labelled 'link-N/i' or 'WCnn termX',
# interfaces it created, and devices carrying a drawio_id.
CABLE_RE = r"^%s(link-[0-9]+/[0-9]+|[A-Za-z][A-Za-z0-9_.-]* term[AZ])$" % re.escape(CAB)
def guarded(what, stale, total):
    # deleting more than 10% of a kind of managed row needs saying so
    if len(stale) > max(3, total * 0.1) and not PAYLOAD.get("allow_bulk_prune"):
        OUT["errors"].append("refusing to delete %d of %d drawing-owned %s; pass "
                             "--allow-bulk-prune if this is intended" % (len(stale), total, what))
        return []
    return stale

pruned = {"devices": 0, "cables": 0, "interfaces": 0, "locations": 0,
          "prefixes": 0, "ips": 0, "vlans": 0}
if not DRY and not OUT["errors"]:
    for cab in Cable.objects.filter(label__regex=CABLE_RE):
        if cab.label not in want_cables:
            cab.delete()
            pruned["cables"] += 1
    owned = mine(Device.objects.all())
    stale = [d for d in owned if d._custom_field_data.get("drawio_id") not in devmap]
    for d in guarded("devices", stale, owned.count()):
        # NOTE: one cleanup run died here with KeyError('cable') inside
        # Nautobot and printed no RESULT at all; report it and carry on
        try:
            d.delete()
            pruned["devices"] += 1
        except Exception as e:
            OUT["errors"].append("could not remove device %s: %s: %s"
                                 % (d.name, type(e).__name__, str(e)[:120]))
    # NOTE: this once ran over every managed interface in Nautobot, so the
    # first sync of a second drawing deleted 82 SC26 ports. Only interfaces
    # on this drawing's devices are candidates.
    for i in Interface.objects.filter(description="managed-by=drawio-pipeline",
                                      device__in=list(mine(Device.objects.all()))):
        if (i.device_id, i.name) not in want_ifaces:
            i.delete()
            pruned["interfaces"] += 1
    if not LEGACY or locmap:
        # children before parents; a location still holding someone else's
        # rows is reported, not forced
        owned_l = list(mine(Location.objects.all()))
        stale_l = [L for L in owned_l if L._custom_field_data.get("drawio_id") not in locmap]
        for L in sorted(guarded("locations", stale_l, len(owned_l)),
                        key=lambda L: -len(L.ancestors()) if hasattr(L, "ancestors") else 0):
            # a location still holding devices is not an error: the device
            # prune may have been refused by the bulk gate, and a raw
            # "protected foreign keys" traceback failed the whole run
            left = Device.objects.filter(location=L).count()
            if left:
                OUT.setdefault("notes", []).append(
                    "block %s still holds %d device(s); not removed" % (L.name, left))
                continue
            try:
                L.delete()
                pruned["locations"] += 1
            except Exception as e:
                OUT.setdefault("notes", []).append(
                    "could not remove block %s: %s" % (L.name, str(e)[:120]))
    for ip in IPAddress.objects.filter(description__contains=MARK):
        if ours(ip.description) and "%s/%d" % (ip.host, ip.mask_length) not in want_ips:
            ip.delete()
            pruned["ips"] += 1
    # prefixes: callouts and the parents derived for drawn addresses, after
    # the addresses themselves are gone
    keep = want_prefixes | want_parents
    owned_p = [p for p in Prefix.objects.filter(namespace=ns, description__contains=MARK)
               if ours(p.description)]
    stale_p = [p for p in owned_p if "%s/%d" % (p.network, p.prefix_length) not in keep]
    for p in guarded("prefixes", stale_p, len(owned_p)):
        try:
            p.delete()
            pruned["prefixes"] += 1
        except Exception as e:
            OUT["errors"].append("could not remove prefix %s: %s" % (p, str(e)[:120]))
    if link_group is None:
        link_group = VLANGroup.objects.filter(name="%s links" % SCOPE.upper()).first()
    if link_group is not None:
        want_v = {v for l in PAYLOAD.get("links") or [] for v in l.get("vlans") or []}
        stale_v = VLAN.objects.filter(vlan_group=link_group).exclude(vid__in=want_v)
        pruned["vlans"] = stale_v.count()
        stale_v.delete()
OUT["pruned"] = pruned

# ---- read back what Nautobot now holds, for the PR comment
def end_name(t):
    if t.interface_id:
        return "%s:%s" % (t.interface.device.name, t.interface.name)
    if t.circuit_termination_id:
        ct = t.circuit_termination
        return "%s/%s" % (ct.circuit.cid, ct.term_side)
    return "?"
def cable_state(c):
    # the snapshot picture needs a cable's speed, VLANs and VRF, read from its
    # first interface end: what Nautobot holds, not what the drawing says
    ts = list(CableToCableTermination.objects.filter(cable=c).select_related(
        "interface__device", "interface__vrf", "circuit_termination__circuit"))
    d = {"label": c.label, **{t.cable_end: end_name(t) for t in ts}}
    i = next((t.interface for t in ts if t.interface_id), None)
    if i is not None:
        d.update(type=i.type, vrf=i.vrf.name if i.vrf_id else None,
                 vlans=sorted(v.vid for v in i.tagged_vlans.all()))
    return d
def ips_of(dev):
    return sorted("%s %s/%d" % (i.name, a.host, a.mask_length)
                  for i in dev.interfaces.all() for a in i.ip_addresses.all())

my_locs = mine(Location.objects.all()).select_related("parent").order_by("name")
OUT["state"] = {
    "scope": SCOPE,
    "locations": [{"name": L.name, "parent": L.parent.name if L.parent_id else None,
                   "address": L.physical_address, "description": L.description}
                  for L in my_locs],
    "devices": [{"name": d.name, "role": d.role.name, "location": d.location.name,
                 "type": "%s %s" % (d.device_type.manufacturer.name, d.device_type.model),
                 "ports": d.interfaces.count(),
                 "tags": sorted(t.name for t in d.tags.all()),
                 "ips": ips_of(d),
                 "vlans": sorted({v.vid for i in d.interfaces.all() for v in i.tagged_vlans.all()}),
                 "vrfs": sorted({i.vrf.name for i in d.interfaces.all() if i.vrf_id})}
                for d in mine(Device.objects.all())
                .select_related("role", "location", "device_type__manufacturer").order_by("name")],
    "cables": sorted([cable_state(c) for c in Cable.objects.filter(label__regex=CABLE_RE)],
                     key=lambda x: x["label"]),
    "circuits": [{"cid": c.cid, "provider": c.provider.name,
                  "capacity": (re.search(r"capacity=([0-9.]+[MGT])", c.description or "") or [None, None])[1],
                  "ends": {t.term_side: t.location.name if t.location else None
                           for t in c.circuit_terminations.all()}}
                 for c in Circuit.objects.filter(description__contains=MARK).order_by("cid")
                 if ours(c.description)],
    "prefixes": [{"prefix": "%s/%d" % (p.network, p.prefix_length),
                  "vrfs": sorted(v.name for v in p.vrfs.all()),
                  "description": p.description}
                 for p in Prefix.objects.filter(namespace=ns, description__contains=MARK)
                 .order_by("ip_version", "network") if ours(p.description)],
    "vlans": [{"vid": v.vid, "group": v.vlan_group.name if v.vlan_group_id else None}
              for v in VLAN.objects.filter(vlan_group__name="%s links" % SCOPE.upper()).order_by("vid")],
}

print("RESULT=" + json.dumps(OUT))
"""


def nautobot_pod():
    out = subprocess.run(
        ["kubectl", "get", "pods", "-n", "mfsada",
         "-l", "app.kubernetes.io/component=nautobot-default",
         "-o", "jsonpath={range .items[*]}{.metadata.name} {.status.conditions[?(@.type==\"Ready\")].status}{\"\\n\"}{end}"],
        capture_output=True, text=True)
    for line in out.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "True":
            return parts[0]
    return None


def apply_remote(payload, expect_noop=False, result_path=None):
    pod = nautobot_pod()
    if not pod:
        print("no Ready nautobot-server pod in ns mfsada", file=sys.stderr)
        return 2

    # write payload + script into the pod, then run it. NOTE: the paths are
    # per run. With one fixed payload path, a PR-validation sync of one
    # drawing overwrote a /draw run's payload mid-flight, and the /draw run
    # then synced (and tried to prune) the wrong drawing.
    import tempfile
    import uuid
    tag = uuid.uuid4().hex[:12]
    remote_payload, remote_script = "/tmp/_sync_%s.json" % tag, "/tmp/_sync_%s.py" % tag
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "payload.json").write_text(json.dumps(payload))
    (d / "sync.py").write_text(REMOTE_TEMPLATE)
    for src, dst in ((d / "payload.json", remote_payload),
                     (d / "sync.py", remote_script)):
        r = subprocess.run(["kubectl", "cp", str(src), "mfsada/%s:%s" % (pod, dst)],
                           capture_output=True, text=True)
        if r.returncode:
            print("copy failed -> %s\n%s" % (dst, r.stderr[-600:]), file=sys.stderr)
            return 2
    r = subprocess.run(
        ["kubectl", "exec", "-n", "mfsada", pod, "--",
         "sh", "-c", "cd /opt/nautobot && SYNC_PAYLOAD=%s PYTHONPATH=/opt/nautobot python %s; "
                     "rc=$?; rm -f %s %s; exit $rc"
         % (remote_payload, remote_script, remote_payload, remote_script)],
        capture_output=True, text=True, timeout=900)

    m = re.search(r"RESULT=(\{.*\})", r.stdout)
    if not m:
        print("sync produced no result\n--- stdout ---\n%s\n--- stderr ---\n%s"
              % (r.stdout[-2000:], r.stderr[-2000:]), file=sys.stderr)
        return 1
    result = json.loads(m.group(1))
    if result_path:
        pathlib.Path(result_path).write_text(json.dumps(result, indent=2))
    # the read-back is for --result and the PR comment, not the log
    print(json.dumps({k: v for k, v in result.items() if k != "state"}, indent=2))
    if result["errors"]:
        return 1
    # "updated" counts too: every circuit was rewritten and reported updated on
    # each run for weeks while this checked only "created"
    if expect_noop and (result.get("created") or result.get("updated")):
        print("EXPECTED a no-op re-run but %d object(s) were created and %d updated -- "
              "not idempotent" % (result.get("created", 0), result.get("updated", 0)),
              file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--drawio", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--expect-noop", action="store_true")
    ap.add_argument("--allow-bulk-prune", action="store_true",
                    help="permit pruning more than 10%% of managed rows. "
                         "Without this, syncing a small test drawing against a "
                         "populated database deletes real data.")
    ap.add_argument("--skip-cluster", action="store_true",
                    help="extract and report only; do not contact Kubernetes")
    ap.add_argument("--json", help="write extracted model here")
    ap.add_argument("--result", help="write the apply result, including what "
                                     "Nautobot holds afterwards, here")
    ap.add_argument("--scope", help="which drawing's rows to write and prune; "
                                    "default: the drawing's <diagram name>")
    a = ap.parse_args(argv)

    if not (a.dry_run or a.apply):
        ap.error("choose --dry-run or --apply")

    extracted = extract(a.drawio)
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps(extracted, indent=2))

    n = len(extracted["circuits"])
    hops = sum(len(c["hops"]) for c in extracted["circuits"].values())
    with_cap = sum(1 for c in extracted["circuits"].values() if c["capacity"])
    with_prov = sum(1 for c in extracted["circuits"].values() if c["provider"])
    print("extracted %d circuits, %d hops, %d locations, %d devices, %d links (%d cables)"
          % (n, hops, len(extracted["locations"]), len(extracted["devices"]),
             len(extracted["links"]), sum(len(l["cables"]) for l in extracted["links"])))
    print("  capacity known: %d/%d | provider known: %d/%d | untagged edges: %d"
          % (with_cap, n, with_prov, n, extracted["untagged_edges"]))
    loops = {k: v["_src"]["self_loops"] for k, v in extracted["circuits"].items()
             if v["_src"].get("self_loops")}
    if loops:
        print("  ! self-loop edges ignored: %s" % loops)
    if extracted.get("dropped_ids"):
        print("  dropped (in text but not on the graph): %s"
              % ", ".join(extracted["dropped_ids"]))
    scope = a.scope or extracted["scope"]
    print("  scope: %s | prefixes: %d | tagged devices: %d | notes (drawing only): %d"
          % (scope, sum(len(p["prefixes"]) for p in extracted["prefixes"]),
             sum(1 for d in extracted["devices"] if d["tags"]), extracted["notes"]))
    if scope is not None and not SAFE_SCOPE.match(scope):
        ap.error("bad --scope %r" % scope)

    if a.skip_cluster:
        print("  skipped cluster (--skip-cluster)")
        return 0
    if scope is None:
        # writing without a scope would let this drawing prune another's rows
        print("no scope: the drawing's <diagram name> is not a usable scope; pass --scope",
              file=sys.stderr)
        return 2

    payload = {
        "circuits": list(extracted["circuits"].values()),
        "hosts": extracted["hosts"],
        "locations": extracted["locations"],
        "devices": extracted["devices"],
        "links": extracted["links"],
        "prefixes": extracted["prefixes"],
        "scope": scope,
        "legacy_scope": LEGACY_SCOPE,
        "device_fields": sorted(DEVICE_FIELDS),
        "iface_type": IFACE_TYPE,
        "dry_run": bool(a.dry_run),
        "allow_bulk_prune": bool(a.allow_bulk_prune),
    }
    return apply_remote(payload, expect_noop=a.expect_noop, result_path=a.result)


if __name__ == "__main__":
    sys.exit(main())
