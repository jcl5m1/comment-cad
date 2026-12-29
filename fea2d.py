"""2D plane-stress FEA for the CAD viewer (runs on the compute box: gmsh + scikit-fem).

job.json (written by viewer/server.py, all in the 2D section frame, mm / N / MPa):
  parts: [{name, include, brep (included parts), rings (rigid parts: list of closed polylines [[u,v],...]),
           thickness, E, nu, anchors: {u, v, rot} (rigid parts: True = fixed), bond (rigid: glued, holds tension too)}]
  forces: [{part, point [u,v], vec [Fu,Fv]}]
  contact_tol (mm), mesh_size (mm, optional)
Included parts are meshed (bonded to each other where they touch or overlap). Rigid (excluded) parts are 3-DOF bodies
(u, v, rotation about the section normal); included-part boundary nodes on or inside a rigid section are tied to it
with compression-only contact (iterated: ties that pull are released). Prints "PROGRESS {json}" lines.
Writes result.json next to job.json.
"""
import json
import math
import os
import sys
import time

import gmsh
import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla
import skfem as fem
from skfem.helpers import ddot, sym_grad, trace

T0 = time.time()


def progress(stage, **kw):
    print("PROGRESS " + json.dumps(dict(stage=stage, t=round(time.time() - T0, 2), **kw)), flush=True)


def seg_dist(P, rings):
    """distance from points P (n,2) to the polygon boundary, and inside flag (even-odd over all rings)"""
    d = np.full(len(P), np.inf)
    near = np.zeros_like(P)
    inside = np.zeros(len(P), bool)
    for r in rings:
        A = np.asarray(r, float)
        B = np.roll(A, -1, axis=0)
        for a, b in zip(A, B):
            ab = b - a
            L2 = ab @ ab or 1e-12
            t = np.clip(((P - a) @ ab) / L2, 0, 1)
            q = a + t[:, None] * ab
            dd = np.hypot(*(P - q).T)
            m = dd < d
            d[m], near[m] = dd[m], q[m]
            # even-odd ray cast (+u direction)
            c = ((a[1] > P[:, 1]) != (b[1] > P[:, 1]))
            xint = a[0] + (P[:, 1] - a[1]) * (b[0] - a[0]) / ((b[1] - a[1]) or 1e-12)
            inside ^= c & (P[:, 0] < xint)
    return d, near, inside


def main(job_path):
    job = json.load(open(job_path))
    jdir = os.path.dirname(os.path.abspath(job_path))
    parts = job["parts"]
    inc = [i for i, p in enumerate(parts) if p["include"] and p.get("brep")]
    rig = [i for i, p in enumerate(parts) if not p["include"] and p.get("rings")]
    if not inc:
        raise SystemExit("no included part has a section at this plane")
    progress("meshing")

    # ---- mesh the included sections (bonded where they touch) ----
    gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    gmsh.model.add("s")
    owner = []
    for i in inc:
        for dim, tag in gmsh.model.occ.importShapes(os.path.join(jdir, parts[i]["brep"])):
            if dim == 2:
                owner.append(((dim, tag), i))
    if len(owner) > 1:
        _, mp = gmsh.model.occ.fragment([o[0] for o in owner[:1]], [o[0] for o in owner[1:]])
        surf_part = {}
        for (src, pi), children in zip(owner, mp):
            for d, t in children:
                if d == 2:
                    surf_part.setdefault(t, pi)          # overlap: first part wins
    else:
        surf_part = {owner[0][0][1]: owner[0][1]}
    gmsh.model.occ.synchronize()
    area = sum(gmsh.model.occ.getMass(2, t) for t in surf_part)
    h = job.get("mesh_size") or float(np.clip(math.sqrt(area) / 45, 0.25, 3.0))
    gmsh.option.setNumber("Mesh.CharacteristicLengthMax", h)
    gmsh.option.setNumber("Mesh.CharacteristicLengthMin", h / 6)
    gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 16)
    gmsh.model.mesh.generate(2)
    tags, xyz, _ = gmsh.model.mesh.getNodes()
    xyz = xyz.reshape(-1, 3)[:, :2]
    idx = {t: k for k, t in enumerate(tags)}
    tris, tpart = [], []
    for t in surf_part:
        et, _, en = gmsh.model.mesh.getElements(2, t)
        for typ, nodes in zip(et, en):
            if typ == 2:
                tr = np.array([idx[n] for n in nodes], dtype=np.int64).reshape(-1, 3)
                tris.append(tr)
                tpart += [surf_part[t]] * len(tr)
    gmsh.finalize()
    tri = np.vstack(tris)
    tpart = np.array(tpart)
    used = np.unique(tri)
    remap = -np.ones(len(xyz), dtype=np.int64)
    remap[used] = np.arange(len(used))
    p2 = xyz[used]
    tri = remap[tri]
    # fix orientation (counter-clockwise)
    a, b, c = p2[tri[:, 0]], p2[tri[:, 1]], p2[tri[:, 2]]
    neg = ((b - a)[:, 0] * (c - a)[:, 1] - (b - a)[:, 1] * (c - a)[:, 0]) < 0
    tri[neg] = tri[neg][:, [0, 2, 1]]
    m = fem.MeshTri(p2.T.copy(), tri.T.copy())
    e = fem.ElementVector(fem.ElementTriP2())
    N = None
    progress("assembling", nodes=int(m.p.shape[1]), elements=int(m.t.shape[1]))

    # ---- stiffness, per part (E, nu, thickness) ----
    K = None
    mats = {}
    for i in inc:
        els = np.where(tpart == i)[0]
        if not len(els):
            continue
        E, nu, th = parts[i].get("E", 2000.0), parts[i].get("nu", 0.38), parts[i]["thickness"]
        lam = E * nu / ((1 + nu) * (1 - 2 * nu)); mu = E / (2 * (1 + nu)); lps = 2 * lam * mu / (lam + 2 * mu)
        mats[i] = (mu, lps)
        b_i = fem.Basis(m, e, intorder=4, elements=els)

        @fem.BilinearForm
        def stiff(u, v, w, th=th, mu=mu, lps=lps):
            eu, ev = sym_grad(u), sym_grad(v)
            return th * (2 * mu * ddot(eu, ev) + lps * trace(eu) * trace(ev))
        Ki = stiff.assemble(b_i)
        K = Ki if K is None else K + Ki
    ib = fem.Basis(m, e, intorder=4)
    N = ib.N
    dl = ib.doflocs                                   # (2, N): location of every dof
    comp = np.zeros(N, int); comp[ib.nodal_dofs[1]] = 1
    try:
        comp[ib.facet_dofs[1]] = 1
    except Exception:
        pass
    # boundary dofs
    bnd = np.unique(ib.get_dofs().flatten()) if hasattr(ib, "get_dofs") else np.arange(N)
    nodes_of = {}                                     # location -> (xdof, ydof)
    for dof in bnd:
        key = (round(dl[0, dof], 6), round(dl[1, dof], 6))
        nodes_of.setdefault(key, [None, None])[comp[dof]] = dof
    bnodes = [(k, v) for k, v in nodes_of.items() if None not in v]
    BP = np.array([k for k, _ in bnodes]) if bnodes else np.zeros((0, 2))
    BD = np.array([v for _, v in bnodes], dtype=np.int64) if bnodes else np.zeros((0, 2), np.int64)

    # ---- rigid bodies: candidate tie nodes ----
    nr = len(rig)
    R0 = N
    cand = []                                         # (rigid k, node row, outward normal of the rigid body)
    tol = job.get("contact_tol", 0.35)
    rc = []
    for k, i in enumerate(rig):
        rings = parts[i]["rings"]
        allp = np.vstack([np.asarray(r) for r in rings])
        rc.append(allp.mean(axis=0))
        if not len(BP):
            continue
        d, near, ins = seg_dist(BP, rings)
        for j in np.where(ins | (d < tol))[0]:
            v = (near[j] - BP[j]) if ins[j] else (BP[j] - near[j])
            L = np.hypot(*v)
            cand.append((k, j, v / L if L > 1e-9 else None))
    progress("contact", candidates=len(cand), rigid=nr)

    # ---- loads ----
    f = np.zeros(N + 3 * nr)
    for F in job.get("forces", []):
        pi = F["part"]
        P, V = np.array(F["point"], float), np.array(F["vec"], float)
        if pi in rig:
            k = rig.index(pi); r = P - rc[k]
            f[R0 + 3 * k] += V[0]; f[R0 + 3 * k + 1] += V[1]; f[R0 + 3 * k + 2] += r[0] * V[1] - r[1] * V[0]
        elif pi in inc and len(BP):
            own = np.array([True] * len(BP))
            d = np.hypot(*(BP - P).T)
            sel = np.where(d < 3.0)[0]
            if len(sel) < 2:
                sel = np.argsort(d)[:3]
            for j in sel:
                f[BD[j, 0]] += V[0] / len(sel); f[BD[j, 1]] += V[1] / len(sel)

    # ---- solve with ties (u_node = U + theta x r), compression-only iterations ----
    Kfull = sp.block_diag([K, sp.csr_matrix((3 * nr, 3 * nr))]).tocsr()
    diag = K.diagonal().mean()
    fixed_r = []
    for k, i in enumerate(rig):
        an = parts[i].get("anchors", {})
        for j, nm in enumerate(("u", "v", "rot")):
            if an.get(nm):
                fixed_r.append(R0 + 3 * k + j)
    eps = sp.diags(np.r_[np.zeros(N), np.full(3 * nr, diag * 1e-9)])
    Kfull = (Kfull + eps).tocsr()
    active = np.ones(len(cand), bool)
    warnings = []
    locked_rot = []
    for it in range(25):
        rows, cols, vals = [], [], []
        tied = {}                                     # dof -> (rigid k, node row, component)
        slide = []                                    # frictionless contact nodes: (k, j, n) -> normal tied, tangent free
        for ci, (k, j, nrm) in enumerate(cand):
            if not active[ci]:
                continue
            tied[BD[j, 0]] = (k, j, 0); tied[BD[j, 1]] = (k, j, 1)
            if nrm is not None and not parts[rig[k]].get("bond"):
                slide.append((k, j, nrm))
        slide_j = {(k, j) for k, j, _ in slide}
        free_u = [d for d in range(N) if d not in tied]
        free_r = [d for d in range(R0, R0 + 3 * nr) if d not in fixed_r]
        q_of = {d: n for n, d in enumerate(free_u + free_r)}
        nq = len(q_of)
        for d in free_u + free_r:
            rows.append(d); cols.append(q_of[d]); vals.append(1.0)
        # bonded nodes: u = U + theta x r (both components)
        for d, (k, j, c) in tied.items():
            if (k, j) in slide_j:
                continue
            x, y = BP[j] - rc[k]
            base = R0 + 3 * k
            terms = [(base, 1.0), (base + 2, -y)] if c == 0 else [(base + 1, 1.0), (base + 2, x)]
            for rd, w in terms:
                if rd in q_of:
                    rows.append(d); cols.append(q_of[rd]); vals.append(w)
        # frictionless contact: u = n (rigid motion . n) + t q_t   (slides freely along the surface)
        for k, j, nrm in slide:
            x, y = BP[j] - rc[k]
            base = R0 + 3 * k
            nx, ny = nrm
            tx, ty = -ny, nx
            un = [(base, nx), (base + 1, ny), (base + 2, ny * x - nx * y)]      # normal part of the rigid motion
            qt = nq; nq += 1
            for comp, (nd, td) in enumerate(((nx, tx), (ny, ty))):
                d = BD[j, comp]
                for rd, w in un:
                    if rd in q_of:
                        rows.append(d); cols.append(q_of[rd]); vals.append(nd * w)
                rows.append(d); cols.append(qt); vals.append(td)
        T = sp.csr_matrix((vals, (rows, cols)), shape=(N + 3 * nr, nq))
        Kr = (T.T @ Kfull @ T).tocsc()
        q = spla.spsolve(Kr, T.T @ f)
        z = T @ q
        r = Kfull @ z - f                             # constraint forces (on the nodes, from the rigid bodies)
        changed = 0
        if os.environ.get("FEA_DEBUG") and it == 0:
            for ci, (k, j, nrm) in enumerate(cand):
                if nrm is not None:
                    P_ = BP[j] - rc[k]
                    print("DBG", parts[rig[k]]["name"][:8], "ang %.0f" % math.degrees(math.atan2(P_[0], -P_[1])),
                          "n (%.2f %.2f)" % tuple(nrm), "r (%.2f %.2f)" % (r[BD[j, 0]], r[BD[j, 1]]),
                          "fn %.3f" % (r[BD[j, 0]] * nrm[0] + r[BD[j, 1]] * nrm[1]))
        for ci, (k, j, nrm) in enumerate(cand):
            if not active[ci] or nrm is None or parts[rig[k]].get("bond"):
                continue                              # bonded supports never let go
            fn = r[BD[j, 0]] * nrm[0] + r[BD[j, 1]] * nrm[1]
            if fn < -1e-6 * max(1.0, np.abs(f).max()):
                active[ci] = False; changed += 1
        # a rigid body nothing resists in rotation (round part on frictionless contact) spins without bound: lock it
        for k in range(nr):
            rd = R0 + 3 * k + 2
            if rd not in fixed_r and abs(z[rd]) > 0.05:
                fixed_r.append(rd); locked_rot.append(parts[rig[k]]["name"]); changed += 1
        progress("solving", iteration=it + 1, released=changed, active=int(active.sum()))
        if not changed:
            break
    else:
        warnings.append("contact iterations did not converge")
    u = z[:N]
    R = z[N:].reshape(-1, 3) if nr else np.zeros((0, 3))
    if nr:
        for k, i in enumerate(rig):
            if np.abs(R[k][:2]).max() > 1e3:
                warnings.append(f"{parts[i]['name']} is barely held (free to move): anchor it or add contact")
        for nm in sorted(set(locked_rot)):
            warnings.append(f"{nm}: nothing resists its rotation (round part, frictionless contact), so its in-plane rotation was locked")

    # ---- stresses ----
    progress("stress")
    gr = ib.interpolate(u).grad
    vm_el = np.zeros(m.t.shape[1])
    for i, (mu, lps) in mats.items():
        els = tpart == i
        exx, eyy, exy = gr[0, 0][els], gr[1, 1][els], 0.5 * (gr[0, 1][els] + gr[1, 0][els])
        tr = exx + eyy
        sxx, syy, sxy = 2 * mu * exx + lps * tr, 2 * mu * eyy + lps * tr, 2 * mu * exy
        vm_el[els] = np.sqrt(sxx ** 2 - sxx * syy + syy ** 2 + 3 * sxy ** 2).max(axis=1)
    nv = m.p.shape[1]
    acc = np.zeros(nv); cnt = np.zeros(nv)
    for kcol in range(3):
        np.add.at(acc, m.t[kcol], vm_el); np.add.at(cnt, m.t[kcol], 1)
    vm_n = acc / np.maximum(cnt, 1)
    ux, uy = u[ib.nodal_dofs[0]], u[ib.nodal_dofs[1]]
    strain = np.zeros(m.t.shape[1])
    for i in mats:
        strain[tpart == i] = vm_el[tpart == i] / parts[i].get("E", 2000.0)
    per_part = []
    span = float(np.ptp(m.p, axis=1).max())
    for i in inc:
        els = tpart == i
        if els.any():
            vtx = np.unique(m.t[:, els])
            vmx = float(vm_el[els].max()); y = parts[i].get("yield")
            per_part.append(dict(name=parts[i]["name"], material=parts[i].get("material", "PETG"), vm_max=vmx,
                                 strain_max=float(strain[els].max()), disp_max=float(np.hypot(ux[vtx], uy[vtx]).max()),
                                 yield_=y, sf=(y / vmx if (y and vmx > 1e-9) else None)))
            if y and vmx > y:
                warnings.append(f"{parts[i]['name']}: {vmx:.0f} MPa is past the {parts[i].get('material', '')} yield (~{y:.0f} MPa): it would yield or break")
    if float(np.hypot(ux, uy).max()) > 0.05 * span:
        warnings.append(f"displacement {np.hypot(ux, uy).max():.1f} mm is large for a {span:.0f} mm part: beyond linear FEA. In reality the "
                        f"geometry changes first (e.g. snap clips spread and let go), so treat these numbers as 'it fails', not as values")
    rigid_out = []
    for k, i in enumerate(rig):
        Fk = np.zeros(2)
        for ci, (kk, j, nrm) in enumerate(cand):
            if kk == k and active[ci]:
                Fk += [r[BD[j, 0]], r[BD[j, 1]]]
        rigid_out.append(dict(name=parts[i]["name"], motion=[float(x) for x in R[k]], contact_force=[float(-x) for x in Fk],
                              contacts=int(sum(1 for ci, c in enumerate(cand) if c[0] == k and active[ci]))))
    res = dict(ok=True, verts=np.round(m.p.T, 4).tolist(), tris=m.t.T.tolist(), tri_part=[parts[i]["name"] for i in tpart],
               vm=np.round(vm_n, 4).tolist(), vm_el=np.round(vm_el, 4).tolist(), disp=np.round(np.c_[ux, uy], 6).tolist(),
               vm_max=float(vm_el.max()), strain_max=float(strain.max()), disp_max=float(np.hypot(ux, uy).max()),
               parts=per_part, rigid=rigid_out, mesh_size=h, nodes=int(nv), elements=int(m.t.shape[1]), dofs=int(N),
               iterations=it + 1, warnings=warnings, seconds=round(time.time() - T0, 2))
    json.dump(res, open(os.path.join(jdir, "result.json"), "w"))
    progress("done", seconds=res["seconds"], dofs=int(N))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except SystemExit as e:
        json.dump(dict(ok=False, error=str(e)), open(os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "result.json"), "w"))
        progress("error", error=str(e))
        sys.exit(1)
