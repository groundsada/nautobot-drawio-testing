# Instructions for Claude when working in this repo

This repo is a **drawio -> Nautobot pipeline**. Read this before editing.

## What the pipeline is

```
diagrams/*.drawio      (sc26, mit-t2, ...: the SOURCE, one scope each)
        |
        |  tools/tag_drawio.py       wraps shapes in <object> metadata
        |  tools/sync_nautobot.py    extracts a model, writes to Nautobot
        v
Nautobot               (a MATERIALIZED VIEW, never the source)
```

**The drawing is authoritative.** Nautobot is downstream. Never hand-edit
Nautobot to "fix" something — fix the diagram, or the next sync will revert it.

## Non-negotiable invariants

1. **Tagging must be lossless.** `tag_drawio.py check` compares every style,
   geometry, and topology attribute between input and output. If it reports a
   difference, the change is wrong, even if the diagram still renders.
2. **`sync` must be idempotent.** A second run must report `created: 0` and
   `updated: 0`. CI enforces this with `--expect-noop`. It used to check only
   "created", and every circuit was rewritten (and counted updated) on every run.
3. **Never invent a value.** If the drawing does not say a provider or a
   capacity, the answer is `None` or a sentinel, never a plausible guess. A
   fabricated `2400G` shipped once and survived several reviews because nothing
   marked it as invented.
4. **Destructive operations need a gate.** Pruning more than 10% of managed
   rows requires `--allow-bulk-prune`. A demo sync once deleted 49 of 52 real
   circuits. A prune the gate refuses must not break the ones after it: a
   block still holding devices is reported and kept, not force-deleted.
   From a PR, `/draw --prune <change>` is the operator saying yes for that
   one comment: without it, removing a building committed the drawing and
   left Nautobot behind with no way through.
5. **A drawing only touches its own scope.** The scope is the drawing's
   `<diagram name>`; rows carry it in custom field `drawio_diagram` (cables:
   label prefix `mit-t2:`; circuits/prefixes/IPs: `diagram=<scope>` in the
   description). SC26 predates this: its rows are the unscoped ones. Every
   query that prunes must go through `mine()` / `ours()`. The first MIT sync
   deleted 82 SC26 ports because the interface prune was global. A row that
   exists but is another drawing's is LEFT ALONE and reported, never adopted:
   a second drawing announcing `2001:db8:100::/48` relabelled the first
   drawing's prefix as its own. Nautobot makes root-level location names
   unique database-wide, so a second drawing's block of the same name is
   stored as `Internet2 (rewan)` and the clash is reported; the drawing
   keeps its own name.

## How to add a new kind of thing (host, circuit, sub-range)

1. Add a sibling shape in the drawing with `<object kind="...">`.
2. Add extraction in `sync_nautobot.py:extract()`.
3. Add remote creation in `REMOTE_TEMPLATE`.
4. Add a test in `tools/test_pipeline.py`, then **mutation-test it**: break the
   code deliberately and confirm the test fails. A test that cannot fail is
   worse than no test.

## The /draw agent (drawing and Nautobot in one run)

`/draw <change>` on a PR runs `.github/workflows/agent-edit.yml`
(`/draw [mit-t2] <change>` picks a drawing, creating it blank if new; else the
one drawing the PR changes; else sc26). Runs queue in comment order (no
`concurrency:` group: it silently cancelled the middle of three comments):
model plan (`tools/llm_edit.py`, ops in `tools/llm_edit_prompt.md`) ->
validated apply to the drawing -> tests, lossless check, drawio-skill lint
(`tools/vendor/drawio_skill/validate.py`) -> render -> commit -> sync the
COMMITTED drawing to Nautobot -> second sync must be a no-op -> snapshot
Nautobot -> reply with the drawing's render, the Nautobot snapshot beside it,
and a table counting both apart.

- **The snapshot is the second source of truth, drawn.** `tools/nautobot_snapshot.py`
  redraws `--result`'s `state` (read from Nautobot's database AFTER the write,
  never from the drawing) with the same renderer and look as the drawing, so
  the two pictures compare by eye. `--model` adds a table counting blocks,
  devices, cables, circuits, prefixes, VLANs and tags on each side; a device
  on one and not the other is named. Only the SVG is committed, to
  `diagrams/rendered/<name>.nautobot.svg`: a snapshot `.drawio` under
  `diagrams/` would be synced back into Nautobot. A failed snapshot never
  fails the edit (`continue-on-error`); `/apply` posts the table per drawing.
  Circuits it cannot place (no ends or no speed in Nautobot) are listed, not
  drawn. `nautobot_view.py`'s Mermaid graph stays, in a collapsed section.

- The model never writes XML or styles. New capabilities are new ops in the
  `Edit` class, each validating its references, plus a line in the prompt.
- Each op applies on its own: a failing op is rolled back (tree snapshot)
  and reported as `! not applied`, the rest still lands. A plan with no
  edits but a reason ("there is no database server") exits 3: the run stays
  green and the reply is "Nothing to do", not a red "Edit not applied". A plan where
  nothing applies writes nothing. Big requests run in stages (`"done":
  false`, up to 6), each planned against the drawing the last one left.
- A new real overlap (device on device, block on block, panel on block, or
  anything on the title or legend) fails the edit: `llm_edit.overlaps()`.
  The vendored lint's overlap count is noise: it counts every device in its
  own block.
- Layout keeps a page shape: new top-level blocks fill a row `PAGE_W` wide
  and then wrap, a block's own rows wrap too, the legend drops below all the
  blocks at once, no line crosses the title band, and a new line's label
  slides along it until it clears the other labels.
- Capacity is any real speed in `SPEEDS` (1G, 40G, 200G, ...), drawn like
  the tier below it. Refusing them made the model "correct" a 1G circuit to
  10G and a 200G link to two 100G ones -- inventing the value it was told.
- A circuit with no id given is named from its two ends and marked
  `cid=placeholder` in Nautobot, instead of the model making an id up.
- Blocks can be `box`/`rounded`/`cloud`/`group` and nest (`parent_location`;
  in Nautobot a child `Area` under its `Site`). `add_cluster` is a group
  block of N like devices in a grid. `tag` (badge / highlight) becomes a
  Nautobot Tag; `add_prefixes` a callout whose prefixes become Prefixes;
  link `vlans`/`vrf`/`a_ip`/`b_ip` become tagged VLANs, VRF and IPs (`vrf`
  may be `2018=LHCONE,2000=RE`: a VRF per VLAN, written as one virtual
  sub-interface `<port>.<vid>` per VLAN, since a port holds one VRF). Notes
  and text panels are drawing-only and say so.
- Objects are keyed in Nautobot by the custom field `drawio_id` (the shape
  id), so a rename in the drawing renames the row.
- Ports are named in `extract_inventory()` (`to <peer>`, `#n` in a bundle, or
  explicit `a_ports`/`b_ports`), deterministically, so re-runs converge.
  Drawn ports (`kind="port"`, child cells of their device, from `add_ports`)
  are interfaces too; a link into a device with drawn ports claims free ones
  (`Edit.claim_ports`), so cables land on real port names, growing the
  drawn row when every port is taken -- a third spine wired to four full
  leaves gave Nautobot a made-up `to spine-3` while the picture showed ten.
- After all ops, `Edit.run` settles the layout: grown blocks push neighbours
  (and the legend) aside, then every line whose end moved is re-routed.
- Logos are vendored in `logos/` (`tools/fetch_logos.py`, simple-icons CC0);
  an unknown brand draws a text badge, never a guessed mark.
- `/draw undo` restores the drawing from before the last agent commit, as a
  new commit (repeat it to go further back).
- Nautobot access: secret `KUBECONFIG_B64` (service account
  `drawio-pipeline`, see `rbac/`), enabled by variable
  `NAUTOBOT_SYNC_ENABLED=true`.

## Commands

```bash
python3 tools/test_pipeline.py                                    # 101 tests
python3 tools/tag_drawio.py tag diagrams/sc26.drawio -o /tmp/t.drawio
python3 tools/tag_drawio.py check diagrams/sc26.drawio /tmp/t.drawio
python3 tools/sync_nautobot.py --drawio /tmp/t.drawio --dry-run --skip-cluster
# a new drawing, and the MIT blueprint built offline from its staged plan
python3 tools/make_blank_diagram.py --empty --name mit-t2 --title "MIT" -o /tmp/b.drawio
python3 tools/llm_edit.py --drawio /tmp/b.drawio --instruction x \
  --plan examples/mit-t2.plan.json -o /tmp/mit.drawio
```

## Style

- Comments explain *why*, especially for anything that looks odd. Several
  `# NOTE:` comments record a bug that was actually hit.
- No silent fallbacks. If data is missing, report it.
- Prefer failing loudly over producing plausible-but-wrong output.
