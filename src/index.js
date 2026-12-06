import { config, validateConfig } from './config.js'
import { loadStore, flushStore } from './store.js'
import { createServer } from './server.js'
import { start } from './whatsapp.js'
import { initDatabase, flushDatabase } from './database.js'
import { remoteFlush } from './remote.js'

validateConfig()
loadStore()
await initDatabase()
if (config.dataDir === '/data') {
  console.log('Session data is configured under persistent path /data')
}
if (config.turso.url) console.log('Remote SQLite backup (Turso) enabled for the login session')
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
