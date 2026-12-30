"""comment-cad server: serves index.html, lists and meshes the STEP files under a designs folder, stores comments.

Run:  python server.py [--root DESIGNS_DIR] [--port 8765]   then open http://localhost:8765
      DESIGNS_DIR defaults to $COMMENT_CAD_ROOT, else ./out under the current directory.
      Optional remote FEA: fea_remote.json next to this file (see fea_remote.example.json).

  GET  /api/files              STEP files under the designs browser's folder (STL hidden from the list)
  POST /api/new {name}         new empty design in that folder;  POST /api/rename {path, name}
  GET  /api/versions?path=     saved versions <dir>/.versions/<file>/<YYMMDD_HHMMSS>.step (made at each review)
  GET/POST /api/root           that folder: {root, parent, dirs}; POST {path} changes it (remembered)
  GET  /api/mesh?path=...      STEP -> JSON: per part (assembly leaf / solid) positions, indices, triangle->face map,
                               B-rep face info (type, area, centre, normal, radius). Cached by path + mtime.
  GET  /files/<path>           raw file (STL is loaded directly by the page)
  GET/POST/PUT/DELETE /api/notes   comments: <root>/viewer_notes.json (Claude reads them; adds "reply" + "status")
  POST /api/cura {path, part}  open the part in UltiMaker Cura (print STL when there is one, else exported)
  GET/POST /api/review         "Send all comments": <root>/viewer_review.json; Claude's watcher picks up state "pending",
                               Claude sets working/done with:  viewer/server.py --review done "message"
"""
import json
import math

import numpy as np
import re
import subprocess
import os
import sys
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))


def _arg(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


OUT = os.path.abspath(_arg("--root") or os.environ.get("COMMENT_CAD_ROOT") or os.path.join(os.getcwd(), "out"))
# OUT holds the viewer's state (comments, review, print orientations, FEA jobs). The folder the designs browser
# shows (BROWSE) starts there and can be changed from the page (parent folder, sub-folder); it is remembered.
ROOTF = os.path.join(OUT, "viewer_root.json")
try:
    BROWSE = json.load(open(ROOTF))["root"]
    assert os.path.isdir(BROWSE)
except Exception:
    BROWSE = OUT
SKIP_DIRS = {".git", ".venv", "venv", "env", "node_modules", "__pycache__", "_fea", "_cura", "site-packages", ".cache"}
MAX_FILES = 4000


def set_browse(path):
    global BROWSE
    p = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(p):
        raise FileNotFoundError(path)
    BROWSE = p
    with open(ROOTF, "w") as f:
        json.dump(dict(root=p), f)
    return root_info()


def root_info():
    try:
        subs = sorted(d for d in os.listdir(BROWSE) if os.path.isdir(os.path.join(BROWSE, d)) and not d.startswith(".") and d not in SKIP_DIRS)
    except OSError:
        subs = []
    par = os.path.dirname(BROWSE)
    return dict(root=BROWSE, parent=par if par != BROWSE else None, home=os.path.expanduser("~"), state=OUT, dirs=subs)


NOTES = os.path.join(OUT, "viewer_notes.json")
ORIENT = os.path.join(OUT, "viewer_orient.json")    # print orientation per part: {"file::part": {normal, point, ...}}


def _orients():
    try:
        with open(ORIENT) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_orients(d):
    with open(ORIENT, "w") as f:
        json.dump(d, f, indent=1)


OVERHANG_DEG = 50.0                                # support needed past 50 deg from vertical


def orient_report(only=None):
    """overhang (>OVERHANG_DEG from vertical, facing down, not on the bed) per oriented part, from the STEP mesh"""
    import math
    out = []
    for key, o in sorted(_orients().items()):
        file, part = key.split("::", 1)
        if only and only not in key:
            continue
        try:
            m = mesh_step(_safe(file))
        except Exception as e:
            out.append(f"{key}: cannot mesh ({e})")
            continue
        up = [-c for c in o["normal"]]
        p0 = o["point"]
        for q in m["parts"]:
            if q["name"] != part:
                continue
            P, I = q["positions"], q["indices"]
            per, tot = {}, 0.0
            for t in range(len(I) // 3):
                a, b, c = ([P[3 * I[3 * t + k] + j] for j in range(3)] for k in range(3))
                u = [b[j] - a[j] for j in range(3)]; w = [c[j] - a[j] for j in range(3)]
                n = [u[1] * w[2] - u[2] * w[1], u[2] * w[0] - u[0] * w[2], u[0] * w[1] - u[1] * w[0]]
                L = math.sqrt(sum(x * x for x in n)) or 1
                cz = sum(((a[j] + b[j] + c[j]) / 3 - p0[j]) * up[j] for j in range(3))
                if sum(n[j] * up[j] for j in range(3)) / L < -math.sin(math.radians(OVERHANG_DEG)) and cz > 0.05:
                    fid = q["faceOfTri"][t]
                    per[fid] = per.get(fid, 0) + L / 2
                    tot += L / 2
            lines = [f"{key}: build (layer-normal) direction {tuple(round(x, 3) for x in up)}; overhang >{OVERHANG_DEG:.0f} deg {tot:.1f} mm2 on {len(per)} faces"]
            for fid, ar in sorted(per.items(), key=lambda x: -x[1])[:12]:
                f = q["faces"][fid]
                lines.append(f"   face #{fid} {f['type']} {ar:.1f} mm2 at {tuple(round(x, 1) for x in f['center'])}")
            out.append("\n".join(lines))
    return "\n".join(out) or "no print orientations set"
REVIEW = os.path.join(OUT, "viewer_review.json")      # {state: idle|pending|working|done, seq, requested, done, message}
PORT = int(_arg("--port") or os.environ.get("VIEWER_PORT", "8765"))
EXT = (".step", ".stp", ".stl")
LIST_EXT = (".step", ".stp")            # the file browser shows STEP only (STL stays fetchable)
_cache, _lock = {}, threading.Lock()
PROGRESS = {}                           # rel path -> {stage, done, total} while a STEP is being meshed


def _safe(rel, base=None):
    base = base or BROWSE
    if base == BROWSE and rel.startswith("_fea/"):          # FEA job files live with the state, not the designs
        base = OUT
    p = os.path.realpath(os.path.join(base, rel))
    if not p.startswith(os.path.realpath(base) + os.sep) or not os.path.isfile(p):
        raise FileNotFoundError(rel)
    return p


def list_files():
    out = []
    for d, dirs, fs in os.walk(BROWSE):
        dirs[:] = [x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS]
        if os.path.relpath(d, BROWSE).count(os.sep) >= 8:
            dirs[:] = []
        for f in fs:
            if f.lower().endswith(LIST_EXT):
                p = os.path.join(d, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                vs = versions(p)
                out.append(dict(path=os.path.relpath(p, BROWSE), size=st.st_size, mtime=st.st_mtime,
                                versions=len(vs), version=vs[0].split(".")[0] if vs else None))
                if len(out) >= MAX_FILES:
                    break
        if len(out) >= MAX_FILES:
            break
    return sorted(out, key=lambda r: (os.path.dirname(r["path"]).count(os.sep), r["path"].lower()))


# ---------------- versions: <dir>/.versions/<file name>/<YYMMDD_HHMMSS>.<ext>, stamped with the file's mtime ----------
def _vdir(p):
    return os.path.join(os.path.dirname(p), ".versions", os.path.basename(p))


def _stamp(p):
    return time.strftime("%y%m%d_%H%M%S", time.localtime(os.path.getmtime(p)))


def versions(p):
    d = _vdir(p)
    try:
        return sorted((f for f in os.listdir(d) if not f.startswith(".")), reverse=True)
    except OSError:
        return []


def snapshot(p):
    """keep a copy of the file as it is now (no-op if this exact state is already the newest version)"""
    import shutil
    if not os.path.isfile(p) or os.path.getsize(p) == 0:
        return None
    ext = os.path.splitext(p)[1]
    name = _stamp(p) + ext
    vs = versions(p)
    if vs and vs[0] == name:
        return None
    os.makedirs(_vdir(p), exist_ok=True)
    shutil.copy2(p, os.path.join(_vdir(p), name))
    return name


def snapshot_all():
    """called at each review hand-off and completion: a new version of every design that changed"""
    made = []
    for f in list_files():
        n = snapshot(os.path.join(BROWSE, f["path"]))
        if n:
            made.append(f"{f['path']}@{n}")
    return made


EMPTY_STEP = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('comment-cad: new design (no geometry yet)'),'2;1');
FILE_NAME('{name}','{time}',(''),(''),'comment-cad','comment-cad','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN {{ 1 0 10303 214 1 1 1 1 }}'));
ENDSEC;
DATA;
ENDSEC;
END-ISO-10303-21;
"""


def _clean_name(name, ext=".step"):
    name = os.path.basename(name.strip())
    if not name or name.startswith(".") or re.search(r'[\\/:*?"<>|]', name):
        raise ValueError("bad file name")
    if not name.lower().endswith((".step", ".stp")):
        name += ext
    return name


def new_design(name, folder=""):
    d = os.path.realpath(os.path.join(BROWSE, folder or ""))
    if not (d == os.path.realpath(BROWSE) or d.startswith(os.path.realpath(BROWSE) + os.sep)) or not os.path.isdir(d):
        raise ValueError("bad folder")
    p = os.path.join(d, _clean_name(name))
    if os.path.exists(p):
        raise ValueError(f"{os.path.basename(p)} already exists")
    with open(p, "w") as f:
        f.write(EMPTY_STEP.format(name=os.path.basename(p), time=time.strftime("%Y-%m-%dT%H:%M:%S")))
    return dict(path=os.path.relpath(p, BROWSE))


def rename_design(rel, name):
    old = _safe(rel)
    new = os.path.join(os.path.dirname(old), _clean_name(name, os.path.splitext(old)[1]))
    if os.path.exists(new):
        raise ValueError(f"{os.path.basename(new)} already exists")
    os.rename(old, new)
    if os.path.isdir(_vdir(old)):
        os.rename(_vdir(old), _vdir(new))
    so, sn = os.path.splitext(old)[0] + ".stl", os.path.splitext(new)[0] + ".stl"
    if os.path.exists(so) and not os.path.exists(sn):
        os.rename(so, sn)
    nrel = os.path.relpath(new, BROWSE)
    notes = _notes()
    for n in notes:
        if n.get("file") == rel and n.get("root", BROWSE) == BROWSE:
            n["file"] = nrel
    _save_notes(notes)
    o = _orients()
    for k in [k for k in o if k.startswith(rel + "::")]:
        o[nrel + k[len(rel):]] = o.pop(k)
        o[nrel + k[len(rel):]]["file"] = nrel
    _save_orients(o)
    return dict(path=nrel)


def _leaves(path):
    """(name, TopoDS_Shape with location) for every leaf part of a STEP file (XCAF names when present)."""
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDF import TDF_Label, TDF_LabelSequence
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopLoc import TopLoc_Location
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    doc = TDocStd_Document(TCollection_ExtendedString("doc"))
    r = STEPCAFControl_Reader()
    r.SetNameMode(True)
    if r.ReadFile(path) != IFSelect_RetDone or not r.Transfer(doc):
        with open(path, errors="ignore") as f:
            if "comment-cad: new design" in f.read(2000):
                return []                                   # a new, still empty design
        raise RuntimeError("STEP read failed")
    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())

    def name(lab):
        a = TDataStd_Name()
        return a.Get().ToExtString() if lab.FindAttribute(TDataStd_Name.GetID_s(), a) else ""

    out = []

    def walk(lab, loc, nm):
        if st.IsReference_s(lab):
            ref = TDF_Label()
            st.GetReferredShape_s(lab, ref)
            walk(ref, loc.Multiplied(st.GetLocation_s(lab)), name(lab) or nm)
            return
        if st.IsAssembly_s(lab):
            seq = TDF_LabelSequence()
            st.GetComponents_s(lab, seq)
            for i in range(1, seq.Length() + 1):
                walk(seq.Value(i), loc, nm)
            return
        shp = st.GetShape_s(lab)
        n = name(lab) or nm
        if not n or n.startswith("Open CASCADE"):
            n = os.path.splitext(os.path.basename(path))[0]
        out.append((n, shp.Moved(loc)))

    roots = TDF_LabelSequence()
    st.GetFreeShapes(roots)
    for i in range(1, roots.Length() + 1):
        walk(roots.Value(i), TopLoc_Location(), name(roots.Value(i)))
    return out


def _face_info(f):
    import cadquery as cq
    t = f.geomType()
    c = f.Center()
    info = dict(type=t, area=round(f.Area(), 3), center=[round(v, 4) for v in c.toTuple()])
    try:
        if t == "PLANE":
            info["normal"] = [round(v, 5) for v in f.normalAt(c).toTuple()]
        elif t in ("CYLINDER", "CONE", "SPHERE", "TORUS"):
            ad = f._geomAdaptor()
            if t == "CYLINDER":
                cy = ad.Cylinder()
                ax = cy.Axis()
                info["radius"] = round(cy.Radius(), 4)
                info["axis"] = [round(v, 5) for v in (ax.Direction().X(), ax.Direction().Y(), ax.Direction().Z())]
                p, d = ax.Location(), ax.Direction()
                v = cq.Vector(c.x - p.X(), c.y - p.Y(), c.z - p.Z())
                s = v.x * d.X() + v.y * d.Y() + v.z * d.Z()
                info["axis_point"] = [round(p.X() + s * d.X(), 4), round(p.Y() + s * d.Y(), 4), round(p.Z() + s * d.Z(), 4)]
            elif t == "SPHERE":
                info["radius"] = round(ad.Sphere().Radius(), 4)
            elif t == "CONE":
                info["half_angle_deg"] = round(math.degrees(ad.Cone().SemiAngle()), 3)
    except Exception:
        pass
    return info


def mesh_step(path):
    import cadquery as cq
    key = (path, os.path.getmtime(path))
    with _lock:
        if key in _cache:
            return _cache[key]
    t0 = time.time()
    rel = os.path.relpath(path, BROWSE)
    PROGRESS[rel] = dict(stage="reading STEP", done=0, total=0)
    parts = []
    leaves = _leaves(path)
    PROGRESS[rel] = dict(stage="meshing", done=0, total=len(leaves))
    for li, (nm, shp) in enumerate(leaves):
        PROGRESS[rel] = dict(stage="meshing", done=li, total=len(leaves))
        s = cq.Shape.cast(shp)
        solids = s.Solids() or [s]
        for k, sol in enumerate(solids):
            bb = sol.BoundingBox()
            tol = max(0.01, min(0.1, bb.DiagonalLength / 1500))
            pos, idx, f_of_t, faces = [], [], [], []
            for fi, f in enumerate(sol.Faces()):
                try:
                    vs, tris = f.tessellate(tol, 0.3)
                except Exception:
                    continue
                base = len(pos) // 3
                for v in vs:
                    pos += [round(v.x, 4), round(v.y, 4), round(v.z, 4)]
                for a, b, c in tris:
                    idx += [base + a, base + b, base + c]
                    f_of_t.append(len(faces))
                faces.append(_face_info(f))
            edges = []
            for e in sol.Edges():
                try:
                    t = e.geomType()
                    L = e.Length()
                    n = 2 if t == "LINE" else max(8, min(96, int(L / max(tol * 4, 0.2))))
                    pts = [round(c, 4) for i in range(n) for c in e.positionAt(i / (n - 1)).toTuple()]
                    info = dict(type=t, length=round(L, 4), pts=pts)
                    if t == "CIRCLE":
                        info["radius"] = round(e.radius(), 4)
                        info["center"] = [round(c, 4) for c in e.arcCenter().toTuple()]
                        try:
                            info["normal"] = [round(c, 5) for c in e.normal().toTuple()]
                        except Exception:
                            pass
                    edges.append(info)
                except Exception:
                    continue
            verts = []
            for vx in sol.Vertices():
                verts += [round(c, 4) for c in vx.toTuple()]
            parts.append(dict(name=nm if len(solids) == 1 else f"{nm} [{k + 1}]", positions=pos, indices=idx,
                              faceOfTri=f_of_t, faces=faces, edges=edges, verts=verts,
                              volume=round(sol.Volume(), 2) if sol.ShapeType() == "Solid" else None))
    res = dict(path=rel, parts=parts, seconds=round(time.time() - t0, 2))
    PROGRESS[rel] = dict(stage="sending", done=len(leaves), total=len(leaves))
    with _lock:
        _cache[key] = res
    return res


def review_state():
    if os.path.exists(REVIEW):
        with open(REVIEW) as f:
            return json.load(f)
    return dict(state="idle", seq=0)


def set_review(state, message=None):
    """state: pending | working | done, or "log" = append a progress line (keeps the state)."""
    r = review_state()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    if state == "log":
        r.setdefault("log", []).append(dict(time=now, text=message or ""))
        r["log"] = r["log"][-30:]
        with open(REVIEW, "w") as f:
            json.dump(r, f, indent=1)
        return r
    r["state"] = state
    if state in ("pending", "done"):
        try:
            made = snapshot_all()                           # pending: baseline; done: what the review changed
            if made:
                r.setdefault("versions", []).extend(made)
                r["versions"] = r["versions"][-50:]
        except Exception as e:
            sys.stderr.write(f"snapshot failed: {e}\n")
    if state == "pending":
        r["seq"] = r.get("seq", 0) + 1
        r["requested"] = now
        r["log"] = []
        r.pop("message", None)
    elif state == "done":
        r["done"] = now
    if message is not None:
        r["message"] = message
    with open(REVIEW, "w") as f:
        json.dump(r, f, indent=1)
    return r


CURA_APP = os.environ.get("CURA_APP", "UltiMaker Cura")


def send_to_cura(rel, part):
    """open a part in Cura. Print STL when one exists (printer comp + print orientation): <stem>.stl for a single-part
    STEP or the part named like the file, <stem>_<part>.stl / <part>.stl for an assembly part. Otherwise export the
    part from the STEP (exact size) to <root>/_cura/."""
    import cadquery as cq
    p = _safe(rel)
    sib = os.path.splitext(p)[0] + ".stl"
    if p.lower().endswith(".stl"):
        stl, ready = p, True
    else:
        leaves = _leaves(p)
        items = []
        for nm, shp in leaves:
            s = cq.Shape.cast(shp)
            sols = s.Solids() or [s]
            items += [(nm if len(sols) == 1 else f"{nm} [{k + 1}]", so) for k, so in enumerate(sols)]
        stem, d0 = os.path.splitext(os.path.basename(p))[0], os.path.dirname(p)
        slug = re.sub(r"[^A-Za-z0-9]+", "_", part).strip("_")
        cands = [os.path.join(d0, f"{stem}_{slug}.stl"), os.path.join(d0, f"{slug}.stl")]   # print STL per assembly part
        if part == stem or len(items) == 1:
            cands.insert(0, sib)
        found = [c for c in cands if os.path.exists(c)]
        if found:
            stl, ready = found[0], True
        else:
            hit = [so for nm, so in items if nm == part]
            if not hit:
                raise FileNotFoundError(f"part {part!r} in {rel}")
            d = os.path.join(OUT, "_cura")
            os.makedirs(d, exist_ok=True)
            stl = os.path.join(d, re.sub(r"[^A-Za-z0-9._-]+", "_", f"{os.path.splitext(os.path.basename(p))[0]}__{part}") + ".stl")
            cq.exporters.export(hit[0], stl, tolerance=0.01, angularTolerance=0.05)
            ready = False
    r = subprocess.run(["open", "-a", CURA_APP, stl], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or "open failed")
    return dict(ok=True, stl=stl, print_ready=ready)


def _notes():
    """comments; each may carry "thread": [{who: you|claude, text, time}] (old single "reply" -> thread)."""
    if not os.path.exists(NOTES):
        return []
    with open(NOTES) as f:
        notes = json.load(f)
    for n in notes:
        if "reply" in n:
            n.setdefault("thread", []).insert(0, dict(who="claude", text=n.pop("reply"), time=n.get("time", "")))
    return notes


def _save_notes(n):
    with open(NOTES, "w") as f:
        json.dump(n, f, indent=1)


# ---------------- 2D FEA on the compute box ----------------
def _remote_cfg():
    """optional remote compute for FEA: fea_remote.json next to this file, e.g.
    {"label": "my-server", "host": "user@host", "remote_dir": "fea_jobs", "python": "~/venv/bin/python",
     "wrapper": "nice -n 10"}   (remote_dir is under ~ on the host; wrapper is prefixed to the command)"""
    try:
        return json.load(open(os.path.join(HERE, "fea_remote.json")))
    except Exception:
        return None


REMOTE = _remote_cfg()
FEA_DIR = os.path.join(OUT, "_fea")
FEA = {}                                         # id -> status
AXES = {"x": ((0, 1, 0), (0, 0, 1)), "y": ((0, 0, 1), (1, 0, 0)), "z": ((1, 0, 0), (0, 1, 0))}   # in-plane (u, v)
ANCH = {"x": ("y", "z", "rx"), "y": ("z", "x", "ry"), "z": ("x", "y", "rz")}


def _timing():
    try:
        return json.load(open(os.path.join(FEA_DIR, "timing.json")))
    except Exception:
        return []


def fea_eta(dofs=None, where="remote"):
    """seconds for a whole job: overhead + per-dof, fitted on past runs (separately for local / remote)"""
    h = [x for x in _timing() if x.get("where", "remote") == where][-12:]
    over = float(np.median([x["total"] - x["solve"] for x in h])) if h else (25.0 if where == "remote" else 4.0)
    per = float(np.median([x["solve"] / max(1, x["dofs"]) for x in h])) if h else (3e-4 if where == "remote" else 5e-4)
    return over + per * (dofs if dofs else 15000)


def _dofs_guess(area):
    h = float(np.clip(math.sqrt(max(area, 1e-6)) / 45, 0.25, 3.0))       # same rule as fea2d.py
    return int(1.6 * 4 * area / (0.433 * h * h))


def _sample_wire(w, step=0.4):
    """closed wire -> evenly spaced 2D points (one curve adaptor; Wire.positionAt rebuilds it every call)"""
    from OCP.BRepAdaptor import BRepAdaptor_CompCurve
    from OCP.GCPnts import GCPnts_UniformAbscissa
    c = BRepAdaptor_CompCurve(w.wrapped)
    n = max(24, min(600, int(w.Length() / step)))
    ua = GCPnts_UniformAbscissa(c, n + 1)
    ps = [c.Value(ua.Parameter(i)) for i in range(1, ua.NbPoints())] if ua.IsDone() else \
         [c.Value(c.FirstParameter() + (c.LastParameter() - c.FirstParameter()) * i / n) for i in range(n)]
    return [[round(p.X(), 4), round(p.Y(), 4)] for p in ps]


def fea_prepare(body, stage=lambda s: None):
    import cadquery as cq
    path = _safe(body["path"])
    stage("reading the STEP file")
    leaves = _leaves(path)
    names = [n for n, _ in leaves]
    shapes = {}
    for n, s in leaves:
        k, j = n, 2
        while k in shapes:
            k = f"{n} [{j}]"; j += 1
        shapes[k] = cq.Shape.cast(s)
    tgt = body["target"]
    if tgt not in shapes:
        raise ValueError(f"no part {tgt}")
    tb = shapes[tgt].BoundingBox()
    dot = lambda a, b: sum(x * y for x, y in zip(a, b))
    if body.get("plane"):                                   # the viewer's section plane: any orientation
        nvec = np.array(body["plane"]["n"], float); nvec /= np.linalg.norm(nvec)
        org = np.array(body["plane"]["p"], float)
    else:                                                   # no section: normal = target's thinnest axis, through
        ext = {"x": tb.xlen, "y": tb.ylen, "z": tb.zlen}    # the first force's point (else the target's mid-plane)
        a0 = min(ext, key=ext.get)
        nvec = np.array({"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}[a0], float)
        fs = body.get("forces") or []
        org = np.array(fs[0]["point"], float) if fs else np.array([tb.center.x, tb.center.y, tb.center.z])
    ax = next((k for k, d in (("x", (1, 0, 0)), ("y", (0, 1, 0)), ("z", (0, 0, 1))) if abs(abs(dot(nvec, d)) - 1) < 1e-6), None)
    if ax:                                                  # axis-aligned: keep the familiar (u, v) axes
        s_ = 1.0 if dot(nvec, {"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}[ax]) > 0 else -1.0
        eu, ev = np.array(AXES[ax][0], float), np.array(AXES[ax][1], float) * s_
    else:
        ref = np.array([0, 0, 1.0]) if abs(nvec[2]) < 0.9 else np.array([1.0, 0, 0])
        eu = np.cross(ref, nvec); eu /= np.linalg.norm(eu); ev = np.cross(nvec, eu)
    eu, ev, nvec = [tuple(float(x) for x in w) for w in (eu, ev, nvec)]
    org = tuple(float(x) for x in org)
    c = dot(org, nvec)
    big = max(1000.0, 4 * max(s.BoundingBox().DiagonalLength for s in shapes.values()))
    plane = cq.Face.makePlane(big, big, basePnt=cq.Vector(*org), dir=cq.Vector(*nvec))
    M = cq.Matrix([[eu[0], eu[1], eu[2], -dot(eu, org)], [ev[0], ev[1], ev[2], -dot(ev, org)],
                   [nvec[0], nvec[1], nvec[2], -c]])       # world -> (u, v, w) about org
    XYZ = ("x", "y", "z"); RXYZ = ("rx", "ry", "rz")

    def held(an, d, names):                                 # fixed along d if every axis d uses is anchored
        return all(an.get(nm) for nm, comp in zip(names, d) if abs(comp) > 1e-6)
    jid = time.strftime("%Y%m%d-%H%M%S")
    jdir = os.path.join(FEA_DIR, jid)
    os.makedirs(jdir, exist_ok=True)
    cfg = body.get("parts", {})
    parts, notes = [], []
    st_area = [0.0]
    for ki, (k, s) in enumerate(shapes.items()):
        stage(f"cutting {k} at the plane ({ki + 1}/{len(shapes)})")
        pc = cfg.get(k, {})
        include = pc.get("include", "reference" not in k.lower())
        try:
            sec = s.intersect(plane)
        except Exception as e:
            notes.append(f"{k}: section failed ({e})"); continue
        faces = sec.Faces()
        if not faces:
            continue
        f2 = cq.Compound.makeCompound(faces).transformGeometry(M)
        bb = s.BoundingBox()
        ws = [dot((x, y, z), nvec) for x in (bb.xmin, bb.xmax) for y in (bb.ymin, bb.ymax) for z in (bb.zmin, bb.zmax)]
        th = max(ws) - min(ws)                              # part depth along the plane normal
        an = pc.get("anchors", {a: True for a in XYZ + RXYZ})
        e = dict(name=k, include=bool(include), thickness=round(th, 4), E=float(pc.get("E", 2000.0)), nu=float(pc.get("nu", 0.38)),
                 material=pc.get("material", "PETG"), **({"yield": float(pc["yield"])} if pc.get("yield") else {}),
                 anchors=dict(u=held(an, eu, XYZ), v=held(an, ev, XYZ), rot=held(an, nvec, RXYZ)),
                 bond=bool(pc.get("bond", all(an.get(a) for a in XYZ + RXYZ))))    # default: fully fixed support = bonded
        if include:
            st_area[0] += sum(fc.Area() for fc in f2.Faces())
            fn = f"p{len(parts)}.brep"
            f2.exportBrep(os.path.join(jdir, fn)); e["brep"] = fn
        else:
            rings = []
            for fc in f2.Faces():
                for w in [fc.outerWire()] + fc.innerWires():
                    rings.append(_sample_wire(w))
            e["rings"] = rings
        parts.append(e)
    idx = {p["name"]: i for i, p in enumerate(parts)}
    forces = []
    for F in body.get("forces", []):
        if F["part"] not in idx:
            notes.append(f"force on {F['part']} skipped: part not cut by the plane"); continue
        p, vv = F["point"], F["vec"]
        p = [p[i] - org[i] for i in range(3)]
        off = dot(p, nvec)
        if abs(off) > 0.5:
            notes.append(f"force on {F['part']} is {off:.1f} mm off the plane: applied at its projection onto the plane")
        oop = dot(vv, nvec)
        if abs(oop) > 1e-6:
            notes.append(f"force on {F['part']}: out-of-plane part {oop:.1f} N ignored (2D)")
        fu, fv = dot(vv, eu), dot(vv, ev)
        pp = parts[idx[F["part"]]]
        if not pp["include"]:
            hd = [nm for nm, comp in (("u", fu), ("v", fv)) if pp["anchors"][nm] and abs(comp) > 1e-6]
            if hd:
                notes.append(f"⚠ force on {F['part']} pushes along an anchored direction of that rigid part: "
                             f"the anchor takes that part of the load and it never reaches the elastic parts (un-anchor it)")
        forces.append(dict(part=idx[F["part"]], point=[dot(p, eu), dot(p, ev)], vec=[fu, fv]))
    if not any(p["include"] for p in parts):
        raise ValueError("no included (elastic) part is cut by the plane")
    job = dict(parts=parts, forces=forces, contact_tol=float(body.get("contact_tol", 0.35)))
    if body.get("mesh_size"):
        job["mesh_size"] = float(body["mesh_size"])
    json.dump(job, open(os.path.join(jdir, "job.json"), "w"))
    plane_info = dict(axis=ax or "custom", c=c, origin=org, u=eu, v=ev, n=nvec, target=tgt, file=body["path"], dofs_guess=_dofs_guess(st_area[0]))
    json.dump(dict(request=body, plane=plane_info, notes=notes), open(os.path.join(jdir, "setup.json"), "w"), indent=1)
    return jid, jdir, plane_info, notes


def _fea_run(jid, jdir):
    st = FEA[jid]
    where = st["where"]
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", REMOTE["host"]] if REMOTE else []
    rd = f"{(REMOTE or {}).get('remote_dir', 'comment_cad_jobs')}/{jid}"
    try:
        if where == "local":
            st.update(stage="starting on this computer")
            pr = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "fea2d.py"), os.path.join(jdir, "job.json")],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=jdir)
        else:
            st.update(stage=f"uploading to {REMOTE.get('label', REMOTE['host'])}")
            subprocess.run(ssh + [f"mkdir -p ~/{rd}"], check=True, capture_output=True, timeout=60)
            files = [os.path.join(jdir, f) for f in os.listdir(jdir) if f.endswith((".json", ".brep"))] + [os.path.join(HERE, "fea2d.py")]
            subprocess.run(["scp", "-q", "-o", "BatchMode=yes"] + files + [f"{REMOTE['host']}:~/{rd}/"], check=True, capture_output=True, timeout=120)
            st.update(stage="queued / starting")
            cmd = f"cd ~/{rd} && {REMOTE.get('wrapper', '')} {REMOTE.get('python', 'python3')} -u fea2d.py job.json"
            pr = subprocess.Popen(ssh + [cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        tail, t_solve0, dofs = [], None, None
        for line in pr.stdout:
            line = line.rstrip()
            tail = (tail + [line])[-15:]
            if line.startswith("PROGRESS "):
                p = json.loads(line[9:])
                if p["stage"] == "assembling":
                    t_solve0 = time.time()
                    dofs = 2 * (p["nodes"] * 4)            # ~P2 dofs
                    st["eta_total"] = (time.time() - st["started"]) + (fea_eta(dofs, where) - fea_eta(0, where)) + 1
                msg = p["stage"] + (f" ({p['nodes']} nodes)" if "nodes" in p else "") + \
                      (f" (contact pass {p['iteration']}, {p['active']} contacts)" if "iteration" in p else "")
                st.update(stage=msg)
                if p["stage"] == "done":
                    dofs = p["dofs"]
            else:
                st["log"] = tail
        pr.wait(timeout=1200)
        if where != "local":
            st.update(stage="downloading result")
            subprocess.run(["scp", "-q", "-o", "BatchMode=yes", f"{REMOTE['host']}:~/{rd}/result.json", os.path.join(jdir, "result.json")],
                           check=True, capture_output=True, timeout=120)
        r = json.load(open(os.path.join(jdir, "result.json")))
        if not r.get("ok"):
            raise RuntimeError(r.get("error", "FEA failed"))
        total = time.time() - st["started"]
        if t_solve0 and dofs:
            h = _timing() + [dict(total=total, solve=time.time() - t_solve0, dofs=dofs, where=where)]
            json.dump(h[-40:], open(os.path.join(FEA_DIR, "timing.json"), "w"))
        st.update(state="done", stage="done", seconds=round(total, 1), result=f"_fea/{st.get('run_id', jid)}/result.json")
    except Exception as e:
        st.update(state="error", error=f"{e}", log=st.get("log", []))


def fea_start(body):
    """returns at once; setup (STEP read + cutting) and the solve run in a thread, reported via fea_status"""
    if any(s["state"] == "running" for s in FEA.values()):
        raise RuntimeError("an FEA job is already running")
    t0 = time.time()
    jid = "job-" + uuid.uuid4().hex[:8]
    st = FEA[jid] = dict(id=jid, state="running", stage="loading the CAD kernel", started=t0, where=None, eta_total=fea_eta(None, "local") + 1)

    def go():
        try:
            rid, jdir, plane, notes = fea_prepare(body, stage=lambda s: st.update(stage=s))
            g = plane["dofs_guess"]
            eta_local = fea_eta(g, "local")
            thr = float(body.get("local_threshold", 30))
            where = body.get("where") or ("local" if (eta_local < thr or not REMOTE) else "remote")
            if where == "remote" and not REMOTE:
                where = "local"
            st.update(stage="setup done", where=where, local_threshold=thr, eta_local=round(eta_local, 1), run_id=rid,
                      eta_total=fea_eta(g, where) + (time.time() - t0), plane=plane, notes=notes)
            _fea_run(jid, jdir)
        except Exception as e:
            st.update(state="error", error=str(e))
    threading.Thread(target=go, daemon=True).start()
    return st


def fea_status(jid):
    s = dict(FEA.get(jid) or {"state": "unknown"})
    if "started" in s:
        s["elapsed"] = round(time.time() - s["started"], 1)
    return s


class H(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (self.command, self.path[:120]))

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                return self._file(os.path.join(HERE, "index.html"), "text/html")
            if u.path == "/config.json":
                return self._file(os.path.join(HERE, "config.json"), "application/json")
            if u.path == "/api/files":
                return self._json(list_files())
            if u.path == "/api/root":
                return self._json(root_info())
            if u.path == "/api/versions":
                p = _safe(q["path"][0])
                rel = q["path"][0]
                return self._json([dict(version=v.split(".")[0], path=os.path.relpath(os.path.join(_vdir(p), v), BROWSE))
                                   for v in versions(p)])
            if u.path == "/api/notes":
                return self._json(_notes())
            if u.path == "/api/orient":
                return self._json(_orients())
            if u.path == "/api/fea/status":
                return self._json(fea_status(q.get("id", [""])[0]))
            if u.path == "/api/fea/eta":
                return self._json(dict(eta=fea_eta(), remote=(REMOTE or {}).get("label") or (REMOTE or {}).get("host")))
            if u.path == "/api/progress":
                return self._json(PROGRESS.get(q.get("path", [""])[0], {}))
            if u.path == "/api/review":
                return self._json(review_state())
            if u.path == "/api/mesh":
                return self._json(mesh_step(_safe(q["path"][0])))
            if u.path.startswith("/files/"):
                return self._file(_safe(unquote(u.path[len("/files/"):])), "application/octet-stream")
            self._json({"error": "not found"}, 404)
        except FileNotFoundError as e:
            self._json({"error": f"no such file: {e}"}, 404)
        except Exception as e:
            self._json({"error": repr(e)}, 500)

    def _file(self, p, ctype):
        with open(p, "rb") as f:
            b = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        if urlparse(self.path).path == "/api/fea/run":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            try:
                return self._json(fea_start(body))
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if urlparse(self.path).path in ("/api/new", "/api/rename"):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            try:
                if urlparse(self.path).path == "/api/new":
                    return self._json(new_design(body.get("name", ""), body.get("folder", "")))
                return self._json(rename_design(body.get("path", ""), body.get("name", "")))
            except (ValueError, FileNotFoundError) as e:
                return self._json({"error": str(e)}, 400)
        if urlparse(self.path).path == "/api/root":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            try:
                return self._json(set_browse(body.get("path", "")))
            except FileNotFoundError as e:
                return self._json({"error": f"no such folder: {e}"}, 404)
        if urlparse(self.path).path == "/api/orient":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            d = _orients()
            body["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
            d[f"{body['file']}::{body['part']}"] = body
            _save_orients(d)
            return self._json(d)
        if urlparse(self.path).path == "/api/review":
            return self._json(set_review("pending"))
        if urlparse(self.path).path == "/api/cura":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            try:
                return self._json(send_to_cura(body.get("path", ""), body.get("part", "")))
            except FileNotFoundError as e:
                return self._json({"error": f"not found: {e}"}, 404)
            except Exception as e:
                return self._json({"error": repr(e)}, 500)
        if urlparse(self.path).path == "/api/notes/reply":
            nid = parse_qs(urlparse(self.path).query).get("id", [None])[0]
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            notes = _notes()
            for n in notes:
                if n.get("id") == nid:
                    msg = dict(who="you", text=body.get("text", ""), time=time.strftime("%Y-%m-%d %H:%M:%S"))
                    if body.get("selection"):
                        msg["selection"] = body["selection"]          # features selected when replying
                    n.setdefault("thread", []).append(msg)
                    n["status"] = "open"                   # a reply re-opens it for the next review
                    _save_notes(notes)
                    return self._json(n)
            return self._json({"error": "no such note"}, 404)
        if urlparse(self.path).path != "/api/notes":
            return self._json({"error": "not found"}, 404)
        n = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        n["id"] = uuid.uuid4().hex[:8]
        n["root"] = BROWSE                                 # file paths in the note are relative to this folder
        n["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        notes = _notes()
        notes.append(n)
        _save_notes(notes)
        self._json(n)

    def do_PUT(self):
        u = urlparse(self.path)
        if u.path != "/api/notes":
            return self._json({"error": "not found"}, 404)
        nid = parse_qs(u.query).get("id", [None])[0]
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        notes = _notes()
        for n in notes:
            if n.get("id") == nid:
                if "callout" in body and len(body) == 1:      # a constraint label was dragged: layout only
                    n["callout"] = body["callout"]
                    _save_notes(notes)
                    return self._json(n)
                n["note"] = body.get("note", n.get("note"))
                n["edited"] = time.strftime("%Y-%m-%d %H:%M:%S")
                _save_notes(notes)
                return self._json(n)
        self._json({"error": "no such note"}, 404)

    def do_DELETE(self):
        u = urlparse(self.path)
        if u.path == "/api/orient":
            q = parse_qs(u.query)
            d = _orients()
            d.pop(f"{q.get('file', [''])[0]}::{q.get('part', [''])[0]}", None)
            _save_orients(d)
            return self._json(d)
        if u.path != "/api/notes":
            return self._json({"error": "not found"}, 404)
        nid = parse_qs(u.query).get("id", [None])[0]
        notes = [n for n in _notes() if nid not in (None, n.get("id"))] if nid else []
        _save_notes(notes)
        self._json({"ok": True, "left": len(notes)})


if __name__ == "__main__":
    av = sys.argv
    if "--review" in av:                                       # agent: --review working|log|done ["message"]
        i = av.index("--review")
        print(json.dumps(set_review(av[i + 1], av[i + 2] if len(av) > i + 2 and not av[i + 2].startswith("--") else None)))
        sys.exit(0)
    if "--orient" in av:                                       # agent: --orient [filter] -> overhang report
        i = av.index("--orient")
        print(orient_report(av[i + 1] if len(av) > i + 1 and not av[i + 1].startswith("--") else None))
        sys.exit(0)
    print(f"comment-cad: http://localhost:{PORT}  (designs from {BROWSE}; comments and state in {OUT})")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
