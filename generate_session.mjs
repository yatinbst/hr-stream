import { TelegramClient } from "telegram";
import { StringSession } from "telegram/sessions/index.js";
import * as readline from "node:readline/promises";
import { stdin as input, stdout as output } from "node:process";
import fs from "node:fs";
import path from "node:path";

const envPath = path.resolve(process.cwd(), ".env");
let envContent = fs.existsSync(envPath) ? fs.readFileSync(envPath, "utf-8") : "";

function getEnvVal(key) {
  const match = envContent.match(new RegExp(`^${key}=(.*)$`, "m"));
  return match ? match[1].trim() : "";
}

const rl = readline.createInterface({ input, output });

console.log("\n==========================================");
console.log("   GramJS Session Generator for Cloudflare");
console.log("==========================================\n");

const apiIdStr = getEnvVal("API_ID") || (await rl.question("Enter API_ID: "));
const apiHash = getEnvVal("API_HASH") || (await rl.question("Enter API_HASH: "));
const botToken = getEnvVal("BOT_TOKEN") || (await rl.question("Enter BOT_TOKEN: "));

const apiId = Number(apiIdStr.trim());
if (!apiId || !apiHash.trim()) {
  console.error("Error: API_ID and API_HASH are required.");
  process.exit(1);
}

console.log(`\nConnecting to Telegram MTProto (API_ID: ${apiId})...`);

const client = new TelegramClient(new StringSession(""), apiId, apiHash.trim(), {
  connectionRetries: 5,
});

try {
  await client.start({
    botAuthToken: botToken.trim(),
  });

  const sessionString = client.session.save();

  console.log("\n==========================================");
  console.log("SUCCESS! Your GramJS Session String is:");
  console.log("==========================================");
  console.log(sessionString);
  console.log("==========================================\n");

  if (fs.existsSync(envPath)) {
    if (envContent.includes("GRAMJS_SESSION=")) {
      envContent = envContent.replace(/^GRAMJS_SESSION=.*$/m, `GRAMJS_SESSION=${sessionString}`);
    } else {
      envContent += `\nGRAMJS_SESSION=${sessionString}\n`;
    }
    fs.writeFileSync(envPath, envContent, "utf-8");
    console.log("-> Automatically updated GRAMJS_SESSION in your .env file!");
  }

  console.log("\nRun this command to upload secret to Cloudflare:");
  console.log(`npx wrangler secret put GRAMJS_SESSION\n`);
} catch (err) {
  console.error("Failed to generate session:", err);
} finally {
  await client.disconnect();
  rl.close();
  process.exit(0);
}
