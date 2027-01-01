#!/usr/bin/env python3
"""Checks for the case.

    python check.py compare out ../stl        distance between new parts and the published ones (about a minute).
                                              Add part names, such as: shell base, to check only those

fit() runs in every build: closed parts, room for the NanoPi, the magnet, the sleeves, pins and screws."""
import math, sys
from pathlib import Path
import numpy as np
from shapes import CS, Solid, along_y, box, cyl, hexagon, mirrored, opened, outline, offset, prism, rect, rrect, read_stl, solid_from_stl

NAMES = ('shell', 'base', 'sma-sleeve-small', 'sma-sleeve-large', 'shell-two-colour-body', 'shell-two-colour-logo')


# ---------------------------------------------------------------- does everything fit together
def metal(c):
    """Simple model of the NanoPi's metal housing with its two side windows."""
    s = prism(rrect(c.METAL_WIDTH, c.METAL_WIDTH, c.METAL_CORNER, 0, c.METAL_Y), 0, c.METAL_HEIGHT)
    w = rrect(36, 11.8, 1.1, c.METAL_Y, 14.1).extrude(4).transform([[0, 0, 1, c.METAL_WIDTH/2 - 1.6], [1, 0, 0, 0], [0, 1, 0, 0]])
    return s - mirrored(w)


def fit(c, parts):
    """c = the module case.py with its sizes, parts = the solids. Stops with a message if something does not fit."""
    bad = []; rows = []
    def test(name, value, limit, ok=None):
        good = (value <= limit) if ok is None else ok; rows.append((name, value, good))
        if not good: bad.append(name)
    shell, base = parts['shell'], parts['base']; h = c.base_height(); up = shell.translate([0, 0, h]); m = metal(c); y = c.CLIP_Y
    for n, s in parts.items():
        if 'logo' not in n: test(f'{n}: pieces', len(s.decompose()), 1)
    clip = mirrored(box(24, 29.2, y - c.CLIP_WIDTH/2 - .4, y + c.CLIP_WIDTH/2 + .4, 0, 23))
    test('NanoPi in place, overlap with the shell (mm3)', (shell ^ m).volume(), .05)
    test('NanoPi pushed in from below, without the clips (mm3)', max(((shell - clip) ^ m.translate([0, 0, -float(d)])).volume() for d in np.linspace(0, 30, 16)), .05)
    test('NanoPi and base (mm3)', (base ^ m.translate([0, 0, h])).volume(), .05)
    test('shell on the base (mm3)', (base ^ up).volume(), .05)
    a, b = offset(outline(shell, .3), .1), outline(base, h - .1)
    test('base stands out past the shell (mm2)', (b - a).area(), .05)
    ring = lambda top: cyl(c.MAGNET_OUTER/2, c.MAGNET_FLOOR, top, 192) - cyl(c.MAGNET_INNER/2, 0, top + 1, 192)
    test('magnet ring put in from above (mm3)', (base ^ ring(h + 9)).volume(), .05)
    test('magnet ring under shell and NanoPi (mm3)', ((up + m.translate([0, 0, h])) ^ ring(c.MAGNET_FLOOR + c.MAGNET_THICK)).volume(), .05)
    wall = opened(outline(base, h/2) - CS.circle((c.MAGNET_OUTER + c.MAGNET_GAP_OUTER)/2, 192), .3)
    pocket = CS.circle((c.MAGNET_OUTER + c.MAGNET_GAP_OUTER)/2 + .8, 192)
    test('wall around the magnet under 0.8 mm (mm2)', (pocket - outline(base, h/2)).area(), .05)
    ears = sum(((cyl(c.INSERT_HOLE/2 + .9, .5, 4, 64) - cyl(c.INSERT_HOLE/2 + .05, 0, 5, 64)).translate([x, q, 0]) - shell for x, q in c.SCREWS), Solid())
    test('plastic around the inserts under 0.9 mm (mm3)', ears.volume(), .05)
    heads = sum(((cyl(c.SCREW_HEAD/2 + .7, 0, 1.5, 64) - cyl(c.SCREW_HEAD/2 + .05, -1, 2, 64)).translate([x, q, 0]) ^ ring(3) for x, q in c.SCREWS), Solid())
    test('screw heads too close to the magnet (mm3)', heads.volume(), .05)
    length = c.sleeve_length()
    for n in ('small', 'large'):
        s = parts[f'sma-sleeve-{n}']; worst = worst_hex = 0.
        for t in np.linspace(-15.5, 0, 32):        # the last 15.5 mm are straight; before that the sleeve is turned past the top cable guide
            go = lambda q: mirrored(c.at_antenna(q.transform([[1, 0, 0, 0], [0, 0, 1, -length - c.SMA_LEDGE + float(t)], [0, 1, 0, c.SMA_Z]])))
            worst = max(worst, (go(s) ^ shell).volume()); worst_hex = max(worst_hex, (go(prism(hexagon(c.SLEEVE_HEX[n] - .1), 0, c.SLEEVE_HEX_DEPTH)) ^ shell).volume())
        test(f'{n} sleeve, straight last 15.5 mm (mm3)', worst, .05); test(f'{n} connector hexagon, same way (mm3)', worst_hex, .05)
        thin = (c.SLEEVE_WIDTH - c.SLEEVE_HEX[n]/math.cos(math.radians(30)))/2
        test(f'{n} sleeve, side wall, at least 0.8 mm (mm)', round(thin, 2), 0, thin >= .8)
    test('step that holds the hexagon, at least 0.5 mm (mm)', round(min(c.SLEEVE_HEX.values())/2 - c.SMA_HOLE/2, 2), 0, min(c.SLEEVE_HEX.values()) - c.SMA_HOLE >= 1)
    washer = mirrored(c.at_antenna(along_y((CS.circle(5, 96) - CS.circle(max(4.8, c.SMA_HOLE/2), 96)).translate([0, c.SMA_Z]), -.1, 0)))
    test('washer has no flat face to sit on (mm3)', (washer - shell).volume(), .05)
    pins = Solid()
    for side, q in c.BUTTONS.values():
        t = Solid.cylinder(c.SHELL_WIDTH/2 - 22.3, c.BUTTON_HOLE/2 - .03, c.BUTTON_HOLE/2 - .03, 64).rotate([0, 90, 0]).translate([25, q, c.BUTTON_Z]); pins += t if side > 0 else t.mirror([1, 0, 0])
    test('pin holes for the buttons blocked (mm3)', (pins ^ shell).volume(), .05)
    if 'shell-two-colour-logo' in parts:
        b, l = parts['shell-two-colour-body'], parts['shell-two-colour-logo']
        test('logo and shell overlap (mm3)', abs((b ^ l).volume()), .05); test('gap between logo and shell (mm3)', abs((shell - b - l).volume()), .05)
        test('logo touches the NanoPi (mm3)', max((l ^ m.translate([0, 0, -float(d)])).volume() for d in np.linspace(0, 30, 16)), .05)
    for n, v, g in rows: print(f'  {"ok " if g else "BAD"} {n}: {v:.3g}')
    if bad: raise SystemExit('Does not fit: ' + '; '.join(bad))


# ---------------------------------------------------------------- compare with published files
def inside(p, v, f):
    """True for points inside a mesh (winding number)."""
    t = v[f]; out = np.zeros(len(p))
    for i, q in enumerate(p):
        a, b, c = (t[:, k] - q for k in range(3)); la, lb, lc = (np.linalg.norm(x, axis=1) for x in (a, b, c))
        out[i] = np.arctan2(np.einsum('ij,ij->i', a, np.cross(b, c)), la*lb*lc + np.einsum('ij,ij->i', a, b)*lc + np.einsum('ij,ij->i', b, c)*la + np.einsum('ij,ij->i', c, a)*lb).sum()/(2*math.pi)
    return out > .5


def distances(a, b, n=12000):
    """Distance from the surface of mesh a (all corners and n more points) to mesh b. Faces inside a that have no thickness are not a surface and are left out."""
    import trimesh
    from trimesh.proximity import closest_point
    (v, f), t = a, a[0][a[1]]; near = t*.98 + t.mean(1, keepdims=True)*.02
    _, first = np.unique(f.ravel(), return_index=True)
    w = np.linalg.norm(np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]), axis=1); normal = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])/np.maximum(w, 1e-12)[:, None]
    rng = np.random.default_rng(1); k = rng.choice(len(f), n, p=w/w.sum()); r = rng.random((n, 2)); r[r.sum(1) > 1] = 1 - r[r.sum(1) > 1]
    p = np.vstack([near.reshape(-1, 3)[first], t[k, 0] + r[:, :1]*(t[k, 1] - t[k, 0]) + r[:, 1:]*(t[k, 2] - t[k, 0])]); face = np.r_[first//3, k]
    m = trimesh.Trimesh(*b, process=False); d = np.concatenate([closest_point(m, q)[1] for q in np.array_split(p, len(p)//20000 + 1)])
    far = np.where((d > .03) & (w[face] > 1e-9))[0]; d[(d > .03) & (w[face] <= 1e-9)] = 0
    if len(far):
        e = normal[face[far]]*.004; real = inside(p[far] + e, *a) != inside(p[far] - e, *a); d[far[~real]] = 0
        return d, p, int((~real).sum())
    return d, p, 0


def compare(new, old, names=NAMES):
    print(f'{"part":24s}{"volume new":>12s}{"published":>12s}{"only new":>10s}{"only publ.":>11s}{"largest distance":>18s}{"points over 0.05":>18s}')
    for n in names:
        if not (Path(new)/f'{n}.stl').exists() or not (Path(old)/f'{n}.stl').exists(): continue
        pa, pb = Path(new)/f'{n}.stl', Path(old)/f'{n}.stl'; A, B = read_stl(pa), read_stl(pb)
        try: a, b = solid_from_stl(pa), solid_from_stl(pb); va, vb, x, y = a.volume(), b.volume(), (a - b).volume(), (b - a).volume()
        except SystemExit: va, vb = [abs(np.einsum('ij,ij->i', v[f][:, 0], np.cross(v[f][:, 1], v[f][:, 2])).sum()/6) for v, f in (A, B)]; x = y = float('nan')
        rows = [distances(A, B), distances(B, A)]; d = np.concatenate([r[0] for r in rows]); p = np.vstack([r[1] for r in rows])
        print(f'{n:24s}{va:12.1f}{vb:12.1f}{x:10.2f}{y:11.2f}{d.max():15.3f} mm{100*(d > .05).mean():16.2f} %')
        seen = []
        for i in np.argsort(-d):
            if d[i] < .05 or len(seen) > 5: break
            if all(np.linalg.norm(p[i] - q) > 3 for q in seen): seen.append(p[i]); print(f'    {d[i]:.3f} mm near x {p[i][0]:.1f}, y {p[i][1]:.1f}, z {p[i][2]:.1f}')
    sys.stdout.flush()


if __name__ == '__main__':
    if len(sys.argv) > 3 and sys.argv[1] == 'compare': compare(sys.argv[2], sys.argv[3], sys.argv[4:] or NAMES)
    else: raise SystemExit(__doc__)
