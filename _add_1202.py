import csv, io, sys, json
from prepost_quote import prepost_quote
DATE='2026-12-02'
SYMS=json.load(io.open(sys.argv[1],encoding='utf-8'))
rows=list(csv.DictReader(io.open('candidates.csv',encoding='utf-8-sig')))
have={r['Symbol'] for r in rows}; add=[]; miss=[]
for s,n in SYMS.items():
    if s in have: continue
    q=prepost_quote(s)
    if not q: miss.append(s); continue
    chg,last,vol=q
    rows.append(dict(Symbol=s,Last='%.2f'%last,ChgPct='%.2f'%chg,Volume=str(int(vol or 0)),Session='headline',SessionDate=DATE,Direction='up' if chg>=0 else 'down',Name=n)); add.append('%s %+.2f'%(s,chg))
f=io.open('candidates.csv','w',encoding='utf-8-sig',newline='')
w=csv.DictWriter(f,fieldnames=['Symbol','Last','ChgPct','Volume','Session','SessionDate','Direction','Name']); w.writeheader(); w.writerows(rows); f.close()
print('added',len(add),add); print('noquote',miss)
