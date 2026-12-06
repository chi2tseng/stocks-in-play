#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nas_studies.py — keep dashboard/studies/ in step with the shared Studies store on the NAS.

The NAS (https://sips.chi2tseng.synology.me:8443) holds the one Studies library that every
site edits (NAS site, GitHub Pages, local dashboard). This folder is a mirror of it: what
build_dashboard.py backfills, what /update-studies edits, and what git snapshots.

  py nas_studies.py              sync now (build_dashboard.py also calls sync() on every build)
  py nas_studies.py setkey [NEW] set or change the edit password (random if NEW is omitted)

Writing to the NAS needs the edit password. It is kept in .nas_key (gitignored) — that file
is also where to look it up when a new browser asks for it.

Which way: compare both sides with the hash recorded at the last sync (.studies_sync.json).
Only the NAS changed -> pull. Only this folder changed -> push. Both changed -> the newer
file wins and the other is kept as studies.json.conflict.bak. Images: copy whatever is
missing on either side. NAS unreachable -> skip, never fatal.
"""
import base64, hashlib, json, os, secrets, sys, urllib.request

DIR = os.path.dirname(os.path.abspath(__file__))
NAS = os.environ.get('SIPS_NAS', 'https://sips.chi2tseng.synology.me:8443')
SDIR = os.path.join(DIR, 'dashboard', 'studies')
SJ = os.path.join(SDIR, 'studies.json')
IDIR = os.path.join(SDIR, 'images')
STATE = os.path.join(DIR, '.studies_sync.json')
KEY_FILE = os.path.join(DIR, '.nas_key')
MIME = {'png': 'png', 'jpg': 'jpeg', 'webp': 'webp', 'gif': 'gif'}


def _req(path, payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
    headers = {'Content-Type': 'application/json', 'User-Agent': 'sips-studies-sync'}
    if os.path.exists(KEY_FILE):
        headers['X-SIPS-Key'] = open(KEY_FILE, encoding='utf-8').read().strip()
    req = urllib.request.Request(NAS + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def _canon(arr):
    return hashlib.sha256(json.dumps(arr, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


def _write_local(arr, mtime=None):
    tmp = SJ + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(arr, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SJ)
    if mtime:
        os.utime(SJ, (mtime, mtime))


def sync(verbose=True):
    say = print if verbose else (lambda *a: None)
    try:
        health = json.loads(_req('/api/health'))
        if health.get('store') != 'nas':
            say('[studies-sync] skipped: %s is not the NAS store' % NAS); return 'skip'
        os.makedirs(IDIR, exist_ok=True)
        nas = json.loads(_req('/studies/studies.json'))
        local = json.load(open(SJ, encoding='utf-8')) if os.path.exists(SJ) else []
        last = (json.load(open(STATE, encoding='utf-8')) if os.path.exists(STATE) else {}).get('hash')
        hn, hl = _canon(nas), _canon(local)
        nas_changed, local_changed = hn != last, hl != last
        if hn == hl:
            action = 'same'
        elif nas_changed and not local_changed:
            action = 'pull'
        elif local_changed and not nas_changed:
            action = 'push'
        else:                                     # both changed (or first run): newer file wins
            local_m = os.path.getmtime(SJ) if os.path.exists(SJ) else 0
            action = 'pull' if health.get('studiesMtime', 0) >= local_m else 'push'
            loser = local if action == 'pull' else nas
            with open(SJ + '.conflict.bak', 'w', encoding='utf-8') as f:
                json.dump(loser, f, ensure_ascii=False, indent=2)
            say('[studies-sync] both sides changed; %s wins, other copy kept as studies.json.conflict.bak'
                % ('NAS' if action == 'pull' else 'local'))
        if action == 'pull':
            _write_local(nas, health.get('studiesMtime')); final = hn
        elif action == 'push':
            _req('/api/studies/save', local); final = hl
        else:
            final = hn
        # images: copy whatever is missing on either side
        nas_idx = json.loads(_req('/studies/images/index.json'))
        have = {f for f in os.listdir(IDIR) if f.rsplit('.', 1)[-1] in MIME}
        down = [f for f in nas_idx.values() if f not in have]
        up = [f for f in have if f not in nas_idx.values()]
        for f in down:
            with open(os.path.join(IDIR, f), 'wb') as out:
                out.write(_req('/studies/images/' + f))
        for f in up:
            key, ext = f.rsplit('.', 1)
            b64 = base64.b64encode(open(os.path.join(IDIR, f), 'rb').read()).decode('ascii')
            _req('/api/studies/image', {'key': key, 'dataUrl': 'data:image/%s;base64,%s' % (MIME[ext], b64)})
        idx = {f.rsplit('.', 1)[0]: f for f in sorted(os.listdir(IDIR)) if f.rsplit('.', 1)[-1] in MIME}
        with open(os.path.join(IDIR, 'index.json'), 'w', encoding='utf-8') as f:
            json.dump(idx, f, ensure_ascii=False, indent=2, sort_keys=True)
        with open(STATE, 'w', encoding='utf-8') as f:
            json.dump({'hash': final, 'nas': NAS}, f)
        say('[studies-sync] %s: %d studies (images: %d down, %d up)'
            % (action, len(nas if action != 'push' else local), len(down), len(up)))
        return action
    except Exception as e:
        say('[studies-sync] skipped (non-fatal): %s' % e)
        return 'skip'


def setkey(new=None):
    abc = 'abcdefghjkmnpqrstuvwxyz23456789'                       # no look-alikes (0/o, 1/l/i)
    new = new or '-'.join(''.join(secrets.choice(abc) for _ in range(4)) for _ in range(3))
    _req('/api/key/set', {'key': new})                            # sends the current key, if any
    with open(KEY_FILE, 'w', encoding='utf-8') as f:
        f.write(new)
    print('[studies-sync] edit password set; it is in %s' % KEY_FILE)


if __name__ == '__main__':
    if sys.argv[1:2] == ['setkey']:
        setkey(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        sys.exit(0 if sync() != 'skip' else 1)
