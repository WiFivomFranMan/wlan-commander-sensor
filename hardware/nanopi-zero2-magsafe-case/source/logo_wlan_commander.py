"""The WLAN Commander logo. It is NOT under CC BY 4.0: do not use it for your own versions of the case.

Redrawn for a 0.4 mm nozzle. Points are pixels of the 1024 px app icon, left half; mirrored about x=512."""
import math,numpy as np,manifold3d as m3
CS=m3.CrossSection;J=m3.JoinType.Round
def smooth(p,n=8):
    p=[np.array(q,float) for q in p];o=[]
    for i in range(len(p)-1):
        a,b,c,d=p[max(i-1,0)],p[i],p[i+1],p[min(i+2,len(p)-1)]
        for k in range(n):
            t=k/n;o.append(.5*((2*b)+(c-a)*t+(2*a-5*b+4*c-d)*t*t+(3*b-a-3*c+d)*t**3))
    return o+[p[-1]]
def area2(p): return sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(p,p[1:]+p[:1]))
def poly(p):
    p=[(float(x),float(-y)) for x,y in p]; return CS([p if area2(p)>0 else p[::-1]])
def line(p,w):
    s=CS(); c=CS.circle(w/2,24)
    for a,b in zip(p,p[1:]): s+=CS.batch_hull([c.translate([a[0],-a[1]]),c.translate([b[0],-b[1]])])
    return s
def both(c): return c+c.translate([-512,0]).mirror([1,0]).translate([512,0])
def arc(cy,r,w,half): return line([(512+r*math.sin(math.radians(t)),cy-r*math.cos(math.radians(t))) for t in np.linspace(-half,half,90)],w)
def parts(width,gap=.55):
    """mm, centred in x, lowest point at y 0. width = outer width of the arcs."""
    k=width/852; G=gap/k
    skull=poly(smooth([(516,206),(450,206),(395,198),(345,214),(318,262),(306,330),(312,400),(330,462),(362,505),(384,548),(424,584),(516,598)]))
    ear=poly(smooth([(372,200),(322,226),(262,274),(196,316),(164,344),(176,386),(212,432),(240,486),(262,500),(290,480),(308,430),(314,360),(322,290),(345,240),(372,200)]))
    earline=line(smooth([(352,236),(324,286),(316,350),(317,410),(300,474)]),G)
    eye=poly(smooth([(362,324),(392,314),(426,326),(450,354),(412,364),(378,354),(362,324)]))
    nose=poly(smooth([(516,408),(474,410),(450,428),(456,458),(484,480),(516,484)]))
    nosegap=nose.offset(G,J,2,0)-nose
    mouth=line([(512,470),(512,522)],G)+line(smooth([(512,520),(474,526),(440,552)]),G)
    brow=line(smooth([(372,284),(420,284),(466,318)]),G*.95)
    head=both(skull+ear)
    cut=both(earline+eye+mouth+nosegap+brow)
    face=head-cut+both(nose)
    arcs=arc(557,500,48,52)+arc(570,430,48,70)
    rings=arcs-head.offset(G,J,2,0);r=.2
    def finish(c):
        c=c.translate([-512,0]).scale([k,k]);c=c.offset(-r,J,2,0).offset(r,J,2,0)      # nothing thinner than one 0.4 mm line
        c=c.offset(r*1.1,J,2,0).offset(-r*1.1,J,2,0);o=CS()                            # no gap under 0.44 mm
        for q in c.decompose():
            if q.area()>.35:o+=q
        return o
    f,a=finish(face),finish(rings);y=-(f+a).bounds()[1]
    return f.translate([0,y]),a.translate([0,y])
def logo(width): f,a=parts(width);return f+a
