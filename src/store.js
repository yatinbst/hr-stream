import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { config } from './config.js'
import { loadDatabaseRules, upsertDatabaseRule, deleteDatabaseRule } from './database.js'

const FILE = () => path.join(config.dataDir, 'store.json')
const MAX_LOGS = 500
const MAX_SEEN = 5000

const state = { rules: [], seenChats: {}, logs: [], accounts: [], activeAccountId: 'default' }
let saveTimer = null

export function loadStore() {
  fs.mkdirSync(config.dataDir, { recursive: true })
  let raw = {}
  try {
    raw = JSON.parse(fs.readFileSync(FILE(), 'utf8'))
  } catch (e) {
    if (e.code !== 'ENOENT') console.error('Could not read store, starting empty:', e.message)
  }

  const jsonRules = Array.isArray(raw.rules) ? raw.rules : []
  const databaseRules = loadDatabaseRules()
  state.rules = databaseRules.length ? databaseRules : jsonRules
  if (!databaseRules.length && jsonRules.length) jsonRules.forEach(upsertDatabaseRule)
  state.seenChats = raw.seenChats && typeof raw.seenChats === 'object' ? raw.seenChats : {}
  state.logs = Array.isArray(raw.logs) ? raw.logs.slice(-MAX_LOGS) : []
  state.accounts = Array.isArray(raw.accounts) ? raw.accounts : []
  state.activeAccountId = typeof raw.activeAccountId === 'string' ? raw.activeAccountId : 'default'
}

function scheduleSave() {
  if (saveTimer) return
  saveTimer = setTimeout(() => {
    saveTimer = null
    const tmp = FILE() + '.tmp'
    fs.writeFileSync(tmp, JSON.stringify(state))
    fs.renameSync(tmp, FILE()) // atomic replace
  }, 500)
}

export function flushStore() {
  if (!saveTimer) return
  clearTimeout(saveTimer); saveTimer = null
  fs.writeFileSync(FILE(), JSON.stringify(state))
}

// ---------- rules ----------
export const getRules = () => state.rules

export function addRule(rule) {
  const r = { id: crypto.randomUUID(), createdAt: new Date().toISOString(), ...rule }
  state.rules.push(r); upsertDatabaseRule(r); scheduleSave(); return r
}

export function updateRule(id, patch) {
  const r = state.rules.find(x => x.id === id)
  if (!r) return null
  Object.assign(r, patch, { id: r.id, createdAt: r.createdAt })
  upsertDatabaseRule(r); scheduleSave(); return r
}

export function deleteRule(id) {
  const before = state.rules.length
  state.rules = state.rules.filter(x => x.id !== id)
  deleteDatabaseRule(id); scheduleSave(); return state.rules.length !== before
}

// ---------- chats seen in incoming messages ----------
export function rememberChat(jid, name, isGroup) {
  const prev = state.seenChats[jid]
  state.seenChats[jid] = { jid, name: name || prev?.name || null, isGroup, lastSeen: Date.now() }
  const keys = Object.keys(state.seenChats)
  if (keys.length > MAX_SEEN) {
    keys.sort((a, b) => state.seenChats[a].lastSeen - state.seenChats[b].lastSeen)
      .slice(0, keys.length - MAX_SEEN).forEach(k => delete state.seenChats[k])
  }
  scheduleSave()
}
export const getSeenChats = () => Object.values(state.seenChats)

// ---------- accounts ----------
export const getAccounts = () => state.accounts
export const getActiveAccountId = () => state.activeAccountId

export function upsertAccount(account) {
  const index = state.accounts.findIndex(item => item.id === account.id)
  if (index >= 0) state.accounts[index] = { ...state.accounts[index], ...account }
  else state.accounts.push(account)
  scheduleSave()
  return account
}

export function setActiveAccountId(accountId) {
  if (!state.accounts.some(account => account.id === accountId)) return false
  state.activeAccountId = accountId
  scheduleSave()
  return true
}

export function renameAccount(accountId, name) {
  const account = state.accounts.find(item => item.id === accountId)
  if (!account) return null
  const cleanName = String(name || '').trim().slice(0, 50)
  if (!cleanName) throw new Error('Account name is required')
  account.name = cleanName
  scheduleSave()
  return account
}

export function removeAccount(accountId) {
  state.accounts = state.accounts.filter(account => account.id !== accountId)
  if (state.activeAccountId === accountId) {
    state.activeAccountId = state.accounts[0]?.id || 'default'
  }
  scheduleSave()
  return state.activeAccountId
}

// ---------- logs ----------
export function addLog(entry) {
  state.logs.push({ at: new Date().toISOString(), ...entry })
  if (state.logs.length > MAX_LOGS) state.logs.splice(0, state.logs.length - MAX_LOGS)
  scheduleSave()
}
export const getLogs = (limit = 100) => state.logs.slice(-limit).reverse()