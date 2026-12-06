import fs from 'node:fs'
import path from 'node:path'
import { BufferJSON, initAuthCreds, proto } from 'baileys'
import {
  loadAuthRows, putAuthRow, deleteAuthRow, deleteAuthAccount, legacySessionRows
} from './database.js'
import { remotePull, remoteSet, remoteDelete, remoteDeleteAccount, remoteEnabled } from './remote.js'

/*
 * Baileys auth state stored in SQLite instead of loose files.
 *
 * - SQLite (session.db) is the single source of truth. Every key change is written immediately
 *   (previous versions only copied files on `creds.update`, so most signal keys were never saved).
 * - Row names are the same as the old file names ("creds.json", "pre-key-1.json", ...), so an
 *   existing logged-in session is migrated automatically on first boot.
 * - With TURSO_* configured, rows are mirrored remotely and restored when the local disk is empty.
 */

const fixName = file => file.replace(/\//g, '__').replace(/\\/g, '__').replace(/:/g, '-')
const SAFE = /^[A-Za-z0-9._=+-]+$/   // base64 key ids contain = and +

export async function useDbAuthState(accountId, legacyDir) {
  let rows = loadAuthRows(accountId)

  // 1) remote mirror: restore anything missing locally (or newer remotely)
  if (remoteEnabled()) {
    let restored = 0
    for (const r of await remotePull(accountId)) {
      const local = rows.get(r.name)
      if (!local || r.ts > local.ts) { putAuthRow(accountId, r.name, r.content, r.ts); restored++ }
    }
    if (restored) console.log(`Restored ${restored} session file(s) from Turso`)
    rows = loadAuthRows(accountId)
  }

  // 2) one-time migration of an old file-based / database.db-based session
  if (!rows.has('creds.json')) {
    const legacy = legacySessionRows(accountId)
    if (legacyDir && fs.existsSync(legacyDir)) {
      for (const name of fs.readdirSync(legacyDir)) {
        const file = path.join(legacyDir, name)
        if (SAFE.test(name) && !/\.(tmp|bak)$/.test(name) && fs.statSync(file).isFile()) legacy[name] = fs.readFileSync(file, 'utf8')   // files on disk are newer than any old DB copy
      }
    }
    if (legacy['creds.json']) {
      for (const [name, content] of Object.entries(legacy)) {
        putAuthRow(accountId, name, content)
        remoteSet(accountId, name, content)
      }
      console.log(`Migrated ${Object.keys(legacy).length} old session file(s) into SQLite`)
      rows = loadAuthRows(accountId)
    }
  }

  const read = name => {
    const row = rows.get(name)
    if (!row) return null
    try { return JSON.parse(row.content, BufferJSON.reviver) }
    catch { return null }
  }
  const write = (name, value) => {
    const content = JSON.stringify(value, BufferJSON.replacer)
    const ts = Date.now()
    rows.set(name, { content, ts })
    putAuthRow(accountId, name, content, ts)
    remoteSet(accountId, name, content, ts)
  }
  const remove = name => {
    if (!rows.delete(name)) return
    deleteAuthRow(accountId, name)
    remoteDelete(accountId, name)
  }

  const creds = read('creds.json') || initAuthCreds()

  return {
    state: {
      creds,
      keys: {
        get: async (type, ids) => {
          const data = {}
          for (const id of ids) {
            let value = read(`${type}-${fixName(String(id))}.json`)
            if (type === 'app-state-sync-key' && value) value = proto.Message.AppStateSyncKeyData.fromObject(value)
            if (value !== null && value !== undefined) data[id] = value
          }
          return data
        },
        set: async data => {
          for (const type in data) {
            for (const id in data[type]) {
              const value = data[type][id]
              const name = `${type}-${fixName(String(id))}.json`
              if (value) write(name, value); else remove(name)
            }
          }
        }
      }
    },
    saveCreds: async () => { write('creds.json', creds) },
    close: () => {}
  }
}

/** Forget the login completely (real logout). */
export function wipeAuthState(accountId) {
  deleteAuthAccount(accountId)
  remoteDeleteAccount(accountId)
}

/** Dashboard "export" helper: { name: base64 } */
export function exportAuthFiles(accountId) {
  const files = {}
  for (const [name, row] of loadAuthRows(accountId)) files[name] = Buffer.from(row.content, 'utf8').toString('base64')
  return files
}

/** Dashboard "import" helper. */
export function importAuthFiles(accountId, files) {
  for (const [name, encoded] of Object.entries(files)) {
    if (!SAFE.test(name) || typeof encoded !== 'string') throw Object.assign(new Error('invalid session file'), { status: 400 })
    const content = Buffer.from(encoded, 'base64').toString('utf8')
    putAuthRow(accountId, name, content)
    remoteSet(accountId, name, content)
  }
}
