import { config, validateConfig } from './config.js'
import { loadStore, flushStore } from './store.js'
import { createServer } from './server.js'
import { start } from './whatsapp.js'
import { initDatabase } from './database.js'

validateConfig()
loadStore()
await initDatabase()
if (config.dataDir === '/data') {
  console.log('Session data is configured under persistent path /data')
}
createServer().listen(config.port, '0.0.0.0', () => console.log(`API listening on :${config.port}`))
start().catch(e => { console.error('WhatsApp start failed:', e) })

for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, () => { try { flushStore() } finally { process.exit(0) } })
}