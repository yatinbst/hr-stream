import { config, validateConfig } from './config.js'
import { loadStore, flushStore } from './store.js'
import { createServer } from './server.js'
import { start } from './whatsapp.js'

validateConfig()
loadStore()
createServer().listen(config.port, () => console.log(`API listening on :${config.port}`))
start().catch(e => { console.error('WhatsApp start failed:', e); process.exit(1) })

for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, () => { try { flushStore() } finally { process.exit(0) } })
}