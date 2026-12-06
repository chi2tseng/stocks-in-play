// SIPs dashboard on the NAS — no login, zero dependencies.
// Serves ../dashboard and keeps the checkout current with GitHub main (git fetch every 2 min).
// Also the one shared Studies store: the same /api/studies/* endpoints as sidecar.py, kept in
// SIPS_STORE (outside the git checkout, so a sync never touches it). The NAS site, GitHub Pages
// and the local dashboard all read and write this one copy. A dated backup is kept per day.
// Reading is open; writing needs the edit password (header X-SIPS-Key) once one has been set
// with POST /api/key/set. Only its SHA-256 is kept, in a file next to the store.
// Started by nas/docker-compose.yml. Local test: `node nas/server.mjs` with SIPS_NO_SYNC=1.
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import crypto from 'node:crypto';
import { execFile } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ROOT = path.join(REPO, 'dashboard');
const PORT = Number(process.env.PORT || 8791);
const SYNC_SEC = Number(process.env.SIPS_SYNC_SEC || 120);
const MIME = { html: 'text/html; charset=utf-8', json: 'application/json; charset=utf-8', js: 'text/javascript; charset=utf-8',
  css: 'text/css; charset=utf-8', svg: 'image/svg+xml', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg',
  webp: 'image/webp', gif: 'image/gif', ico: 'image/x-icon', txt: 'text/plain; charset=utf-8' };
const GZIP = new Set(['html', 'json', 'js', 'css', 'svg', 'txt']);
const gzCache = new Map();           // file path -> { tag, buf }
const STORE = process.env.SIPS_STORE || path.resolve(REPO, '..', 'studies');   // /data/studies on the NAS
const IMAGES = path.join(STORE, 'images');
const STUDIES_JSON = path.join(STORE, 'studies.json');
const BACKUPS = path.join(STORE, 'backup');
const IMG_EXT = ['png', 'jpg', 'webp', 'gif'];
const CORS = { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Methods': 'GET,POST,DELETE,OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type, X-SIPS-Key' };
const KEY_FILE = STORE + '.key';                 // outside STORE, so /studies/* can never serve it
const sha = (s) => crypto.createHash('sha256').update(String(s)).digest();
const keyHash = () => (fs.existsSync(KEY_FILE) ? Buffer.from(fs.readFileSync(KEY_FILE, 'utf8').trim(), 'hex') : null);
const keyOk = (req) => { const h = keyHash(); return !!h && h.length === 32 && crypto.timingSafeEqual(h, sha(req.headers['x-sips-key'] || '')); };

// First run: seed the store from the copy committed in git.
fs.mkdirSync(IMAGES, { recursive: true });
fs.mkdirSync(BACKUPS, { recursive: true });
if (!fs.existsSync(STUDIES_JSON)) {
  const seed = path.join(ROOT, 'studies');
  if (fs.existsSync(path.join(seed, 'studies.json'))) fs.copyFileSync(path.join(seed, 'studies.json'), STUDIES_JSON);
  else fs.writeFileSync(STUDIES_JSON, '[]');
  for (const f of fs.existsSync(path.join(seed, 'images')) ? fs.readdirSync(path.join(seed, 'images')) : [])
    if (IMG_EXT.includes(f.split('.').pop())) fs.copyFileSync(path.join(seed, 'images', f), path.join(IMAGES, f));
}
const imageIndex = () => Object.fromEntries(fs.readdirSync(IMAGES)
  .filter((f) => IMG_EXT.includes(f.split('.').pop())).map((f) => [f.slice(0, f.lastIndexOf('.')), f]));
const writeIndex = () => fs.writeFileSync(path.join(IMAGES, 'index.json'), JSON.stringify(imageIndex(), null, 2));
writeIndex();
const atomic = (file, data) => { fs.writeFileSync(file + '.tmp', data); fs.renameSync(file + '.tmp', file); };
const sendJson = (res, code, obj) =>
  res.writeHead(code, { 'Content-Type': MIME.json, 'Cache-Control': 'no-store', ...CORS }).end(JSON.stringify(obj));
const readBody = (req, maxBytes) => new Promise((resolve, reject) => {
  const parts = []; let n = 0;
  req.on('data', (c) => { n += c.length; if (n > maxBytes) { reject(new Error('body too large')); req.destroy(); } else parts.push(c); });
  req.on('end', () => resolve(Buffer.concat(parts).toString('utf8')));
  req.on('error', reject);
});

async function api(req, res, p) {
  if (req.method === 'GET' && p === '/api/health') {
    const studies = JSON.parse(fs.readFileSync(STUDIES_JSON, 'utf8'));
    return sendJson(res, 200, { ok: true, writable: true, studiesCount: Array.isArray(studies) ? studies.length : 0,
      imagesCount: Object.keys(imageIndex()).length, studiesMtime: fs.statSync(STUDIES_JSON).mtimeMs / 1000, store: 'nas',
      needsKey: !!keyHash(), keyOk: keyOk(req) });
  }
  if (keyHash() && !keyOk(req)) return sendJson(res, 401, { ok: false, error: 'edit password required' });
  if (req.method === 'POST' && p === '/api/key/set') {          // first call sets it; later calls need the current one
    const { key = '' } = JSON.parse(await readBody(req, 4096));
    if (String(key).length < 8) return sendJson(res, 400, { ok: false, error: 'password must be at least 8 characters' });
    atomic(KEY_FILE, sha(key).toString('hex'));
    return sendJson(res, 200, { ok: true });
  }
  if (req.method === 'POST' && p === '/api/studies/save') {
    const arr = JSON.parse(await readBody(req, 20e6));
    if (!Array.isArray(arr)) return sendJson(res, 400, { ok: false, error: 'expected JSON array of studies' });
    const bak = path.join(BACKUPS, `studies-${new Date().toISOString().slice(0, 10)}.json`);
    if (!fs.existsSync(bak)) {                       // state before the first save of each day; keep 60 days
      fs.copyFileSync(STUDIES_JSON, bak);
      for (const old of fs.readdirSync(BACKUPS).sort().slice(0, -60)) fs.unlinkSync(path.join(BACKUPS, old));
    }
    atomic(STUDIES_JSON, JSON.stringify(arr, null, 2));
    return sendJson(res, 200, { ok: true, count: arr.length });
  }
  if (req.method === 'POST' && p === '/api/studies/image') {
    const { key = '', dataUrl = '' } = JSON.parse(await readBody(req, 30e6));
    const m = /^data:image\/(png|jpeg|jpg|webp|gif);base64,(.+)$/s.exec(dataUrl);
    if (!/^[A-Za-z0-9_-]{1,128}$/.test(key) || !m) return sendJson(res, 400, { ok: false, error: 'bad key or dataUrl' });
    const ext = m[1] === 'jpeg' ? 'jpg' : m[1];
    for (const e of IMG_EXT) if (e !== ext) fs.rmSync(path.join(IMAGES, `${key}.${e}`), { force: true });
    const bin = Buffer.from(m[2], 'base64');
    atomic(path.join(IMAGES, `${key}.${ext}`), bin);
    writeIndex();
    return sendJson(res, 200, { ok: true, path: `studies/images/${key}.${ext}`, bytes: bin.length });
  }
  const del = req.method === 'DELETE' && /^\/api\/studies\/image\/([A-Za-z0-9_-]{1,128})\/?$/.exec(p);
  if (del) {
    for (const e of IMG_EXT) fs.rmSync(path.join(IMAGES, `${del[1]}.${e}`), { force: true });
    writeIndex();
    return sendJson(res, 200, { ok: true });
  }
  sendJson(res, 404, { ok: false, error: `unknown ${req.method}: ${p}` });
}
const state = { commit: '', commitTime: '', checkedAt: '', error: '' };

const git = (...args) => new Promise((res, rej) =>
  execFile('git', ['-C', REPO, ...args], { timeout: 300000 }, (e, out, err) => (e ? rej(new Error(err || e.message)) : res(out.trim()))));

async function readHead() {
  [state.commit, state.commitTime] = (await git('log', '-1', '--format=%h %cI')).split(' ');
}

async function sync() {
  try {
    await git('fetch', '--depth', '1', 'origin', 'main');
    if ((await git('rev-parse', 'FETCH_HEAD')) !== (await git('rev-parse', 'HEAD'))) {
      const serverChanged = (await git('diff', '--name-only', 'HEAD', 'FETCH_HEAD', '--', 'nas/server.mjs')) !== '';
      await git('reset', '--hard', 'FETCH_HEAD');
      gzCache.clear();
      if (serverChanged) { console.log('server.mjs changed, restarting'); process.exit(0); }   // docker restarts us on the new code
      await readHead();
      console.log(new Date().toISOString(), 'updated to', state.commit);
      await git('reflog', 'expire', '--expire=now', '--all');
      await git('gc', '-q', '--prune=now');          // shallow history: drop yesterday's blobs
    }
    state.error = '';
  } catch (e) {
    state.error = String(e.message).slice(0, 300);
    console.error(new Date().toISOString(), 'sync failed:', state.error);
  }
  state.checkedAt = new Date().toISOString();
}

http.createServer((req, res) => {
  let p;
  try { p = decodeURIComponent(new URL(req.url, 'http://x').pathname); } catch { res.writeHead(400).end(); return; }
  if (p.includes('\0')) { res.writeHead(400).end(); return; }        // fs calls throw on NUL bytes
  if (req.method === 'OPTIONS') { res.writeHead(204, CORS).end(); return; }
  if (p.startsWith('/api/')) { api(req, res, p).catch((e) => sendJson(res, 400, { ok: false, error: String(e.message) })); return; }
  if (req.method !== 'GET' && req.method !== 'HEAD') { res.writeHead(405).end(); return; }
  if (p === '/nas-status') {
    res.writeHead(200, { 'Content-Type': MIME.json, 'Cache-Control': 'no-store' }).end(JSON.stringify(state));
    return;
  }
  if (p.endsWith('/')) p += 'index.html';
  // /studies/* comes from the shared store, everything else from the git checkout.
  const base = p.startsWith('/studies/') ? STORE : ROOT;
  const file = path.join(base, p.startsWith('/studies/') ? p.slice('/studies'.length) : p);
  if (!file.startsWith(base + path.sep) || file.startsWith(BACKUPS)) { res.writeHead(403).end(); return; }
  fs.stat(file, (err, st) => {
    if (err || !st.isFile()) { res.writeHead(404, { 'Content-Type': MIME.txt }).end('not found'); return; }
    const ext = path.extname(file).slice(1).toLowerCase();
    const tag = `"${st.size}-${Math.floor(st.mtimeMs)}"`;
    const head = { 'Content-Type': MIME[ext] || 'application/octet-stream', ETag: tag, ...CORS,
      'Cache-Control': base === STORE ? 'no-store' : /^(png|svg|jpg|webp)$/.test(ext) ? 'public, max-age=86400' : 'no-cache' };
    if (req.headers['if-none-match'] === tag) { res.writeHead(304, head).end(); return; }
    const gz = GZIP.has(ext) && /\bgzip\b/.test(req.headers['accept-encoding'] || '');
    if (!gz) {
      res.writeHead(200, { ...head, 'Content-Length': st.size });
      if (req.method === 'HEAD') res.end(); else fs.createReadStream(file).pipe(res);
      return;
    }
    const send = (buf) => {
      res.writeHead(200, { ...head, 'Content-Encoding': 'gzip', Vary: 'Accept-Encoding', 'Content-Length': buf.length });
      res.end(req.method === 'HEAD' ? undefined : buf);
    };
    const hit = gzCache.get(file);
    if (hit && hit.tag === tag) { send(hit.buf); return; }
    fs.readFile(file, (e, raw) => {
      if (e) { res.writeHead(500).end(); return; }
      const buf = zlib.gzipSync(raw);
      gzCache.set(file, { tag, buf });
      send(buf);
    });
  });
}).on('clientError', (e, sock) => sock.destroy()).listen(PORT, '0.0.0.0', () => console.log(`SIPs dashboard on :${PORT}, root ${ROOT}`));

if (!process.env.SIPS_NO_SYNC) {
  readHead().catch(() => {}).then(sync);
  setInterval(sync, SYNC_SEC * 1000);
}
