#!/usr/bin/env python3
"""Puts the new parts on one plate and writes a Bambu Studio project with the PETG settings of the published files.

    python make_3mf.py                     reads ./out, writes ./out/case.3mf
    python make_3mf.py --one-colour        logo or text in the same colour as the case
    python make_3mf.py --from out --to my-case.3mf

Two colours are used when ./out has the two-colour parts. Filament 1 is the case, filament 2 the logo.
The settings are for a Bambu Lab H3C with a 0.4 mm nozzle. Bambu Studio is not needed to write the file."""
import argparse, json, zipfile
from pathlib import Path
import numpy as np
from shapes import read_stl

HERE = Path(__file__).resolve().parent
SHELL = {'wall_generator': 'arachne'}                                    # supports are on for the shell only
BASE = {'enable_support': '0'}
SLEEVE = {'wall_generator': 'arachne', 'min_bead_width': '45%', 'min_feature_size': '20%', 'wall_loops': '3', 'outer_wall_line_width': '0.42',
          'inner_wall_line_width': '0.42', 'enable_support': '0', 'sparse_infill_density': '100%'}
HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'
NS = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
      'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" unit="millimeter" xml:lang="en-US" requiredextensions="p"')
REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
MODEL = 'http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel'
TYPES = HEAD + ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')


def meta(k, v): return f'<metadata key="{k}" value="{v}"/>'


def objects(src, one_colour):
    """List of (name, [(part name, mesh, filament)], centre on the plate, settings)."""
    def load(n): return read_stl(src/f'{n}.stl')
    two = (src/'shell-two-colour-logo.stl').exists()
    if two and not one_colour: shell = [('Case', load('shell-two-colour-body'), 1), ('Logo', load('shell-two-colour-logo'), 2)]
    else: shell = [('Case', load('shell-one-colour-with-logo' if two else 'shell'), 1)]
    wide = np.ptp(shell[0][1][0][:, 0]); x = max(105, wide/2 + 15)
    out = [('Shell', shell, (x, 125), SHELL), ('Base', [('Base', load('base'), 1)], (x + max(100, wide + 14), 125), BASE)]
    for row, size in enumerate(('small', 'large')):
        m = load(f'sma-sleeve-{size}')
        out += [(f'{size.capitalize()} SMA sleeve {i + 1}', [('Sleeve', m, 1)], (145 + 20*i, 210 + 20*row), SLEEVE) for i in range(2)]
    return out


def write(objs, target):
    colours = max(f for _, parts, _, _ in objs for _, _, f in parts)
    settings = json.loads((HERE/'bambu'/('settings-two-colour.json' if colours > 1 else 'settings-one-colour.json')).read_text())
    count = iter(range(1, 999)); files, res, items, sets, inst, rel = {}, [], [], [], [], []; pid = 1
    def uid(): n = next(count); return f'{n:08d}-0000-4000-8000-{n:012d}'          # plain numbers, so the same parts give the same file
    for n, (name, parts, (x, y), options) in enumerate(objs):
        path = f'3D/Objects/object_{n + 1}.model'; oid = 100 + n; mesh, comp, sub = '', '', ''
        v = np.vstack([p[1][0] for p in parts]); lo, hi = v.min(0), v.max(0)
        for part, (v, f), filament in parts:
            mesh += (f'<object id="{pid}" type="model"><mesh><vertices>' + ''.join('<vertex x="%.6f" y="%.6f" z="%.6f"/>' % tuple(q) for q in v) + '</vertices><triangles>'
                     + ''.join('<triangle v1="%d" v2="%d" v3="%d"/>' % tuple(q) for q in f) + '</triangles></mesh></object>')
            comp += f'<component p:path="/{path}" objectid="{pid}" p:UUID="{uid()}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
            sub += (f'<part id="{pid}" subtype="normal_part">' + meta('name', part) + meta('matrix', '1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1') + meta('extruder', filament)
                    + f'<mesh_stat face_count="{len(f)}" edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/></part>')
            pid += 1
        files[path] = HEAD + f'<model {NS}><metadata name="BambuStudio:3mfVersion">1</metadata><resources>{mesh}</resources></model>'
        res.append(f'<object id="{oid}" p:UUID="{uid()}" type="model"><components>{comp}</components></object>')
        items.append(f'<item objectid="{oid}" p:UUID="{uid()}" transform="1 0 0 0 1 0 0 0 1 {x - (lo[0] + hi[0])/2:.6f} {y - (lo[1] + hi[1])/2:.6f} {-lo[2]:.6f}" printable="1"/>')
        sets.append(f'<object id="{oid}">' + meta('name', name) + meta('extruder', 1) + ''.join(meta(*o) for o in options.items()) + sub + '</object>')
        inst.append('<model_instance>' + meta('object_id', oid) + meta('instance_id', 0) + meta('identify_id', 300 + n) + '</model_instance>')
        rel.append(f'<Relationship Target="/{path}" Id="rel-{n + 1}" Type="{MODEL}"/>')
    files['[Content_Types].xml'] = TYPES
    files['_rels/.rels'] = HEAD + f'<Relationships xmlns="{REL}"><Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="{MODEL}"/></Relationships>'
    files['3D/_rels/3dmodel.model.rels'] = HEAD + f'<Relationships xmlns="{REL}">' + ''.join(rel) + '</Relationships>'
    files['3D/3dmodel.model'] = (HEAD + f'<model {NS}><metadata name="Application">BambuStudio-02.09.01.70</metadata><metadata name="BambuStudio:3mfVersion">1</metadata>'
        '<metadata name="Title">MagSafe case for the NanoPi Zero2, built from the source</metadata><metadata name="License">CC BY 4.0</metadata><resources>'
        + ''.join(res) + f'</resources><build p:UUID="{uid()}">' + ''.join(items) + '</build></model>')
    files['Metadata/model_settings.config'] = (HEAD + '<config>' + ''.join(sets) + '<plate>' + meta('plater_id', 1) + meta('plater_name', 'NanoPi Zero2 case') + meta('locked', 'false')
        + meta('filament_map_mode', 'Auto For Flush') + ''.join(inst) + '</plate></config>')
    files['Metadata/project_settings.config'] = json.dumps(settings, indent=2)
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items(): z.writestr(zipfile.ZipInfo(k, (2027, 1, 1, 0, 0, 0)), v, zipfile.ZIP_DEFLATED)
    return colours


def main(argv=None):
    p = argparse.ArgumentParser(description='Write a Bambu Studio project'); p.add_argument('--from', dest='src', default='out'); p.add_argument('--to')
    p.add_argument('--one-colour', action='store_true'); a = p.parse_args(argv); src = Path(a.src); target = Path(a.to or src/'case.3mf')
    if not (src/'shell.stl').exists(): raise SystemExit(f'No parts in {src}. Run case.py first.')
    n = write(objects(src, a.one_colour), target); print(f'{target}: {"two colours" if n > 1 else "one colour"}')


if __name__ == '__main__': main()
