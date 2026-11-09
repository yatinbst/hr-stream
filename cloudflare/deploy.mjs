import { spawnSync } from "node:child_process";

for (const name of ["BOT_TOKEN"]) {
  if (!process.env[name]) throw new Error(`${name} must be configured as a Cloudflare Build secret`);
}

const webhookUrl = new URL(process.env.WEBHOOK_URL || "https://hr-stream.hrbot.workers.dev/telegram/webhook");
if (webhookUrl.protocol !== "https:" || webhookUrl.pathname !== "/telegram/webhook") {
  throw new Error("WEBHOOK_URL must be an HTTPS URL ending in /telegram/webhook");
}
process.env.WEBHOOK_URL = webhookUrl.href.replace(/\/$/, "");
const deployment = spawnSync("npx", ["--yes", "wrangler@4.159.0", "deploy"], { stdio: "inherit" });
if (deployment.error) throw new Error("Could not start Wrangler deployment");
if (deployment.status !== 0) process.exit(deployment.status ?? 1);

await import("./set-webhook.mjs");