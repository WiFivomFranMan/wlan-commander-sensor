# Instructions for AI assistants

You change a 3D-printed case for the NanoPi Zero2 with two antennas and a magnet ring. Everything is in `case.py`; all sizes are at its top, in millimetres. There is no CAD file.

## How to work

1. Set up once: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`. Keep the fixed versions: another version of manifold3d gives slightly different curves.
2. Find the size at the top of `case.py`. Try it with `--set NAME=VALUE` first. Edit the file when the person wants to keep the change.
3. Run `.venv/bin/python case.py` (about 3 seconds). It ends with `Files are in out`, or with `Does not fit:` and the reason. Then no new files are written, and the files in `out` are from an earlier build.
4. Look at the lines it prints. Every line must start with `ok`. Do not change a limit in `check.py` to make a build pass.
5. If you changed code and not only a size, also run `.venv/bin/python examples.py` (about 20 seconds). All five must say `ok`.
6. Run `.venv/bin/python make_3mf.py` if the person uses Bambu Studio.
7. Tell the person which size you changed, the screw length the build prints, and that the new version is not printed yet.

## Parts

| File in `out` | What it does | How it is printed |
|---|---|---|
| `shell.stl` | Side walls around the NanoPi, antenna blocks, clips, cable guides, screw inserts | As it lies. Supports from the plate under the four cable guides that open down |
| `base.stl` | Pocket for the magnet ring. Closes the shell from below with six screws | As it lies, no supports |
| `sma-sleeve-small.stl`, `sma-sleeve-large.stl` | Hold the hexagon of an antenna connector. Two of one size are needed | As they lie, no supports |
| `shell-two-colour-body.stl`, `shell-two-colour-logo.stl` | Shell with logo or text, in two colours | Together, as one object |
| `shell-one-colour-with-logo.stl` | The same as one part | Like the shell |

## Coordinates

- x is left and right, y is front and back, z is up. x 0, y 0 is the centre of the magnet ring. The centre of the NanoPi is at y -15.
- "Front" is +y: the antennas, and the plate that carries the logo. "Right" is +x, seen with the antennas pointing away from you. The logo is read from that side too.
- Shell and base each start at z 0 in their own file. Put together, the shell stands on the base: add `base_height()` to its z.
- Left and right are the same, except the cable guides, the button holes and the notch for the microSD card.

## Sizes that must not change for looks

Change these only if the person has measured other hardware. They are marked `FIT` in `case.py`.

| Sizes | Why |
|---|---|
| `METAL_*` | The measured metal housing of the NanoPi. Smaller: it does not go in. Larger: it rattles and the clips miss |
| `CLIP_*` | The clips reach into the side windows of the metal housing |
| `BUTTONS`, `BUTTON_Z` | The holes must meet the buttons RST, RCRY and MASK |
| `SD_X`, `SD_WIDTH`, `SD_FLOOR` | The microSD card must come out above the floor of the notch |
| `SCREWS`, `PEGS` | Shell and base share them. Base screws must miss the magnet ring, inserts need plastic around them |
| `METAL_SCREWS` | The threads in the NanoPi's metal housing |
| `MAGNET_OUTER`, `MAGNET_INNER`, `MAGNET_THICK` | The real magnet ring. The base height follows from them |
| `SLEEVE_HEX`, `SLEEVE_HEX_DEPTH` | The real hexagon of the antenna connector |
| `GUIDES` | They keep the cables clear of vents and clips. The sleeves are turned past them when they go in |

## Values we tried

Each of these was changed alone. The build was closed and all fit checks passed. That says nothing about strength or print quality. For several changes at once, let the build check again.

| Size | Normal | Tried |
|---|---|---|
| `WALL_ABOVE_METAL` | 3.1 | 2 to 10 |
| `SHELL_WIDTH` | 66.6 | 65.6 to 74.6. +2 makes each side wall 1 mm thicker |
| `WALL_TOP_ROUND` | 3 | 1 to 4 |
| `SMA_HOLE` | 6.5 | 6.2 to 7.3. It must stay 1 mm smaller than the smallest `SLEEVE_HEX` |
| `SMA_CORNER_ROUND` | 4 | 2 to 4. With 6 the washer has no flat face |
| `MAGNET_OUTER` | 55.92 | 54 to 57. With 60 the wall around it is gone |
| `MAGNET_INNER` | 46.95 | 44 to 46.95 |
| `MAGNET_THICK` | 3.98 | 2 to 6. Use the screw length the build prints |
| `SLEEVE_HEX` | 8.3, 8.4 | 7.8 to 9 |
| `INSERT_HOLE` | 3.3 | 3.3 to 4 |
| `VENT_WIDTH` | 3.9 | 3 to 4.5, or no vents with `VENT_Y=()` |
| `GRIP_DEPTH` | 1.5 | 0 to 2 |
| `BASE_EDGE_ROUND` | 1.4 | 0.5 to 2 |

Not checked by the build: wall thickness in general, strength, overhangs, heat and the pull of the magnet. Say so if a change touches them.

## Five examples

`examples.py` builds all five and measures the result on the finished files.

**1. "Make the walls 1 mm higher."** The wall above the hooks grows, everything else stays.

```sh
.venv/bin/python case.py --set WALL_ABOVE_METAL=4.1
```

Result: the shell is 29.02 mm high instead of 28.02.

**2. "Put my logo on the front."** Any SVG with filled shapes. `LOGO_WIDTH` is its width, 25 mm. It gets smaller if it does not fit.

```sh
.venv/bin/python case.py --logo example-logo.svg
```

Result: a logo of 24.8 x 12.4 mm that stands out 0.4 mm. If parts are missing, they were lines or text in the SVG: turn them into filled paths, or they were thinner than 0.4 mm.

**3. "Bigger antenna hole."** The hole changes in the shell and in both sleeves.

```sh
.venv/bin/python case.py --set SMA_HOLE=7
```

Result: a rod of 7 mm goes through, normal is 6.5. If the hexagon is larger too, change `SLEEVE_HEX`, for example `--set "SLEEVE_HEX={'small':8.3,'large':9}"`.

**4. "I have a different magnet."** Ask for outside diameter, inside diameter and thickness.

```sh
.venv/bin/python case.py --set MAGNET_OUTER=54 --set MAGNET_INNER=46 --set MAGNET_THICK=3
```

Result: the ring fits, the base is 3.62 mm high instead of 4.60, and the screws are M2.5 x 6 instead of M2.5 x 8.

**5. "Write LAB 7 on the right wall."** Capital letters, digits and `- . / +`. The letters are simple lines made in `shapes.py`, so no font is needed. For other letters use an SVG.

```sh
.venv/bin/python case.py --text "LAB 7" --place right
```

Result: text of 19.7 x 5.0 mm on top of the wall, 0.4 mm high.

## Changing the code

- Each part is a function: `shell_square()`, `base_square()`, `sleeve()`. `shell_and_base()` finishes the edges.
- `+` joins solids, `-` cuts, `^` keeps what both have. Parts for both sides are made for +x and doubled with `mirrored()`.
- Order matters in `shell_square()`: the cable guides come last, or the vents cut them off.
- Add a new fixed size at the top with its unit and reason, not in the middle of a function.
- If you add something that must fit, add a check to `fit()` in `check.py`.

## Licence

CC BY 4.0: keep the credit to WLAN Geeks. The WLAN Commander name and logo (`logo_wlan_commander.py`) are not under this licence. Do not use them for a changed case. The normal build has no logo.
