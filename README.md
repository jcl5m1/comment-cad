# comment-cad

A local, browser-based viewer for STEP models that lets you **comment on the geometry** and hand those comments to
an AI coding agent (or a colleague) for review. It also has measuring, section views, 3D-print checks and a quick
**2D FEA**.

The server is Python (CadQuery / OpenCASCADE for STEP, gmsh + scikit-fem for FEA). The page is plain three.js. There's no
build step.

## Run

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python server.py --root /path/to/your/step/files     # default: ./out under the current directory
# open http://localhost:8765
```

`--port` (or `VIEWER_PORT`) changes the port. `COMMENT_CAD_ROOT` can set the designs folder instead of `--root`.

### One-click launch with a background reviewer

`launch.sh <project dir> [state folder, default out] [port, default 8765]` starts the server if it isn't running. It also
starts a background Claude Code session (`claude --bg`, auto mode) that follows [REVIEWER.md](REVIEWER.md), unless one is
already active for that project, and then opens the page. The server uses `<project>/.venv/bin/python` (set `CC_PYTHON` to
change it). On macOS you can wrap it in a desktop app:

```bash
osacompile -o ~/Desktop/CommentCAD.app -e 'do shell script "/path/to/comment-cad/launch.sh /path/to/project > /dev/null 2>&1 &"'
```

Manage the reviewer with `claude agents`, `claude logs <id>` and `claude stop <id>`.

## What it does

- **Designs browser:** STEP files under the root, as a foldable tree you can sort by date or name. Assembly parts appear in
  a Components tree, where you can hide, isolate and unhide them. Each design folds to one row (folded at first; the open
  ones are remembered per folder). Your view is kept across reloads.
- **Picking:** click a face, edge or corner (it snaps to the nearest one). Shift+click selects several. The panel shows B-rep
  info: type, radius, axis, area and length.
- **Comments:** click a feature and type a note. A numbered pin marks the spot. Each comment has a reply thread, and replies
  carry the current selection. With nothing selected, the comment box applies to the whole design (or the folder when
  no design is open).
- **New designs, rename, versions:** ＋ in the Designs panel creates an empty design in the current folder (describe it in a
  comment and send it). Right-click a file to rename it or open an older version alongside the current one. A version
  is saved as `.versions/<file>/<YYMMDD_HHMMSS>.step` each time a review is sent and finished, for every design that changed.
- **Send all comments:** writes `viewer_review.json` with state `pending`. An agent watching that file reviews the open comments,
  updates the designs and replies in the threads. It posts progress with
  `server.py --review working | log "msg" | done "summary"`, and the page reloads when the review is done. Comments are stored in
  `viewer_notes.json` in the designs folder.
- **Measure:** click a corner, edge or face (A) and optionally a second one (B; further clicks replace B, clicking A again
  drops it). Every measurement the selection allows is listed: positions, lengths, radius/diameter, circumference or arc
  length and sweep, areas, cone angle, and between the two: min/max distance, point and centre distances with Δx/Δy/Δz,
  perpendicular distance to a plane, distance to an axis, axis-to-axis, gap between cylinders or planes, and angles
  (face-face dihedral, line-line, line-face). Click one to draw it as a dimension (linear with arrows, angle arc, radius or
  leader); *Add constraint* keeps it in the comments for the agent to respect and in the drawing after *Clear measures*.
  Drag a constraint's label to move its callout (on the principal plane facing the view); right-click it to delete it.
- **Grid:** metric, lines every 10ⁿ mm. Each power of ten fades in as you zoom, is solid when a cell is a tenth of the window
  width, and drops out once a cell is the whole width (`grid` in `config.json`). A ruler under the view cube shows the current scale:
  the largest power of ten that fits in 150 px, at its true length with tenth ticks (`scale.max_px`).
- **Section view:** right-click a flat face. Drag the arrow to move the plane and the disc to move the handle. Cut faces
  are hatched, and the grid follows the plane. Right-click the handle to close it.
- **Print check:** right-click a flat face › *Set as print bed*. This shows layer lines and highlights overhangs past
  50° in red. `server.py --orient` gives a per-face overhang report.
- **2D FEA (plane stress):**
  - **Setup:** right-click › *FEA: add force here*. In the FEA panel, each part is elastic (meshed, with a material
    from a built-in list of printed plastics, nylon, metals and wood) or rigid. Rigid parts get anchored axes and
    *bond* (glued) or *push* (frictionless, compression-only) contact.
  - **Running:** it runs at the section plane. Jobs run locally when the estimate is under a threshold (⚙ Settings), else
    on an optional remote host over SSH (copy `fea_remote.example.json` to `fea_remote.json`).
  - **Results:** a stress plot on the section plane with a legend and a deformation scale. The summary has the safety
    factor against yield, and a diagnosis appears when the result is uniform.
- **Send to Cura** (macOS): right-click a part. If a print STL exists next to the STEP file it's used, otherwise the part
  is exported.

Tunable values live in `config.json`: arrow and on-screen control sizes, the section view's cross-fade width
(`section.fade_deg`, the angle around edge-on over which the two halves blend), pick radii, grid fading, edge crease angle, camera
field of view and damping, print-check overhang angle and layer height, and the light/dark 3D colours. Keys left out use the
defaults in `index.html`.

## Files

| file | what |
|---|---|
| `server.py` | HTTP server, STEP meshing, comments/review state, print-orientation and FEA job management |
| `index.html` | the whole viewer (three.js from a CDN) |
| `fea2d.py` | the 2D FEA solver; runs locally or on the remote host |
| `config.json` | viewer look-and-feel settings |
| `fea_remote.example.json` | template for the optional remote FEA host |

## License

Apache License 2.0. See [LICENSE](LICENSE).
