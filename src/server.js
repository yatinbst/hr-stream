import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import express from 'express'
import helmet from 'helmet'
import cors from 'cors'
import rateLimit from 'express-rate-limit'
import { config } from './config.js'
import { getRules, addRule, updateRule, deleteRule, getLogs } from './store.js'
import { limiterStats } from './limiter.js'
import { getStatus, getQr, listChats, logout, requestPairingCode, toJid, listAccounts, createAccount, switchAccount, getActiveAccountIdValue, renameAccount, deleteAccount, modifyChat, restartSession, refreshContactsByPhones, inspectChat, fetchChatHistory, updateOwnProfile, getMessages } from './whatsapp.js'
import { authStats } from './database.js'
import { exportAuthFiles, importAuthFiles } from './authState.js'
import { remoteEnabled } from './remote.js'

const keyBuf = () => crypto.createHash('sha256').update(config.apiKey).digest()

function requireKey(req, res, next) {
  const h = req.get('authorization') || ''
  const token = h.startsWith('Bearer ') ? h.slice(7) : ''
  const given = crypto.createHash('sha256').update(token).digest()
  if (!token || !crypto.timingSafeEqual(given, keyBuf())) return res.status(401).json({ error: 'unauthorized' })
  next()
}

function cleanRule(body, partial = false) {
  const out = {}
  const err = m => { throw Object.assign(new Error(m), { status: 400 }) }
  if (!partial || body.name !== undefined) {
    const name = String(body.name ?? '').trim()
    if (!name || name.length > 80) err('name is required (max 80 chars)')
    out.name = name
  }
  if (!partial || body.sources !== undefined) {
    if (!Array.isArray(body.sources) || body.sources.length === 0 || body.sources.length > 50) err('sources must be 1-50 chats')
    out.sources = [...new Set(body.sources.map(s => toJid(s) || err(`invalid source: ${s}`)))]
  }
  if (!partial || body.destination !== undefined) {
    out.destination = toJid(body.destination) || err('invalid destination')
  }
  for (const f of ['enabled', 'showSender', 'textOnly']) {
    if (body[f] !== undefined) out[f] = !!body[f]
    else if (!partial) out[f] = f === 'enabled' || f === 'showSender'
  }
  for (const f of ['prefix', 'suffix']) {
    if (body[f] !== undefined) {
      const value = String(body[f]).trim().slice(0, 500)
      out[f] = value
    }
  }
  const dest = out.destination
  if (dest && out.sources?.includes(dest)) err('destination cannot also be a source')
  return out
}

export function createServer() {
  const app = express()
  app.set('trust proxy', 1)  // Railway/Koyeb sit behind one proxy
  app.disable('x-powered-by')
  app.use(helmet({ contentSecurityPolicy: false }))
  app.use(express.json({ limit: '10mb' }))

  app.get('/health', (_req, res) => {
    let durable = false
    try {
      fs.mkdirSync(config.dataDir, { recursive: true })
      const probe = path.join(config.dataDir, '.persistence-check')
      fs.writeFileSync(probe, 'ok')
      fs.rmSync(probe, { force: true })
      durable = true
    } catch {}
    const stats = authStats()
    res.json({
      ok: true, dataDir: config.dataDir, durable,
      sessionInSqlite: stats.files > 0, sessionFiles: stats.files,
      database: fs.existsSync(path.join(config.dataDir, 'database.db')),
      sessionDb: fs.existsSync(path.join(config.dataDir, 'session.db')),
      remoteBackup: remoteEnabled()
    })
  })
  app.get('/session-health', (_req, res) => {
    const stats = authStats()
    res.json({
      dataDir: config.dataDir,
      mountedVolumeLikely: config.dataDir === '/data',
      sessionInSqlite: stats.files > 0,
      accountCount: stats.accounts,
      remoteBackup: remoteEnabled()
    })
  })

  const publicDir = path.join(path.dirname(fileURLToPath(import.meta.url)), 'public')
  app.get(['/', '/dashboard'], (_req, res) => res.sendFile(path.join(publicDir, 'index.html')))

  app.get('/session/export', requireKey, (_req, res) => {
    try { res.json({ files: exportAuthFiles(getActiveAccountIdValue()) }) }
    catch (e) { res.status(500).json({ error: 'session export failed' }) }
  })
  app.post('/session/import', requireKey, (req, res) => {
    try {
      const files = req.body?.files
      if (!files || typeof files !== 'object' || Array.isArray(files)) {
        return res.status(400).json({ error: 'files object is required' })
      }
      importAuthFiles(getActiveAccountIdValue(), files)
      setImmediate(() => restartSession().catch(() => {}))
      res.json({ imported: true })
    } catch (e) { res.status(e.status || 500).json({ error: e.status ? e.message : 'session import failed' }) }
  })

  const api = express.Router()
  api.use(cors({ origin: config.dashboardOrigins, methods: ['GET', 'POST', 'PATCH', 'DELETE'], allowedHeaders: ['Authorization', 'Content-Type'], maxAge: 600 }))
  // Brute-force guard: 20 failed auths per 15 min per IP
  api.use(rateLimit({ windowMs: 15 * 60_000, limit: 20, skipSuccessfulRequests: true, standardHeaders: 'draft-7', legacyHeaders: false, requestWasSuccessful: (_q, r) => r.statusCode !== 401 }))
  // General API limit: 120 requests per minute per IP
  api.use(rateLimit({ windowMs: 60_000, limit: 120, standardHeaders: 'draft-7', legacyHeaders: false }))
  api.use(requireKey)

  api.get('/status', (_q, res) => res.json({ ...getStatus(), limiter: limiterStats(), activeAccountId: getActiveAccountIdValue() }))
  api.get('/qr', (_q, res) => res.json({ qr: getQr() }))
  api.post('/pairing-code', async (req, res, next) => {
    try { res.json({ code: await requestPairingCode(req.body?.phone) }) } catch (e) { e.status = 400; next(e) }
  })
  api.post('/logout', async (_q, res) => { await logout(); res.json({ ok: true }) })
  api.post('/chats/:jid/action', async (req, res, next) => {
    try {
      const allowedActions = new Set(['archive', 'pin', 'mute', 'markRead'])
      if (!allowedActions.has(req.body?.action)) throw Object.assign(new Error('Unsupported chat action'), { status: 400 })
      const jid = String(req.params.jid || '')
      const value = req.body.action === 'mute' ? req.body.value : req.body.value === true
      res.json(await modifyChat(jid, req.body.action, value))
    } catch (e) { e.status = e.status || 400; next(e) }
  })
  api.get('/accounts', (_q, res) => res.json({ accounts: listAccounts() }))
  api.post('/accounts', async (req, res, next) => {
    try {
      const account = createAccount(req.body?.name)
      await switchAccount(account.id)
      res.status(201).json(account)
    } catch (e) { e.status = 400; next(e) }
  })
  api.post('/accounts/:id/switch', async (req, res, next) => {
    try { res.json(await switchAccount(req.params.id)) } catch (e) { e.status = 400; next(e) }
  })
  api.patch('/accounts/:id', (req, res, next) => {
    try { res.json(renameAccount(req.params.id, req.body?.name)) } catch (e) { e.status = e.status || 400; next(e) }
  })
  api.delete('/accounts/:id', async (req, res, next) => {
    try { res.json(await deleteAccount(req.params.id)) } catch (e) { e.status = e.status || 400; next(e) }
  })

  api.get('/chats/:jid/inspect', async (req, res, next) => {
    try { res.json(await inspectChat(req.params.jid, req.query.picture === 'high')) } catch (e) { e.status = e.status || 400; next(e) }
  })
  api.get('/chats/:jid/messages', (req, res, next) => {
    try { res.json(getMessages(req.params.jid, req.query.before, req.query.limit)) } catch (e) { e.status = e.status || 400; next(e) }
  })
  api.post('/chats/:jid/history', async (req, res, next) => {
    try { res.json(await fetchChatHistory(req.params.jid, req.body?.quantity, req.body?.oldestMessage)) } catch (e) { e.status = e.status || 400; next(e) }
  })
  api.post('/profile', async (req, res, next) => {
    try { res.json(await updateOwnProfile(req.body || {})) } catch (e) { e.status = e.status || 400; next(e) }
  })
  api.post('/contacts/refresh', async (req, res, next) => {
    try { res.json(await refreshContactsByPhones(req.body?.phones)) } catch (e) { e.status = e.status || 400; next(e) }
  })
  api.get('/chats', async (req, res, next) => {
    try {
      const chats = await listChats(req.query.q, req.query.limit)
      const groups = chats.filter(chat => chat.isGroup)
      const contacts = chats.filter(chat => !chat.isGroup)
      res.json({ groups, contacts, count: chats.length })
    } catch (e) { next(e) }
  })

  api.get('/rules', (_q, res) => res.json({ rules: getRules() }))
  api.post('/rules', (req, res) => res.status(201).json(addRule(cleanRule(req.body || {}))))
  api.patch('/rules/:id', (req, res) => {
    const r = updateRule(req.params.id, cleanRule(req.body || {}, true))
    r ? res.json(r) : res.status(404).json({ error: 'not found' })
  })
  api.delete('/rules/:id', (req, res) => deleteRule(req.params.id) ? res.json({ ok: true }) : res.status(404).json({ error: 'not found' }))

  api.get('/logs', (req, res) => {
    const limit = Math.min(500, Math.max(1, Number(req.query.limit) || 100))
    res.json({ logs: getLogs(limit) })
  })

  app.use('/api', api)
  app.use((_q, res) => res.status(404).json({ error: 'not found' }))
  // eslint-disable-next-line no-unused-vars
  app.use((err, _q, res, _n) => {
    const status = err.status || 500
    if (status >= 500) console.error(err)
    res.status(status).json({ error: status >= 500 ? 'internal error' : err.message })
  })
  return app
}