# Editable source of the case

Change a size, add your own logo, and get new STL files in a few seconds. The whole case is a Python script with named sizes in millimetres. You can edit it yourself, or open this folder with an AI assistant and say what you want: "make the walls 1 mm higher", "put my logo on the front". The assistant finds its instructions in [AGENTS.md](AGENTS.md).

**Not printed yet.** The parts made with this source were checked on the computer only. Print one and try the fit before you make more.

## Build

You need Python 3.12 or newer. In this folder:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python case.py
```

On Windows, write `.venv\Scripts\` instead of `.venv/bin/`, and `py` instead of `python3`.

The new parts are in `out`: `shell.stl`, `base.stl`, `sma-sleeve-small.stl` and `sma-sleeve-large.stl`. Each build checks that the parts are closed and fit together. If something does not fit, it says what, and writes no files.

## Change something

```sh
.venv/bin/python case.py --set WALL_ABOVE_METAL=4.1
.venv/bin/python case.py --logo my-logo.svg
.venv/bin/python case.py --text "LAB 7" --place right
```

All sizes are at the top of [`case.py`](case.py), each with a short comment. You can use `--set` several times, or edit the file.

A logo must be an SVG file with filled shapes. White shapes become holes. With a logo or text, you also get:

- `shell-two-colour-body.stl` and `shell-two-colour-logo.stl`: load both together as one object
- `shell-one-colour-with-logo.stl`: the same in one part

## Make a Bambu Studio file

```sh
.venv/bin/python make_3mf.py
```

This writes `out/case.3mf`: all parts on one plate, with the PETG settings of our published files. The settings are for a Bambu Lab H3C with a 0.4 mm nozzle. For another Bambu printer, change the printer first, then choose its PETG profile again. Add `--one-colour` if the logo should have the colour of the case.

For any other slicer, use the STL files. The print settings are in the [README of the case](../README.md).

## What you can rely on

All parts are built from sizes. None of them starts from a finished STL file. There is no STEP file, because the script works with triangles and not with true curved surfaces.

With the original sizes, the result is nearly the same as the published R26 files:

| Part | Volume here | Volume published | Largest distance |
|---|---|---|---|
| Shell | 34,312 mm³ | 34,315 mm³ | 0.75 mm in two small spots, see below |
| Base | 18,619 mm³ | 18,620 mm³ | 0.07 mm |
| Small sleeve | 259.4 mm³ | 259.4 mm³ | 0.07 mm, in the letter S |
| Large sleeve | 254.8 mm³ | 254.8 mm³ | 0.06 mm, in the letter L |
| Logo | 170.0 mm³ | 170.0 mm³ | 0.03 mm |

The shell differs in two places. The published file has two tiny hollows inside the plastic near the antennas (0.75 mm) and a small unrounded piece on the front edge (0.3 mm). Here the plastic is solid and the edge is round. More than 99.9 % of the points we measured on the shell are closer than 0.05 mm.

To measure it again (about a minute, needs the folder `../stl`):

```sh
.venv/bin/pip install -r requirements-check.txt
.venv/bin/python case.py --logo wlan-commander --out out-r26
.venv/bin/python check.py compare out-r26 ../stl
```

## Files

| File | What it is |
|---|---|
| `case.py` | All sizes and all parts |
| `shapes.py` | Small helpers: outlines, letters, SVG, STL |
| `check.py` | Does everything fit, and the comparison with the published files |
| `make_3mf.py`, `bambu/` | The Bambu Studio file and its settings |
| `examples.py` | Builds and measures the five examples in AGENTS.md |
| `example-logo.svg` | A simple picture to try `--logo` |
| `logo_wlan_commander.py` | Our logo, only needed for the comparison |

## Licence

[CC BY 4.0](LICENSE), like the rest of the case. You may use, change, print and sell it if you give credit, for example:

> Based on "MagSafe case for the NanoPi Zero2" by WLAN Geeks, CC BY 4.0

The WLAN Commander name and logo are not part of this licence. This includes the file `logo_wlan_commander.py`. The normal build has no logo. Use your own for your versions.
