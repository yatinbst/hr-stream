interface D1PreparedStatement {
  bind(...values: unknown[]): D1PreparedStatement;
  first<T = Record<string, unknown>>(): Promise<T | null>;
  run(): Promise<{ meta: { changes: number } }>;
  all<T = Record<string, unknown>>(): Promise<{ results: T[] }>;
}

interface D1Database {
  prepare(query: string): D1PreparedStatement;
}

interface ExecutionContext {
  waitUntil(promise: Promise<unknown>): void;
}

interface Env {
  BOT_TOKEN: string;
  OWNER_ID: string;
  STORAGE_CHANNEL_ID: string;
  LINK_SECRET: string;
  BASE_URL: string;
  DB: D1Database;
}

interface FileRecord {
  file_id: string;
  owner_id: number;
  chat_id: number;
  message_id: number;
  telegram_file_id: string;
  file_unique_id: string;
  source_chat_id: number;
  source_message_id: number;
  source_file_unique_id: string;
  file_size: number;
  mime_type: string;
  filename: string;
  caption: string | null;
  metadata: string;
  uploaded_at: string;
}

const MAX_BOT_API_DOWNLOAD = 20 * 1024 * 1024;

async function deriveWebhookSecret(botToken: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(botToken), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const signature = await crypto.subtle.sign(
    "HMAC", key, new TextEncoder().encode("hr-stream-webhook-v1"),
  );
  return Array.from(new Uint8Array(signature), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;",
  })[character]!);
}

function constantTimeEqual(left: string, right: string): boolean {
  if (left.length !== right.length) return false;
  let difference = 0;
  for (let index = 0; index < left.length; index += 1) {
    difference |= left.charCodeAt(index) ^ right.charCodeAt(index);
  }
  return difference === 0;
}

async function fileSignature(fileId: string, ownerId: number, secret: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const signature = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${fileId}:${ownerId}`));
  return Array.from(new Uint8Array(signature), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function telegramCall(env: Env, method: string, payload: Record<string, unknown> = {}): Promise<any> {
  for (let attempt = 0; attempt < 4; attempt += 1) {
    let response: Response;
    try {
      response = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
    } catch {
      if (attempt === 3) throw new Error("Telegram Bot API request failed");
      await new Promise((resolve) => setTimeout(resolve, 2 ** attempt * 1000));
      continue;
    }
    const result = await response.json();
    if (response.ok && result.ok) return result.result;
    if (attempt < 3 && (response.status === 429 || response.status >= 500)) {
      const retrySeconds = Number(result.parameters?.retry_after ?? 2 ** attempt);
      await new Promise((resolve) => setTimeout(resolve, Math.min(Math.max(retrySeconds, 1), 30) * 1000));
      continue;
    }
    throw new Error("Telegram Bot API request failed");
  }
  throw new Error("Telegram Bot API retry limit reached");
}

async function ensureTelegramWebhook(env: Env): Promise<boolean> {
  if (!env.BOT_TOKEN || !env.BASE_URL) return false;
  const webhookUrl = new URL("/telegram/webhook", `${env.BASE_URL.replace(/\/$/, "")}/`).href;
  const current = await telegramCall(env, "getWebhookInfo");
  if (current.url !== webhookUrl) {
    await telegramCall(env, "setWebhook", {
      url: webhookUrl,
      secret_token: await deriveWebhookSecret(env.BOT_TOKEN),
      allowed_updates: ["message"],
    });
  }
  const verified = await telegramCall(env, "getWebhookInfo");
  return verified.url === webhookUrl;
}

async function sendMessage(env: Env, chatId: number, text: string): Promise<void> {
  await telegramCall(env, "sendMessage", { chat_id: chatId, text: text.slice(0, 4000), disable_web_page_preview: true });
}

function mediaInfo(message: Record<string, any>): { type: string; media: Record<string, any> } | null {
  for (const type of ["video", "document", "audio", "photo"]) {
    const value = message[type];
    if (value) return { type, media: type === "photo" ? value[value.length - 1] : value };
  }
  return null;
}

async function handleMessage(env: Env, message: Record<string, any>, context: ExecutionContext): Promise<void> {
  const sender = message.from;
  const chat = message.chat;
  if (!sender?.id || chat?.type !== "private") return;
  const userId = Number(sender.id);
  const now = new Date().toISOString();
  await env.DB.prepare(
    "INSERT INTO users (telegram_user_id, username, created_at) VALUES (?, ?, ?) ON CONFLICT(telegram_user_id) DO UPDATE SET username = excluded.username",
  ).bind(userId, sender.username ?? null, now).run();

  const text = String(message.text ?? "").trim();
  const command = text.startsWith("/") ? text.split(/\s+/, 1)[0].split("@", 1)[0] : "";
  const isOwner = userId === Number(env.OWNER_ID);
  if (command === "/start") {
    await sendMessage(env, chat.id, "Welcome to Telegram cloud storage. Send a video, document, or audio file to store it, or use /help.");
    return;
  }
  if (command === "/help") {
    await sendMessage(env, chat.id, "Commands: /start, /help, /stats, /delete FILE_ID, /status. Owner: /broadcast MESSAGE.");
    return;
  }
  if (command === "/status") {
    await sendMessage(env, chat.id, "Service: online\nDeployment: Cloudflare Workers webhook\nStreaming: Telegram Bot API files up to 20 MiB.");
    return;
  }
  if (command === "/stats") {
    const row = isOwner
      ? await env.DB.prepare("SELECT COUNT(*) AS count, COALESCE(SUM(file_size), 0) AS bytes FROM files").first<any>()
      : await env.DB.prepare("SELECT COUNT(*) AS count, COALESCE(SUM(file_size), 0) AS bytes FROM files WHERE owner_id = ?").bind(userId).first<any>();
    await sendMessage(env, chat.id, `Files: ${row?.count ?? 0}\nStored bytes: ${row?.bytes ?? 0}`);
    return;
  }
  if (command === "/broadcast") {
    if (!isOwner) {
      await sendMessage(env, chat.id, "This command is restricted to the owner.");
      return;
    }
    const announcement = text.slice(text.indexOf(" ") + 1).trim();
    if (!announcement || announcement === text) {
      await sendMessage(env, chat.id, "Usage: /broadcast message");
      return;
    }
    context.waitUntil((async () => {
      const users = await env.DB.prepare("SELECT telegram_user_id FROM users").all<{ telegram_user_id: number }>();
      for (const user of users.results) {
        try { await sendMessage(env, user.telegram_user_id, announcement); } catch { /* Continue across blocked users. */ }
        await new Promise((resolve) => setTimeout(resolve, 40));
      }
    })());
    await sendMessage(env, chat.id, "Broadcast started.");
    return;
  }
  if (command === "/delete") {
    const fileId = text.split(/\s+/)[1] ?? "";
    const record = await env.DB.prepare("SELECT * FROM files WHERE file_id = ?").bind(fileId).first<FileRecord>();
    if (!record || (!isOwner && record.owner_id !== userId)) {
      await sendMessage(env, chat.id, "File not found.");
      return;
    }
    try {
      await telegramCall(env, "deleteMessage", { chat_id: record.chat_id, message_id: record.message_id });
    } catch {
      await sendMessage(env, chat.id, "Telegram Bot API could not delete this channel message. Older messages require Python MTProto mode.");
      return;
    }
    await env.DB.prepare("DELETE FROM files WHERE file_id = ?").bind(fileId).run();
    await sendMessage(env, chat.id, "File deleted.");
    return;
  }

  const info = mediaInfo(message);
  if (!info) return;
  if (!isOwner) {
    await sendMessage(env, chat.id, "Uploads are restricted to the configured owner in Workers mode.");
    return;
  }
  const sourceUniqueId = String(info.media.file_unique_id ?? "");
  if (!sourceUniqueId) {
    await sendMessage(env, chat.id, "Telegram did not provide a stable file identifier.");
    return;
  }
  const existing = await env.DB.prepare(
    "SELECT file_id FROM files WHERE owner_id = ? AND source_file_unique_id = ?",
  ).bind(userId, sourceUniqueId).first<{ file_id: string }>();
  if (existing) {
    await sendMessage(env, chat.id, `This file is already stored. File ID: ${existing.file_id}`);
    return;
  }

  const stored = await telegramCall(env, "copyMessage", {
    chat_id: env.STORAGE_CHANNEL_ID,
    from_chat_id: chat.id,
    message_id: message.message_id,
  });
  const fileId = crypto.randomUUID().replaceAll("-", "");
  const defaultMime = info.type === "video" ? "video/mp4" : info.type === "photo" ? "image/jpeg" : "application/octet-stream";
  const mimeType = String(info.media.mime_type ?? defaultMime);
  const filename = String(info.media.file_name ?? `telegram-${fileId}`);
  const metadata = JSON.stringify({ media_type: info.type, attributes: info.media });
  const record: FileRecord = {
    file_id: fileId,
    owner_id: userId,
    chat_id: Number(env.STORAGE_CHANNEL_ID),
    message_id: Number(stored.message_id),
    telegram_file_id: String(info.media.file_id),
    file_unique_id: sourceUniqueId,
    source_chat_id: Number(chat.id),
    source_message_id: Number(message.message_id),
    source_file_unique_id: sourceUniqueId,
    file_size: Number(info.media.file_size ?? 0),
    mime_type: mimeType,
    filename,
    caption: message.caption ?? null,
    metadata,
    uploaded_at: now,
  };
  try {
    await env.DB.prepare(
      "INSERT INTO files (file_id, owner_id, chat_id, message_id, telegram_file_id, file_unique_id, source_chat_id, source_message_id, source_file_unique_id, file_size, mime_type, filename, caption, metadata, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ).bind(
      record.file_id, record.owner_id, record.chat_id, record.message_id, record.telegram_file_id,
      record.file_unique_id, record.source_chat_id, record.source_message_id, record.source_file_unique_id,
      record.file_size, record.mime_type, record.filename, record.caption, record.metadata, record.uploaded_at,
    ).run();
  } catch {
    try { await telegramCall(env, "deleteMessage", { chat_id: record.chat_id, message_id: record.message_id }); } catch { /* Leave cleanup to channel administration. */ }
    throw new Error("Could not save uploaded file metadata");
  }

  const signature = await fileSignature(fileId, userId, env.LINK_SECRET);
  const url = new URL(env.BASE_URL);
  const query = `owner=${userId}&sig=${signature}`;
  await sendMessage(env, chat.id,
    `Stored: ${filename} (${record.file_size} bytes)\nFile ID: ${fileId}\n` +
    `Player: ${url.origin}/watch/${fileId}?${query}\nDownload: ${url.origin}/download/${fileId}?${query}`,
  );
}

function parseRange(value: string, size: number): [number, number] | null {
  const match = /^bytes=(\d*)-(\d*)$/.exec(value.trim());
  if (!match || size <= 0 || (!match[1] && !match[2])) return null;
  let start: number;
  let end: number;
  if (!match[1]) {
    const suffix = Number(match[2]);
    if (!suffix) return null;
    start = Math.max(0, size - suffix);
    end = size - 1;
  } else {
    start = Number(match[1]);
    end = match[2] ? Number(match[2]) : size - 1;
  }
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || start >= size || end < start) return null;
  return [start, Math.min(end, size - 1)];
}

async function readBounded(body: ReadableStream<Uint8Array>, maximum: number): Promise<Uint8Array> {
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maximum) {
      await reader.cancel();
      throw new Error("Telegram response exceeds the Worker download limit");
    }
    chunks.push(value);
  }
  const result = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    result.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return result;
}

async function loadAuthorizedFile(request: Request, env: Env, fileId: string): Promise<FileRecord | Response> {
  const record = await env.DB.prepare("SELECT * FROM files WHERE file_id = ?").bind(fileId).first<FileRecord>();
  if (!record) return jsonResponse({ error: "File not found" }, 404);
  const url = new URL(request.url);
  const ownerId = Number(url.searchParams.get("owner"));
  const supplied = url.searchParams.get("sig") ?? "";
  const expected = await fileSignature(fileId, ownerId, env.LINK_SECRET);
  if (ownerId !== record.owner_id || !constantTimeEqual(supplied, expected)) {
    return jsonResponse({ error: "Invalid or unauthorized link" }, 401);
  }
  return record;
}

async function serveFile(request: Request, env: Env, record: FileRecord, download: boolean): Promise<Response> {
  if (record.file_size > MAX_BOT_API_DOWNLOAD) {
    return jsonResponse({ error: "Workers Bot API downloads are limited to 20 MiB; use Python MTProto mode for large files." }, 501);
  }

  const disposition = `${download ? "attachment" : "inline"}; filename*=UTF-8''${encodeURIComponent(record.filename)}`;
  const headers = new Headers({
    "content-type": record.mime_type,
    "content-length": String(record.file_size),
    "content-disposition": disposition,
    "accept-ranges": "bytes",
    "cache-control": "private, no-store",
    "x-content-type-options": "nosniff",
  });
  const range = request.headers.get("range");
  const parsed = range ? parseRange(range, record.file_size) : null;
  if (range && !parsed) return new Response(null, { status: 416, headers: { "content-range": `bytes */${record.file_size}`, "accept-ranges": "bytes" } });
  if (parsed) {
    const [start, end] = parsed;
    headers.set("content-length", String(end - start + 1));
    headers.set("content-range", `bytes ${start}-${end}/${record.file_size}`);
  }
  if (request.method === "HEAD") return new Response(null, { status: parsed ? 206 : 200, headers });

  const fileResult = await telegramCall(env, "getFile", { file_id: record.telegram_file_id });
  const upstream = await fetch(`https://api.telegram.org/file/bot${env.BOT_TOKEN}/${fileResult.file_path}`);
  if (!upstream.ok || !upstream.body) return jsonResponse({ error: "Telegram file is unavailable" }, 502);
  if (!parsed) return new Response(upstream.body, { headers });

  const [start, end] = parsed;
  let bytes: Uint8Array;
  try {
    bytes = await readBounded(upstream.body, MAX_BOT_API_DOWNLOAD);
  } catch {
    return jsonResponse({ error: "Telegram response exceeds the Worker download limit" }, 502);
  }
  const expectedLength = record.file_size;
  if (bytes.byteLength !== expectedLength) return jsonResponse({ error: "Telegram returned an incomplete file" }, 502);
  const body = bytes.slice(start, end + 1);
  return new Response(body, { status: 206, headers });
}

async function handleMediaRoute(request: Request, env: Env, pathname: string): Promise<Response | null> {
  const match = /^\/(watch|stream|download)\/([a-f\d]{32})$/i.exec(pathname);
  if (!match) return null;
  const [, action, fileId] = match;
  const loaded = await loadAuthorizedFile(request, env, fileId);
  if (loaded instanceof Response) return loaded;
  if (action === "watch") {
    const url = new URL(request.url);
    const query = `owner=${loaded.owner_id}&sig=${encodeURIComponent(url.searchParams.get("sig") ?? "")}`;
    const title = escapeHtml(loaded.filename);
    const streamUrl = `/stream/${fileId}?${query}`;
    const downloadUrl = `/download/${fileId}?${query}`;
    return new Response(`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>body{margin:0;background:#111;color:#f5f5f5;font:16px system-ui,sans-serif;min-height:100vh;display:grid;place-items:center}.player{width:min(100%,1100px);padding:24px;box-sizing:border-box}h1{font-size:20px;overflow-wrap:anywhere}video{display:block;width:100%;max-height:78vh;background:#000}a{color:#8ed2c3}</style></head><body><main class="player"><h1>${title}</h1><video controls playsinline preload="metadata" src="${streamUrl}"></video><p><a href="${downloadUrl}">Download file</a></p></main></body></html>`, {
      headers: { "content-type": "text/html; charset=utf-8", "cache-control": "private, no-store", "x-content-type-options": "nosniff" },
    });
  }
  return serveFile(request, env, loaded, action === "download");
}

export default {
  async fetch(request: Request, env: Env, context: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/") {
      let webhookReady = false;
      try {
        webhookReady = await ensureTelegramWebhook(env);
      } catch {
        webhookReady = false;
      }
      return new Response(`<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>HR Stream</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, sans-serif; color: #172521; background: #f3f6f4; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 20px; }
    main { width: min(100%, 560px); padding: 28px; background: #fff; border: 1px solid #dce5df; border-radius: 8px; }
    h1 { margin: 0 0 12px; font-size: 24px; }
    p { line-height: 1.55; }
    .status { display: flex; align-items: center; gap: 9px; font-weight: 650; }
    .dot { width: 10px; height: 10px; border-radius: 50%; background: #a66a22; }
    .dot.ok { background: #25815c; }
    a { color: #17684d; }
    code { overflow-wrap: anywhere; }
  </style>
</head>
<body>
  <main>
    <h1>HR Stream</h1>
    <p class="status"><span id="dot" class="dot"></span><span id="status">Checking Worker and database…</span></p>
    <p id="telegram-status">${webhookReady ? "Telegram webhook is registered." : "Telegram webhook could not be verified. Check the BOT_TOKEN and BASE_URL Worker settings."}</p>
    <p>The full storage and course admin dashboard runs in the Python deployment. This Cloudflare Worker provides the Bot API adapter only.</p>
    <p><a href="/health">Health endpoint</a></p>
  </main>
  <script>
    fetch('/health').then((response) => {
      return response.json().then((result) => ({ response, result }));
    }).then(({ response, result }) => {
      document.getElementById('status').textContent = !response.ok
        ? 'Worker is deployed, but the database check failed'
        : result.bot_configured
          ? 'Worker and database are available'
          : 'Worker and database are available, but required bot secrets are missing';
      document.getElementById('dot').classList.toggle('ok', response.ok);
    }).catch(() => {
      document.getElementById('status').textContent = 'Health check unavailable';
    });
  </script>
</body>
</html>`, {
        headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "x-content-type-options": "nosniff" },
      });
    }
    if (request.method === "GET" && url.pathname === "/admin") {
      return new Response(`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>HR Stream Admin</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f3f6f4;color:#172521;font:16px system-ui,sans-serif}.panel{max-width:620px;margin:20px;padding:28px;background:#fff;border:1px solid #dce5df;border-radius:8px}h1{font-size:24px}p{line-height:1.55}a{color:#17684d}</style></head><body><main class="panel"><h1>Admin dashboard unavailable on Workers</h1><p>The Cloudflare Worker handles Telegram webhook updates and D1-backed file operations. The full storage and course dashboard is served by the Python FastAPI deployment at <code>/admin</code>.</p><p><a href="/">Worker status</a></p></main></body></html>`, {
        status: 501,
        headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "x-content-type-options": "nosniff" },
      });
    }
    if (request.method === "GET" && url.pathname === "/health") {
      try {
        await env.DB.prepare("SELECT 1 AS ok").first();
        const botConfigured = Boolean(
          env.BOT_TOKEN && env.OWNER_ID &&
          env.STORAGE_CHANNEL_ID && env.LINK_SECRET && env.BASE_URL,
        );
        return jsonResponse({ status: "ok", database: "ok", bot_configured: botConfigured });
      } catch {
        return jsonResponse({ status: "unavailable", database: "unavailable" }, 503);
      }
    }
    if (request.method === "POST" && url.pathname === "/telegram/webhook") {
      const expectedSecret = await deriveWebhookSecret(env.BOT_TOKEN ?? "");
      if (!env.BOT_TOKEN || !constantTimeEqual(request.headers.get("x-telegram-bot-api-secret-token") ?? "", expectedSecret)) {
        return jsonResponse({ error: "Unauthorized" }, 401);
      }
      let update: Record<string, any>;
      try { update = await request.json(); } catch { return jsonResponse({ error: "Invalid update" }, 400); }
      const updateId = Number(update.update_id);
      if (!Number.isSafeInteger(updateId)) return jsonResponse({ error: "Invalid update ID" }, 400);
      const inserted = await env.DB.prepare("INSERT OR IGNORE INTO updates (update_id, status, created_at) VALUES (?, 'processing', ?)")
        .bind(updateId, new Date().toISOString()).run();
      if (!inserted.meta.changes) {
        const previous = await env.DB.prepare("SELECT status, created_at FROM updates WHERE update_id = ?").bind(updateId).first<{ status: string; created_at: string }>();
        if (previous?.status === "completed") return jsonResponse({ ok: true });
        if (previous?.status === "processing" && Date.now() - Date.parse(previous.created_at) < 300_000) {
          return jsonResponse({ error: "Update is still processing" }, 503);
        }
        await env.DB.prepare("UPDATE updates SET status = 'processing', created_at = ? WHERE update_id = ?")
          .bind(new Date().toISOString(), updateId).run();
      }
      try {
        if (update.message) await handleMessage(env, update.message, context);
        await env.DB.prepare("UPDATE updates SET status = 'completed' WHERE update_id = ?").bind(updateId).run();
      } catch {
        await env.DB.prepare("UPDATE updates SET status = 'failed' WHERE update_id = ?").bind(updateId).run();
        return jsonResponse({ error: "Could not process update" }, 500);
      }
      return jsonResponse({ ok: true });
    }
    if (request.method === "GET" || request.method === "HEAD") {
      const response = await handleMediaRoute(request, env, url.pathname);
      if (response) {
        if (request.method === "HEAD") return new Response(null, { status: response.status, headers: response.headers });
        return response;
      }
    }
    return jsonResponse({ error: "Not found" }, 404);
  },
};