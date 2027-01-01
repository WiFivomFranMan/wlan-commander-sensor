# MagSafe case for the NanoPi Zero2 sensor

A case for a NanoPi Zero2 in its metal housing, with a Wi-Fi card and two antennas. A magnet ring in the base holds it to a phone, a tripod mount or anything made of steel.

![Left: one colour. Right: two colours with the WLAN Commander logo](images/case.png)

**Not printed yet.** This is the January 1, 2027 design (R26), checked on the computer only: both Bambu Studio files slice without a warning. Print one and try the fit before you make more.

## Files

**With Bambu Studio, take one of these two.** Everything is on one plate and the PETG settings are saved in the file.

| File | What it is | Time and filament |
|---|---|---|
| [`bambu/case-one-colour-petg.3mf`](bambu/case-one-colour-petg.3mf) | The case in one colour | 1 h 43 min, 46 g |
| [`bambu/case-two-colour-logo-petg.3mf`](bambu/case-two-colour-logo-petg.3mf) | The case with the WLAN Commander logo in a second colour | 1 h 48 min, 47 g |

**With any other slicer, take the single parts:**

| File | What it is |
|---|---|
| [`stl/shell.stl`](stl/shell.stl) | Shell, one colour, no lettering |
| [`stl/base.stl`](stl/base.stl) | Base with the pocket for the magnet ring |
| [`stl/sma-sleeve-small.stl`](stl/sma-sleeve-small.stl), [`stl/sma-sleeve-large.stl`](stl/sma-sleeve-large.stl) | Sleeves that hold the antenna connectors. Print two of the size that fits yours |
| [`stl/shell-two-colour-body.stl`](stl/shell-two-colour-body.stl), [`stl/shell-two-colour-logo.stl`](stl/shell-two-colour-logo.stl) | The shell with the logo, two parts in two colours. Load both together as one object |

**Want to change it?** The [source](source/README.md) builds these parts from named sizes: make the walls higher, move a hole, add your own logo. It also has instructions for AI assistants.

## You also need

- 1 magnet ring for MagSafe, about 56 mm outside, 47 mm inside, 4.0 mm thick
- 6 heat-set inserts M2.5, 4 mm long, about 3.5 mm wide
- 6 countersunk screws M2.5 × 8
- 2 antenna leads to RP-SMA with their nuts and washers

The small sleeve is for connectors with a hexagon of about 8.0 mm, the large one for up to about 8.3 mm.

## Print

Use PETG, because the Wi-Fi card gets warm. The Bambu files are made for a Bambu Lab H3C with a 0.4 mm nozzle, Bambu PETG Basic and the
textured PEI plate. Open the file, choose your own spools, press "Slice plate". For another Bambu printer, change the printer first, then
choose its PETG profile again. Each file has two small and two large sleeves. You need two of one size, so you can delete the others.

With another slicer: 0.2 mm layers, 4 walls, 20 % gyroid, nozzle 255 °C (first layer 245 °C), plate 70 °C.

Print the shell with its open side up, as the file lies. It needs small tree supports, from the plate only, under the four cable guides that point down. They stand in front of the holes for the RST, MASK and RCRY buttons, so clean those holes afterwards. Base and sleeves need no supports.

## Put it together

1. Press the six inserts into the bottom of the shell with a soldering iron.
2. Push a sleeve into each antenna opening from the inside, straight along the connector, until it stops.
3. Push the connector through the sleeve from the inside. Put washer and nut on from the outside. Tighten gently.
4. Lay the cables behind the guides, then push the NanoPi in from below until it clicks.
5. Put the magnet ring into the base. Its strong side faces down, away from the NanoPi.
6. Screw the base on with the six outer screws. The four inner holes are for optional M2.5 screws into the NanoPi's metal housing.

To take the NanoPi out, remove the base and press the two release tabs outward.

## Licence

The case (everything in this folder) is licensed under [Creative Commons Attribution 4.0 International](LICENSE) (CC BY 4.0). You may use, change, print and sell it if you give credit, for example:

> "MagSafe case for the NanoPi Zero2" by WLAN Geeks, CC BY 4.0

The WLAN Commander name and logo are not part of this licence. Use the plain shell for your own versions.
