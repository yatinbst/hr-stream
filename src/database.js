import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import initSqlJs from 'sql.js'
import { config } from './config.js'

let db = null
let SQL = null

function key() {
  return crypto.createHash('sha256').update(config.sessionDbKey || config.apiKey).digest()
}

function encrypt(bytes) {
  const nonce = crypto.randomBytes(12)
  const cipher = crypto.createCipheriv('aes-256-gcm', key(), nonce)
  const ciphertext = Buffer.concat([cipher.update(bytes), cipher.final()])
  return Buffer.concat([nonce, cipher.getAuthTag(), ciphertext])
}

function decrypt(bytes) {
  if (bytes.length < 28) throw new Error('Invalid database file')
  const nonce = bytes.subarray(0, 12)
  const tag = bytes.subarray(12, 28)
  const ciphertext = bytes.subarray(28)
  const decipher = crypto.createDecipheriv('aes-256-gcm', key(), nonce)
  decipher.setAuthTag(tag)
  return Buffer.concat([decipher.update(ciphertext), decipher.final()])
}

export async function initDatabase() {
  SQL = await initSqlJs({ locateFile: file => path.join(process.cwd(), 'node_modules', 'sql.js', 'dist', file) })
  fs.mkdirSync(config.dataDir, { recursive: true, mode: 0o700 })
  const file = path.join(config.dataDir, 'database.db')
  if (fs.existsSync(file)) {
    try { db = new SQL.Database(decrypt(fs.readFileSync(file))) }
    catch (error) {
      const recovery = `${file}.unreadable-${Date.now()}`
      fs.renameSync(file, recovery)
      fs.chmodSync(recovery, 0o600)
      console.error(`Session database key mismatch; preserved unreadable file at ${recovery}`)
      db = new SQL.Database()
    }
  } else {
    db = new SQL.Database()
  }
  db.run(`CREATE TABLE IF NOT EXISTS session_files (account_id TEXT, name TEXT, content TEXT NOT NULL, updated_at INTEGER, PRIMARY KEY(account_id, name));`)
  db.run(`CREATE TABLE IF NOT EXISTS chats (jid TEXT PRIMARY KEY, name TEXT, is_group INTEGER DEFAULT 0, phone TEXT, business_profile TEXT, profile_picture TEXT, status TEXT, updated_at INTEGER);`)
  db.run(`CREATE TABLE IF NOT EXISTS business_profiles (jid TEXT PRIMARY KEY, profile TEXT NOT NULL, updated_at INTEGER);`)
  persistDatabase()
  return db
}

export function persistDatabase() {
  if (!db) return
  const file = path.join(config.dataDir, 'database.db')
  const tmp = `${file}.tmp`
  fs.writeFileSync(tmp, encrypt(Buffer.from(db.export())))
  fs.chmodSync(tmp, 0o600)
  fs.renameSync(tmp, file)
  fs.chmodSync(file, 0o600)
}

export function syncAuthDirectory(accountId, authDir) {
  if (!db || !fs.existsSync(authDir)) return
  const statement = db.prepare(`INSERT INTO session_files(account_id,name,content,updated_at) VALUES(?,?,?,?) ON CONFLICT(account_id,name) DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at`)
  for (const name of fs.readdirSync(authDir)) {
    const filePath = path.join(authDir, name)
    if (!fs.statSync(filePath).isFile()) continue
    statement.run([accountId, name, fs.readFileSync(filePath).toString('base64'), Date.now()])
  }
  statement.free()
  persistDatabase()
}

export function restoreAuthDirectory(accountId, authDir) {
  if (!db) return false
  const rows = db.exec(`SELECT name,content FROM session_files WHERE account_id='${accountId.replace(/'/g, "''")}'`)
  if (!rows.length) return false
  fs.mkdirSync(authDir, { recursive: true, mode: 0o700 })
  let restored = 0
  for (const row of rows[0].values) {
    const name = row[0]
    if (!/^[A-Za-z0-9._-]+$/.test(name)) continue
    fs.writeFileSync(path.join(authDir, name), Buffer.from(row[1], 'base64'), { mode: 0o600 })
    restored++
  }
  return restored > 0
}

export function upsertChat(chat) {
  if (!db || !chat?.jid) return
  db.run(`CREATE TABLE IF NOT EXISTS chats (jid TEXT PRIMARY KEY, name TEXT, is_group INTEGER DEFAULT 0, phone TEXT, business_profile TEXT, profile_picture TEXT, status TEXT, updated_at INTEGER);`)
  const columns = db.exec(`PRAGMA table_info(chats)`)[0]?.values.map(row => row[1]) || []
  if (!columns.includes('profile_picture')) db.run(`ALTER TABLE chats ADD COLUMN profile_picture TEXT`)
  if (!columns.includes('status')) db.run(`ALTER TABLE chats ADD COLUMN status TEXT`)
  db.run(`INSERT INTO chats(jid,name,is_group,phone,business_profile,profile_picture,status,updated_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(jid) DO UPDATE SET name=excluded.name,is_group=excluded.is_group,phone=excluded.phone,business_profile=COALESCE(excluded.business_profile,business_profile),profile_picture=COALESCE(excluded.profile_picture,profile_picture),status=COALESCE(excluded.status,status),updated_at=excluded.updated_at`, [chat.jid, chat.name || chat.jid, chat.isGroup ? 1 : 0, chat.phone || null, chat.businessProfile ? JSON.stringify(chat.businessProfile) : null, chat.profilePicture || null, chat.status || null, Date.now()])
  persistDatabase()
}

export function upsertBusinessProfile(jid, profile) {
  if (!db || !jid) return
  db.run(`INSERT INTO business_profiles(jid,profile,updated_at) VALUES(?,?,?) ON CONFLICT(jid) DO UPDATE SET profile=excluded.profile,updated_at=excluded.updated_at`, [jid, JSON.stringify(profile), Date.now()])
  persistDatabase()
}

export function listDatabaseChats(search = '', limit = 5000) {
  if (!db) return []
  const query = String(search || '').trim().toLowerCase()
  const rows = db.exec(`SELECT jid,name,is_group,phone,business_profile FROM chats ORDER BY updated_at DESC LIMIT ${Math.max(1, Math.min(5000, Number(limit) || 5000))}`)
  if (!rows.length) return []
  return rows[0].values
    .map(row => ({ jid: row[0], name: row[1], isGroup: !!row[2], phone: row[3], businessProfile: row[4] ? JSON.parse(row[4]) : null }))
    .filter(chat => !query || `${chat.name || ''} ${chat.jid || ''} ${chat.phone || ''}`.toLowerCase().includes(query))
}
