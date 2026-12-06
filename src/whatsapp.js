import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import pino from 'pino'
import QRCode from 'qrcode'
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestBaileysVersion, useMultiFileAuthState,
  getContentType, normalizeMessageContent, jidNormalizedUser, isJidGroup, isJidStatusBroadcast
} from 'baileys'
import { config } from './config.js'
import { getRules, getSeenChats, rememberChat, addLog, getAccounts, getActiveAccountId, upsertAccount, setActiveAccountId, removeAccount } from './store.js'
import { enqueue } from './limiter.js'
import { initDatabase, restoreAuthDirectory, syncAuthDirectory, upsertChat, upsertBusinessProfile, listDatabaseChats } from './database.js'

const logger = pino({ level: config.logLevel })
const AUTH_DIR = () => path.join(config.dataDir, 'auth')

let sock = null
let status = 'starting'            // starting | qr | open | reconnecting | logged_out
let qrDataUrl = null
let retry = 0
let groupNames = {}
let chatNames = {}
let contactNames = {}
let activeAccountId = getActiveAccountId()
let closeAuth = null
const seenIds = new Set()
const lastMessages = new Map()          // de-dupe message ids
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

export async function start(accountId = getActiveAccountId(), accountName = 'WhatsApp') {
  activeAccountId = accountId
  setActiveAccountId(accountId)

  const authDir = accountId === 'default'
    ? AUTH_DIR()
    : path.join(config.dataDir, 'accounts', accountId, 'auth')
  fs.mkdirSync(authDir, { recursive: true })
  await initDatabase()
  restoreAuthDirectory(accountId, authDir)
  const authState = await useMultiFileAuthState(authDir)

  closeAuth = authState.close
  const { state, saveCreds } = authState
  upsertAccount({ id: accountId, name: accountName, status: 'starting', updatedAt: Date.now() })
  let version
  try { ({ version } = await fetchLatestBaileysVersion()) } catch { /* use built-in */ }

  sock = makeWASocket({
    ...(version ? { version } : {}),
    auth: state,
    logger,
    browser: Browsers.baileys(config.deviceName),
    markOnlineOnConnect: false,     // don't look "always online"
    syncFullHistory: true,
    generateHighQualityLinkPreview: false
  })

  sock.ev.on('creds.update', async () => {
    await saveCreds()
    syncAuthDirectory(accountId, authDir)
  })

  sock.ev.on('connection.update', async ({ connection, lastDisconnect, qr }) => {
    if (qr) {
      status = 'qr'
      upsertAccount({ id: activeAccountId, name: accountName, status: 'qr', updatedAt: Date.now() })
      qrDataUrl = await QRCode.toDataURL(qr, { margin: 1, width: 320 })
    }
    if (connection === 'open') {
      status = 'open'; qrDataUrl = null; retry = 0
      upsertAccount({ id: activeAccountId, name: accountName, status: 'open', phone: sock.user?.id?.split(':')[0] || null, updatedAt: Date.now() })
      addLog({ type: 'system', message: `Connected as ${sock.user?.id}` })
      refreshGroups()
      refreshContacts()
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
        upsertAccount({ id: activeAccountId, name: accountName, status: 'reconnecting', updatedAt: Date.now() })
        const delay = Math.min(60_000, 2000 * 2 ** retry++)
        logger.warn({ code }, `connection closed, retrying in ${delay}ms`)
        setTimeout(start, delay)
      }
    }
  })

  sock.ev.on('groups.update', updates => {
    for (const g of updates) if (g.id && g.subject) groupNames[g.id] = g.subject
  })

  const ingestChats = chats => {
    for (const chat of chats || []) {
      if (!chat?.id) continue
      chatNames[chat.id] = chat.name || chat.subject || chat.notify || chatNames[chat.id] || chat.id
      if (!isJidGroup(chat.id)) {
        contactNames[chat.id] = chatNames[chat.id]
        rememberChat(chat.id, chatNames[chat.id], false)
        upsertChat({ jid: chat.id, name: chatNames[chat.id], isGroup: false })
      } else {
        rememberChat(chat.id, chatNames[chat.id], true)
        upsertChat({ jid: chat.id, name: chatNames[chat.id], isGroup: true })
      }
    }
  }
  sock.ev.on('chats.set', ({ chats }) => ingestChats(chats))
  sock.ev.on('chats.upsert', ingestChats)
  sock.ev.on('chats.update', ingestChats)
  sock.ev.on('contacts.set', ({ contacts }) => {
    for (const contact of contacts || []) {
      if (contact.id) {
        contactNames[contact.id] = contact.notify || contact.name || contactNames[contact.id] || contact.id
        rememberChat(contact.id, contactNames[contact.id], false)
      }
    }
  })
  sock.ev.on('contacts.upsert', contacts => {
    for (const contact of contacts) {
      if (contact.id) {
        contactNames[contact.id] = contact.notify || contact.name || contactNames[contact.id] || contact.id
        rememberChat(contact.id, contactNames[contact.id], false)
      }
    }
  })
  sock.ev.on('contacts.update', contacts => {
    for (const contact of contacts) {
      if (contact.id) {
        contactNames[contact.id] = contact.notify || contact.name || contactNames[contact.id] || contact.id
        rememberChat(contact.id, contactNames[contact.id], false)
      }
    }
  })

  sock.ev.on('messaging-history.set', event => {
    addLog({ type: 'history', jid: event?.chats?.[0]?.id || null, messages: event?.messages?.length || 0, isLatest: event?.isLatest || false })
  })

  sock.ev.on('messages.upsert', ({ messages, type }) => {
    if (type !== 'notify') return // ignore history/appends so nothing old floods out
    for (const m of messages) {
      try { handleMessage(m) } catch (e) { logger.error(e, 'handleMessage failed') }
    }
  })
}

async function refreshContacts() {
  if (!sock || status !== 'open') return
  try {
    const chats = await sock.getChats?.()
    if (Array.isArray(chats)) {
      for (const chat of chats) {
        if (!chat?.id) continue
        const name = chat.name || chat.subject || chat.notify || chatNames[chat.id] || chat.id
        if (isJidGroup(chat.id)) {
          groupNames[chat.id] = name
        } else {
          contactNames[chat.id] = name
          chatNames[chat.id] = name
          rememberChat(chat.id, name, false)
          upsertChat({ jid: chat.id, name, isGroup: false })
          try {
            const profile = await sock.getBusinessProfile(chat.id)
            if (profile) {
              upsertBusinessProfile(chat.id, profile)
              upsertChat({ jid: chat.id, name, isGroup: false, businessProfile: profile })
            }
          } catch {}
        }
      }
    }
  } catch (e) { logger.warn(e, 'could not refresh chats') }
}

async function refreshGroups() {
  try {
    const all = await sock.groupFetchAllParticipating()
    groupNames = Object.fromEntries(Object.values(all).map(g => [g.id, g.subject]))
  } catch (e) { logger.warn(e, 'could not fetch groups') }
}

export async function listChats(search = '', limit = 5000) {
  if (status === 'open') {
    await Promise.all([refreshGroups(), refreshContacts()])
  }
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
  const query = String(search || '').trim().toLowerCase()
  const cached = listDatabaseChats(search, limit)
  const chats = [...groups, ...contacts, ...cached].filter((chat, index, all) => chat?.jid && all.findIndex(item => item.jid === chat.jid) === index)
  const filtered = query
    ? chats.filter(chat => `${chat.name || ''} ${chat.jid || ''}`.toLowerCase().includes(query))
    : chats
  return filtered.slice(0, Math.max(1, Number(limit) || 5000))
}

function wipeAuth() {
  try { fs.rmSync(AUTH_DIR(), { recursive: true, force: true }) } catch {}
}

export async function modifyChat(jid, action, value) {
  const normalized = toJid(jid)
  if (!normalized) throw new Error('Invalid chat JID')

  let modification
  if (action === 'archive') {
    if (value === true && !lastMessages.get(normalized)) throw new Error('Receive or synchronize one message in this chat before archiving')
    modification = { archive: value === true, lastMessages: lastMessages.get(normalized) ? [lastMessages.get(normalized)] : [] }
  }
  else if (action === 'pin') modification = { pin: value === true }
  else if (action === 'mute') {
    const durations = { eightHours: 8 * 60 * 60 * 1000, sevenDays: 7 * 24 * 60 * 60 * 1000 }
    modification = { mute: value === null || value === 'off' ? null : durations[value] }
    if (value !== null && value !== 'off' && !modification.mute) throw new Error('Mute duration must be eightHours or sevenDays')
  }
  else if (action === 'markRead') {
    if (!lastMessages.get(normalized)) throw new Error('Receive or synchronize one message in this chat before changing read state')
    modification = { markRead: value === true, lastMessages: [lastMessages.get(normalized)] }
  }
  else throw new Error('Unsupported chat action')

  if (status !== 'open' || !sock) throw new Error('WhatsApp is not connected')
  await sock.chatModify(modification, normalized)
  addLog({ type: 'chat', message: `${action} updated for ${normalized}` })
  return { jid: normalized, action, ok: true }
}

export async function logout(accountId = getActiveAccountId()) {
  try { await sock?.logout() } catch {}
  try { closeAuth?.() } catch {}
  closeAuth = null
  if (accountId === 'default') {
    wipeAuth()
  } else {
    fs.rmSync(path.join(config.dataDir, 'accounts', accountId), { recursive: true, force: true })
  }
  removeAccount(accountId)
  status = 'logged_out'; qrDataUrl = null
  setTimeout(() => start(getActiveAccountId()), 1000)
}

export async function requestPairingCode(phone) {
  if (!sock) throw new Error('Socket not ready')
  if (sock.authState.creds.registered) throw new Error('Already logged in')
  const raw = String(phone || '').trim()
  if (!raw.startsWith('+')) {
    throw new Error('Enter phone number with country code, for example +91 9876543210')
  }
  const normalized = raw.slice(1).replace(/\D/g, '')
  if (!normalized || normalized.length < 8 || normalized.length > 15) {
    throw new Error('Enter phone number with country code, for example +91 9876543210')
  }
  return sock.requestPairingCode(normalized)
}

export async function inspectChat(jid, highResPicture = false) {
  if (status !== 'open' || !sock) throw new Error('WhatsApp is not connected')
  const normalized = toJid(jid)
  if (!normalized) throw new Error('Invalid JID')
  const [registered] = await sock.onWhatsApp(normalized) || []
  const [statusResult] = await sock.fetchStatus(normalized) || []
  const businessProfile = await sock.getBusinessProfile(normalized).catch(() => null)
  const profilePicture = await sock.profilePictureUrl(normalized, highResPicture ? 'image' : 'preview').catch(() => null)
  const result = { jid: normalized, exists: !!registered?.exists, status: statusResult?.status || null, businessProfile, profilePicture }
  upsertChat({ jid: normalized, name: contactNames[normalized] || chatNames[normalized] || normalized, isGroup: isJidGroup(normalized), businessProfile, profilePicture })
  if (businessProfile) upsertBusinessProfile(normalized, businessProfile)
  return result
}

export async function fetchChatHistory(jid, quantity = 50, oldestMessage) {
  if (status !== 'open' || !sock) throw new Error('WhatsApp is not connected')
  const normalized = toJid(jid)
  if (!normalized) throw new Error('Invalid JID')
  const count = Math.min(50, Math.max(1, Number(quantity) || 50))
  if (!oldestMessage?.key || !oldestMessage?.messageTimestamp) throw new Error('Provide the oldest known message key and messageTimestamp')
  const requestId = await sock.fetchMessageHistory(count, oldestMessage.key, oldestMessage.messageTimestamp)
  addLog({ type: 'history-request', jid: normalized, count, requestId })
  return { jid: normalized, count, requestId, delivery: 'messaging-history.set' }
}

export async function updateOwnProfile({ status: profileStatus, name, picture, removePicture }) {
  if (!sock || status !== 'open') throw new Error('WhatsApp is not connected')
  if (typeof profileStatus === 'string') await sock.updateProfileStatus(profileStatus.slice(0, 139))
  if (typeof name === 'string') await sock.updateProfileName(name.slice(0, 25))
  if (picture) await sock.updateProfilePicture(sock.user.id, picture)
  if (removePicture) await sock.removeProfilePicture(sock.user.id)
  addLog({ type: 'profile', message: 'Own profile updated' })
  return { ok: true }
}

export async function refreshContactsByPhones(phones) {
  if (status !== 'open' || !sock) throw new Error('WhatsApp is not connected')
  const numbers = [...new Set((Array.isArray(phones) ? phones : []).map(phone => String(phone).trim().replace(/[^\d]/g, '')).filter(phone => phone.length >= 8 && phone.length <= 15))].slice(0, 100)
  if (!numbers.length) throw new Error('Provide up to 100 phone numbers')

  const results = await sock.onWhatsApp(...numbers)
  let found = 0
  for (const result of results || []) {
    if (!result?.exists || !result?.jid) continue
    found++
    const jid = result.jid
    let name = contactNames[jid] || chatNames[jid] || jid
    try {
      const profile = await sock.getBusinessProfile(jid)
      if (profile) {
        name = profile.name || profile.category?.name || name
        upsertBusinessProfile(jid, profile)
        upsertChat({ jid, name, isGroup: false, phone: String(jid).split('@')[0], businessProfile: profile })
      } else {
        upsertChat({ jid, name, isGroup: false, phone: String(jid).split('@')[0] })
      }
    } catch {
      upsertChat({ jid, name, isGroup: false, phone: String(jid).split('@')[0] })
    }
    contactNames[jid] = name
    chatNames[jid] = name
    rememberChat(jid, name, false)
  }
  return { checked: numbers.length, found }
}

export function listAccounts() {
  const accounts = getAccounts()
  if (!accounts.length) {
    upsertAccount({ id: 'default', name: 'Primary account', status, updatedAt: Date.now() })
  }
  return getAccounts().map(account => ({ ...account, active: account.id === getActiveAccountId() }))
}

export function createAccount(name) {
  const cleanName = String(name || '').trim().slice(0, 50)
  if (!cleanName) throw new Error('Account name is required')
  const id = `${cleanName.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 24) || 'account'}-${crypto.randomUUID().slice(0, 8)}`
  upsertAccount({ id, name: cleanName, status: 'starting', updatedAt: Date.now() })
  setActiveAccountId(id)
  return { id, name: cleanName }
}

export async function restartSession() {
  try { await sock?.end?.(true) } catch {}
  try { closeAuth?.() } catch {}
  closeAuth = null
  sock = null
  status = 'starting'
  qrDataUrl = null
  await start(getActiveAccountId(), 'WhatsApp')
}

export async function switchAccount(accountId) {
  const account = getAccounts().find(item => item.id === accountId)
  if (!account) throw new Error('Account not found')
  try { await sock?.end?.(true) } catch {}
  try { closeAuth?.() } catch {}
  closeAuth = null
  sock = null
  status = 'starting'; qrDataUrl = null
  setActiveAccountId(accountId)
  await start(accountId, account.name)
  return account
}

export function getActiveAccountIdValue() {
  return getActiveAccountId()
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
  lastMessages.set(key.remoteJid, {
    key,
    messageTimestamp: Number(m.messageTimestamp || Math.floor(Date.now() / 1000))
  })
  if (ts && Date.now() - ts > config.limits.maxMessageAgeSec * 1000) return

  const content = normalizeMessageContent(m.message)
  const ctype = content ? getContentType(content) : null
  if (!ctype || SKIP_TYPES.has(ctype)) return

  const isGroup = !!isJidGroup(key.remoteJid)
  const chats = [...new Set(chatCandidates(key))]
  const chatName = isGroup ? (groupNames[key.remoteJid] || null) : (m.pushName || null)
  rememberChat(chats[chats.length - 1] || key.remoteJid, chatName, isGroup)

  const rules = getRules().filter(r => r.enabled)
  for (const rule of rules) {
    const dest = rule.destination
    if (chats.includes(dest)) continue                      // loop guard: message is in the destination chat
    if (!rule.sources.some(source => {
      const normalizedSource = toJid(source)
      return normalizedSource && (chats.includes(normalizedSource) || chats.includes(source) || key.remoteJid === normalizedSource)
    })) continue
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