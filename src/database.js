import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { fileURLToPath } from 'node:url'
import initSqlJs from 'sql.js'
import { config } from './config.js'

/*
 * Two encrypted SQLite files (sql.js, AES-256-GCM) inside DATA_DIR:
 *   session.db  - WhatsApp login (creds + signal keys). Tiny, flushed almost immediately.
 *   database.db - chats, contacts, messages cache. Can grow, flushed in the background.
 * Keeping them apart means a busy history sync never delays saving the login session.
 */

let SQL = null
let mainDb = null
let sessionDb = null
let initPromise = null

// ---------- encryption ----------
const key = () => crypto.createHash('sha256').update(config.sessionDbKey || config.apiKey).digest()

function encrypt(bytes) {
  const nonce = crypto.randomBytes(12)
  const cipher = crypto.createCipheriv('aes-256-gcm', key(), nonce)
  const ciphertext = Buffer.concat([cipher.update(bytes), cipher.final()])
  return Buffer.concat([nonce, cipher.getAuthTag(), ciphertext])
}

function decrypt(bytes) {
  if (bytes.length < 28) throw new Error('Invalid database file')
  const decipher = crypto.createDecipheriv('aes-256-gcm', key(), bytes.subarray(0, 12))
  decipher.setAuthTag(bytes.subarray(12, 28))
  return Buffer.concat([decipher.update(bytes.subarray(28)), decipher.final()])
}

/** Text helpers used for the optional remote mirror (so nothing leaves the box in plaintext). */
export const encryptText = text => encrypt(Buffer.from(text, 'utf8')).toString('base64')
export const decryptText = b64 => decrypt(Buffer.from(b64, 'base64')).toString('utf8')

// ---------- file handling ----------
function openEncrypted(file) {
  if (fs.existsSync(file)) {
    try { return new SQL.Database(decrypt(fs.readFileSync(file))) }
    catch {
      const recovery = `${file}.unreadable-${Date.now()}`
      fs.renameSync(file, recovery)
      fs.chmodSync(recovery, 0o600)
      console.error(`Database key mismatch (SESSION_DB_KEY / API_KEY changed?); preserved unreadable file at ${recovery}`)
    }
  }
  return new SQL.Database()
}

function writeEncrypted(file, db) {
  const tmp = `${file}.tmp`
  fs.writeFileSync(tmp, encrypt(Buffer.from(db.export())), { mode: 0o600 })
  fs.renameSync(tmp, file)
}

/** Debounced writer: waits `delay` after the last change, but never longer than `maxWait` in total. */
function makePersister(file, getDb, delay, maxWait) {
  let timer = null
  let firstAt = 0
  const run = () => {
    timer = null; firstAt = 0
    const db = getDb()
    if (!db) return
    try { writeEncrypted(file, db) } catch (e) { console.error(`Could not write ${path.basename(file)}:`, e.message) }
  }
  return {
    schedule() {
      const now = Date.now()
      if (!firstAt) firstAt = now
      if (timer) clearTimeout(timer)
      timer = setTimeout(run, Math.max(0, Math.min(delay, firstAt + maxWait - now)))
    },
    flush() { if (timer) { clearTimeout(timer); run() } },
    now() { if (timer) clearTimeout(timer); run() }
  }
}

let mainPersist = null
let sessionPersist = null

function columnsOf(db, table) {
  return db.exec(`PRAGMA table_info(${table})`)[0]?.values.map(r => r[1]) || []
}
function addMissingColumns(db, table, defs) {
  const have = columnsOf(db, table)
  for (const [name, type] of Object.entries(defs)) {
    if (!have.includes(name)) db.run(`ALTER TABLE ${table} ADD COLUMN ${name} ${type}`)
  }
}

export function initDatabase() {
  if (initPromise) return initPromise
  initPromise = (async () => {
    const wasmDir = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'node_modules', 'sql.js', 'dist')
    SQL = await initSqlJs({ locateFile: file => path.join(wasmDir, file) })
    fs.mkdirSync(config.dataDir, { recursive: true, mode: 0o700 })

    const mainFile = path.join(config.dataDir, 'database.db')
    const sessionFile = path.join(config.dataDir, 'session.db')
    mainDb = openEncrypted(mainFile)
    sessionDb = openEncrypted(sessionFile)

    sessionDb.run(`CREATE TABLE IF NOT EXISTS auth_files (account_id TEXT NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL, updated_at INTEGER, PRIMARY KEY(account_id, name))`)

    // legacy table (older versions kept the login here); still read once for migration
    mainDb.run(`CREATE TABLE IF NOT EXISTS session_files (account_id TEXT, name TEXT, content TEXT NOT NULL, updated_at INTEGER, PRIMARY KEY(account_id, name))`)
    mainDb.run(`CREATE TABLE IF NOT EXISTS chats (jid TEXT PRIMARY KEY, name TEXT, is_group INTEGER DEFAULT 0, phone TEXT, business_profile TEXT, profile_picture TEXT, status TEXT, updated_at INTEGER)`)
    addMissingColumns(mainDb, 'chats', { lid: 'TEXT', pn_jid: 'TEXT', last_ts: 'INTEGER', unread: 'INTEGER' })
    mainDb.run(`CREATE TABLE IF NOT EXISTS contacts (jid TEXT PRIMARY KEY, lid TEXT, pn_jid TEXT, saved_name TEXT, push_name TEXT, verified_name TEXT, updated_at INTEGER)`)
    mainDb.run(`CREATE TABLE IF NOT EXISTS business_profiles (jid TEXT PRIMARY KEY, profile TEXT NOT NULL, updated_at INTEGER)`)
    mainDb.run(`CREATE TABLE IF NOT EXISTS messages (jid TEXT NOT NULL, id TEXT NOT NULL, from_me INTEGER DEFAULT 0, participant TEXT, push_name TEXT, ts INTEGER, type TEXT, text TEXT, PRIMARY KEY(jid, id))`)
    mainDb.run(`CREATE INDEX IF NOT EXISTS messages_jid_ts ON messages(jid, ts)`)
    mainDb.run(`CREATE TABLE IF NOT EXISTS rules (id TEXT PRIMARY KEY, rule_json TEXT NOT NULL, updated_at INTEGER NOT NULL)`)

    mainPersist = makePersister(mainFile, () => mainDb, 4000, 20000)
    sessionPersist = makePersister(sessionFile, () => sessionDb, 150, 1000)
    mainPersist.now(); sessionPersist.now()
    return true
  })()
  return initPromise
}

/** Write everything to disk right now (used on shutdown). */
export function loadDatabaseRules() {
  if (!mainDb) return []
  return q(mainDb, `SELECT rule_json FROM rules ORDER BY updated_at ASC`).map(r => {
    try { return JSON.parse(r.rule_json) } catch { return null }
  }).filter(Boolean)
}

export function upsertDatabaseRule(rule) {
  if (!mainDb || !rule?.id) return
  mainDb.run(`INSERT INTO rules(id,rule_json,updated_at) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET rule_json=excluded.rule_json,updated_at=excluded.updated_at`, [rule.id, JSON.stringify(rule), Date.now()])
  mainPersist.schedule()
}

export function deleteDatabaseRule(id) {
  if (!mainDb) return false
  const before = q(mainDb, `SELECT COUNT(*) AS n FROM rules WHERE id=?`, [id])[0]?.n || 0
  mainDb.run(`DELETE FROM rules WHERE id=?`, [id])
  mainPersist.schedule()
  return !!before
}

export function flushDatabase() {
  mainPersist?.now()
  sessionPersist?.now()
}
export const persistDatabase = flushDatabase

const q = (db, sql, params = []) => {
  const stmt = db.prepare(sql)
  try {
    stmt.bind(params)
    const rows = []
    while (stmt.step()) rows.push(stmt.getAsObject())
    return rows
  } finally { stmt.free() }
}
const inTransaction = (db, fn) => {
  db.run('BEGIN')
  try { fn(); db.run('COMMIT') } catch (e) { try { db.run('ROLLBACK') } catch {} throw e }
}

// =====================================================================
// Login session (auth) storage
// =====================================================================
export function loadAuthRows(accountId) {
  if (!sessionDb) return new Map()
  const map = new Map()
  for (const r of q(sessionDb, `SELECT name, content, updated_at FROM auth_files WHERE account_id=?`, [accountId])) {
    map.set(r.name, { content: r.content, ts: Number(r.updated_at) || 0 })
  }
  return map
}

export function putAuthRow(accountId, name, content, ts = Date.now()) {
  sessionDb.run(`INSERT INTO auth_files(account_id,name,content,updated_at) VALUES(?,?,?,?) ON CONFLICT(account_id,name) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at`, [accountId, name, content, ts])
  sessionPersist.schedule()
}

export function deleteAuthRow(accountId, name) {
  sessionDb.run(`DELETE FROM auth_files WHERE account_id=? AND name=?`, [accountId, name])
  sessionPersist.schedule()
}

export function deleteAuthAccount(accountId) {
  if (!sessionDb) return
  sessionDb.run(`DELETE FROM auth_files WHERE account_id=?`, [accountId])
  mainDb?.run(`DELETE FROM session_files WHERE account_id=?`, [accountId])
  sessionPersist.now(); mainPersist?.schedule()
}

/** Old versions stored the login as base64 rows in database.db -> return them as {name: text}. */
export function legacySessionRows(accountId) {
  if (!mainDb) return {}
  const out = {}
  for (const r of q(mainDb, `SELECT name, content FROM session_files WHERE account_id=?`, [accountId])) {
    if (/^[A-Za-z0-9._=+-]+$/.test(r.name) && !/\.(tmp|bak)$/.test(r.name)) out[r.name] = Buffer.from(r.content, 'base64').toString('utf8')
  }
  return out
}

export function authStats() {
  if (!sessionDb) return { accounts: 0, files: 0 }
  const r = q(sessionDb, `SELECT COUNT(DISTINCT account_id) AS a, COUNT(*) AS f FROM auth_files`)[0]
  return { accounts: r?.a || 0, files: r?.f || 0 }
}

// =====================================================================
// Chats / contacts / messages cache
// =====================================================================
const nz = v => (v === undefined || v === null || v === '' ? null : v)

/** Merge-update: fields that are undefined/null never overwrite what we already know. */
export function upsertChats(list) {
  if (!mainDb || !list?.length) return
  inTransaction(mainDb, () => {
    for (const c of list) {
      if (!c?.jid) continue
      mainDb.run(
        `INSERT INTO chats(jid,name,is_group,phone,business_profile,profile_picture,status,lid,pn_jid,last_ts,unread,updated_at)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
         ON CONFLICT(jid) DO UPDATE SET
           name=COALESCE(excluded.name,name),
           is_group=excluded.is_group,
           phone=COALESCE(excluded.phone,phone),
           business_profile=COALESCE(excluded.business_profile,business_profile),
           profile_picture=COALESCE(excluded.profile_picture,profile_picture),
           status=COALESCE(excluded.status,status),
           lid=COALESCE(excluded.lid,lid),
           pn_jid=COALESCE(excluded.pn_jid,pn_jid),
           last_ts=MAX(COALESCE(excluded.last_ts,0),COALESCE(last_ts,0)),
           unread=COALESCE(excluded.unread,unread),
           updated_at=excluded.updated_at`,
        [c.jid, nz(c.name), c.isGroup ? 1 : 0, nz(c.phone), c.businessProfile ? JSON.stringify(c.businessProfile) : null,
          nz(c.profilePicture), nz(c.status), nz(c.lid), nz(c.pnJid), nz(c.lastTs), c.unread ?? null, Date.now()])
    }
  })
  mainPersist.schedule()
}
export const upsertChat = chat => upsertChats([chat])

export function upsertContacts(list) {
  if (!mainDb || !list?.length) return
  inTransaction(mainDb, () => {
    for (const c of list) {
      if (!c?.jid) continue
      mainDb.run(
        `INSERT INTO contacts(jid,lid,pn_jid,saved_name,push_name,verified_name,updated_at) VALUES(?,?,?,?,?,?,?)
         ON CONFLICT(jid) DO UPDATE SET
           lid=COALESCE(excluded.lid,lid), pn_jid=COALESCE(excluded.pn_jid,pn_jid),
           saved_name=COALESCE(excluded.saved_name,saved_name), push_name=COALESCE(excluded.push_name,push_name),
           verified_name=COALESCE(excluded.verified_name,verified_name), updated_at=excluded.updated_at`,
        [c.jid, nz(c.lid), nz(c.pnJid), nz(c.savedName), nz(c.pushName), nz(c.verifiedName), Date.now()])
    }
  })
  mainPersist.schedule()
}

export function getSenderName(jid) {
  if (!mainDb || !jid) return null
  const ids = aliasesOf(jid)
  const marks = ids.map(() => '?').join(',')
  const contact = q(mainDb, `SELECT saved_name,push_name,verified_name FROM contacts WHERE jid IN (${marks}) OR lid IN (${marks}) OR pn_jid IN (${marks}) LIMIT 1`, [...ids, ...ids, ...ids])[0]
  if (contact) {
    const name = contact.saved_name || contact.verified_name || contact.push_name
    if (name) return name
  }
  const profile = q(mainDb, `SELECT jid,profile FROM business_profiles WHERE jid IN (${marks}) LIMIT 1`, ids)[0]
  if (profile) {
    try {
      const value = JSON.parse(profile.profile)
      if (value?.name) return value.name
    } catch {}
  }
  const chat = q(mainDb, `SELECT name FROM chats WHERE jid IN (${marks}) OR lid IN (${marks}) OR pn_jid IN (${marks}) LIMIT 1`, [...ids, ...ids, ...ids])[0]
  return chat?.name || null
}

export function upsertBusinessProfile(jid, profile) {
  if (!mainDb || !jid) return
  mainDb.run(`INSERT INTO business_profiles(jid,profile,updated_at) VALUES(?,?,?) ON CONFLICT(jid) DO UPDATE SET profile=excluded.profile,updated_at=excluded.updated_at`, [jid, JSON.stringify(profile), Date.now()])
  mainPersist.schedule()
}

/** messages: [{jid,id,fromMe,participant,pushName,ts,type,text}] */
export function deletePlaceholderMessages() {
  if (!mainDb) return 0
  const before = q(mainDb, `SELECT COUNT(*) AS n FROM messages WHERE type='placeholderMessage'`)[0]?.n || 0
  mainDb.run(`DELETE FROM messages WHERE type='placeholderMessage'`)
  mainPersist.schedule()
  return before
}

export function insertMessages(list) {
  if (!mainDb || !list?.length) return
  const touched = new Set()
  inTransaction(mainDb, () => {
    for (const m of list) {
      if (!m?.jid || !m?.id) continue
      // a "waiting" stub must never overwrite real content; real content always replaces a stub
      mainDb.run(
        `INSERT INTO messages(jid,id,from_me,participant,push_name,ts,type,text) VALUES(?,?,?,?,?,?,?,?)
         ON CONFLICT(jid,id) DO UPDATE SET text=COALESCE(excluded.text,text), type=COALESCE(excluded.type,type), ts=COALESCE(excluded.ts,ts)
         WHERE ${m.waiting ? "0" : "1"}`,
        [m.jid, m.id, m.fromMe ? 1 : 0, nz(m.participant), nz(m.pushName), m.ts || 0, nz(m.type), nz(m.text)])
      touched.add(m.jid)
    }
    const max = config.maxMessagesPerChat
    if (max > 0) {
      for (const jid of touched) {
        mainDb.run(`DELETE FROM messages WHERE jid=? AND ts < COALESCE((SELECT ts FROM messages WHERE jid=? ORDER BY ts DESC LIMIT 1 OFFSET ?),0)`, [jid, jid, max])
      }
    }
  })
  mainPersist.schedule()
}

/** All ids a chat is known under (phone jid + lid), so history stays together. */
export function aliasesOf(jid) {
  const out = new Set([jid])
  if (!mainDb) return [...out]
  for (const table of ['chats', 'contacts']) {
    for (const r of q(mainDb, `SELECT jid,lid,pn_jid FROM ${table} WHERE jid=? OR lid=? OR pn_jid=?`, [jid, jid, jid])) {
      for (const v of [r.jid, r.lid, r.pn_jid]) if (v) out.add(v)
    }
  }
  return [...out]
}

export function listMessages(jid, { before = 0, limit = 50 } = {}) {
  if (!mainDb) return []
  const aliases = aliasesOf(jid)
  const marks = aliases.map(() => '?').join(',')
  const lim = Math.max(1, Math.min(200, Number(limit) || 50))
  const rows = q(mainDb,
    `SELECT jid,id,from_me,participant,push_name,ts,type,text FROM messages WHERE jid IN (${marks}) ${before ? 'AND ts < ?' : ''} ORDER BY ts DESC LIMIT ${lim}`,
    before ? [...aliases, Number(before)] : aliases)
  return rows.reverse().map(r => ({ jid: r.jid, id: r.id, fromMe: !!r.from_me, participant: r.participant, pushName: r.push_name, ts: r.ts, type: r.type, text: r.text }))
}

export function oldestMessage(jid) {
  if (!mainDb) return null
  const aliases = aliasesOf(jid)
  const r = q(mainDb, `SELECT jid,id,from_me,ts FROM messages WHERE jid IN (${aliases.map(() => '?').join(',')}) ORDER BY ts ASC LIMIT 1`, aliases)[0]
  return r ? { key: { remoteJid: r.jid, id: r.id, fromMe: !!r.from_me }, messageTimestamp: r.ts } : null
}

export function newestMessage(jid) {
  if (!mainDb) return null
  const aliases = aliasesOf(jid)
  const r = q(mainDb, `SELECT jid,id,from_me,ts FROM messages WHERE jid IN (${aliases.map(() => '?').join(',')}) ORDER BY ts DESC LIMIT 1`, aliases)[0]
  return r ? { key: { remoteJid: r.jid, id: r.id, fromMe: !!r.from_me }, messageTimestamp: r.ts } : null
}

/** Record that a phone jid and an @lid are the same person (only touches rows that already exist). */
export function linkAliases(pairs) {
  if (!mainDb || !pairs?.length) return
  inTransaction(mainDb, () => {
    for (const { lid, pn } of pairs) {
      if (!lid || !pn) continue
      mainDb.run(`UPDATE chats SET lid=?, pn_jid=? WHERE jid IN (?,?)`, [lid, pn, lid, pn])
      mainDb.run(`UPDATE contacts SET lid=?, pn_jid=? WHERE jid IN (?,?)`, [lid, pn, lid, pn])
    }
  })
  mainPersist.schedule()
}

export function messageCount(jid) {
  if (!mainDb) return 0
  const aliases = aliasesOf(jid)
  return q(mainDb, `SELECT COUNT(*) AS n FROM messages WHERE jid IN (${aliases.map(() => '?').join(',')})`, aliases)[0]?.n || 0
}

const phoneOf = jid => {
  const m = /^(\d{6,16})(?::\d+)?@s\.whatsapp\.net$/.exec(jid || '')
  return m ? m[1] : null
}

/**
 * Everything we know, WhatsApp style: every chat (saved or not, groups too, newest first),
 * then saved contacts that never had a chat. A phone jid and its @lid twin are merged into one entry.
 */
export function listDatabaseChats(search = '', limit = 5000) {
  if (!mainDb) return []
  const chats = q(mainDb, `SELECT jid,name,is_group,phone,business_profile,profile_picture,lid,pn_jid,last_ts,unread FROM chats`)
  const contacts = q(mainDb, `SELECT jid,lid,pn_jid,saved_name,push_name,verified_name FROM contacts`)
  const lastMsg = new Map(q(mainDb, `SELECT jid, MAX(ts) AS ts FROM messages GROUP BY jid`).map(r => [r.jid, r.ts]))

  const entries = []
  const byAlias = new Map()
  const entryFor = (jid, lid, pn) => {
    const ids = [jid, lid, pn].filter(Boolean)
    let entry = ids.map(id => byAlias.get(id)).find(Boolean)
    if (!entry) { entry = { ids: new Set(), isGroup: false, hasChat: false, lastTs: 0 }; entries.push(entry) }
    for (const id of ids) { entry.ids.add(id); byAlias.set(id, entry) }
    return entry
  }

  for (const c of chats) {
    const e = entryFor(c.jid, c.lid, c.pn_jid)
    e.hasChat = true
    e.isGroup = e.isGroup || !!c.is_group
    e.chatName = e.chatName || c.name
    e.phone = e.phone || c.phone
    e.profile = e.profile || c.business_profile
    e.picture = e.picture || c.profile_picture
    e.unread = Math.max(e.unread || 0, c.unread || 0)
    e.lastTs = Math.max(e.lastTs, Number(c.last_ts) || 0, Number(lastMsg.get(c.jid)) || 0)
  }
  for (const c of contacts) {
    const e = entryFor(c.jid, c.lid, c.pn_jid)
    e.savedName = e.savedName || c.saved_name
    e.pushName = e.pushName || c.push_name
    e.verifiedName = e.verifiedName || c.verified_name
  }

  const query = String(search || '').trim().toLowerCase()
  const out = []
  for (const e of entries) {
    const ids = [...e.ids]
    const jid = ids.find(id => id.endsWith('@g.us')) || ids.find(id => id.endsWith('@s.whatsapp.net')) || ids[0]
    const lid = ids.find(id => id.endsWith('@lid')) || null
    const phone = phoneOf(jid) || e.phone || null
    const saved = !!e.savedName
    const name = e.savedName || e.chatName || e.verifiedName || e.pushName || (phone ? `+${phone}` : jid.split('@')[0])
    const row = {
      jid, lid, name, isGroup: e.isGroup || jid.endsWith('@g.us'), phone, saved,
      pushName: e.pushName || null, hasChat: e.hasChat, unread: e.unread || 0,
      lastMessageAt: e.lastTs || 0,
      businessProfile: e.profile ? JSON.parse(e.profile) : null,
      profilePicture: e.picture || null
    }
    if (query && !`${row.name} ${row.pushName || ''} ${ids.join(' ')} ${phone ? `+${phone}` : ''}`.toLowerCase().includes(query)) continue
    out.push(row)
  }
  out.sort((a, b) => (b.hasChat - a.hasChat) || (b.lastMessageAt - a.lastMessageAt) || String(a.name).localeCompare(String(b.name)))
  return out.slice(0, Math.max(1, Math.min(10000, Number(limit) || 5000)))
}
