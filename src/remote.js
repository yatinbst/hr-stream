import { config } from './config.js'
import { encryptText, decryptText } from './database.js'

/*
 * OPTIONAL remote SQLite mirror (Turso / libSQL) for the WhatsApp login session.
 *
 * Why: on hosts without a persistent disk (Koyeb/Render free, Heroku-style), /data is wiped on
 * every redeploy - so even the local SQLite file is gone and WhatsApp asks for a QR again.
 * With TURSO_DATABASE_URL + TURSO_AUTH_TOKEN set, every session change is mirrored (encrypted)
 * to Turso and restored automatically on the next boot.
 */

const TABLE = 'wa_session'
let client = null
let failedOnce = false
const pending = new Map()           // "account\0name" -> { op, account, name, content, ts }
let timer = null
let flushing = null

export const remoteEnabled = () => !!config.turso.url

function normalizeUrl(url) {
  // libsql:// would use a WebSocket (missing on Node 20); plain https works everywhere.
  return url.replace(/^libsql:\/\//i, 'https://')
}

async function getClient() {
  if (client) return client
  const url = normalizeUrl(config.turso.url)
  // web build = pure fetch (no native module); file: URLs (local libSQL file, handy for tests) need the node build
  const { createClient } = url.startsWith('file:') ? await import('@libsql/client') : await import('@libsql/client/web')
  const c = createClient({ url, authToken: config.turso.authToken || undefined })
  await c.execute(`CREATE TABLE IF NOT EXISTS ${TABLE} (account_id TEXT NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL, updated_at INTEGER, PRIMARY KEY(account_id, name))`)
  client = c
  return c
}

/** Returns [{ name, content, ts }] (decrypted) or [] when disabled / unreachable. Never throws. */
export async function remotePull(accountId) {
  if (!remoteEnabled()) return []
  try {
    const c = await getClient()
    const rs = await c.execute({ sql: `SELECT name, content, updated_at FROM ${TABLE} WHERE account_id = ?`, args: [accountId] })
    const out = []
    for (const row of rs.rows) {
      try { out.push({ name: String(row.name), content: decryptText(String(row.content)), ts: Number(row.updated_at) || 0 }) }
      catch { /* encrypted with another key - ignore this row */ }
    }
    return out
  } catch (e) {
    console.error('Turso session restore failed (continuing with local data):', e.message)
    return []
  }
}

function queue(entry) {
  if (!remoteEnabled()) return
  pending.set(`${entry.account}\0${entry.name}`, entry)
  if (!timer) timer = setTimeout(() => { timer = null; remoteFlush().catch(() => {}) }, 1500)
}

export const remoteSet = (account, name, content, ts = Date.now()) => queue({ op: 'set', account, name, content, ts })
export const remoteDelete = (account, name) => queue({ op: 'del', account, name })
export function remoteDeleteAccount(account) {
  if (!remoteEnabled()) return
  for (const k of [...pending.keys()]) if (k.startsWith(`${account}\0`)) pending.delete(k)
  queue({ op: 'wipe', account, name: '*' })
}

export async function remoteFlush() {
  if (!remoteEnabled()) return
  if (flushing) return flushing
  flushing = (async () => {
    try {
      while (pending.size) {
        const batch = [...pending.entries()].slice(0, 100)
        const stmts = batch.map(([, e]) => {
          if (e.op === 'set') return { sql: `INSERT INTO ${TABLE}(account_id,name,content,updated_at) VALUES(?,?,?,?) ON CONFLICT(account_id,name) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at`, args: [e.account, e.name, encryptText(e.content), e.ts] }
          if (e.op === 'del') return { sql: `DELETE FROM ${TABLE} WHERE account_id=? AND name=?`, args: [e.account, e.name] }
          return { sql: `DELETE FROM ${TABLE} WHERE account_id=?`, args: [e.account] }
        })
        const c = await getClient()
        await c.batch(stmts, 'write')
        for (const [k, e] of batch) if (pending.get(k) === e) pending.delete(k)   // keep entries changed meanwhile
        failedOnce = false
      }
    } catch (e) {
      if (!failedOnce) console.error('Turso sync failed, will retry:', e.message)
      failedOnce = true
      if (!timer) timer = setTimeout(() => { timer = null; remoteFlush().catch(() => {}) }, 10_000)
    } finally { flushing = null }
  })()
  return flushing
}
