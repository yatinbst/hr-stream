const required = ["BOT_TOKEN", "WEBHOOK_URL", "WEBHOOK_SECRET"];
for (const name of required) {
  if (!process.env[name]) throw new Error(`${name} is required`);
}

const response = await fetch(`https://api.telegram.org/bot${process.env.BOT_TOKEN}/setWebhook`, {
  method: "POST",
  headers: { "content-type": "application/json" },
  body: JSON.stringify({
    url: process.env.WEBHOOK_URL,
    secret_token: process.env.WEBHOOK_SECRET,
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