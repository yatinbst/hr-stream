import { PythonContainer, type PythonContainerEnv } from "./python-container";
import { TelegramClient } from "telegram";
import { StringSession } from "telegram/sessions/index.js";


export { PythonContainer };

interface D1PreparedStatement {
  bind(...values: unknown[]): D1PreparedStatement;
  first<T = Record<string, unknown>>(): Promise<T | null>;
  run(): Promise<{ meta: { changes: number } }>;
  all<T = Record<string, unknown>>(): Promise<{ results: T[] }>;
}

interface D1Database {
  prepare(query: string): D1PreparedStatement;
  batch(statements: D1PreparedStatement[]): Promise<unknown[]>;
}

interface ExecutionContext {
  waitUntil(promise: Promise<unknown>): void;
}

interface Env extends PythonContainerEnv {
  API_ID?: string;
  API_HASH?: string;
  GRAMJS_SESSION?: string;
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

const ADMIN_PAGE = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <title>HR Stream Admin</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, sans-serif; color: #172521; background: #f2f6f3; }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; }
    header { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 18px max(20px, calc((100% - 1120px) / 2)); background: #fff; border-bottom: 1px solid #dce5df; }
    h1 { margin: 0; font-size: 20px; }
    main { width: min(100%, 1120px); margin: 0 auto; padding: 24px 20px 40px; }
    button, input, textarea { font: inherit; }
    button { min-height: 40px; padding: 8px 13px; border: 1px solid #17684d; border-radius: 5px; background: #17684d; color: white; cursor: pointer; }
    button.secondary { background: white; color: #17684d; }
    button.danger { background: white; border-color: #ad3d35; color: #ad3d35; }
    button:disabled { opacity: .55; cursor: wait; }
    input, textarea { width: 100%; padding: 10px 12px; border: 1px solid #cbd8d0; border-radius: 5px; background: white; color: inherit; }
    label { display: grid; gap: 6px; font-size: 14px; font-weight: 600; }
    .toolbar, .search, .broadcast { display: flex; align-items: end; gap: 10px; }
    .search input { max-width: 360px; }
    .summary { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin: 20px 0 24px; }
    .metric { padding: 16px; background: white; border: 1px solid #dce5df; border-radius: 6px; }
    .metric span { display: block; color: #52635a; font-size: 13px; }
    .metric strong { display: block; margin-top: 5px; font-size: 22px; overflow-wrap: anywhere; }
    section { margin-top: 24px; }
    h2 { margin: 0 0 12px; font-size: 17px; }
    .table-wrap { overflow-x: auto; border: 1px solid #dce5df; border-radius: 6px; background: white; }
    table { width: 100%; border-collapse: collapse; text-align: left; }
    th, td { padding: 11px 12px; border-bottom: 1px solid #e8eee9; vertical-align: middle; }
    th { color: #52635a; font-size: 12px; font-weight: 650; }
    td { font-size: 14px; }
    td.name { min-width: 210px; overflow-wrap: anywhere; }
    td.actions { white-space: nowrap; }
    td.actions a { margin-right: 10px; color: #17684d; }
    .broadcast textarea { min-height: 80px; resize: vertical; }
    .notice { min-height: 24px; margin: 12px 0; color: #52635a; }
    .notice.error { color: #ad3d35; }
    #login { max-width: 440px; margin: 64px auto; padding: 22px; background: white; border: 1px solid #dce5df; border-radius: 6px; }
    #login h2 { margin-bottom: 6px; }
    #dashboard[hidden], #login[hidden] { display: none; }
    @media (max-width: 640px) {
      header { padding: 14px 16px; }
      main { padding: 18px 12px 30px; }
      .summary { grid-template-columns: 1fr; gap: 8px; }
      .metric { padding: 12px; }
      .toolbar, .search, .broadcast { align-items: stretch; flex-direction: column; }
      .search input { max-width: none; }
      .table-wrap { border: 0; background: transparent; }
      table { min-width: 680px; }
    }
  </style>
</head>
<body>
  <header><h1>HR Stream / Storage</h1><button id="logout" class="secondary" hidden>Log out</button></header>
  <main>
    <form id="login">
      <h2>Admin access</h2>
      <p>In the bot's private chat, send <code>/admin_token</code> as the configured owner.</p>
      <p id="login-notice" class="notice error" role="status"></p>
      <label>Owner token<input id="token" type="password" autocomplete="current-password" required></label>
      <p><button type="submit">Sign in</button></p>
    </form>
    <div id="dashboard" hidden>
      <p id="notice" class="notice" role="status"></p>
      <div class="summary">
        <div class="metric"><span>Stored files</span><strong id="file-count">-</strong></div>
        <div class="metric"><span>Stored bytes</span><strong id="file-bytes">-</strong></div>
        <div class="metric"><span>Bot users</span><strong id="user-count">-</strong></div>
      </div>
      <section>
        <div class="toolbar"><h2>Files</h2><form id="search" class="search"><label>Search filename<input id="query" type="search" maxlength="120"></label><button class="secondary" type="submit">Search</button></form></div>
        <div class="table-wrap"><table><thead><tr><th>File</th><th>Type</th><th>Size</th><th>Uploaded</th><th>Actions</th></tr></thead><tbody id="files"></tbody></table></div>
      </section>
      <section>
        <h2>Broadcast</h2>
        <form id="broadcast" class="broadcast"><label>Message<textarea id="message" maxlength="4000" required></textarea></label><button type="submit">Send to users</button></form>
      </section>
    </div>
  </main>
  <script>
    const login = document.getElementById('login');
    const dashboard = document.getElementById('dashboard');
    const notice = document.getElementById('notice');
    const tokenInput = document.getElementById('token');
    const logout = document.getElementById('logout');
    let token = sessionStorage.getItem('hr-admin-token') || '';
    function showNotice(text, error = false) { notice.textContent = text; notice.classList.toggle('error', error); }
    function showDashboard(active) { login.hidden = active; dashboard.hidden = !active; logout.hidden = !active; }
    function formatBytes(value) {
      const bytes = Number(value) || 0;
      if (bytes < 1024) return bytes + ' B';
      const units = ['KB', 'MB', 'GB', 'TB'];
      let size = bytes / 1024;
      let index = 0;
      while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
      return size.toFixed(1) + ' ' + units[index];
    }
    async function api(path, options = {}) {
      const response = await fetch(path, {
        ...options,
        headers: { 'X-Admin-Token': token, ...(options.headers || {}) },
      });
      const result = await response.json().catch(() => ({}));
      if (response.status === 401) throw new Error('Admin token is invalid or expired. Sign in again.');
      if (!response.ok) throw new Error(result.error || 'Request failed.');
      return result;
    }
    async function loadFiles() {
      const result = await api('/api/admin/files?q=' + encodeURIComponent(document.getElementById('query').value));
      const body = document.getElementById('files');
      body.replaceChildren();
      for (const file of result.files) {
        const row = document.createElement('tr');
        const name = document.createElement('td'); name.className = 'name'; name.textContent = file.filename;
        const type = document.createElement('td'); type.textContent = file.mime_type;
        const size = document.createElement('td'); size.textContent = formatBytes(file.file_size);
        const date = document.createElement('td'); date.textContent = new Date(file.uploaded_at).toLocaleString();
        const actions = document.createElement('td'); actions.className = 'actions';
        const view = document.createElement('a'); view.href = file.player_url; view.target = '_blank'; view.rel = 'noopener noreferrer'; view.textContent = 'Play';
        const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'danger'; remove.textContent = 'Delete';
        remove.addEventListener('click', async () => {
          if (!confirm('Delete ' + file.filename + ' from Telegram storage?')) return;
          try { await api('/api/admin/files/' + encodeURIComponent(file.file_id), { method: 'DELETE' }); await refresh(); showNotice('File deleted.'); }
          catch (error) { showNotice(error.message, true); }
        });
        actions.append(view, remove); row.append(name, type, size, date, actions); body.append(row);
      }
      if (!result.files.length) { const row = document.createElement('tr'); const cell = document.createElement('td'); cell.colSpan = 5; cell.textContent = 'No files found.'; row.append(cell); body.append(row); }
    }
    async function refresh() {
      try {
        const summary = await api('/api/admin/summary');
        document.getElementById('file-count').textContent = Number(summary.file_count).toLocaleString();
        document.getElementById('file-bytes').textContent = formatBytes(summary.storage_bytes);
        document.getElementById('user-count').textContent = Number(summary.user_count).toLocaleString();
        await loadFiles();
        showDashboard(true);
      } catch (error) {
        if (dashboard.hidden) {
          document.getElementById('login-notice').textContent = error.message;
        } else {
          showNotice(error.message, true);
        }
        if (error.message.includes('token')) { token = ''; sessionStorage.removeItem('hr-admin-token'); showDashboard(false); }
      }
    }
    login.addEventListener('submit', async (event) => {
      event.preventDefault(); token = tokenInput.value.trim();
      await refresh();
      if (dashboard.hidden) tokenInput.value = '';
      else sessionStorage.setItem('hr-admin-token', token);
    });
    logout.addEventListener('click', () => { token = ''; sessionStorage.removeItem('hr-admin-token'); tokenInput.value = ''; showDashboard(false); showNotice('Signed out.'); });
    document.getElementById('search').addEventListener('submit', async (event) => { event.preventDefault(); try { await loadFiles(); } catch (error) { showNotice(error.message, true); } });
    document.getElementById('broadcast').addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = event.currentTarget.querySelector('button'); button.disabled = true;
      try {
        await api('/api/admin/broadcast', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ message: document.getElementById('message').value }) });
        document.getElementById('message').value = ''; showNotice('Broadcast queued. Delivery may take time for large user lists.');
      } catch (error) { showNotice(error.message, true); }
      finally { button.disabled = false; }
    });
    if (token) { tokenInput.value = token; refresh(); }
  </script>
</body>
</html>`;

const MAX_BOT_API_DOWNLOAD = 20 * 1024 * 1024;
let schemaInitialization: Promise<void> | null = null;

async function ensureD1Schema(env: Env): Promise<void> {
  if (!schemaInitialization) {
    schemaInitialization = env.DB.batch([
      env.DB.prepare(`CREATE TABLE IF NOT EXISTS users (
        telegram_user_id INTEGER PRIMARY KEY,
        username TEXT,
        created_at TEXT NOT NULL
      )`),
      env.DB.prepare(`CREATE TABLE IF NOT EXISTS files (
        file_id TEXT PRIMARY KEY,
        owner_id INTEGER NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        telegram_file_id TEXT NOT NULL,
        file_unique_id TEXT NOT NULL,
        source_chat_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL,
        source_file_unique_id TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        mime_type TEXT NOT NULL,
        filename TEXT NOT NULL,
        caption TEXT,
        metadata TEXT NOT NULL,
        uploaded_at TEXT NOT NULL,
        UNIQUE(owner_id, source_file_unique_id)
      )`),
      env.DB.prepare("CREATE INDEX IF NOT EXISTS files_by_owner ON files(owner_id, uploaded_at DESC)"),
      env.DB.prepare(`CREATE TABLE IF NOT EXISTS updates (
        update_id INTEGER PRIMARY KEY,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
      )`),
    ]).then(() => undefined).catch((error) => {
      schemaInitialization = null;
      throw error;
    });
  }
  await schemaInitialization;
}

async function deriveWebhookSecret(botToken: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(botToken), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const signature = await crypto.subtle.sign(
    "HMAC", key, new TextEncoder().encode("hr-stream-webhook-v1"),
  );
  return Array.from(new Uint8Array(signature), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function deriveAdminToken(botToken: string, ownerId: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(botToken), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const signature = await crypto.subtle.sign(
    "HMAC", key, new TextEncoder().encode(`hr-stream-admin:${ownerId}`),
  );
  return Array.from(new Uint8Array(signature), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function isAdminRequest(request: Request, env: Env): Promise<boolean> {
  const provided = request.headers.get("x-admin-token") ?? "";
  if (!provided || !env.BOT_TOKEN || !env.OWNER_ID) return false;
  return constantTimeEqual(provided, await deriveAdminToken(env.BOT_TOKEN, env.OWNER_ID));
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
  await telegramCall(env, "setMyCommands", {
    commands: [
      { command: "start", description: "Open your storage" },
      { command: "help", description: "Show available commands" },
      { command: "stats", description: "Show file statistics" },
      { command: "delete", description: "Delete a stored file" },
      { command: "status", description: "Show service status" },
      { command: "logout", description: "Python MTProto session logout" },
      { command: "login", description: "Python MTProto session login" },
      { command: "admin_token", description: "Owner: open the web dashboard" },
      { command: "broadcast", description: "Owner: broadcast a message" },
    ],
  });
  return verified.url === webhookUrl;
}

async function handleAdminApi(
  request: Request,
  env: Env,
  context: ExecutionContext,
  pathname: string,
): Promise<Response | null> {
  if (!pathname.startsWith("/api/admin/")) return null;
  if (!await isAdminRequest(request, env)) return jsonResponse({ error: "Admin token required" }, 401);

  if (request.method === "GET" && pathname === "/api/admin/summary") {
    const [files, users] = await Promise.all([
      env.DB.prepare("SELECT COUNT(*) AS file_count, COALESCE(SUM(file_size), 0) AS storage_bytes FROM files").first<{ file_count: number; storage_bytes: number }>(),
      env.DB.prepare("SELECT COUNT(*) AS user_count FROM users").first<{ user_count: number }>(),
    ]);
    return jsonResponse({
      file_count: Number(files?.file_count ?? 0),
      storage_bytes: Number(files?.storage_bytes ?? 0),
      user_count: Number(users?.user_count ?? 0),
    });
  }

  if (request.method === "GET" && pathname === "/api/admin/files") {
    const url = new URL(request.url);
    const query = (url.searchParams.get("q") ?? "").trim().slice(0, 120);
    const limit = Math.min(Math.max(Number(url.searchParams.get("limit")) || 100, 1), 200);
    const offset = Math.max(Number(url.searchParams.get("offset")) || 0, 0);
    const result = await env.DB.prepare(
      "SELECT file_id, owner_id, chat_id, message_id, filename, mime_type, file_size, uploaded_at FROM files WHERE (? = '' OR instr(lower(filename), lower(?)) > 0) ORDER BY uploaded_at DESC LIMIT ? OFFSET ?",
    ).bind(query, query, limit, offset).all<Pick<FileRecord, "file_id" | "owner_id" | "chat_id" | "message_id" | "filename" | "mime_type" | "file_size" | "uploaded_at">>();
    const files = await Promise.all(result.results.map(async (file) => {
      const signature = await fileSignature(file.file_id, file.owner_id, env.LINK_SECRET);
      return {
        ...file,
        player_url: `/watch/${file.file_id}?owner=${file.owner_id}&sig=${signature}`,
      };
    }));
    return jsonResponse({ files, limit, offset });
  }

  const fileMatch = /^\/api\/admin\/files\/([a-f\d]{32})$/i.exec(pathname);
  if (request.method === "DELETE" && fileMatch) {
    const record = await env.DB.prepare("SELECT * FROM files WHERE file_id = ?").bind(fileMatch[1]).first<FileRecord>();
    if (!record) return jsonResponse({ error: "File not found" }, 404);
    try {
      await telegramCall(env, "deleteMessage", { chat_id: record.chat_id, message_id: record.message_id });
    } catch {
      return jsonResponse({ error: "Telegram could not delete this message. Older messages require Python MTProto mode." }, 502);
    }
    await env.DB.prepare("DELETE FROM files WHERE file_id = ?").bind(record.file_id).run();
    return jsonResponse({ deleted: true, file_id: record.file_id });
  }

  if (request.method === "POST" && pathname === "/api/admin/broadcast") {
    let payload: { message?: unknown };
    try {
      payload = await request.json() as { message?: unknown };
    } catch {
      return jsonResponse({ error: "Invalid request body" }, 400);
    }
    const message = typeof payload.message === "string" ? payload.message.trim() : "";
    if (!message || message.length > 4000) return jsonResponse({ error: "Message must be 1-4000 characters" }, 422);
    const userCount = await env.DB.prepare("SELECT COUNT(*) AS user_count FROM users").first<{ user_count: number }>();
    if (Number(userCount?.user_count ?? 0) > 400) {
      return jsonResponse({ error: "Cloudflare broadcast is limited to 400 users per request; use the Python deployment for larger lists." }, 413);
    }
    context.waitUntil((async () => {
      let lastId = 0;
      let delivered = 0;
      let failed = 0;
      while (true) {
        const batch = await env.DB.prepare(
          "SELECT telegram_user_id FROM users WHERE telegram_user_id > ? ORDER BY telegram_user_id LIMIT 100",
        ).bind(lastId).all<{ telegram_user_id: number }>();
        if (!batch.results.length) break;
        for (const user of batch.results) {
          lastId = user.telegram_user_id;
          try { await sendMessage(env, user.telegram_user_id, message); delivered += 1; }
          catch { failed += 1; }
          await new Promise((resolve) => setTimeout(resolve, 50));
        }
        if (batch.results.length < 100) break;
      }
      await sendMessage(env, Number(env.OWNER_ID), `Broadcast complete. Delivered: ${delivered}; failed: ${failed}.`);
    })());
    return jsonResponse({ queued: true }, 202);
  }

  return jsonResponse({ error: "Admin endpoint not found" }, 404);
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
  const text = String(message.text ?? "").trim();
  const command = text.startsWith("/") ? text.split(/\s+/, 1)[0].split("@", 1)[0] : "";
  const isOwner = userId === Number(env.OWNER_ID);
  if (command === "/admin_token") {
    if (!isOwner) {
      await sendMessage(env, chat.id, "This command is restricted to the owner.");
      return;
    }
    const token = await deriveAdminToken(env.BOT_TOKEN, env.OWNER_ID);
    await sendMessage(env, chat.id, `Web admin token (keep private):\n${token}`);
    return;
  }

  const now = new Date().toISOString();
  await env.DB.prepare(
    "INSERT INTO users (telegram_user_id, username, created_at) VALUES (?, ?, ?) ON CONFLICT(telegram_user_id) DO UPDATE SET username = excluded.username",
  ).bind(userId, sender.username ?? null, now).run();

  if (command === "/start") {
    await sendMessage(env, chat.id, "Welcome to Telegram cloud storage. Send a video, document, or audio file to store it, or use /help.");
    return;
  }
  if (command === "/help") {
    await sendMessage(env, chat.id, "Commands: /start, /help, /stats, /delete FILE_ID, /status. Use /logout and /login in the Python bot to reset its MTProto session. Owner: /admin_token, /broadcast MESSAGE.");
    return;
  }
  if (command === "/logout" || command === "/login") {
    await sendMessage(
      env,
      chat.id,
      "Cloudflare Workers uses Telegram Bot API and has no MTProto user session to reset. Use /logout, then /login in the Python bot for MTProto streaming. Worker playback is limited to Telegram Bot API files up to 20 MiB.",
    );
    return;
  }
  if (command === "/status") {
    await sendMessage(env, chat.id, `Service: online\nDeployment: Cloudflare Workers webhook\nMTProto 2GB Streaming: ${env.GRAMJS_SESSION ? "Active (GramJS)" : "Limited to 20MB (add GRAMJS_SESSION)"}`);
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


let cachedGramClient: TelegramClient | null = null;
let gramInitPromise: Promise<TelegramClient> | null = null;

async function getGramJsClient(env: Env): Promise<TelegramClient> {
  if (cachedGramClient && cachedGramClient.connected) {
    return cachedGramClient;
  }
  if (!gramInitPromise) {
    gramInitPromise = (async () => {
      const sessionStr = (env.GRAMJS_SESSION ?? "").trim();
      if (!sessionStr) throw new Error("GRAMJS_SESSION is not configured in Worker secrets");
      const apiId = Number(env.API_ID);
      const apiHash = (env.API_HASH ?? "").trim();
      if (!apiId || !apiHash) throw new Error("API_ID and API_HASH are required for GramJS MTProto");

      const session = new StringSession(sessionStr);
      const client = new TelegramClient(session, apiId, apiHash, {
        connectionRetries: 5,
        useWSS: true,
      });

      await client.connect();
      cachedGramClient = client;
      return client;
    })().catch((err) => {
      gramInitPromise = null;
      throw err;
    });
  }
  return gramInitPromise;
}

async function serveFileGramJs(
  request: Request,
  env: Env,
  record: FileRecord,
  download: boolean,
): Promise<Response> {
  const client = await getGramJsClient(env);
  const channelTarget = record.chat_id || env.STORAGE_CHANNEL_ID;
  const channelEntity = await client.getEntity(channelTarget);
  const messages = await client.getMessages(channelEntity, { ids: [record.message_id] });
  const msg = messages[0];
  if (!msg || !msg.media) {
    return jsonResponse({ error: "Media not found in storage channel" }, 404);
  }

  const disposition = `${download ? "attachment" : "inline"}; filename*=UTF-8''${encodeURIComponent(record.filename)}`;
  const headers = new Headers({
    "content-type": record.mime_type || "video/mp4",
    "content-disposition": disposition,
    "accept-ranges": "bytes",
    "cache-control": "private, no-store",
    "x-content-type-options": "nosniff",
  });

  const range = request.headers.get("range");
  const parsed = range ? parseRange(range, record.file_size) : null;
  if (range && !parsed) {
    return new Response(null, {
      status: 416,
      headers: { "content-range": `bytes */${record.file_size}`, "accept-ranges": "bytes" },
    });
  }

  if (request.method === "HEAD") {
    if (parsed) {
      const [start, end] = parsed;
      headers.set("content-length", String(end - start + 1));
      headers.set("content-range", `bytes ${start}-${end}/${record.file_size}`);
      return new Response(null, { status: 206, headers });
    }
    headers.set("content-length", String(record.file_size));
    return new Response(null, { status: 200, headers });
  }

  if (parsed) {
    const [start, end] = parsed;
    const length = end - start + 1;
    headers.set("content-length", String(length));
    headers.set("content-range", `bytes ${start}-${end}/${record.file_size}`);

    const chunkStream = client.iterDownload({
      file: msg.media,
      offset: BigInt(start),
      limit: length,
      chunkSize: 128 * 1024,
    });

    const readable = new ReadableStream({
      async pull(controller) {
        for await (const chunk of chunkStream) {
          controller.enqueue(chunk);
        }
        controller.close();
      },
    });

    return new Response(readable, { status: 206, headers });
  }

  headers.set("content-length", String(record.file_size));
  const fullStream = client.iterDownload({
    file: msg.media,
    chunkSize: 256 * 1024,
  });

  const readable = new ReadableStream({
    async pull(controller) {
      for await (const chunk of fullStream) {
        controller.enqueue(chunk);
      }
      controller.close();
    },
  });

  return new Response(readable, { status: 200, headers });
}

async function serveFileBotApi(request: Request, env: Env, record: FileRecord, download: boolean): Promise<Response> {
  if (record.file_size > MAX_BOT_API_DOWNLOAD) {
    return jsonResponse({ error: "Workers Bot API downloads are limited to 20 MiB; use GramJS MTProto session for files up to 2 GiB." }, 501);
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


async function serveFile(request: Request, env: Env, record: FileRecord, download: boolean): Promise<Response> {
  const canUseGramJs = Boolean(env.GRAMJS_SESSION && env.API_ID && env.API_HASH);

  if (canUseGramJs) {
    try {
      return await serveFileGramJs(request, env, record, download);
    } catch (error) {
      console.error("GramJS MTProto streaming failed:", error);
      if (record.file_size <= MAX_BOT_API_DOWNLOAD) {
        return await serveFileBotApi(request, env, record, download);
      }
      const message = error instanceof Error ? error.message : "MTProto streaming failed";
      return jsonResponse({ error: `Streaming failed: ${message}` }, 502);
    }
  }

  if (record.file_size > MAX_BOT_API_DOWNLOAD) {
    return jsonResponse({
      error: "Files over 20 MiB require GRAMJS_SESSION to stream via MTProto on Cloudflare Workers. Run node generate_session.mjs and upload it via npx wrangler secret put GRAMJS_SESSION.",
    }, 501);
  }

  return await serveFileBotApi(request, env, record, download);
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
    if (env.PYTHON_CONTAINER) {
      return env.PYTHON_CONTAINER.getByName("hr-stream-python").fetch(request);
    }

    const url = new URL(request.url);
    try {
      await ensureD1Schema(env);
    } catch (error) {
      console.error("D1 schema initialization failed", error instanceof Error ? error.message : "unknown error");
      return jsonResponse({ status: "unavailable", error: "Could not initialize D1 schema" }, 503);
    }
    const adminResponse = await handleAdminApi(request, env, context, url.pathname);
    if (adminResponse) return adminResponse;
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
    <p>This Worker provides a basic storage dashboard. Course, role, and full CMS administration remain in the Python deployment.</p>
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
      return new Response(ADMIN_PAGE, {
        headers: {
          "content-type": "text/html; charset=utf-8",
          "cache-control": "no-store",
          "referrer-policy": "no-referrer",
          "content-security-policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
          "x-content-type-options": "nosniff",
        },
      });
    }
    if (request.method === "GET" && url.pathname === "/health") {
      try {
        await env.DB.prepare("SELECT 1 AS ok").first();
      } catch {
        return jsonResponse({ status: "unavailable", database: "unavailable" }, 503);
      }
      try {
        await Promise.all([
          env.DB.prepare("SELECT 1 FROM users LIMIT 1").first(),
          env.DB.prepare("SELECT 1 FROM files LIMIT 1").first(),
          env.DB.prepare("SELECT 1 FROM updates LIMIT 1").first(),
        ]);
      } catch (error) {
        console.error("D1 schema check failed", error instanceof Error ? error.message : "unknown error");
        return jsonResponse({ status: "unavailable", database: "ok", schema: "missing" }, 503);
      }
      const botConfigured = Boolean(
        env.BOT_TOKEN && env.OWNER_ID &&
        env.STORAGE_CHANNEL_ID && env.LINK_SECRET && env.BASE_URL,
      );
      return jsonResponse({ status: "ok", database: "ok", schema: "ok", bot_configured: botConfigured });
    }
    const videoMatch = /^\/api\/video\/([a-f\d]{32})$/i.exec(url.pathname);
    if (request.method === "GET" && videoMatch) {
      const loaded = await loadAuthorizedFile(request, env, videoMatch[1]);
      if (loaded instanceof Response) return loaded;
      return jsonResponse({
        id: loaded.file_id,
        filename: loaded.filename,
        mime_type: loaded.mime_type,
        file_size: loaded.file_size,
        uploaded_at: loaded.uploaded_at,
        streaming_supported: loaded.file_size <= MAX_BOT_API_DOWNLOAD,
      });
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
      } catch (error) {
        await env.DB.prepare("UPDATE updates SET status = 'failed' WHERE update_id = ?").bind(updateId).run();
        console.error("Telegram webhook update failed", {
          update_id: updateId,
          error: error instanceof Error ? error.message : "unknown error",
        });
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
  async scheduled(_controller: unknown, env: Env): Promise<void> {
    if (!env.PYTHON_CONTAINER) return;
    const response = await env.PYTHON_CONTAINER.getByName("hr-stream-python").fetch(
      new Request("https://container.internal/health"),
    );
    await response.body?.cancel();
    if (!response.ok) throw new Error(`Python container health check failed with ${response.status}`);
  },
};
