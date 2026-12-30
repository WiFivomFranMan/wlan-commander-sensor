"""Fit four corner taps; reserve the fifth center tap for validation."""
import argparse, hashlib, json, math, statistics
from pathlib import Path
from wc_display_profiles import profile as panel_profile, PI
TARGETS = [(20,20),(459,20),(459,299),(20,299),(240,195)]
def solve(matrix, vector):
    rows = [list(map(float,row))+[float(value)] for row,value in zip(matrix,vector)]
    for col in range(3):
        pivot = max(range(col,3),key=lambda row:abs(rows[row][col]))
        rows[col],rows[pivot] = rows[pivot],rows[col]
        if abs(rows[col][col]) < 1e-10: raise ValueError('degenerate taps')
        divisor = rows[col][col]; rows[col] = [v/divisor for v in rows[col]]
        for row in range(3):
            if row != col:
                factor = rows[row][col]
                rows[row] = [a-factor*b for a,b in zip(rows[row],rows[col])]
    return [row[3] for row in rows]
def fit(points, targets=TARGETS):
    design = [[point[0]/4095,point[1]/4095,1] for point in points[:4]]
    normal = [[sum(row[i]*row[j] for row in design) for j in range(3)] for i in range(3)]
    return [solve(normal,[sum(row[i]*target[axis] for row,target in zip(design,targets[:4]))
                          for i in range(3)]) for axis in range(2)]
def project(coefficients, point):
    return [sum(c*v for c,v in zip(axis,[point[0]/4095,point[1]/4095,1])) for axis in coefficients]
def calibrate(data, indices):
    assert isinstance(data['serial'],str) and data['serial']
    panel=panel_profile(data.get('profile',PI));width,height=panel['size']
    assert data['framebuffer']['name'] == panel['framebuffer']
    assert data['framebuffer']['width'] == width and data['framebuffer']['height'] == height
    assert len(indices)==5 and len(set(indices))==5
    assert all(1 <= index <= len(data['contacts']) for index in indices), 'Invalid contact selection'
    assert all(data['axes'][axis]['minimum']==0 and data['axes'][axis]['maximum']==maximum for axis,maximum in zip(('x','y'),panel['axes'])), 'Unexpected raw axis range'
    points=[]
    for index in indices:
        contact=data['contacts'][index-1]
        assert 'end' in contact and contact['samples'], 'Need five completed, ordered contacts'
        points.append([statistics.median(sample[axis] for sample in contact['samples'])*4095/maximum for axis,maximum in zip(('x','y'),panel['axes'])])
    targets=data.get('targets',TARGETS)
    assert len(targets)==5 and all(len(t)==2 and 0<=t[0]<width and 0<=t[1]<height for t in targets)
    coefficients=fit(points, targets)
    errors=[math.dist(project(coefficients, point),target) for point,target in zip(points,targets)]
    assert max(errors[:4]) <= 12, 'Corner fit inconsistent; repeat the taps'
    assert errors[4] <= 12, 'Center validation failed; repeat the taps'
    determinant=coefficients[0][0]*coefficients[1][1]-coefficients[0][1]*coefficients[1][0]
    assert abs(determinant) > 10000, 'Calibration does not cover the screen'
    return dict(status='calibrated',serial=data['serial'],size=[width,height],driver=panel['framebuffer'],
                normalized_raw_max=4095,coefficients=coefficients,contact_indices=indices,raw_medians=points,targets=targets,
                corner_errors_pixels=errors[:4],center_validation_error_pixels=errors[4],
                center_in_fit=False,physical_visual_confirmation_required=True)
def main():
    p=argparse.ArgumentParser(); p.add_argument('capture',type=Path); p.add_argument('output',type=Path)
    p.add_argument('--contacts',default='1,2,3,4,5'); a=p.parse_args()
    data=json.loads(a.capture.read_text())
    result=calibrate(data,list(map(int,a.contacts.split(','))))
    result['capture_sha256']=hashlib.sha256(a.capture.read_bytes()).hexdigest()
    a.output.write_text(json.dumps(result,indent=2)+'\n'); print(json.dumps(result,indent=2))
if __name__=='__main__': main()
