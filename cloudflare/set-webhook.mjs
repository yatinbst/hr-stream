import { createHmac } from "node:crypto";

const required = ["BOT_TOKEN"];
for (const name of required) {
  if (!process.env[name]) throw new Error(`${name} is required`);
}

const webhookUrl = new URL(process.env.WEBHOOK_URL || "https://hr-stream.hrbot.workers.dev/telegram/webhook");
if (webhookUrl.protocol !== "https:" || webhookUrl.pathname !== "/telegram/webhook") {
  throw new Error("WEBHOOK_URL must be an HTTPS URL ending in /telegram/webhook");
}
const webhookUrlValue = webhookUrl.href.replace(/\/$/, "");
const webhookSecret = createHmac("sha256", process.env.BOT_TOKEN).update("hr-stream-webhook-v1").digest("hex");

const response = await fetch(`https://api.telegram.org/bot${process.env.BOT_TOKEN}/setWebhook`, {
  method: "POST",
  headers: { "content-type": "application/json" },
  body: JSON.stringify({
    url: webhookUrlValue,
    secret_token: webhookSecret,
    allowed_updates: ["message"],
  }),
});

let result;
try {
  result = await response.json();
} catch {
  throw new Error("Telegram returned an invalid response");
}
if (!response.ok || !result.ok) throw new Error("Telegram rejected webhook registration");
console.log("Telegram webhook registered.");