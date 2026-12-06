import 'dotenv/config'
import path from 'node:path'

function int(name, def) {
  const v = Number.parseInt(process.env[name] ?? '', 10)
  return Number.isFinite(v) && v >= 0 ? v : def
}

export const config = {
  port: int('PORT', 8080),
  apiKey: process.env.API_KEY || '',
  dashboardOrigins: (process.env.DASHBOARD_ORIGIN || '')
    .split(',').map(s => s.trim()).filter(Boolean),
  // Railway: a attached Volume exposes its mount path here, so sessions survive redeploys with no extra setup
  dataDir: path.resolve(process.env.DATA_DIR || process.env.RAILWAY_VOLUME_MOUNT_PATH || './data'),
  deviceName: (process.env.DEVICE_NAME || 'HR Stream').trim().slice(0, 50),
  logLevel: process.env.LOG_LEVEL || 'warn',
  sessionDbKey: process.env.SESSION_DB_KEY || '',

  // Full chat history sync (all chats incl. non-saved numbers). Uses a desktop-style
  // device registration, which is what makes WhatsApp send the complete chat list.
  fullHistory: (process.env.FULL_HISTORY || 'true').toLowerCase() !== 'false',
  // Keep at most this many messages per chat in the SQLite cache
  maxMessagesPerChat: int('MAX_MESSAGES_PER_CHAT', 1000),

  // OPTIONAL remote SQLite (Turso / libSQL) mirror of the login session.
  // Needed ONLY when the host has no persistent disk: /data is wiped on every redeploy there.
  turso: {
    url: (process.env.TURSO_DATABASE_URL || '').trim(),
    authToken: (process.env.TURSO_AUTH_TOKEN || '').trim()
  },

  // Account-safety limits for OUTGOING forwards
  limits: {
    minGapMs: int('MIN_GAP_MS', 4000),        // minimum wait between two sends
    jitterMs: int('JITTER_MS', 3000),         // extra random wait (0..jitter)
    perMinute: int('MAX_PER_MINUTE', 8),
    perHour: int('MAX_PER_HOUR', 100),
    perDay: int('MAX_PER_DAY', 400),
    maxQueue: int('MAX_QUEUE', 200),          // beyond this, new forwards are dropped
    maxMessageAgeSec: int('MAX_MESSAGE_AGE_SEC', 120) // ignore old messages after reconnect
  }
}

export function validateConfig() {
  const errors = []
  if (config.apiKey.length < 32) errors.push('API_KEY must be set and at least 32 characters long')
  if (config.dashboardOrigins.length === 0) errors.push('DASHBOARD_ORIGIN must be set (your dashboard URL, comma-separated for several)')
  if (errors.length) {
    console.error('Config error:\n - ' + errors.join('\n - '))
    process.exit(1)
  }
}