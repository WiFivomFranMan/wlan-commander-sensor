"""Small helpers for case.py: flat shapes, solids, text, SVG and STL files."""
import math, struct
import numpy as np
import manifold3d as m3
CS, Solid, Mesh64, ROUND = m3.CrossSection, m3.Manifold, m3.Mesh64, m3.JoinType.Round


# ---------------------------------------------------------------- flat shapes
def poly(p):
    """Polygon from corner points, in any direction."""
    a = sum(p[i][0]*p[(i + 1) % len(p)][1] - p[(i + 1) % len(p)][0]*p[i][1] for i in range(len(p)))
    return CS([list(p) if a > 0 else list(p)[::-1]])
def rect(x0, x1, y0, y1): return CS([[(x0, y0), (x1, y0), (x1, y1), (x0, y1)]])
def rrect(w, l, r, cx=0., cy=0., n=28):
    return CS([[(sx*(w/2 - r) + cx + r*math.cos(math.radians(a + 90*i/n)), sy*(l/2 - r) + cy + r*math.sin(math.radians(a + 90*i/n)))
                for sx, sy, a in ((1, 1, 0), (-1, 1, 90), (-1, -1, 180), (1, -1, 270)) for i in range(n + 1)]])
def hexagon(flats): return CS.circle(flats/math.sqrt(3), 6)
def offset(c, d, n=0): return c.offset(d, ROUND, 2., n)
def blend(c, r): return offset(offset(c, r), -r)               # rounds inside corners
def opened(c, r, n=0): return offset(offset(c, -r, n), r, n)   # rounds outside corners, drops thin strips


# ---------------------------------------------------------------- solids
def prism(c, z0, z1): return c.extrude(z1 - z0).translate([0, 0, z0])
def along_y(c, y0, y1): return c.extrude(y1 - y0).rotate([90, 0, 0]).translate([0, y1, 0])   # c is drawn as (x, z)
def along_x(c, x0, x1): return c.extrude(x1 - x0).transform([[0, 0, 1, x0], [1, 0, 0, 0], [0, 1, 0, 0]])   # c is (y, z)
def box(x0, x1, y0, y1, z0, z1): return Solid.cube([x1 - x0, y1 - y0, z1 - z0]).translate([x0, y0, z0])
def cyl(r, z0, z1, n=96): return Solid.cylinder(z1 - z0, r, r, n).translate([0, 0, z0])
def mirrored(s): return s + s.mirror([1, 0, 0])


def arc_loft(rings, zs):
    """Solid through outlines with the same number of points."""
    n = len(rings[0]); k = len(rings); v = [(x, y, z) for ring, z in zip(rings, zs) for x, y in ring]; f = []
    for a in range(0, (k - 1)*n, n):
        for i in range(n): j = (i + 1) % n; f += [(a + i, a + n + j, a + n + i), (a + i, a + j, a + n + j)]
    for t in m3.triangulate([np.array(rings[0], float)]): f.append((t[2], t[1], t[0]))
    for t in m3.triangulate([np.array(rings[-1], float)]): f.append(tuple((k - 1)*n + q for q in t))
    s = Solid(Mesh64(np.array(v, float), np.array(f, np.uint64)))
    if not s.num_tri(): raise SystemExit(f'loft failed: {s.status()}')
    return s


def clean(s, least=.03):
    """Drops specks that are smaller than a nozzle dot."""
    c = [x for x in s.decompose() if abs(x.volume()) > least]
    return Solid.compose(c) if len(c) > 1 else c[0]


def outline(s, z):
    """Outer edge of a solid at height z, holes filled."""
    return CS([p for p in s.slice(z).to_polygons() if sum(a[0]*b[1] - b[0]*a[1] for a, b in zip(p, np.roll(p, -1, 0))) > 0])


# ---------------------------------------------------------------- text: plain line letters, no font file needed
LETTERS = {
 'A': '0,0 2,6 4,0;.7,2 3.3,2', 'B': '0,0 0,6 2.6,6 3.6,5.3 3.6,3.9 2.6,3.2 0,3.2;2.6,3.2 4,2.4 4,.8 2.8,0 0,0', 'C': '4,5 3,6 1,6 0,5 0,1 1,0 3,0 4,1',
 'D': '0,0 0,6 2.5,6 4,4.5 4,1.5 2.5,0 0,0', 'E': '4,6 0,6 0,0 4,0;0,3.1 3,3.1', 'F': '4,6 0,6 0,0;0,3.1 3,3.1', 'G': '4,5 3,6 1,6 0,5 0,1 1,0 3,0 4,1 4,2.8 2.3,2.8',
 'H': '0,0 0,6;4,0 4,6;0,3 4,3', 'I': '0,0 0,6', 'J': '3.5,6 3.5,1 2.5,0 1,0 0,1', 'K': '0,0 0,6;4,6 0,2.4;1.3,3.6 4,0', 'L': '0,6 0,0 3.6,0', 'M': '0,0 0,6 2.5,2 5,6 5,0',
 'N': '0,0 0,6 4,0 4,6', 'O': '1,0 0,1 0,5 1,6 3,6 4,5 4,1 3,0 1,0', 'P': '0,0 0,6 3,6 4,5.2 4,3.5 3,2.7 0,2.7', 'Q': '1,0 0,1 0,5 1,6 3,6 4,5 4,1 3,0 1,0;2.4,1.6 4.2,-.4',
 'R': '0,0 0,6 3,6 4,5.2 4,3.7 3,2.9 0,2.9;2,2.9 4,0', 'S': '4,5.1 3,6 1,6 0,5.1 0,4 1,3.2 3,2.8 4,2 4,.9 3,0 1,0 0,.9', 'T': '0,6 4,6;2,6 2,0', 'U': '0,6 0,1 1,0 3,0 4,1 4,6',
 'V': '0,6 2,0 4,6', 'W': '0,6 1.4,0 2.8,5 4.2,0 5.6,6', 'X': '0,0 4,6;0,6 4,0', 'Y': '0,6 2,3 4,6;2,3 2,0', 'Z': '0,6 4,6 0,0 4,0',
 '0': '1,0 0,1 0,5 1,6 3,6 4,5 4,1 3,0 1,0', '1': '0,4.6 1.6,6 1.6,0', '2': '0,5 1,6 3,6 4,5 4,3.8 0,0 4,0', '3': '0,6 4,6 2,3.6 3.2,3.5 4,2.6 4,1 3,0 1,0 0,.9',
 '4': '3,0 3,6 0,1.8 4.2,1.8', '5': '3.7,6 .3,6 0,3.3 2.6,3.6 4,2.6 4,1 2.9,0 1,0 0,.8', '6': '3.6,6 1.6,5.2 0,2.8 0,1 1,0 3,0 4,1 4,2.4 3,3.4 1,3.4 0,2.4', '7': '0,6 4,6 1.4,0',
 '8': '1,3.2 .2,4 .2,5.2 1,6 3,6 3.8,5.2 3.8,4 3,3.2 1,3.2 0,2.3 0,.9 1,0 3,0 4,.9 4,2.3 3,3.2', '9': '.4,0 2.4,.8 4,3.2 4,5 3,6 1,6 0,5 0,3.6 1,2.6 3,2.6 4,3.6',
 '-': '0,2.8 2.4,2.8', '.': '0,0 0,.05', '/': '0,-.3 2.6,6.3', '+': '0,2.8 3.2,2.8;1.6,1.2 1.6,4.4'}


def line(points, width):
    c = CS.circle(width/2, 24); s = CS()
    for a, b in zip(points, points[1:]): s += CS.batch_hull([c.translate(a), c.translate(b)])
    return s


def text_shape(t, height, stroke=None):
    """Text centred on 0, 0. height = capital letters. Strokes are at least 0.6 mm, so a 0.4 mm nozzle can print them."""
    stroke = stroke or max(.6, .17*height); k = (height - stroke)/6; x = 0.; out = CS()
    for ch in t.upper():
        if ch == ' ': x += 3*k + stroke; continue
        if ch not in LETTERS: raise SystemExit(f'There is no letter for "{ch}". Use A-Z, 0-9 and - . / +, or an SVG file.')
        lines = [[tuple(float(q)*k for q in p.split(',')) for p in l.split()] for l in LETTERS[ch].split(';')]
        for l in lines: out += line([(x + a, b) for a, b in l], stroke)
        x += max(p[0] for l in lines for p in l) + 2*stroke
    b = out.bounds(); return out.translate([-(b[0] + b[2])/2, -(b[1] + b[3])/2])


def svg_shape(path, width):
    """Filled shapes of an SVG file, as one flat shape of the given width. White shapes cut holes.
    Lines without filling, pictures and text are ignored: turn them into filled paths first."""
    from svgelements import SVG, Path as SvgPath, Shape, Move
    out = CS()
    for e in SVG.parse(str(path)).elements():
        if not isinstance(e, Shape) or e.fill.value is None or e.fill.alpha == 0: continue
        rings = []
        for sub in SvgPath(e).as_subpaths():
            pts = []
            for seg in SvgPath(sub):
                if isinstance(seg, Move) or seg.start is None: continue
                n = 1 if type(seg).__name__ in ('Line', 'Close') else 16
                pts += [seg.point(i/n) for i in range(n)]
            if len(pts) > 2: rings.append([(float(p.x), -float(p.y)) for p in pts])
        if not rings: continue
        c = CS(rings, m3.FillRule.EvenOdd if e.values.get('fill-rule') == 'evenodd' else m3.FillRule.NonZero)
        white = min(e.fill.red, e.fill.green, e.fill.blue) > 240
        out = out - c if white else out + c
    if out.area() <= 0: raise SystemExit(f'No filled shapes found in {path}')
    b = out.bounds(); k = width/(b[2] - b[0]); out = out.translate([-(b[0] + b[2])/2, -(b[1] + b[3])/2]).scale([k, k])
    out = opened(out, .2); out = blend(out, .22)                # nothing thinner than one line, no gap under 0.44 mm
    small = [c for c in out.decompose() if c.area() > .35]
    if not small: raise SystemExit('Everything in this logo is too fine to print.')
    return CS([p for c in small for p in c.to_polygons()])


# ---------------------------------------------------------------- STL
def arrays(s):
    q = s.to_mesh64(); v, f = np.asarray(q.vert_properties[:, :3]), np.array(q.tri_verts).astype(np.int64)
    if len(q.merge_from_vert): k = np.arange(len(v)); k[q.merge_from_vert] = q.merge_to_vert; f = k[f]
    return v, f


def open_edges(v, f):
    """Edges that are not shared by exactly two triangles, with points compared by position as a slicer does."""
    u, i = np.unique(np.asarray(v, np.float32), axis=0, return_inverse=True); f = i.ravel()[f]
    e = np.sort(np.r_[f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]], 1)
    return int((np.unique(e, axis=0, return_counts=True)[1] != 2).sum())


def write_stl(s, path):
    """Writes a closed STL file. Flat leftovers are removed with a tolerance of at most 0.012 mm."""
    for tol in (0, .0005, .001, .002, .003, .005, .008, .012):
        v, f = arrays(s.simplify(tol) if tol else s)
        u, i = np.unique(v.astype(np.float32), axis=0, return_inverse=True); f = i.ravel()[f]
        for _ in range(6):                                      # triangles without area, and pairs on the same three points
            f = f[(f[:, 0] != f[:, 1]) & (f[:, 1] != f[:, 2]) & (f[:, 0] != f[:, 2])]
            _, j, n = np.unique(np.sort(f, 1), axis=0, return_inverse=True, return_counts=True); ok = n[j.ravel()] == 1
            if ok.all(): break
            f = f[ok]
        if not open_edges(u, f): break
    else: raise SystemExit(f'{path} is not closed')
    t = u[f]; n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]); n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)
    d = np.zeros(len(f), np.dtype([('n', '<f4', 3), ('v', '<f4', (3, 3)), ('a', '<u2')])); d['n'], d['v'] = n, t
    with open(path, 'wb') as h: h.write(b'NanoPi Zero2 MagSafe case, CC BY 4.0'.ljust(80, b' ') + struct.pack('<I', len(f)) + d.tobytes())


def read_stl(path):
    """Returns points and triangles of a binary STL file."""
    b = open(path, 'rb').read(); n = struct.unpack('<I', b[80:84])[0]
    t = np.frombuffer(b, np.dtype([('n', '<f4', 3), ('v', '<f4', (3, 3)), ('a', '<u2')]), n, 84)['v']
    u, i = np.unique(t.reshape(-1, 3), axis=0, return_inverse=True); return u.astype(float), i.reshape(-1, 3)


def solid_from_stl(path):
    v, f = read_stl(path); s = Solid(Mesh64(v, f.astype(np.uint64)))
    if not s.num_tri(): raise SystemExit(f'{path}: {s.status()}')
    return s
