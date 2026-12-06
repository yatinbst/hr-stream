import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import pino from 'pino'
import QRCode from 'qrcode'
import makeWASocket, {
  Browsers, DisconnectReason, downloadMediaMessage,
  getContentType, normalizeMessageContent, jidNormalizedUser, isJidGroup, isJidStatusBroadcast,
  isJidBroadcast, isJidNewsletter, isLidUser, isPnUser, toNumber
} from 'baileys'
import { config } from './config.js'
import { getRules, getSeenChats, addLog, getAccounts, getActiveAccountId, upsertAccount, setActiveAccountId, renameAccount as renameAccountInStore, removeAccount } from './store.js'
import { enqueue } from './limiter.js'
import {
  initDatabase, upsertChats, upsertContacts, upsertBusinessProfile, insertMessages, deletePlaceholderMessages, listDatabaseChats,
  listMessages, oldestMessage as dbOldestMessage, newestMessage as dbNewestMessage, messageCount, linkAliases, getSenderName
} from './database.js'
import { useDbAuthState, wipeAuthState } from './authState.js'

const logger = pino({ level: config.logLevel })
const AUTH_DIR = () => path.join(config.dataDir, 'auth')
const legacyAuthDir = accountId => accountId === 'default' ? AUTH_DIR() : path.join(config.dataDir, 'accounts', accountId, 'auth')

let sock = null
let status = 'starting'            // starting | qr | open | reconnecting | logged_out
let qrDataUrl = null
let retry = 0
let groupNames = {}
let generation = 0                 // bumped on every (re)start so events from an old socket are ignored
let lastGroupRefresh = 0
let lastError = null
let seenChatsImported = false
let activeAccountId = getActiveAccountId()
let closeAuth = null
const seenIds = new Set()
const qrRecoveryAttempts = new Set()
const lastMessages = new Map()          // de-dupe message ids
const lidToPn = new Map()               // @lid <-> phone jid pairs learnt from WhatsApp
const pnToLid = new Map()
const SKIP_TYPES = new Set([
  'protocolMessage', 'reactionMessage', 'senderKeyDistributionMessage',
  'pollUpdateMessage', 'messageContextInfo', 'keepInAppMessage', 'encReactionMessage',
  'placeholderMessage'
])

export function getStatus() {
  return {
    status,
    me: sock?.user ? { id: sock.user.id, name: sock.user.name || null } : null,
    hasQr: !!qrDataUrl,
    lastError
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

const num = v => {
  if (v === null || v === undefined) return 0
  if (typeof v === 'number') return v
  try { return toNumber(v) } catch { return Number(v) || 0 }
}

const skipJid = jid => !jid || isJidStatusBroadcast(jid) || isJidBroadcast(jid) || isJidNewsletter(jid)

function rememberMapping(lid, pn) {
  if (!lid || !pn) return
  lidToPn.set(lid, pn); pnToLid.set(pn, lid)
}

function unwrapNestedMessage(content) {
  return normalizeMessageContent(content) || content
}

function extractVisibleText(content, type) {
  const normalized = unwrapNestedMessage(content)
  const c = normalized?.[type]
  if (type === 'conversation') return normalized.conversation || null
  if (type === 'extendedTextMessage') return c?.text || null

  const preferredKeys = new Set([
    'text', 'caption', 'title', 'footer', 'description', 'displayText',
    'selectedDisplayText', 'selectedRowId', 'name', 'hydratedContentText',
    'hydratedTitleText', 'hydratedFooterText', 'singleSelectReply'
  ])
  const found = []
  const walk = value => {
    if (!value) return
    if (typeof value === 'string') {
      if (value.trim()) found.push(value.trim())
      return
    }
    if (Array.isArray(value)) { for (const item of value) walk(item); return }
    if (typeof value === 'object') {
      for (const [key, item] of Object.entries(value)) {
        if (preferredKeys.has(key)) {
          if (typeof item === 'string' && item.trim()) found.push(item.trim())
          else walk(item)
        } else walk(item)
      }
    }
  }
  walk(normalized)
  return [...new Set(found)].join('\n') || null
}

/** Text of business / template / interactive messages (OTP "Copy code", buttons, CTA links). */
function businessText(content) {
  const parts = []
  const push = v => { if (typeof v === 'string' && v.trim()) parts.push(v.trim()) }
  const tpl = content?.templateMessage?.hydratedTemplate || content?.templateMessage?.hydratedFourRowTemplate
  if (tpl) {
    push(tpl.hydratedTitleText); push(tpl.hydratedContentText); push(tpl.hydratedFooterText)
    for (const b of tpl.hydratedButtons || []) push(b?.quickReplyButton?.displayText || b?.urlButton?.displayText || b?.callButton?.displayText)
  }
  const im = content?.interactiveMessage
  if (im) {
    push(im.header?.title); push(im.body?.text); push(im.footer?.text)
    for (const b of im.nativeFlowMessage?.buttons || []) {
      let params = null
      try { params = b?.buttonParamsJson ? JSON.parse(b.buttonParamsJson) : null } catch {}
      if (b?.name === 'cta_copy' && params?.copy_code) push(`Code: ${params.copy_code}`)
      else push(params?.display_text)
    }
  }
  const bm = content?.buttonsMessage
  if (bm) {
    push(bm.contentText); push(bm.footerText)
    for (const b of bm.buttons || []) push(b?.buttonText?.displayText)
  }
  const hs = content?.highlyStructuredMessage?.hydratedHsm?.hydratedTemplate
  if (hs) { push(hs.hydratedTitleText); push(hs.hydratedContentText); push(hs.hydratedFooterText) }
  return parts.length ? [...new Set(parts)].join('\n') : null
}

/** Messages WhatsApp delivered but we could not read (decrypt failed / placeholder). */
const WAITING_TEXT = '⏳ Waiting for this message (WhatsApp has not delivered its content yet)'
function stubInfo(m) {
  const stub = m?.messageStubType
  const params = m?.messageStubParameters
  return { stub: stub ?? null, params: Array.isArray(params) ? params.join(' | ') : null }
}

function textOf(content, type) {
  const c = content?.[type]
  switch (type) {
    case 'conversation': return content.conversation
    case 'extendedTextMessage': return c?.text || null
    case 'imageMessage': return c?.caption ? `📷 ${c.caption}` : '📷 Photo'
    case 'videoMessage': return c?.caption ? `🎥 ${c.caption}` : '🎥 Video'
    case 'audioMessage': return c?.ptt ? '🎤 Voice message' : '🎵 Audio'
    case 'documentMessage': return `📄 ${c?.fileName || c?.caption || 'Document'}`
    case 'stickerMessage': return 'Sticker'
    case 'contactMessage': return `👤 ${c?.displayName || 'Contact'}`
    case 'contactsArrayMessage': return '👤 Contacts'
    case 'locationMessage': case 'liveLocationMessage': return '📍 Location'
    case 'pollCreationMessage': case 'pollCreationMessageV2': case 'pollCreationMessageV3': return `📊 ${c?.name || 'Poll'}`
    default: {
      const biz = businessText(content)
      if (biz) return biz
      const wanted = new Set(['text', 'caption', 'title', 'footer', 'description', 'displayText', 'selectedDisplayText', 'selectedRowId', 'name', 'hydratedContentText', 'hydratedTitleText', 'hydratedFooterText'])
      const found = []
      const walk = value => {
        if (!value) return
        if (typeof value === 'string') return
        if (Array.isArray(value)) { for (const item of value) walk(item); return }
        if (typeof value === 'object') {
          for (const [key, item] of Object.entries(value)) {
            if (wanted.has(key) && typeof item === 'string' && item.trim()) found.push(item.trim())
            else walk(item)
          }
        }
      }
      walk(content?.[type])
      return extractVisibleText(content, type) || null
    }
  }
}

// ---------- ingest: chats / contacts / messages -> SQLite ----------
function ingestChats(chats) {
  const rows = []
  const links = []
  for (const c of chats || []) {
    const jid = c?.id
    if (skipJid(jid)) continue
    const lid = c.lidJid || (isLidUser(jid) ? jid : null)
    const pnJid = c.pnJid || (isPnUser(jid) ? jid : null)
    if (lid && pnJid) { rememberMapping(lid, pnJid); links.push({ lid, pn: pnJid }) }
    rows.push({
      jid, name: c.name || c.displayName || c.subject || null, isGroup: !!isJidGroup(jid), lid, pnJid,
      lastTs: num(c.conversationTimestamp) || num(c.lastMessageRecvTimestamp) || null,
      unread: c.unreadCount ?? null
    })
  }
  upsertChats(rows)
  linkAliases(links)
}

function ingestContacts(contacts) {
  const rows = []
  const links = []
  for (const c of contacts || []) {
    const jid = c?.id
    if (skipJid(jid) || isJidGroup(jid)) continue
    const lid = c.lid || (isLidUser(jid) ? jid : null)
    const pnJid = c.phoneNumber || (isPnUser(jid) ? jid : null)
    if (lid && pnJid) { rememberMapping(lid, pnJid); links.push({ lid, pn: pnJid }) }
    rows.push({ jid, lid, pnJid, savedName: c.name, pushName: c.notify, verifiedName: c.verifiedName })
    const displayName = c.name || c.verifiedName || c.notify
    if (displayName) upsertChats([{ jid, lid, pnJid, name: displayName, isGroup: false }])
  }
  upsertContacts(rows)
  linkAliases(links)
}

function ingestMessages(messages) {
  const msgs = []
  const chatRows = new Map()
  const contactRows = []
  const links = []
  for (const m of messages || []) {
    const key = m?.key
    const lidJid = key?.remoteJid
    const jid = key?.remoteJidAlt || lidJid
    if (skipJid(jid) || !key.id) continue
    const ts = num(m.messageTimestamp) || Math.floor(Date.now() / 1000)
    const isGroup = !!isJidGroup(jid)

    // no readable content: decrypt failure stub (CIPHERTEXT / "Message absent from node") or placeholderMessage
    const content = m.message ? normalizeMessageContent(m.message) : null
    const type = content ? getContentType(content) : null
    let waiting = false, stub = null
    if (!m.message || !type || type === 'placeholderMessage') {
      if (key.fromMe) continue
      waiting = true; stub = stubInfo(m)
      logger.warn({ jid, id: key.id, type, ...stub }, 'message content unavailable (business/placeholder/decrypt failure)')
    } else if (SKIP_TYPES.has(type)) continue

    if (isLidUser(lidJid) && isPnUser(key.remoteJidAlt)) { rememberMapping(lidJid, key.remoteJidAlt); links.push({ lid: lidJid, pn: key.remoteJidAlt }) }
    msgs.push({
      jid, id: key.id, fromMe: !!key.fromMe, ts,
      type: waiting ? 'waiting' : type,
      text: waiting ? WAITING_TEXT + (stub?.params ? ` [${stub.params}]` : '') : textOf(content, type),
      waiting,
      participant: isGroup ? (key.participantAlt || key.participant || m.participant || null) : null,
      pushName: key.fromMe ? null : (m.pushName || null)
    })
    const prev = chatRows.get(jid)
    chatRows.set(jid, {
      jid, isGroup, name: isGroup ? null : (m.pushName || prev?.name || null),
      lastTs: Math.max(prev?.lastTs || 0, ts) || null,
      lid: isLidUser(jid) ? jid : (pnToLid.get(jid) || null),
      pnJid: isPnUser(jid) ? jid : (lidToPn.get(jid) || (isPnUser(key.remoteJidAlt) ? key.remoteJidAlt : null))
    })
    if (!isGroup && !key.fromMe && m.pushName) contactRows.push({ jid, pushName: m.pushName, lid: isLidUser(jid) ? jid : null, pnJid: isPnUser(jid) ? jid : null })
  }
  upsertChats([...chatRows.values()])
  upsertContacts(contactRows)
  linkAliases(links)
  insertMessages(msgs)
  return msgs.length
}

export async function start(accountId = getActiveAccountId(), accountName) {
  const gen = ++generation
  activeAccountId = accountId
  setActiveAccountId(accountId)
  const alive = () => gen === generation
  const known = getAccounts().find(a => a.id === accountId)
  const label = accountName || known?.name || 'WhatsApp'

  await initDatabase()
  deletePlaceholderMessages()
  if (!seenChatsImported) {                      // chats remembered by older versions (store.json)
    seenChatsImported = true
    upsertChats(getSeenChats().filter(c => c?.jid && !skipJid(c.jid)).map(c => ({ jid: c.jid, name: c.name, isGroup: !!c.isGroup })))
  }
  const authState = await useDbAuthState(accountId, legacyAuthDir(accountId))
  if (!alive()) return                           // a newer start() took over while we were loading

  closeAuth = authState.close
  const { state, saveCreds } = authState
  upsertAccount({ id: accountId, name: label, status: 'starting', updatedAt: Date.now() })
  if (!alive()) return

  sock = makeWASocket({
    auth: state,
    logger,
    // Fresh QR pairing stays on the standard profile to avoid 428. Registered sessions
    // use macOS Desktop so WhatsApp returns the complete history payload.
    browser: state.creds.registered && config.fullHistory
      ? Browsers.macOS('Desktop')
      : Browsers.baileys(config.deviceName),
    markOnlineOnConnect: false,     // don't look "always online"
    syncFullHistory: config.fullHistory,
    generateHighQualityLinkPreview: false
  })
  const mySock = sock

  let reconnectTimer = null
  let terminatedCount = 0
  const reconnect = delay => {
    status = 'reconnecting'
    upsertAccount({ id: accountId, name: label, status: 'reconnecting', updatedAt: Date.now() })
    if (reconnectTimer) clearTimeout(reconnectTimer)
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      if (!alive()) return
      start(accountId, label).catch(e => { logger.error(e, 'restart failed'); reconnect(Math.min(60_000, delay * 2)) })
    }, delay)
  }

  mySock.ev.on('creds.update', async () => {
    try { await saveCreds() } catch (e) { logger.error(e, 'saving credentials failed') }
  })

  mySock.ev.on('connection.update', async ({ connection, lastDisconnect, qr }) => {
    if (!alive()) return
    if (qr) {
      status = 'qr'
      upsertAccount({ id: accountId, name: label, status: 'qr', updatedAt: Date.now() })
      qrDataUrl = await QRCode.toDataURL(qr, { margin: 1, width: 320 })
    }
    if (connection === 'open') {
      status = 'open'; qrDataUrl = null; retry = 0; lastError = null
      qrRecoveryAttempts.delete(accountId)
      upsertAccount({ id: accountId, name: label, status: 'open', phone: mySock.user?.id?.split(':')[0] || null, updatedAt: Date.now() })
      addLog({ type: 'system', message: `Connected as ${mySock.user?.id}` })
      refreshGroups()
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode
      lastError = `closed: ${code ?? ''} ${lastDisconnect?.error?.message || ''}`.trim()
      if (code === DisconnectReason.loggedOut) {
        // WhatsApp really removed this device -> forget the dead login so a fresh QR can be scanned
        status = 'logged_out'
        addLog({ type: 'system', message: 'Logged out from phone. Scan a new QR.' })
        wipeAuthState(accountId)
        try { fs.rmSync(legacyAuthDir(accountId), { recursive: true, force: true }) } catch {}
        setTimeout(() => { if (alive()) start(accountId, label).catch(e => logger.error(e, 'restart failed')) }, 2000)
      } else if (code === DisconnectReason.restartRequired) {
        reconnect(500)                                   // normal right after scanning the QR
      } else if (code === DisconnectReason.connectionReplaced) {
        // same login is live somewhere else (e.g. the previous container during a rolling redeploy)
        logger.warn('connection replaced by another instance, retrying in 15s')
        reconnect(15_000)
      } else if (code === 408 && !state.creds.registered) {
        status = 'starting'; qrDataUrl = null
        upsertAccount({ id: accountId, name: label, status: 'starting', updatedAt: Date.now() })
        addLog({ type: 'system', message: 'QR expired. Starting a fresh WhatsApp pairing QR.' })
        setTimeout(() => { if (alive()) start(accountId, label).catch(e => logger.error(e, 'fresh QR restart failed')) }, 750)
      } else if (code === 428) {
        // 428 is a transient server/socket termination, not evidence of logout.
        // Never wipe auth here: it can destroy an otherwise valid linked session.
        terminatedCount++
        status = 'reconnecting'
        const delay = state.creds.registered
          ? Math.min(60_000, 15_000 * 2 ** Math.min(retry++, 2))
          : Math.min(30_000, 10_000 * 2 ** Math.min(retry++, 1))
        logger.warn({ code, registered: state.creds.registered, terminatedCount }, `connection terminated, reconnecting in ${delay}ms`)
        reconnect(delay)
      } else {
        const delay = Math.min(60_000, 2000 * 2 ** retry++)
        logger.warn({ code }, `connection closed, retrying in ${delay}ms`)
        reconnect(delay)
      }
    }
  })

  mySock.ev.on('groups.update', updates => {
    if (!alive()) return
    for (const g of updates) if (g.id && g.subject) { groupNames[g.id] = g.subject; upsertChats([{ jid: g.id, name: g.subject, isGroup: true }]) }
  })

  mySock.ev.on('lid-mapping.update', ({ lid, pn } = {}) => {
    if (!alive()) return
    rememberMapping(lid, pn); linkAliases([{ lid, pn }])
  })

  // Full sync delivered by WhatsApp after pairing (and for on-demand "fetch history" requests)
  mySock.ev.on('messaging-history.set', ({ chats, contacts, messages, lidPnMappings, isLatest, progress, syncType }) => {
    if (!alive()) return
    for (const m of lidPnMappings || []) rememberMapping(m.lid, m.pn)
    linkAliases(lidPnMappings || [])
    ingestContacts(contacts)
    ingestChats(chats)
    const stored = ingestMessages(messages)
    addLog({ type: 'history', chats: chats?.length || 0, contacts: contacts?.length || 0, messages: stored, progress: progress ?? null, isLatest: !!isLatest, syncType: syncType ?? null })
  })
  mySock.ev.on('chats.upsert', chats => { if (alive()) ingestChats(chats) })
  mySock.ev.on('chats.update', chats => { if (alive()) ingestChats(chats) })
  mySock.ev.on('contacts.upsert', contacts => { if (alive()) ingestContacts(contacts) })
  mySock.ev.on('contacts.update', contacts => { if (alive()) ingestContacts(contacts) })

  mySock.ev.on('messages.upsert', ({ messages, type }) => {
    if (!alive()) return
    for (const m of messages || []) {
      const c = m?.message ? normalizeMessageContent(m.message) : null
      logger.info({ upsertType: type, jid: m?.key?.remoteJid, alt: m?.key?.remoteJidAlt, id: m?.key?.id, kind: c ? getContentType(c) : null, ...stubInfo(m) }, 'messages.upsert')
    }
    try { ingestMessages(messages) } catch (e) { logger.error(e, 'saving messages failed') }
    // Process every upsert variant; handleMessage applies timestamp, duplicate, placeholder,
    // source-rule, and rate-limit guards. This avoids dropping live resend/append variants.
    for (const m of messages || []) {
      try { handleMessage(m) } catch (e) { logger.error(e, 'handleMessage failed') }
    }
  })
}

async function refreshGroups(force = false) {
  if (!sock || status !== 'open') return
  if (!force && Date.now() - lastGroupRefresh < 60_000) return
  lastGroupRefresh = Date.now()
  try {
    const all = await sock.groupFetchAllParticipating()
    groupNames = Object.fromEntries(Object.values(all).map(g => [g.id, g.subject]))
    upsertChats(Object.values(all).map(g => ({ jid: g.id, name: g.subject, isGroup: true })))
  } catch (e) { logger.warn(e, 'could not fetch groups') }
}

/** Every chat WhatsApp-style (saved + unsaved numbers + groups, newest first), straight from SQLite. */
export async function listChats(search = '', limit = 5000) {
  await initDatabase()
  await refreshGroups()
  return listDatabaseChats(search, limit)
}

export function getMessages(jid, before, limit) {
  const normalized = toJid(jid)
  if (!normalized) throw new Error('Invalid JID')
  return { jid: normalized, messages: listMessages(normalized, { before, limit }), total: messageCount(normalized) }
}


export async function modifyChat(jid, action, value) {
  const normalized = toJid(jid)
  if (!normalized) throw new Error('Invalid chat JID')

  const lastMessage = lastMessages.get(normalized) || dbNewestMessage(normalized)
  let modification
  if (action === 'archive') {
    if (value === true && !lastMessage) throw new Error('Receive or synchronize one message in this chat before archiving')
    modification = { archive: value === true, lastMessages: lastMessage ? [lastMessage] : [] }
  }
  else if (action === 'pin') modification = { pin: value === true }
  else if (action === 'mute') {
    const durations = { eightHours: 8 * 60 * 60 * 1000, sevenDays: 7 * 24 * 60 * 60 * 1000 }
    modification = { mute: value === null || value === 'off' ? null : durations[value] }
    if (value !== null && value !== 'off' && !modification.mute) throw new Error('Mute duration must be eightHours or sevenDays')
  }
  else if (action === 'markRead') {
    if (!lastMessage) throw new Error('Receive or synchronize one message in this chat before changing read state')
    modification = { markRead: value === true, lastMessages: [lastMessage] }
  }
  else throw new Error('Unsupported chat action')

  if (status !== 'open' || !sock) throw new Error('WhatsApp is not connected')
  await sock.chatModify(modification, normalized)
  addLog({ type: 'chat', message: `${action} updated for ${normalized}` })
  return { jid: normalized, action, ok: true }
}

export async function logout(accountId = getActiveAccountId()) {
  generation++                                   // ignore the close events caused by this logout
  try { await sock?.logout() } catch {}
  try { sock?.end?.(undefined) } catch {}
  try { closeAuth?.() } catch {}
  closeAuth = null
  sock = null
  wipeAuthState(accountId)
  try { fs.rmSync(legacyAuthDir(accountId), { recursive: true, force: true }) } catch {}
  if (accountId !== 'default') {
    try { fs.rmSync(path.join(config.dataDir, 'accounts', accountId), { recursive: true, force: true }) } catch {}
  }
  removeAccount(accountId)
  status = 'logged_out'; qrDataUrl = null
  setTimeout(() => start(getActiveAccountId()).catch(e => logger.error(e, 'restart failed')), 1000)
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
  upsertChats([{ jid: normalized, isGroup: !!isJidGroup(normalized), businessProfile, profilePicture, status: result.status }])
  if (businessProfile) upsertBusinessProfile(normalized, businessProfile)
  return result
}

/**
 * Ask the phone for older messages of one chat. The anchor is the oldest message we already
 * have stored (or one passed in by the caller). The reply arrives asynchronously through
 * `messaging-history.set` and is saved to SQLite - read it with getMessages().
 */
export async function fetchChatHistory(jid, quantity = 50, oldestMessage) {
  if (status !== 'open' || !sock) throw new Error('WhatsApp is not connected')
  const normalized = toJid(jid)
  if (!normalized) throw new Error('Invalid JID')
  const count = Math.min(50, Math.max(1, Number(quantity) || 50))
  const anchor = oldestMessage?.key && oldestMessage?.messageTimestamp ? oldestMessage : dbOldestMessage(normalized)
  if (!anchor) throw new Error('No message of this chat is stored yet. Receive/send one message here (or re-link the device for a full history sync) and try again')
  const seconds = num(anchor.messageTimestamp)
  const requestId = await sock.fetchMessageHistory(count, anchor.key, seconds < 1e12 ? seconds * 1000 : seconds)   // WhatsApp expects milliseconds
  addLog({ type: 'history-request', jid: normalized, count, requestId })
  return { jid: normalized, count, requestId, stored: messageCount(normalized), delivery: 'messaging-history.set' }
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
    let profile = null
    try { profile = await sock.getBusinessProfile(jid) } catch {}
    upsertContacts([{ jid, pnJid: isPnUser(jid) ? jid : null, verifiedName: profile?.name || null }])
    if (profile) upsertBusinessProfile(jid, profile)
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

export function renameAccount(accountId, name) {
  const account = renameAccountInStore(accountId, name)
  if (!account) throw new Error('Account not found')
  return account
}

export async function deleteAccount(accountId) {
  const account = getAccounts().find(item => item.id === accountId)
  if (!account) throw new Error('Account not found')
  const active = accountId === getActiveAccountId()

  if (active) generation++
  try { await sock?.end?.(undefined) } catch {}
  try { closeAuth?.() } catch {}
  closeAuth = null
  if (active) sock = null
  wipeAuthState(accountId)
  try { fs.rmSync(legacyAuthDir(accountId), { recursive: true, force: true }) } catch {}
  if (accountId !== 'default') {
    try { fs.rmSync(path.join(config.dataDir, 'accounts', accountId), { recursive: true, force: true }) } catch {}
  }
  const nextId = removeAccount(accountId)
  if (active) {
    status = 'starting'; qrDataUrl = null
    setTimeout(() => start(nextId).catch(e => logger.error(e, 'restart failed')), 500)
  }
  return { ok: true, activeAccountId: nextId }
}

export async function restartSession() {
  generation++
  try { await sock?.end?.(undefined) } catch {}
  try { closeAuth?.() } catch {}
  closeAuth = null
  sock = null
  status = 'starting'
  qrDataUrl = null
  await start(getActiveAccountId())
}

export async function switchAccount(accountId) {
  const account = getAccounts().find(item => item.id === accountId)
  if (!account) throw new Error('Account not found')
  generation++
  try { await sock?.end?.(undefined) } catch {}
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
  const base = [key.remoteJid, key.remoteJidAlt, key.participant, key.participantAlt].filter(Boolean).map(j => jidNormalizedUser(j))
  const extra = base.flatMap(j => [lidToPn.get(j), pnToLid.get(j)]).filter(Boolean)
  return [...new Set([...base, ...extra])]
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
  if (ctype === 'placeholderMessage' || m.message?.placeholderMessage) {
    if (key.id) seenIds.delete(key.id)
    logger.debug({ jid: key.remoteJid, messageId: key.id, type: ctype }, 'placeholder message received; content unavailable')
    return
  }

  const isGroup = !!isJidGroup(key.remoteJid)
  const chats = [...new Set(chatCandidates(key))]
  const chatName = isGroup ? (groupNames[key.remoteJid] || null) : (m.pushName || null)

  const rules = getRules().filter(r => r.enabled)
  for (const rule of rules) {
    const dest = rule.destination
    if (chats.includes(dest)) continue                      // loop guard: message is in the destination chat
    if (!rule.sources.some(source => {
      const normalizedSource = toJid(source)
      return normalizedSource && (chats.includes(normalizedSource) || chats.includes(source) || key.remoteJid === normalizedSource)
    })) continue
    if (rule.textOnly && !['conversation', 'extendedTextMessage'].includes(ctype)) continue

    const sourceJid = key.remoteJidAlt || key.remoteJid
    const sender = m.pushName
      || getSenderName(sourceJid)
      || getSenderName(key.remoteJid)
      || (key.participantAlt || key.participant || sourceJid).split('@')[0]
    const header = isGroup ? `📩 ${sender} · ${chatName || 'Group'}` : `📩 ${sender}`
    const templateText = content.templateMessage?.hydratedTemplate?.hydratedFourRowTemplate
      || content.templateMessage?.hydratedTemplate?.hydratedTitleText
      || content.templateMessage?.hydratedTemplate?.hydratedFooterText
      || content.templateButtonReplyMessage?.selectedDisplayText
      || content.templateMessage?.hydratedTemplate?.hydratedContentText
      || null
    const buttonTexts = [...(content.buttonsMessage?.buttons || content.templateMessage?.hydratedTemplate?.hydratedButtons || [])]
      .map(button => button?.buttonText?.displayText || button?.displayText || button?.name || button?.text || button?.rowId || null)
      .filter(Boolean)
    const interactiveText = content.interactiveMessage?.body?.text
      || content.interactiveMessage?.footer?.text
      || content.interactiveMessage?.title?.text
      || content.buttonsResponseMessage?.selectedDisplayText
      || content.listResponseMessage?.title
      || content.listResponseMessage?.singleSelectReply?.selectedRowId
      || null
    const baseText = textOf(content, ctype)
    const recursiveText = []
    const wantedKeys = new Set(['text', 'caption', 'title', 'footer', 'description', 'displayText', 'selectedDisplayText', 'selectedRowId', 'name', 'hydratedContentText', 'hydratedTitleText', 'hydratedFooterText'])
    const walkText = value => {
      if (!value) return
      if (typeof value === 'string') {
        if (value.trim()) recursiveText.push(value.trim())
        return
      }
      if (Array.isArray(value)) { for (const item of value) walkText(item); return }
      if (typeof value === 'object') {
        for (const [key, item] of Object.entries(value)) {
          if (wantedKeys.has(key) && typeof item === 'string') {
            if (item.trim()) recursiveText.push(item.trim())
          } else walkText(item)
        }
      }
    }
    walkText(content)
    const text = (baseText && !/^\[[^\]]+\]$/.test(baseText) ? baseText : null)
      || businessText(content)
      || templateText
      || interactiveText
      || (buttonTexts.length ? `${recursiveText.join('\n')}\n${buttonTexts.join('\n')}`.trim() : [...new Set(recursiveText)].join('\n'))
      || null
    const prefix = String(rule.prefix || '').trim()
    const suffix = String(rule.suffix || '').trim()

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
      const forwardedText = [rule.showSender ? header : null, prefix, text, suffix].filter(Boolean).join('\n\n')
      ok = enqueue(() => job({ text: forwardedText }))
    } else {
      const prefixText = [rule.showSender ? header : null, prefix].filter(Boolean).join('\n\n')
      const suffixText = suffix
      if (prefixText) enqueue(() => job({ text: prefixText }, 'prefix'))
      ok = enqueue(async () => {
        try {
          const buffer = await downloadMediaMessage(m, 'buffer', {})
          const media = content[ctype]
          let payload
          if (ctype === 'imageMessage') payload = { image: buffer, caption: media?.caption || '' }
          else if (ctype === 'videoMessage') payload = { video: buffer, caption: media?.caption || '' }
          else if (ctype === 'audioMessage') payload = { audio: buffer, mimetype: media?.mimetype || 'audio/ogg', ptt: !!media?.ptt }
          else if (ctype === 'documentMessage') payload = { document: buffer, mimetype: media?.mimetype || 'application/octet-stream', fileName: media?.fileName || 'Document', caption: media?.caption || '' }
          else if (ctype === 'stickerMessage') payload = { sticker: buffer }
          else payload = { text: textOf(content, ctype) }
          await job(payload, ctype)
        } catch (e) {
          addLog({ ...logBase, ok: false, error: `media forwarding failed: ${e?.message || e}` })
        }
      })
      if (suffixText) enqueue(() => job({ text: suffixText }, 'suffix'))
    }
    if (!ok) addLog({ ...logBase, ok: false, error: 'queue full, dropped (rate limit protection)' })
  }
}
// exported for tests
export const _ingest = {
  chats: ingestChats,
  contacts: ingestContacts,
  messages: ingestMessages,
  textOf,
  extractVisibleText,
  unwrapNestedMessage
}
