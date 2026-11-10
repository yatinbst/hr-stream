# Telegram Cloud Storage and Streaming

FastAPI and Telethon store media in a private Telegram channel and serve byte-range playback from Telegram. MongoDB stores metadata and API-key records. No external object storage is used.

## Configuration

Application environment variables are listed in `.env.example`:

- `API_ID`, `API_HASH`: Telegram application credentials from [my.telegram.org](https://my.telegram.org).
- `BOT_TOKEN`: bot token from BotFather.
- `OWNER_ID` or `ADMIN_IDS`: the owner/admin Telegram ID, or a comma-separated admin list. Legacy `ADMIN_ID` is accepted.
- `ENCRYPTION_KEY`: Fernet key used to encrypt the MTProto session in MongoDB.
- `DATABASE_URL`, `DB_NAME`: MongoDB connection URI and database name. `MONGO_URI` and `MONGO_DB_URL` remain accepted aliases. The Python application currently requires MongoDB.
- `STORAGE_CHANNEL_ID`: integer channel ID; negative IDs are supported.
- `DEPLOYMENT_MODE`: `polling` (default, full Telethon feature set) or `webhook` (FastAPI Bot API adapter).
- `WEBHOOK_URL`: required in webhook mode and must use HTTPS with the `/telegram/webhook` path. Telegram's header secret is derived internally from `BOT_TOKEN`.
- `PORT`, `BASE_URL`: listening port and public HTTPS origin used to construct permanent playback links.
- `TOPIC_ARCHIVE_PATH`: optional persistent location for the SQLite topic archive.

Copy `.env.example` to `.env` and fill in the required values. Generate `ENCRYPTION_KEY` with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Keep `.env` private and never commit or print its values in logs. The service fails at startup with the names of missing or malformed settings; it does not supply fake credentials.

## First-Time Setup

1. Create a Telegram bot and a private channel. Add both the bot and the Telegram account used for MTProto as channel administrators. The bot posts incoming uploads; the logged-in user client reads and streams stored messages and performs admin file deletion.
2. Generate a Fernet key, fill in `.env`, then install Python 3.11+ and dependencies:

   ```sh
   python -m venv .venv
   . .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Start the service with `uvicorn app.main:app --host 0.0.0.0 --port 8000`, then message the bot privately and send `/login`. Follow the phone, OTP, and optional 2FA prompts. OTP/password messages are deleted after receipt; the session string is encrypted before it is saved to MongoDB, so service restarts restore it automatically.
4. Use `/status` to check the session, `/logout` to clear it, and `/cancel` to abort an in-progress login. Logout removes the local encrypted record even if Telegram cannot confirm remote revocation; if revocation fails, remove the old session from Telegram Settings > Devices. Keep `ENCRYPTION_KEY` unchanged across restarts. If it changes or is lost, the saved session cannot be decrypted; `/logout` clears the local record so you can `/login` again, but cannot revoke that old device session. Login expires after five minutes. `/resend` requests another OTP if the code expires.
5. Send `/start`, then use `/upload` and the storage commands. The bot needs administrator access to the private storage channel.

Polling is the default and retains the existing course, topic archive, interactive account login, and storage commands. In Python webhook mode, set `DEPLOYMENT_MODE=webhook` and `WEBHOOK_URL=https://your-host/telegram/webhook`; startup registers the webhook with Telegram. The request header secret is derived internally from `BOT_TOKEN`, so no separate secret setting is needed. The endpoint validates that header and deduplicates update IDs. Webhook mode supports private file uploads, `/start`, `/help`, `/stats`, `/delete`, `/status`, and owner-only `/broadcast`. The interactive `/login`, course navigation, and topic archive handlers remain polling-only. To provision the encrypted MTProto session, first run polling mode and complete `/login`; then switch to webhook mode. Without that session, uploads can be copied but Python streaming returns 503.

The bot needs permission to post in the private storage channel, and the user account needs permission to read and delete stored messages. Uploads reuse Telegram's existing media reference to copy the file from the incoming message into the storage channel server-side; the server does not download and upload a second copy. The application accepts media up to 2 GiB when Telegram permits it. Telegram's current account/API restrictions still apply; the service does not bypass them or promise unlimited storage, bandwidth, or concurrency.

## Admin And Playback

The dashboard is served at `/admin`. In a private chat with the bot, the configured administrator sends `/admin_token`; the bot returns a token derived internally from `BOT_TOKEN` and the first `ADMIN_IDS` value. This avoids another environment variable. Enter that token in the dashboard. Do not share it. The admin token is never logged or stored in `.env`.

Course administration is available at `/admin/courses`; public published/free catalog browsing is at `/learn`. The manager supports paginated course search, course short names and attempts, course/subject/chapter active, disabled, and archived states, subject codes, chapter numbers, thumbnails, display ordering, per-course subject and chapter counts, and drag ordering. Subject names and codes are unique within a course, and chapter names and numbers are unique within a subject. Existing MongoDB course, subject, chapter, and content IDs are retained: each child record stores its parent ID, and content links continue to reference their existing chapter and Telegram file IDs. Deleting a course, subject, chapter, or content link preserves Telegram files by default; a separate confirmation is required to remove unreferenced Telegram messages. In the storage dashboard, the administrator can explicitly allow or revoke Telegram upload access per user; this does not grant admin permissions. `/api/v1/cms/*` provides CRUD, ordering, role administration, user controls, usage/history, activity, and overview APIs. The configured administrator is the super admin; moderators receive hashed, revocable tokens and a fixed role permission set. Sensitive administrator changes and denied permission attempts are audited.

In Telegram, `/courses` opens the published course catalog and `/continue` lists recent learning progress. Admin commands include `/course_new`, `/course_publish COURSE_ID`, and `/subject_new COURSE_ID Name`. Add chapters and link course content from the web course manager at `/admin/courses`.

## Topic Archive

The bot processes pending group or channel history when an administrator runs `/update` in that chat. A text-only message starts a topic; supported videos, PDFs, and other documents are attached to the current topic, with captions and Telegram message IDs saved. Media before the first topic is stored under `Untitled / General`. Each chat has an independent cursor, and processed message IDs prevent duplicate items on later updates. The Telethon `NewMessage` handler receives both group messages and channel posts; `/update` responses are posted as new messages so they work in broadcast channels too.

Add the bot as an administrator in each group or channel so it can read chat history. In channels, Telegram must expose the posting administrator's identity for the admin check; channel posts sent as the channel itself cannot be verified as an individual admin. The SQLite database defaults to `~/.hr-stream/topic_archive.sqlite3`; set `TOPIC_ARCHIVE_PATH` to a persistent location when the host filesystem is ephemeral. Media records store Bot API-compatible `file_id` values.

Set **Public playback URL** in the dashboard, or `BASE_URL`, to the deployed HTTPS origin. Upload confirmations include a permanent signed player URL and a download URL. These are bearer links: anyone holding a link can use it until the file is deleted or the owner loses access. The HMAC signature is derived from server credentials; no credential is included in the URL. API-created playback links remain short-lived. The default `http://localhost:8000` is for local testing only.

Create an API key from the dashboard or `POST /api/v1/admin/api-keys`. Keys must be scoped to a Telegram `owner_id` or explicit `allowed_file_ids`; they can also have permissions, domain restrictions, request limits, and an expiration. Plaintext API keys are returned only at creation/regeneration and are stored as hashes.

Use the API key with `POST /api/v1/playback/{file_id}` to obtain a signed, expiring URL for an HTML5 `<video>` source. The signing secret is derived internally from `API_HASH` and `BOT_TOKEN`. Revoking the API key invalidates its signed playback URLs. Use HTTPS at the hosting provider or reverse proxy.

## Endpoints

- `GET /health`: minimal readiness endpoint.
- `GET|HEAD /api/v1/stream/{file_id}`: API-key or signed-URL playback with single byte-range support.
- `GET /api/v1/info/{file_id}`, `GET /api/v1/files`: API key with `read` permission.
- `POST /api/v1/playback/{file_id}`: API key with `stream` permission; creates a signed URL.
- `POST /api/v1/admin/playback/{file_id}`: admin-only signed URL used by the built-in video player.
- `/api/v1/admin/*`: dashboard metrics, files, users, upload history, and API-key management; requires the derived admin token in `X-Admin-Token`.
- `/api/v1/cms/*`: role-protected course hierarchy, user/admin management, file linking, activity, and public-course endpoints. Only published public courses and free visible chapters/content are exposed without an admin token; restricted/premium access is checked in bot navigation and per-user access lists.

CMS route groups include `/api/v1/cms/courses`, `/subjects`, `/chapters`, `/contents`, `/admins`, `/users`, `/files`, `/overview`, and `/activity`. Hierarchy delete endpoints accept `?delete_stored_files=true` only when the admin explicitly chooses to remove unreferenced Telegram files; the default is false.

In `/admin`, use **Play** on any stored video to open the built-in player. Permanent `/watch/{file_id}` links serve a responsive HTML5 player with native pause, seek, buffering, and fullscreen controls. Python byte-range requests use the persisted MTProto user session and stream in chunks without staging the whole file. `GET|HEAD /api/v1/stream/{file_id}` returns `Accept-Ranges`, correct `Content-Length`/MIME headers, `206 Partial Content` for valid ranges, and `416` for invalid ranges. Add `download=1` to an authorized stream URL for attachment disposition.

## Deployment


### Python Deployments

Python deployments use FastAPI, Telethon/MTProto, and MongoDB. They support large Telegram media within Telegram account/API limits and stream byte ranges through MTProto in chunks. Configure `API_ID`, `API_HASH`, `BOT_TOKEN`, `OWNER_ID` or `ADMIN_IDS`, `STORAGE_CHANNEL_ID`, `DATABASE_URL`, and `ENCRYPTION_KEY`; set `BASE_URL` to the public HTTPS origin. `MONGO_URI` and `MONGO_DB_URL` are accepted database aliases.

- Docker: `docker build -t hr-stream .` then run the image with credentials as runtime environment variables. `.env` is not copied into the image. The image runs as a non-root user and starts through `start.sh`. Mount persistent storage at `/home/app/.hr-stream` if the topic archive needs to survive restarts; the logged-in user session is encrypted in MongoDB.
- Render: use `render.yaml`, set its environment values, and provision MongoDB separately. The manifest defaults to polling and provisions a persistent disk for local session/archive state.
- Koyeb: use `koyeb.yaml` with the Dockerfile and set the referenced secrets (`api-id`, `api-hash`, `bot-token`, `admin-ids`, `mongo-uri`, `encryption-key`, and `storage-channel-id`). The Mongo secret maps to `DATABASE_URL`. Set `BASE_URL` after the service hostname is assigned. MongoDB stores the encrypted user session; attach persistent storage for `TOPIC_ARCHIVE_PATH` if topic history must persist.
- VPS or another Python host: install Python 3.11+, run `pip install -r requirements.txt`, configure environment variables, and start with `sh start.sh` or `uvicorn app.main:app --host 0.0.0.0 --port "$PORT"`. Put the service behind HTTPS. Run one application process: the rate limiter and upload coordination are process-local, and one Telethon session must not be opened by multiple workers.

### Python Webhook Setup

Set `DEPLOYMENT_MODE=webhook`, `WEBHOOK_URL=https://your-domain/telegram/webhook`, and `BASE_URL=https://your-domain`. The FastAPI startup registers the URL with Telegram using a header secret derived from `BOT_TOKEN`; no separate webhook-secret setting is required. Keep the bot in exactly one active update mode. Switching back to polling clears the registered Bot API webhook. Provision the encrypted user session in polling mode first if Python streaming is required.

### Cloudflare Containers

The Cloudflare Worker now proxies the web app, Telegram bot traffic, and playback requests to the existing Python/Telethon app running in a Cloudflare Container. The Worker streams responses from the container; the container reads Telegram media with the saved MTProto user session. This keeps application compute on Cloudflare, but **uses MongoDB Atlas** for the app database and encrypted MTProto session. The D1 binding remains for the legacy Worker adapter and is not used by the container-backed app.

Containers require a Cloudflare Workers Paid plan and an available Docker-compatible engine for builds. Configure `OWNER_ID`, `STORAGE_CHANNEL_ID`, `BASE_URL`, `DEPLOYMENT_MODE=polling`, and `CONTAINER_CONFIG_VERSION` in `[vars]` in `wrangler.toml`. Set these as Worker secrets (not plain variables):

```sh
npx wrangler secret put API_ID
npx wrangler secret put API_HASH
npx wrangler secret put BOT_TOKEN
npx wrangler secret put DATABASE_URL
npx wrangler secret put ENCRYPTION_KEY
```

`DATABASE_URL` must be a TLS MongoDB Atlas connection URI, and `ENCRYPTION_KEY` must be a valid Fernet key. Give the Atlas database user only the privileges the app needs and configure Atlas network access for the Cloudflare Container's outbound connections. The tracked Wrangler config previously contained inline bot and link-signing credentials; treat them as compromised, rotate them, remove the inline values from `[vars]`, and use secrets instead before deploying. Increment `CONTAINER_CONFIG_VERSION` and redeploy after rotating secrets so the Durable Object restarts the container with the new environment.

The Python app polls Telegram in this setup; do not run `cloudflare/set-webhook.mjs` or configure a Bot API webhook for the same bot. The Worker Cron Trigger checks the container every five minutes so polling can continue across idle periods. This keeps a `standard-1` container active and incurs Cloudflare container compute charges. Configure Workers Builds to run `node cloudflare/deploy.mjs`, or deploy with `npx wrangler deploy`. Cloudflare builds the repository's root `Dockerfile` and routes requests through the Worker to the container.

After deploying and setting secrets, open the Worker URL once to start the container. In a private chat with the bot, send `/login` and follow the phone, OTP, and optional 2FA prompts. The app encrypts the saved MTProto session in MongoDB using `ENCRYPTION_KEY`; it is restored after container restarts. Then upload media and use the signed player links as usual. The existing Telethon stream handler serves byte ranges in bounded chunks and is configured for files up to 2 GiB, subject to Telegram account/API limits and the Cloudflare plan, container availability, and runtime limits. Video bytes are relayed through Cloudflare and consume network bandwidth; this is not direct browser-to-Telegram streaming and does not provide zero-bandwidth playback.

`/health` checks the Python service and MongoDB. Full Python features, including MTProto login, course/topic handling, and large-file streaming, are served through the container-backed Worker.

## Testing Checklist

Run the automated suite with `pip install -r requirements.txt pytest` and `PYTHONPATH=. pytest`. Tests cover configuration, signed access, upload metadata, API ranges, CMS behavior, and dashboard routes. Before production, also verify:

- Polling startup, `/login`, restart/session restoration, `/status`, upload authorization, `/broadcast`, `/delete`, and provider health checks.
- Webhook startup registration, valid/invalid secret headers, duplicate update delivery, file copy, original caption/filename/MIME/size/IDs, owner/admin command access, and recovery after a failed update.
- `GET`, `HEAD`, open-ended and suffix ranges, valid `206`, invalid `416`, seek/pause/resume/fullscreen, MIME and content length, cancellation/disconnect, and a large file that is streamed without full in-memory buffering.
- Permanent player and download links without exposing Telegram credentials; confirm owner bans and file deletion revoke access. Confirm temporary API links expire and revoked API keys stop working.
- Cloudflare Container startup and health checks, secret forwarding, MongoDB session restoration, polling continuity, Telegram login, byte-range playback, disconnect handling, and a representative large-file seek test. Verify stream bytes pass through Cloudflare and monitor container/runtime limits and bandwidth charges.
- Render/Koyeb environment configuration, HTTPS public URL, MongoDB connectivity, restart behavior, and persistent topic archive storage if enabled.

## Tests

Run `pip install -r requirements.txt pytest` and `pytest`. Offline tests cover range behavior, API authentication, signing, CMS hierarchy CRUD, moderator permissions, file-preserving deletion, user visibility, and dashboard pages. Live Telegram upload/seek/concurrency and MongoDB integration checks require real credentials and a configured private channel/database.