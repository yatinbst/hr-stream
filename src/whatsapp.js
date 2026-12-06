import fs from 'node:fs'
import path from 'node:path'
import pino from 'pino'
import QRCode from 'qrcode'
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestBaileysVersion, useMultiFileAuthState,
  useSqliteAuthState, migrateAuthState,
  getContentType, normalizeMessageContent, jidNormalizedUser, isJidGroup, isJidStatusBroadcast
} from 'baileys'
import { config } from './config.js'
import { getRules, getSeenChats, rememberChat, addLog } from './store.js'
import { enqueue } from './limiter.js'

const logger = pino({ level: config.logLevel })
const AUTH_DIR = () => path.join(config.dataDir, 'auth')

let sock = null
let status = 'starting'            // starting | qr | open | reconnecting | logged_out
let qrDataUrl = null
let retry = 0
let groupNames = {}
let chatNames = {}
let contactNames = {}
const seenIds = new Set()          // de-dupe message ids
const SKIP_TYPES = new Set([
  'protocolMessage', 'reactionMessage', 'senderKeyDistributionMessage',
  'pollUpdateMessage', 'messageContextInfo', 'keepInAppMessage', 'encReactionMessage'
])

export function getStatus() {
  return {
    status,
    me: sock?.user ? { id: sock.user.id, name: sock.user.name || null } : null,
    hasQr: !!qrDataUrl
  }
}
export const getQr = () => qrDataUrl

/** Accepts "+91 98765-43210", "919876543210", or a full jid. */
export function toJid(input) {
  const s = String(input || '').trim()
  if (/^[\w.-]+@(s\.whatsapp\.net|g\.us|lid)$/.test(s)) return s
  const digits = s.replace(/\D/g, '')
  if (digits.length >= 8 && digits.length <= 15) return `${digits}@s.whatsapp.net`
  return null
}

export async function start() {
  fs.mkdirSync(AUTH_DIR(), { recursive: true })
  fs.mkdirSync(path.dirname(config.authDbPath), { recursive: true })
  const sqliteAuth = await useSqliteAuthState({ dbPath: config.authDbPath })

  if (fs.existsSync(path.join(AUTH_DIR(), 'creds.json'))) {
    const legacyAuth = await useMultiFileAuthState(AUTH_DIR())
    try {
      await migrateAuthState({ from: legacyAuth.state, to: sqliteAuth.state, logger })
    } finally {
      legacyAuth.close?.()
    }
  }

  const { state, saveCreds } = sqliteAuth
  let version
  try { ({ version } = await fetchLatestBaileysVersion()) } catch { /* use built-in */ }

  sock = makeWASocket({
    ...(version ? { version } : {}),
    auth: state,
    logger,
    browser: Browsers.baileys(config.deviceName),
    markOnlineOnConnect: false,     // don't look "always online"
    syncFullHistory: false,
    generateHighQualityLinkPreview: false
  })

  sock.ev.on('creds.update', saveCreds)

  sock.ev.on('connection.update', async ({ connection, lastDisconnect, qr }) => {
    if (qr) {
      status = 'qr'
      qrDataUrl = await QRCode.toDataURL(qr, { margin: 1, width: 320 })
    }
    if (connection === 'open') {
      status = 'open'; qrDataUrl = null; retry = 0
      addLog({ type: 'system', message: `Connected as ${sock.user?.id}` })
      refreshGroups()
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode
      if (code === DisconnectReason.loggedOut) {
        status = 'logged_out'
        addLog({ type: 'system', message: 'Logged out from phone. Scan a new QR.' })
        wipeAuth()
        setTimeout(start, 2000)
      } else {
        status = 'reconnecting'
        const delay = Math.min(60_000, 2000 * 2 ** retry++)
        logger.warn({ code }, `connection closed, retrying in ${delay}ms`)
        setTimeout(start, delay)
      }
    }
  })

  sock.ev.on('groups.update', updates => {
    for (const g of updates) if (g.id && g.subject) groupNames[g.id] = g.subject
  })

  sock.ev.on('chats.upsert', chats => {
    for (const chat of chats) {
      if (chat.id && chat.name) chatNames[chat.id] = chat.name
    }
  })
  sock.ev.on('chats.update', chats => {
    for (const chat of chats) {
      if (chat.id && chat.name) chatNames[chat.id] = chat.name
    }
  })
  sock.ev.on('contacts.upsert', contacts => {
    for (const contact of contacts) {
      if (contact.id) contactNames[contact.id] = contact.notify || contact.name || contactNames[contact.id] || contact.id
    }
  })
  sock.ev.on('contacts.update', contacts => {
    for (const contact of contacts) {
      if (contact.id) contactNames[contact.id] = contact.notify || contact.name || contactNames[contact.id] || contact.id
    }
  })

  sock.ev.on('messages.upsert', ({ messages, type }) => {
    if (type !== 'notify') return // ignore history/appends so nothing old floods out
    for (const m of messages) {
      try { handleMessage(m) } catch (e) { logger.error(e, 'handleMessage failed') }
    }
  })
}

async function refreshGroups() {
  try {
    const all = await sock.groupFetchAllParticipating()
    groupNames = Object.fromEntries(Object.values(all).map(g => [g.id, g.subject]))
  } catch (e) { logger.warn(e, 'could not fetch groups') }
}

export async function listChats() {
  if (status === 'open') await refreshGroups()
  const groups = Object.entries(groupNames).map(([jid, name]) => ({ jid, name, isGroup: true }))
  const seenContacts = getSeenChats().filter(chat => !chat.isGroup)
  const contacts = seenContacts.map(chat => ({
    jid: chat.jid,
    name: contactNames[chat.jid] || chat.name || chat.jid,
    isGroup: false
  }))
  for (const jid of Object.keys(chatNames)) {
    if (!isJidGroup(jid) && !contacts.some(contact => contact.jid === jid)) {
      contacts.push({ jid, name: chatNames[jid] || jid, isGroup: false })
    }
  }
  for (const jid of Object.keys(contactNames)) {
    if (!isJidGroup(jid) && !contacts.some(contact => contact.jid === jid)) {
      contacts.push({ jid, name: contactNames[jid] || jid, isGroup: false })
    }
  }
  return [...groups, ...contacts]
}

function wipeAuth() {
  try { fs.rmSync(AUTH_DIR(), { recursive: true, force: true }) } catch {}
}

export async function logout() {
  try { await sock?.logout() } catch {}
  wipeAuth()
  status = 'logged_out'; qrDataUrl = null
  setTimeout(start, 1000)
}

export async function requestPairingCode(phone) {
  if (!sock) throw new Error('Socket not ready')
  if (sock.authState.creds.registered) throw new Error('Already logged in')
  const digits = String(phone).replace(/\D/g, '')
  if (digits.length < 8 || digits.length > 15) throw new Error('Invalid phone number')
  return sock.requestPairingCode(digits)
}

function chatCandidates(key) {
  return [key.remoteJid, key.remoteJidAlt].filter(Boolean).map(j => jidNormalizedUser(j))
}

function handleMessage(m) {
  const key = m.key
  if (!key?.remoteJid || !m.message) return
  if (key.fromMe) return                                    // never forward own messages
  if (isJidStatusBroadcast(key.remoteJid)) return           // skip status updates
  if (key.id && seenIds.has(key.id)) return
  if (key.id) { seenIds.add(key.id); if (seenIds.size > 5000) seenIds.delete(seenIds.values().next().value) }

  const ts = Number(m.messageTimestamp || 0) * 1000
  if (ts && Date.now() - ts > config.limits.maxMessageAgeSec * 1000) return

  const content = normalizeMessageContent(m.message)
  const ctype = content ? getContentType(content) : null
  if (!ctype || SKIP_TYPES.has(ctype)) return

  const isGroup = !!isJidGroup(key.remoteJid)
  const chats = chatCandidates(key)
  const chatName = isGroup ? (groupNames[key.remoteJid] || null) : (m.pushName || null)
  rememberChat(chats[chats.length - 1] || key.remoteJid, chatName, isGroup)

  const rules = getRules().filter(r => r.enabled)
  for (const rule of rules) {
    const dest = rule.destination
    if (chats.includes(dest)) continue                      // loop guard: message is in the destination chat
    if (!rule.sources.some(s => chats.includes(s))) continue
    if (rule.textOnly && !['conversation', 'extendedTextMessage'].includes(ctype)) continue

    const sender = m.pushName || (key.participantAlt || key.participant || key.remoteJidAlt || key.remoteJid).split('@')[0]
    const header = isGroup ? `📩 ${sender} · ${chatName || 'Group'}` : `📩 ${sender}`
    const text = content.conversation || content.extendedTextMessage?.text

    const logBase = { type: 'forward', ruleId: rule.id, ruleName: rule.name, from: key.remoteJid, to: dest, sender, kind: ctype }
    const send = async (payload) => {
      if (status !== 'open') throw new Error('not connected')
      await sock.sendPresenceUpdate('composing', dest).catch(() => {})
      await new Promise(r => setTimeout(r, 800 + Math.random() * 1200))
      await sock.sendPresenceUpdate('paused', dest).catch(() => {})
      return sock.sendMessage(dest, payload)
    }
    const job = async (payload, note) => {
      try { await send(payload); addLog({ ...logBase, ok: true, note }) }
      catch (e) { addLog({ ...logBase, ok: false, error: String(e?.message || e) }) }
    }

    let ok
    if (text) {
      ok = enqueue(() => job({ text: rule.showSender ? `${header}\n\n${text}` : text }))
    } else {
      if (rule.showSender) enqueue(() => job({ text: header }, 'header'))
      ok = enqueue(() => job({ forward: m }))
    }
    if (!ok) addLog({ ...logBase, ok: false, error: 'queue full, dropped (rate limit protection)' })
  }
}