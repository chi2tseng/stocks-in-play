// SIPs dashboard on the NAS — read-only static site, no login, zero dependencies.
// Serves ../dashboard and keeps the checkout current with GitHub main (git fetch every 2 min).
// Started by nas/docker-compose.yml. Local test: `node nas/server.mjs` with SIPS_NO_SYNC=1.
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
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
      await git('reset', '--hard', 'FETCH_HEAD');
      gzCache.clear();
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
  if (req.method !== 'GET' && req.method !== 'HEAD') { res.writeHead(405).end(); return; }
  let p;
  try { p = decodeURIComponent(new URL(req.url, 'http://x').pathname); } catch { res.writeHead(400).end(); return; }
  if (p === '/nas-status') {
    res.writeHead(200, { 'Content-Type': MIME.json, 'Cache-Control': 'no-store' }).end(JSON.stringify(state));
    return;
  }
  if (p.endsWith('/')) p += 'index.html';
  const file = path.join(ROOT, p);
  if (file !== ROOT && !file.startsWith(ROOT + path.sep)) { res.writeHead(403).end(); return; }
  fs.stat(file, (err, st) => {
    if (err || !st.isFile()) { res.writeHead(404, { 'Content-Type': MIME.txt }).end('not found'); return; }
    const ext = path.extname(file).slice(1).toLowerCase();
    const tag = `"${st.size}-${Math.floor(st.mtimeMs)}"`;
    const head = { 'Content-Type': MIME[ext] || 'application/octet-stream', ETag: tag,
      'Cache-Control': ext === 'png' || ext === 'svg' || ext === 'jpg' || ext === 'webp' ? 'public, max-age=86400' : 'no-cache' };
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
}).listen(PORT, '0.0.0.0', () => console.log(`SIPs dashboard on :${PORT}, root ${ROOT}`));

if (!process.env.SIPS_NO_SYNC) {
  readHead().catch(() => {}).then(sync);
  setInterval(sync, SYNC_SEC * 1000);
}
