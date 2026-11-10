import { spawnSync } from "node:child_process";

const result = spawnSync("npx", ["--yes", "wrangler@4.159.0", "deploy"], { stdio: "inherit" });
if (result.error) throw new Error("Could not start Wrangler");
if (result.status !== 0) process.exit(result.status ?? 1);