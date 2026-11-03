# Telegram Cloud Storage and Streaming

FastAPI and Telethon store media in a private Telegram channel and serve byte-range playback from Telegram. MongoDB stores metadata and API-key records. No external object storage is used.

## Configuration

The only application environment variables are in `.env.example`:

- `API_ID`, `API_HASH`: Telegram application credentials from [my.telegram.org](https://my.telegram.org).
- `BOT_TOKEN`: bot token from BotFather.
- `ADMIN_ID`: numeric Telegram ID of the administrator.
- `MONGO_DB_URL`: MongoDB connection URI.
- `STORAGE_CHANNEL_ID`: integer channel ID; negative IDs are supported.

Copy `.env.example` to `.env` and fill in all six values. A blank local `.env` is included as a private template. The service fails at startup with the names of missing or malformed settings; it does not supply fake credentials. `.env` and Telethon session files are excluded from Git.

## First-Time Setup

1. Create a Telegram bot and a private channel. Add both the bot and the Telegram user account used for MTProto as channel administrators. The bot posts incoming uploads; the user session reads and streams stored messages and performs admin file deletion.
2. Install Python 3.11+ and dependencies, then fill in `.env`:

   ```sh
   python -m venv .venv
   . .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Run `python -m app.auth_setup login` in a secure interactive terminal. On first authorization, Telethon prompts for the phone number, OTP, and (if enabled) 2FA password. It stores the user session in `~/.hr-stream/user.session` with private directory/file permissions. Do not copy it into the repository or expose it to the frontend. Re-running setup reuses an authorized session; normal service restarts do not request an OTP. To log out from a stopped service, run `python -m app.auth_setup logout`.
4. Start the service with `uvicorn app.main:app --host 0.0.0.0 --port 8000`. Configure a persistent volume for `~/.hr-stream` on hosted deployments or the user session must be authorized again after the volume is lost.
5. Open the bot and send `/start`, then send files. Commands include `/upload`, `/mystorage`, `/search`, `/delete`, `/stats`, and `/cancel`. The configured admin can use `/login` to get secure terminal instructions and `/logout` to revoke the active MTProto user session. Phone, OTP, and 2FA prompts are never collected in bot chat.

The bot needs permission to post in the private storage channel, and the user account needs permission to read and delete stored messages. Uploads reuse Telegram's existing media reference to copy the file from the incoming message into the storage channel server-side; the server does not download and upload a second copy. The application accepts media up to 2 GiB when Telegram permits it. Telegram's current account/API restrictions still apply; the service does not bypass them or promise unlimited storage, bandwidth, or concurrency.

## Admin And Playback

The dashboard is served at `/admin`. In a private chat with the bot, the configured administrator sends `/admin_token`; the bot returns a token derived internally from `BOT_TOKEN` and `ADMIN_ID`. This avoids another environment variable. Enter that token in the dashboard. Do not share it. The admin token is never logged or stored in `.env`.

Course administration is available at `/admin/courses`; public published/free catalog browsing is at `/learn`. The manager supports course publishing/visibility, subject and chapter editing, drag ordering, existing Telegram-file linking, thumbnail selection, video/PDF preview, and safe hierarchy deletion. Deleting a course, subject, chapter, or content link preserves Telegram files by default; a separate confirmation is required to remove unreferenced Telegram messages. In the storage dashboard, the administrator can explicitly allow or revoke Telegram upload access per user; this does not grant admin permissions. `/api/v1/cms/*` provides CRUD, ordering, role administration, user controls, usage/history, activity, and overview APIs. The configured administrator is the super admin; moderators receive hashed, revocable tokens and a fixed role permission set. Sensitive administrator changes and denied permission attempts are audited.

In Telegram, `/courses` opens the published course catalog and `/continue` lists recent learning progress. Admin commands include `/course_new`, `/course_publish COURSE_ID`, and `/subject_new COURSE_ID Name`. Add chapters and link course content from the web course manager at `/admin/courses`.

## Topic Archive

The bot processes pending group or channel history when an administrator runs `/update` in that chat. A text-only message starts a topic; supported videos, PDFs, and other documents are attached to the current topic, with captions and Telegram message IDs saved. Media before the first topic is stored under `Untitled / General`. Each chat has an independent cursor, and processed message IDs prevent duplicate items on later updates. The Telethon `NewMessage` handler receives both group messages and channel posts; `/update` responses are posted as new messages so they work in broadcast channels too.

Add the bot as an administrator in each group or channel so it can read chat history. In channels, Telegram must expose the posting administrator's identity for the admin check; channel posts sent as the channel itself cannot be verified as an individual admin. The SQLite database defaults to `~/.hr-stream/topic_archive.sqlite3`; set `TOPIC_ARCHIVE_PATH` to a persistent location when the host filesystem is ephemeral. Media records store Bot API-compatible `file_id` values.

Set **Public playback URL** in the dashboard to the deployed HTTPS origin. After each successful upload, the bot replies with an owner-scoped signed stream URL that expires after one hour. The default `http://localhost:8000` is for local testing only.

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

In `/admin`, use **Play** on any stored video to open the built-in player. It uses HTML5 controls for pause and byte-range seeking, offers playback speeds from 0.75× to 2×, and clears the signed stream URL when the dialog closes.

## Deployment

- Docker: build with `docker build -t hr-stream .`; provide the six variables as runtime secrets, never bake them into the image. The container runs as a non-root user; mount persistent storage at `/home/app/.hr-stream`.
- Render: `render.yaml` declares the six variables and a session disk. Set their values in the Render dashboard and provision MongoDB separately.
- Koyeb: `koyeb.yaml` deploys the existing Dockerfile on port `8000`; no buildpack is needed. Create Koyeb secrets named `api-id`, `api-hash`, `bot-token`, `admin-id`, `mongo-db-url`, `storage-channel-id`, and `telegram-user-session`. The manifest maps these secrets to the required environment variables; provision MongoDB separately. To create the session secret, run `python -m app.auth_setup login` locally, then `python -m app.auth_setup export` and enter its output as the `telegram-user-session` secret. Never commit or log session or credential values.
- VPS: keep `~/.hr-stream` on persistent storage, run behind HTTPS, and supervise `uvicorn app.main:app --host 0.0.0.0 --port 8000`.

All non-secret tuning values (stream chunk size, concurrent streams, request limits, cache lifetime, upload cap, and signed-link TTL) use internal defaults in `app/config.py`; no additional environment settings are required. Rate limiting is process-local, so use one API process unless a shared limiter is added.

## Tests

Run `pip install -r requirements.txt pytest` and `pytest`. Offline tests cover range behavior, API authentication, signing, CMS hierarchy CRUD, moderator permissions, file-preserving deletion, user visibility, and dashboard pages. Live Telegram upload/seek/concurrency and MongoDB integration checks require real credentials and a configured private channel/database.