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
  dataDir: path.resolve(process.env.DATA_DIR || './data'),
  authDbPath: path.resolve(process.env.AUTH_DB_PATH || process.env.DATA_DIR || './data', 'auth.db'),
  deviceName: (process.env.DEVICE_NAME || 'HR Stream').trim().slice(0, 50),
  logLevel: process.env.LOG_LEVEL || 'warn',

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