#!/usr/bin/env python3
"""MagSafe case for the NanoPi Zero2 - editable source.

    python case.py                                  build everything into ./out
    python case.py --set WALL_ABOVE_METAL=4.1       change a size without editing this file
    python case.py --logo my-logo.svg               put a logo on the front
    python case.py --text "LAB 7" --place right     put text on the case

All sizes are millimetres. Read AGENTS.md before you change a size marked FIT.

Coordinates: x = left/right, y = front/back, z = up. x 0, y 0 is the centre of the magnet ring.
The NanoPi's centre is at y = -15. The antennas and the logo are at the +y end ("front").
Shell and base each start at z 0. Put together, the shell stands on the base at z = base height.
Almost everything is the same on the left and on the right, so most parts are made for +x and mirrored.
"""
import argparse, ast, math, sys
from pathlib import Path
import numpy as np
from shapes import (CS, Solid, along_y, arc_loft, blend, box, clean, cyl, hexagon, mirrored,
                    offset, opened, outline, poly, prism, rect, rrect, svg_shape, text_shape, write_stl)

# ====================================================================================== SIZES
# --- The NanoPi Zero2 in its metal housing. FIT: measured, do not change for another look.
METAL_WIDTH = 49.7            # square, the larger of the two sides
METAL_HEIGHT = 24.12
METAL_CORNER = 5.0            # corner rounding seen from above
METAL_Y = -15.0               # centre of the NanoPi, seen from the centre of the magnet ring
METAL_GAP = 0.5               # free width around the metal, both sides together
METAL_TOP_GAP = 0.8           # free height between the metal and the four hooks that hold it

# --- Magnet ring and the small alignment magnet. FIT: measure your own magnet.
MAGNET_OUTER = 55.92          # outside diameter
MAGNET_INNER = 46.95          # inside diameter
MAGNET_THICK = 3.98
MAGNET_GAP_OUTER = 0.5        # pocket is this much wider than the ring (diameter)
MAGNET_GAP_INNER = 1.55       # middle island is this much smaller than the ring's hole (diameter)
MAGNET_GAP_TOP = 0.02         # the ring is clamped: nearly no free height
MAGNET_FLOOR = 0.6            # plastic between the ring and the phone. Thinner = stronger pull
ALIGN_WIDTH, ALIGN_LENGTH = 7.4, 16.4   # pocket for the alignment magnet, x and y
ALIGN_Y = -38.0               # its centre
ALIGN_FLOOR = 1.4             # plastic under it

# --- Shell: walls
SHELL_WIDTH = 66.6            # outside, without the antenna corners. +2 makes each side wall 1 mm thicker
SHELL_CORNER = 14.0           # rounding of the corners seen from above
WALL_ABOVE_METAL = 3.1        # wall above the hooks' lower side. +1 makes the walls 1 mm higher
WALL_TOP_ROUND = 3.0          # rounding of the upper outside edge
GRIP_DEPTH, GRIP_HEIGHT, GRIP_Z = 1.5, 18.0, 13.5   # 0 = no hollow; hollow for the fingers: depth, height, middle

# --- Shell: lower plate, and the outline it shares with the base
PLATE_THICK = 4.0             # height of the plate and of the two bars under the port openings
PLATE_EDGE_ROUND = 1.2
COVER_RADIUS = 30.0           # the plate covers the magnet ring with this radius
EAR_RADIUS = 4.3              # plate around the two front screws
WALL_FOOT_ROUND = 8.0         # soft transition from the front wall to the plate

# --- Shell: openings for the plugs (front and back)
PORT_WIDTH = 38.0
PORT_CORNER = 3.0             # wall ends, seen from above
PORT_TOP_ROUND = 1.5          # wall ends, upper edge
SD_X, SD_WIDTH = 2.0, 15.0    # notch for the microSD card in the back bar: left edge, width. FIT
SD_FLOOR = 2.11               # height of the notch floor at the metal. FIT: 1 mm under the card slot
SD_FALL = 0.9                 # the floor falls this much to the outside, room for a fingernail
SD_SCOOP_LEFT, SD_SCOOP_RIGHT = 9.0, 1.2   # how far the shallow finger bowl reaches past the notch

# --- Shell: antennas
SMA_X, SMA_Y, SMA_Z = 30.2, 25.5, 18.0     # middle of the flat face where the washer sits
SMA_ANGLE = 20.0              # antennas lean outward by this many degrees
SMA_HOLE = 6.5                # hole for the connector thread, in the shell and in the sleeves
SMA_BLOCK = 18.6              # width of the block around the connector
SMA_CORNER_ROUND = 4.0        # outer corner of that block, also on the base
SMA_BLOCK_ROUND = 1.2         # its other edges
SMA_BLOCK_FILLET = 2.5        # inside corner between block and front wall
SMA_LEDGE = 1.6               # fixed wall behind the washer. The sleeve stops against it

# --- Sleeves that hold the hexagon of the connector
SLEEVE_HEX = {'small': 8.3, 'large': 8.4}  # across the flats. Connector hexagon + about 0.1 to 0.3
SLEEVE_HEX_DEPTH = 3.2        # FIT: thickness of the connector hexagon
SLEEVE_PANEL = 0.8            # plastic in front of the hexagon
SLEEVE_WIDTH = 12.0           # outside
SLEEVE_GAP = 0.2              # the socket in the shell is this much wider
SLEEVE_MARKS = True           # tiny S or L on the back

# --- Shell: air vents in the side walls
VENT_Y = (-24.4, -14.2, -4.0) # middle of each vent. () = no vents
VENT_Z = (11.5, 14.5, 17.5)   # bottom, middle and top of the arrow shape
VENT_WIDTH = 3.9              # width of the slot
VENT_SWEEP = 1.8              # how pointed the arrow is
VENT_LEAN = 2.0               # slots run at an angle through the wall: y per mm of x
CABLE_POCKET_X = 28.2         # the inside of the side walls is hollow up to this x, room for the cables

# --- Screws, inserts and pegs. FIT: shell and base use the same positions
SCREWS = [(27.5, 22.0), (-27.5, 22.0), (29.1, -19.0), (-29.1, -19.0), (22.0, -43.0), (-22.0, -43.0)]
INSERT_HOLE = 3.3             # for M2.5 heat-set inserts about 3.5 wide
INSERT_DEPTH = 4.5            # insert length 4 + 0.5
INSERT_RELIEF = (6.5, 0.6)    # shallow hollow in the base over each insert: diameter, depth
SCREW_HOLE, SCREW_HEAD = 2.9, 5.4          # M2.5 countersunk
SCREW_HEAD_SINK = 0.3         # the head sits this deep in the base
METAL_SCREWS = 19.5           # the four inner holes, +/- from the NanoPi's centre
PEGS = [(0.0, 14.2), (-12.0, -44.2), (29.2, -27.0), (-29.2, -27.0)]
PEG, PEG_HEIGHT, PEG_GAP = 4.0, 2.0, 0.4   # diameter, height, hole is this much wider

# --- Base
BASE_EDGE_ROUND = 1.4         # lower outside edge

# --- Shell: clips that hold the NanoPi ("release tabs"). FIT: they reach into the metal's side windows
CLIP_Y, CLIP_TOP = -30.0, 20.0
CLIP_WIDTH = 5.0
CLIP_NOSE = 24.3              # the nose reaches inward to this x

# --- Shell: pin holes for the buttons. FIT
BUTTONS = {'RST': (1, -1.2635), 'RCRY': (1, -16.5254), 'MASK': (-1, -1.2635)}   # side, y
BUTTON_Z, BUTTON_HOLE = 7.25, 2.8

# --- Shell: cable guides. side, opens 'up' or 'down', y from, y to, z of the floor or roof, z of the finger tip,
#     brace height at 'y from' and at 'y to', x to which the guide reaches into the wall, y of a wider foot (or None)
GUIDES = [(1, 'down', 0.6, 3.1, 15.9, 13.2, 3.4, 3.4, 29.0, None),
          (1, 'down', -17.4, -15.25, 10.5, 8.85, 1.8, 3.8, 28.25, None),
          (1, 'up', -22.1, -19.8, 8.3, 10.1, 0, 0, 28.25, None),
          (-1, 'down', 0.6, 3.1, 15.9, 13.2, 3.4, 3.4, 29.0, None),
          (-1, 'up', -5.1, -3.1, 8.0, 9.8, 0, 0, 28.25, None),
          (-1, 'down', -9.5, -7.4, 9.7, 7.9, 1.0, 2.6, 28.25, -5.9)]
GUIDE_FINGER = 25.2, 26.2     # the finger stands between these x. The cable lies behind it

# --- Logo or text
LOGO_WIDTH = 25.0             # it is made smaller if it does not fit
LOGO_UP, LOGO_DOWN = 0.4, 0.4 # stands out of the surface, and reaches into it
TEXT_HEIGHT = 5.0             # capital letters. Made smaller if the text does not fit


# ============================================================================ SIZES THAT FOLLOW
def shell_height(): return METAL_HEIGHT + METAL_TOP_GAP + WALL_ABOVE_METAL
def base_height(): return MAGNET_FLOOR + MAGNET_THICK + MAGNET_GAP_TOP
def inside(): return METAL_WIDTH + METAL_GAP
def screw_length(): return max([n for n in (4, 5, 6, 8, 10, 12, 16, 20) if n <= base_height() - SCREW_HEAD_SINK + INSERT_DEPTH], default=4)
def sleeve_length(): return SLEEVE_HEX_DEPTH + SLEEVE_PANEL
def arc_inset(r, t): return r - math.sqrt(max(0., r*r - t*t))    # how far a rounded edge has moved in at height t


# ============================================================================ OUTLINES FROM ABOVE
def cavity2d(): return rrect(inside(), inside(), METAL_CORNER + METAL_GAP/2, 0, METAL_Y)
def wall2d(grow=0.): return rrect(SHELL_WIDTH + 2*grow, SHELL_WIDTH + 2*grow, SHELL_CORNER + grow, 0, METAL_Y)
def front_y(): return METAL_Y + SHELL_WIDTH/2


def plate2d():
    """Walls, round cover over the magnet and the two screw ears, without the antenna blocks."""
    ring = CS([[(COVER_RADIUS*math.cos(math.radians(a)), COVER_RADIUS*math.sin(math.radians(a))) for a in range(0, 360, 3)]])
    o = CS.batch_hull([wall2d(), ring])
    for x, y in SCREWS[:2]:
        o += CS.batch_hull([CS.circle(EAR_RADIUS, 96).translate([x, y]), wall2d()])
    return blend(o, 3.)


def antenna2d():
    """One antenna block (+x): a soft curve from the side wall to the flat antenna face, and back to the front wall."""
    s, c = math.sin(math.radians(SMA_ANGLE)), math.cos(math.radians(SMA_ANGLE))
    (x1, y1), (x0, y0) = [(SMA_X + w*c, SMA_Y - w*s) for w in (SMA_BLOCK/2, -SMA_BLOCK/2)]
    xw, yw = SHELL_WIDTH/2, front_y(); yt = yw - SHELL_CORNER
    dx, dy = x1 - xw, y1 - yt
    r = (dx*dx + dy*dy)/(2*dx); a = math.pi - math.atan2(dy, dx - r)
    curve = [(xw + r - r*math.cos(a*k/48), yt + r*math.sin(a*k/48)) for k in range(49)]
    x2 = x0 - (y0 - yw)/c*s
    return poly(curve + [(x0, y0), (x2, yw), (x2, yw - 6), (xw - 7, yt + 3.5)])


def walls2d():
    o = opened(blend(antenna2d() + wall2d(), SMA_BLOCK_FILLET), SMA_BLOCK_ROUND)
    return o + o.mirror([1, 0])


def antenna_corner2d(o):
    """What is cut off the outer antenna corners to round them. o = outline before. Shell and base use the same cut."""
    zone = rect(SMA_X + .8, 60, 12, 40)
    d = (o - opened(o, SMA_CORNER_ROUND, 96)) ^ (zone + zone.mirror([1, 0]))
    d = CS([p for c in d.decompose() if c.area() > .05 for p in c.to_polygons()])
    return offset(offset(d, -.02), .021)


# ============================================================================ PARTS OF THE SHELL
def at_antenna(s):
    """Takes a solid drawn around the antenna axis (axis = y, flat face = y 0) to its place on the +x side."""
    return s.rotate([0, 0, -SMA_ANGLE]).translate([SMA_X, SMA_Y, 0])


def sleeve2d(gap=0.):
    """Cross section of the sleeve (gap 0) around the antenna axis."""
    w = SLEEVE_WIDTH/2; return poly([(-w, .6 - w), (w, .6 - w), (w, w - 3.9), (w - 3.4, w - .5), (3.4 - w, w - .5), (-w, w - 3.9)])


def antenna_cuts():
    """Hole for the thread and the straight passage for the sleeve. Both have a roof that prints without support."""
    r = SMA_HOLE/2; w = (SLEEVE_WIDTH + SLEEVE_GAP)/2; tip = r*math.sqrt(2)
    hole = CS.batch_hull([CS.circle(r, 96), poly([(-.01, tip - .02), (.01, tip - .02), (0, tip)])])
    socket = poly([(-w, .6 - w), (w, .6 - w), (w, w - 3.95), (0, 2*w - 3.95), (-w, w - 3.95)])
    return mirrored(at_antenna(along_y(hole.translate([0, SMA_Z]), -35, 14) + along_y(socket.translate([0, SMA_Z]), -35, -SMA_LEDGE)))


def port_cut(side):
    """Opening for the plugs at the front (side 1) or the back (-1)."""
    h = shell_height(); o = rrect(PORT_WIDTH, 30, PORT_CORNER, 0, METAL_Y + side*(SHELL_WIDTH/2 - 1.8)); n = 10
    s = prism(o, PLATE_THICK, h + 2 + PLATE_THICK)
    for i in range(n):
        t = PORT_TOP_ROUND*i/n
        s += prism(offset(o, arc_inset(PORT_TOP_ROUND, t)), h - PORT_TOP_ROUND + t, h - PORT_TOP_ROUND + t + PORT_TOP_ROUND/n + .01)
    return s


def sd_cut():
    """Notch for the microSD card in the back bar, with a shallow bowl for the finger."""
    x0, x1, floor = SD_X, SD_X + SD_WIDTH, SD_FLOOR; xc = (x0 + x1)/2
    yin, yout = METAL_Y - inside()/2, METAL_Y - SHELL_WIDTH/2
    def cut(y0, y1, z): return along_y(rrect(SD_WIDTH, 12 - z, 1.2, xc, (12 + z)/2), y0, y1)
    s = Solid.batch_hull([cut(yin - .005, yin + .005, floor), cut(yout - .005, yout + .005, floor - SD_FALL)])
    s += cut(yin, yin + 20, floor) + cut(yout - 20, yout, floor - SD_FALL)
    a, b = x0 - SD_SCOOP_LEFT, x1 + SD_SCOOP_RIGHT; h = PLATE_THICK - floor; c = (b - a)/2; r = (h*h + c*c)/(2*h)
    bowl = CS.circle(r, 256).translate([(a + b)/2, floor + r]) ^ rect(a - .5, b + .5, floor - 1, floor + h + .1)
    s += along_y(bowl, yout - 5, yin + 5)
    y0, y1, e = METAL_Y - 61.5, METAL_Y - 1.5, .8       # .8 mm bevel along the rim
    s += Solid.batch_hull([box(x0, x1, y0, y1, PLATE_THICK - e - .01, PLATE_THICK - e + .01), box(x0 - e, x1 + e, y0, y1, PLATE_THICK - .01, PLATE_THICK + .01)])
    return s + box(x0 - e, x1 + e, y0, y1, PLATE_THICK, PLATE_THICK + 8)


def grip_cut():
    """Hollow for the fingers on the +x wall. Runs out softly on all sides."""
    if GRIP_DEPTH <= 0: return Solid()
    ys = np.linspace(METAL_Y + 19, METAL_Y - 19, 129); zs = np.linspace(GRIP_Z - GRIP_HEIGHT/2, GRIP_Z + GRIP_HEIGHT/2, 97)
    far = SHELL_WIDTH/2 + 37; rings = []
    for z in zs:
        d = GRIP_DEPTH*(1 + math.cos(math.pi*(z - GRIP_Z)/(GRIP_HEIGHT/2)))/2
        fade = np.clip((abs(ys - METAL_Y) - 11)/8, 0, 1)
        rings.append([(SHELL_WIDTH/2 - d*(1 + math.cos(math.pi*f))/2, y) for y, f in zip(ys, fade)] + [(far, ys[-1]), (far, ys[0])])
    return arc_loft(rings, zs)


def hooks():
    """Four hooks over the upper corners of the metal housing. They fade out at both ends."""
    ri, c = METAL_CORNER + METAL_GAP/2, METAL_WIDTH/2 - METAL_CORNER; z0, h = METAL_HEIGHT + METAL_TOP_GAP, shell_height(); out = Solid()
    def piece(k, n, deg):
        land, reach = 2.*k, 3.*k                        # flat underside, then 45 degrees up
        return Solid.revolve(poly([(ri, z0), (ri - land, z0), (ri - reach, z0 + reach - land), (ri - reach, h), (ri + 2, h), (ri + 2, z0)]), n, deg)
    turn, fade, n = 114., 16., 16; step = fade/n; mid = turn - 2*fade
    for sx in (-1, 1):
        for sy in (-1, 1):
            a0 = math.degrees(math.atan2(sy, sx)) - turn/2
            s = piece(1., 96, mid).rotate([0, 0, a0 + fade])
            for e in range(n):
                k = max(.1, math.cos(math.pi/2*(e + 1)/n))
                for a in (a0 + fade - (e + 1)*step, a0 + fade + mid + e*step): s += piece(k, 24, step + .05).rotate([0, 0, a])
            out += s.translate([c*sx, METAL_Y + c*sy, 0])
    return out


def screw_holes(s):
    """Screw posts and holes for the heat-set inserts."""
    r = INSERT_HOLE/2
    for i, (x, y) in enumerate(SCREWS):
        if i > 1: s += Solid.cylinder(8, 2.75, 2.35, 64).translate([x, y, 0])     # the two front screws are in solid plastic
        s -= (cyl(r, -1, INSERT_DEPTH, 64) + Solid.cylinder(r, r, .05, 64).translate([0, 0, INSERT_DEPTH - .01])
              + Solid.cylinder(.4, r + .4, r, 64)).translate([x, y, 0])
    return s


def peg_holes():
    r = (PEG + PEG_GAP)/2; h = PEG_HEIGHT + .1; out = Solid()
    for x, y in PEGS: out += (cyl(r, -1, h, 64) + Solid.cylinder(r*math.tan(math.radians(33)), r, .05, 64).translate([0, 0, h - .01])).translate([x, y, 0])
    return out


def vent_channels(x0, x1, extra=0.):
    """The arrow-shaped slots between two x values, +x side."""
    out = Solid(); start = CABLE_POCKET_X + 3.6      # the same place inside for every wall thickness, so the guides stay on solid wall
    for yc in VENT_Y:
        d = [CS.circle(VENT_WIDTH/2, 48).translate(p) for p in ((yc - VENT_SWEEP, VENT_Z[0]), (yc + VENT_SWEEP, VENT_Z[1]), (yc - VENT_SWEEP, VENT_Z[2]))]
        o = offset(CS.batch_hull(d[:2]) + CS.batch_hull(d[1:]), extra) if extra else CS.batch_hull(d[:2]) + CS.batch_hull(d[1:])
        out += o.extrude(x1 - x0).transform([[0, 0, 1, x0], [1, 0, VENT_LEAN, VENT_LEAN*(x0 - start)], [0, 1, 0, 0]])
    return out


def inner_cuts():
    """Room for the cables inside the side walls and the inner part of the vents. Keeps 1.7 mm of plastic around screws and pegs."""
    x = CABLE_POCKET_X
    pocket = along_y(poly([(0, -1), (x, -1), (x, 19.5), (x - 3, 22.5), (0, 22.5)]), -37, 4) ^ prism(rrect(2*x, 41, 2, 0, -16.5), -1, 23)
    vents = vent_channels(23, SHELL_WIDTH/2 + 1.7) - box(20, x, -47.5, -33.65, 9, 20)              # the back corner stays whole
    keep = Solid(); ball = Solid.sphere(1.7, 24); r = INSERT_HOLE/2
    post = Solid.batch_hull([ball.translate([r*math.cos(a), r*math.sin(a), z]) for a in np.linspace(0, 2*math.pi, 33)[:-1] for z in (0., INSERT_DEPTH)]
                            + [Solid.sphere(1.75, 24).translate([0, 0, INSERT_DEPTH + r])]) + cyl(2.75, 0, 8, 48)
    for px, py in SCREWS: keep += post.translate([px, py, 0])
    for px, py in PEGS: keep += cyl((PEG + PEG_GAP)/2 + 1.6, 0, 5.2, 64).translate([px, py, 0])
    return mirrored(pocket + vents) - keep


def clips(s):
    """Springy tabs that click into the side windows of the metal housing. Push them outward to take the NanoPi out."""
    y, top, w = CLIP_Y, CLIP_TOP, CLIP_WIDTH/2
    room = box(24, 28.8, y - w - 1.1, y + w + 1.1, 3.1, 22.2)
    arm = opened(blend(poly([(25.6, 21.4), (26.5, 21.4), (26.5, 6), (28.2, 2.4), (31, 2.4), (31, 0), (28.2, 0), (25.6, 4.5)]), 1.4), .35)
    part = along_y(arm, y - w, y + w)
    part += along_y(poly([(25.7, top - 3.6), (CLIP_NOSE, top - 1.2), (CLIP_NOSE, top), (26.45, top), (26.45, top - 3.6)]), y - 1.8, y + 1.8)
    part += prism(rrect(1.75, 6, .6, 26.425, y), 14, 15.2)                                     # pad for the finger
    part += prism(poly([(25.8, y - .18), (26.5, y - .18), (26.5, y - .5), (27.1, y), (26.5, y + .5), (26.5, y + .18), (25.8, y + .18)]), 15.2, 15.55)
    part += box(27.4, 29.1, y - w - .3, y + w + .3, 20.2, 21.8)                                # stop: not further than 0.9 mm outward
    keep = Solid()
    for px, py in PEGS: keep += cyl(3.4, 0, 6, 64).translate([px, py, 0])
    return s - (mirrored(room) - keep) + mirrored(part)


def button_cuts():
    out = Solid()
    for side, y in BUTTONS.values():
        t = Solid.cylinder(SHELL_WIDTH/2 - 18.3, BUTTON_HOLE/2, BUTTON_HOLE/2, 96).rotate([0, 90, 0]).translate([22, y, BUTTON_Z])
        out += t if side > 0 else t.mirror([1, 0, 0])
    return out


def guides():
    """Hooks on the side walls that hold the antenna cables. Those that open down need a small support when printed."""
    i, f = GUIDE_FINGER; wall = CABLE_POCKET_X; out = Solid()
    for side, kind, y0, y1, z, tip, low, high, root, wide in GUIDES:
        if kind == 'up':
            s = along_y(poly([(root, z - 4), (wall, z - 4), (i, z - 1), (i, tip), (f, tip), (f, z + .5), (f + .5, z), (root, z)]), y0, y1)
        else:
            s = along_y(poly([(i, tip), (f, tip), (f, z - .5), (f + .5, z), (root, z), (root, z + .6), (i, z + .6)]), y0, y1)
            pts = [(x, y, q) for y, h in ((y0, low), (y1, high)) for x, q in ((i, z), (root, z), (root, z + h), (wall, z + h), (i, z + min(h, 1.2)))]
            s += Solid.hull_points(np.array(pts, float))
            if wide is not None:                       # wider foot on solid wall, beyond the vent opening
                pts = [(x, wide, q) for x in (wall, root) for q in (z, z + high - .4)] + [(x, y1, q) for x, q in ((wall, z), (root, z), (wall, z + high), (root, z + high), (i, z + .8), (i, z + 1.2))]
                s += Solid.hull_points(np.array(pts, float))
        out += s if side > 0 else s.mirror([1, 0, 0])
    x, y = SCREWS[2]
    return out - mirrored(cyl(2.4, -1, 6.9, 64).translate([x, y, 0]))


# ============================================================================ THE PRINTED PARTS
def shell_square():
    """The shell before its outer antenna corners are rounded."""
    h, hole, walls, plate = shell_height(), cavity2d(), walls2d(), plate2d(); R, n = WALL_TOP_ROUND, 16
    s = prism(walls - hole, 0, h - R)
    for i in range(n): s += prism(offset(walls, -arc_inset(R, R*i/n)) - hole, h - R + R*i/n, h - R + R*(i + 1)/n)
    # the plate over the magnet, with a rounded edge, and the soft foot of the front wall
    R, n = PLATE_EDGE_ROUND, 8; low = PLATE_THICK - R; extra = prism(plate - wall2d(), 0, low)
    for i in range(n):
        o = opened(offset(plate, -arc_inset(R, R*i/n)) - wall2d(), .05)
        if o.area() > .01: extra += prism(o, low + R*i/n, low + R*(i + 1)/n)
    R = WALL_FOOT_ROUND; a = np.linspace(0, math.pi/2, 97)
    foot = arc_loft([max(wall2d(max(.01, R*(1 - math.sin(t)))).to_polygons(), key=len) for t in a], [low + R*(1 - math.cos(t)) for t in a])
    s += extra + ((foot ^ prism(offset(plate, -.2), 0, 15)) - prism(offset(wall2d(), -.1), 0, 20))
    ports = port_cut(1) + port_cut(-1)
    s = s - ports - sd_cut() - mirrored(grip_cut())
    s -= mirrored(at_antenna(box(-30, 30, 0, 60, PLATE_THICK, PLATE_THICK + 60))) + antenna_cuts()
    s = s + hooks() - ports
    s = screw_holes(s) - peg_holes() - inner_cuts()
    s = clips(s) - peg_holes() - button_cuts()
    throat = vent_channels(23, SHELL_WIDTH/2 + 1.7, .025) ^ box(CABLE_POCKET_X, SHELL_WIDTH/2 + 2.7, -50, 10, 0, h)
    return clean(s - mirrored(throat) + guides())


def base_square(shell):
    """The base before its edges are rounded. Its outline is the outline of the shell."""
    h, top = base_height(), base_height() + PEG_HEIGHT
    b = prism(outline(shell, .5), 0, h)
    b -= cyl((MAGNET_OUTER + MAGNET_GAP_OUTER)/2, MAGNET_FLOOR, h + 1, 160) - cyl((MAGNET_INNER - MAGNET_GAP_INNER)/2, 0, h + 2, 160)
    b -= prism(rect(-ALIGN_WIDTH/2, ALIGN_WIDTH/2, ALIGN_Y - ALIGN_LENGTH/2, ALIGN_Y + ALIGN_LENGTH/2), ALIGN_FLOOR, h + 1)
    r, q = SCREW_HOLE/2, SCREW_HEAD/2
    hole = cyl(r, -1, h + 1, 64) + cyl(q, -.01, SCREW_HEAD_SINK, 64) + Solid.cylinder(q - r, q, r, 64).translate([0, 0, SCREW_HEAD_SINK])
    m = METAL_SCREWS
    for x, y in [(sx*m, METAL_Y + sy*m) for sx in (-1, 1) for sy in (-1, 1)] + SCREWS: b -= hole.translate([x, y, 0])
    for x, y in PEGS: b += cyl(PEG/2, h - .4, top, 48).translate([x, y, 0])
    for x, y in SCREWS: b -= cyl(INSERT_RELIEF[0]/2, h - INSERT_RELIEF[1], h + .02, 96).translate([x, y, 0])
    return b


def base_edge_cut(base, corner):
    """Rounds the lower outside edge. The lowest part is a 45 degree slope, so it prints without support."""
    o = outline(base, 2.) - corner; big = offset(o, 3); r = BASE_EDGE_ROUND; n = 14; zs = np.linspace(0, r, n + 1); s = Solid()
    for a, b in zip(zs, zs[1:]):
        z = (a + b)/2; inset = r*(2 - math.sqrt(2)) - z if z < r*(1 - math.sqrt(.5)) else arc_inset(r, r - z)
        s += prism(big - offset(o, -inset, 96), a if a else -1, b)
    return s


def sleeve(size):
    """Sleeve for the connector's hexagon, as it is printed: back side down."""
    s = prism(sleeve2d(), 0, sleeve_length()) - prism(hexagon(SLEEVE_HEX[size]), -.1, SLEEVE_HEX_DEPTH) - cyl(SMA_HOLE/2, -1, sleeve_length() + 1, 96)
    if SLEEVE_MARKS: s -= prism(text_shape(size[0].upper(), .85, .2).translate([5.45, 0]), -.01, .24)
    return s


def shell_and_base():
    shell = shell_square(); base = base_square(shell); c = antenna_corner2d(outline(shell, 3.)); tool = prism(c, -1, 60)
    return clean(shell - tool).simplify(.002), clean(base - tool - base_edge_cut(base, c)).simplify(.002)   # 2 micrometres: smaller files


# ============================================================================ LOGO AND TEXT
def put(shell, art, place):
    """Finds room for a flat shape and returns (body, art as solid). place: front, left or right."""
    h = shell_height()
    if place == 'front':
        z = PLATE_THICK; room = offset((shell.slice(z - .05) - shell.slice(z + .4)) ^ rect(-24, 24, METAL_Y + 25.3, 60), -.7)
        at = [(0, y) for y in np.arange(front_y() - 11, front_y() + 12, .1)]
    else:
        side = 1 if place == 'right' else -1; z = h; art = art.rotate(90*side); room = offset(shell.slice(z - .02) ^ rect(side*(inside()/2) if side > 0 else -60, 60 if side > 0 else -inside()/2, -60, 60), -.3)
        at = [(side*x, y) for y in np.arange(METAL_Y - 8, METAL_Y + 8.1, .5) for x in np.arange(inside()/2 + 1, SHELL_WIDTH/2 - 1, .1)]
    b = art.bounds(); art = art.translate([-(b[0] + b[2])/2, -(b[1] + b[3])/2])
    for scale in np.arange(1, .2, -.02):
        a = art.scale([scale, scale]); ok = [p for p in at if (a.translate(p) - room).area() < .01]
        if ok: break
    else: raise SystemExit('The logo or text does not fit there. Make it shorter.')
    c = np.array(ok).mean(0); best = min(ok, key=lambda p: np.hypot(*(np.array(p) - c))); a = a.translate(best if place != 'front' else tuple(c)); b = a.bounds()
    print(f'  logo or text: {b[2]-b[0]:.1f} x {b[3]-b[1]:.1f} mm' + (f', made smaller to {scale*100:.0f} %' if scale < .99 else ''))
    return clean(shell - prism(a, z - LOGO_DOWN, z + 2)), prism(a, z - LOGO_DOWN, z + LOGO_UP)


def art_from(a):
    """The flat shape for --logo or --text, or None."""
    if a.text: return text_shape(a.text, TEXT_HEIGHT)
    if a.logo == 'wlan-commander':
        from logo_wlan_commander import logo
        return logo(LOGO_WIDTH)
    if a.logo: return svg_shape(a.logo, LOGO_WIDTH)


# ============================================================================ COMMAND LINE
def set_size(text):
    """NAME=value. Only names of sizes at the top of this file."""
    k, _, v = text.partition('='); k = k.strip(); old = globals().get(k)
    if not k.isupper() or not isinstance(old, (int, float, tuple, list, dict)): raise SystemExit(f'There is no size called {k}')
    try: new = ast.literal_eval(v.strip())
    except (ValueError, SyntaxError): raise SystemExit(f'{k}: "{v}" is not a number')
    if isinstance(old, (int, float)) != isinstance(new, (int, float)): raise SystemExit(f'{k} must look like this: {k}={old}')
    globals()[k] = new


def main(argv=None):
    p = argparse.ArgumentParser(description='Build the NanoPi Zero2 case')
    p.add_argument('--set', action='append', default=[], metavar='NAME=VALUE', help='change one size, can be repeated')
    p.add_argument('--logo', help="an SVG file, or the word wlan-commander")
    p.add_argument('--text', help='A-Z, 0-9 and - . / + instead of a logo')
    p.add_argument('--place', choices=('front', 'left', 'right'), default='front')
    p.add_argument('--out', default='out')
    a = p.parse_args(argv); out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    for s in a.set: set_size(s)
    shell, base = shell_and_base(); parts = {'shell': shell, 'base': base, 'sma-sleeve-small': sleeve('small'), 'sma-sleeve-large': sleeve('large')}
    art = art_from(a)
    if art is not None: parts['shell-two-colour-body'], parts['shell-two-colour-logo'] = put(shell, art, a.place)
    import check
    check.fit(sys.modules[__name__], parts)
    for n in ('shell-two-colour-body', 'shell-two-colour-logo', 'shell-one-colour-with-logo'): (out/f'{n}.stl').unlink(missing_ok=True)   # from an earlier build
    for n, s in parts.items(): write_stl(s, out/f'{n}.stl')
    if art is not None: write_stl(parts['shell-two-colour-body'] + parts['shell-two-colour-logo'].translate([0, 0, -.001]), out/'shell-one-colour-with-logo.stl')
    print(f'Shell {shell_height():.2f} mm and base {base_height():.2f} mm high. Screws: M2.5 x {screw_length()}. Files are in {out}')
    return parts


if __name__ == '__main__': main()
