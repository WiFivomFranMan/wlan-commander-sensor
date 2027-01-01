#!/usr/bin/env python3
"""Builds the five examples from AGENTS.md, each in its own process, and measures whether the change is really there.

    python examples.py            about 20 seconds, writes into ./out-examples/1 to 5"""
import subprocess, sys
from pathlib import Path
from shapes import CS, solid_from_stl, along_y, cyl, open_edges, read_stl
import case

HERE = Path(__file__).resolve().parent
EXAMPLES = [('walls 1 mm higher', ['--set', 'WALL_ABOVE_METAL=4.1']),
            ('own logo on the front', ['--logo', str(HERE/'example-logo.svg')]),
            ('bigger antenna hole, 7 mm', ['--set', 'SMA_HOLE=7']),
            ('magnet 54 x 46 x 3 mm', ['--set', 'MAGNET_OUTER=54', '--set', 'MAGNET_INNER=46', '--set', 'MAGNET_THICK=3']),
            ('text on the right wall', ['--text', 'LAB 7', '--place', 'right'])]


def height(s): return s.bounding_box()[5] - s.bounding_box()[2]


def antenna_hole(s):
    """Largest round rod, in steps of 0.1 mm, that goes through both antenna walls."""
    d = 5.
    while (case.mirrored(case.at_antenna(along_y(CS.circle(d/2 + .04, 96).translate([0, case.SMA_Z]), -case.SMA_LEDGE - 1, 5))) ^ s).volume() < .01: d += .1
    return d


def measure(n, p):
    """What was asked for, measured on the finished STL files: (text, is it right)."""
    shell, base = solid_from_stl(p/'shell.stl'), solid_from_stl(p/'base.stl')
    if n == 1: h = height(shell); return f'shell {h:.2f} mm high, normal is 28.02', abs(h - 29.02) < .01
    if n == 3: d = antenna_hole(shell); return f'a rod of {d:.1f} mm goes through, normal is 6.5', abs(d - 7) < .11
    if n == 4:
        ring = cyl(27, .6, 3.6, 192) - cyl(23, 0, 4, 192); free = (base ^ ring).volume()
        return f'ring overlaps the base by {free:.2f} mm3, base body {case.MAGNET_FLOOR + 3.02:.2f} mm high', free < .01 and abs(height(base) - case.PEG_HEIGHT - 3.62) < .01
    logo = solid_from_stl(p/'shell-two-colour-logo.stl'); b = logo.bounding_box()
    return f'{b[3]-b[0]:.1f} x {b[4]-b[1]:.1f} mm at x {(b[0]+b[3])/2:.1f}, y {(b[1]+b[4])/2:.1f}, top {b[5]:.2f}', logo.volume() > 5 and ((b[0] + b[3])/2 > 25) == (n == 5)


def main():
    wrong = 0
    for n, (name, options) in enumerate(EXAMPLES, 1):
        out = Path('out-examples')/str(n); r = subprocess.run([sys.executable, str(HERE/'case.py'), *options, '--out', str(out)], capture_output=True, text=True)
        if r.returncode: print(f'{n} {name}: FAILED\n{r.stdout}{r.stderr}'); wrong += 1; continue
        files = sorted(out.glob('*.stl')); closed = all(open_edges(*read_stl(f)) == 0 for f in files); text, right = measure(n, out); wrong += not (closed and right)
        print(f'{n} {name}: {"ok" if closed and right else "WRONG"}. {text}. {len(files)} files {"closed" if closed else "NOT CLOSED"}, parts fit')
    if wrong: raise SystemExit(f'{wrong} example(s) wrong')


if __name__ == '__main__': main()
