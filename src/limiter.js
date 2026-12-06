import { config } from './config.js'

// Serial send queue with min gap + jitter + rolling minute/hour/day caps.
// Nothing is sent in bursts, which keeps the account looking like a human.
const sentAt = []          // timestamps of sends within the last 24h
const queue = []
let running = false
let lastSend = 0

const sleep = ms => new Promise(r => setTimeout(r, ms))

function countSince(ms) {
  const t = Date.now() - ms
  let n = 0
  for (let i = sentAt.length - 1; i >= 0 && sentAt[i] > t; i--) n++
  return n
}

function waitNeeded() {
  const L = config.limits
  const now = Date.now()
  while (sentAt.length && sentAt[0] < now - 86_400_000) sentAt.shift()
  if (countSince(86_400_000) >= L.perDay) return sentAt[sentAt.length - L.perDay] + 86_400_000 - now
  if (countSince(3_600_000) >= L.perHour) return sentAt[sentAt.length - L.perHour] + 3_600_000 - now
  if (countSince(60_000) >= L.perMinute) return sentAt[sentAt.length - L.perMinute] + 60_000 - now
  const gap = lastSend + L.minGapMs - now
  return gap > 0 ? gap : 0
}

/** Returns false when the queue is full (job dropped). */
export function enqueue(job) {
  if (queue.length >= config.limits.maxQueue) return false
  queue.push(job)
  if (!running) run()
  return true
}

async function run() {
  running = true
  while (queue.length) {
    let w = waitNeeded()
    while (w > 0) { await sleep(Math.min(w, 30_000)); w = waitNeeded() }
    await sleep(Math.floor(Math.random() * (config.limits.jitterMs + 1)))
    const job = queue.shift()
    try { await job() } catch (e) { console.error('send job failed:', e?.message || e) }
    lastSend = Date.now()
    sentAt.push(lastSend)
  }
  running = false
}

export function limiterStats() {
  return {
    queued: queue.length,
    sentLastMinute: countSince(60_000),
    sentLastHour: countSince(3_600_000),
    sentLast24h: countSince(86_400_000),
    limits: config.limits
  }
}