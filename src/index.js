import { config, validateConfig } from './config.js'
import fs from 'node:fs'
import path from 'node:path'
import { loadStore, flushStore, getActiveAccountId } from './store.js'
import { createServer } from './server.js'
import { start } from './whatsapp.js'
import { initDatabase, flushDatabase, loadAuthRows } from './database.js'
import { remoteFlush } from './remote.js'

validateConfig()
await initDatabase()
loadStore()
// ---- session persistence self-check (shows up in Railway deploy logs) ----
{
  let writable = true
  try {
    const probe = path.join(config.dataDir, '.write-test')
    fs.writeFileSync(probe, String(Date.now())); fs.rmSync(probe)
  } catch (e) { writable = false; console.error(`[storage] DATA_DIR ${config.dataDir} is NOT writable (${e.code}). On Railway set RAILWAY_RUN_UID=0 so the Volume is writable.`) }
  const onRailway = !!process.env.RAILWAY_ENVIRONMENT
  const volume = process.env.RAILWAY_VOLUME_MOUNT_PATH
  const volumeOk = volume ? path.resolve(volume) === config.dataDir : false
  const hasSession = loadAuthRows(getActiveAccountId()).has('creds.json')
  console.log(`[storage] dir=${config.dataDir} writable=${writable} turso=${!!config.turso.url} volume=${volume || 'none'} savedLogin=${hasSession}`)
  if (onRailway && !volumeOk && !config.turso.url) {
    console.error('[storage] WARNING: no Volume mounted at DATA_DIR and no Turso configured - the WhatsApp login WILL be lost on every redeploy. Attach a Railway Volume (mount path /data) or set TURSO_DATABASE_URL + TURSO_AUTH_TOKEN.')
  } else if (onRailway && volume && !volumeOk) {
    console.error(`[storage] WARNING: Volume is mounted at ${volume} but DATA_DIR is ${config.dataDir}. Remove the DATA_DIR variable or set it to ${volume}.`)
  }
}
createServer().listen(config.port, '0.0.0.0', () => console.log(`API listening on :${config.port}`))
const boot = () => start().catch(e => {
  console.error('WhatsApp start failed, retrying in 10s:', e)
  setTimeout(boot, 10_000)
})
boot()

// On redeploy the platform sends SIGTERM: write everything to disk (and Turso) before exiting.
let stopping = false
for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, async () => {
    if (stopping) return
    stopping = true
    try { flushStore(); flushDatabase() } catch (e) { console.error('flush failed:', e.message) }
    try { await Promise.race([remoteFlush(), new Promise(r => setTimeout(r, 4000))]) } catch {}
    process.exit(0)
  })
}
