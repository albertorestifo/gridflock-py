import re, sys, math, collections
feat=None; z=0; x=y=None; T=0; out=collections.defaultdict(list); tool=0
for line in open(sys.argv[1]):
    if line.startswith('; FEATURE:'): feat=line[10:].strip(); continue
    if line.startswith(';Z:'): z=float(line[3:]); continue
    m=re.match(r'^T(\d+)', line)
    if m: tool=int(m.group(1)); continue
    if line.startswith(('G1 ','G0 ','G1\t')):
        d=dict((k,float(v)) for k,v in re.findall(r'([XYZE])(-?[\d.]+)', line))
        nx,ny=d.get('X',x),d.get('Y',y)
        if 'Z' in d: z=d['Z']
        if feat in ('Bridge','Floating vertical shell') and d.get('E',0)>0 and x is not None and nx is not None:
            out[feat].append((math.hypot(nx-x,ny-y), round(z,2), round(nx,1), round(ny,1), tool))
        x,y=nx,ny
for f,v in out.items():
    v.sort(reverse=True)
    L=[s[0] for s in v]
    print(f, 'segments', len(v), 'max %.1f mm'%L[0], '>6mm:', sum(l>6 for l in L), '>10mm:', sum(l>10 for l in L), 'tools', sorted(set(s[4] for s in v)))
    print('  top:', v[:6])
    zs=collections.Counter(s[1] for s in v if s[0]>6); print('  z of >6mm:', sorted(zs.items())[:12], '...' if len(zs)>12 else '')
