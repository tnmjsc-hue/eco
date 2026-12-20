import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { verifyForexPointer, verifyForexCalendar } from '../public/forex-factory-model.js';

const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const pointerPath = '/data/forex-factory/latest.json';
const statusPath = '/data/forex-factory/status.json';
const pointerBytes = await readFile('public' + pointerPath);
const statusBytes = await readFile('public' + statusPath);
const pointer = JSON.parse(pointerBytes);
verifyForexPointer(pointer);
const data = await readFile('public' + pointer.url);
if (hash(data) !== pointer.sha256) throw Error('Invalid calendar release hash');
verifyForexCalendar(JSON.parse(data), pointer);

const assets = [[pointerPath, hash(pointerBytes)], [statusPath, hash(statusBytes)], [pointer.url, pointer.sha256]];
for (let attempt = 0; attempt < 40; attempt++) {
  await new Promise(resolve => setTimeout(resolve, 10000));
  if (attempt === 9) {
    const hook = process.env.CLOUDFLARE_DEPLOY_HOOK;
    if (!hook || new URL(hook).hostname !== 'api.cloudflare.com') throw Error('Missing approved Pages deployment hook');
    try {
      const response = await fetch(hook, {method:'POST', signal:AbortSignal.timeout(30000)});
      if (!response.ok) throw Error();
      await response.body?.cancel();
    } catch {
      throw Error('Pages deployment hook failed');
    }
  }
  try {
    const checks = await Promise.all(['https://eco.tnmp.cloud', 'https://eco-tnmp.pages.dev'].flatMap(origin =>
      assets.map(async ([path, expected]) => {
        const response = await fetch(origin + path, {cache:'no-store', signal:AbortSignal.timeout(15000)});
        return response.ok && hash(Buffer.from(await response.arrayBuffer())) === expected;
      })
    ));
    if (checks.every(Boolean)) {
      console.log(JSON.stringify({production_verified:true, release_id:pointer.release_id}));
      process.exit(0);
    }
  } catch { /* CDN may still serve the preceding release. */ }
}
throw Error('Production calendar did not match verified display assets');
