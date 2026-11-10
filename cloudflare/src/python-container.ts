import { DurableObject } from "cloudflare:workers";

export interface PythonContainerEnv {
  API_ID?: string;
  API_HASH?: string;
  BOT_TOKEN?: string;
  DATABASE_URL?: string;
  DB_NAME?: string;
  ENCRYPTION_KEY?: string;
  OWNER_ID?: string;
  ADMIN_IDS?: string;
  STORAGE_CHANNEL_ID?: string;
  BASE_URL?: string;
  DEPLOYMENT_MODE?: string;
  CONTAINER_CONFIG_VERSION?: string;
  PYTHON_CONTAINER: PythonContainerNamespace;
}

interface PythonContainerStub {
  fetch(request: Request): Promise<Response>;
}

interface PythonContainerNamespace {
  getByName(name: string): PythonContainerStub;
}

const PORT = 8000;
const INACTIVITY_TIMEOUT_MS = 10 * 60 * 1000;
const READINESS_ATTEMPTS = 100;
const READINESS_INTERVAL_MS = 200;

function containerEnvironment(env: PythonContainerEnv): Record<string, string> {
  const required: Array<[string, string | undefined]> = [
    ["API_ID", env.API_ID],
    ["API_HASH", env.API_HASH],
    ["BOT_TOKEN", env.BOT_TOKEN],
    ["DATABASE_URL", env.DATABASE_URL],
    ["ENCRYPTION_KEY", env.ENCRYPTION_KEY],
    ["OWNER_ID or ADMIN_IDS", env.ADMIN_IDS || env.OWNER_ID],
    ["STORAGE_CHANNEL_ID", env.STORAGE_CHANNEL_ID],
    ["BASE_URL", env.BASE_URL],
  ];
  const missing = required.filter(([, value]) => !value?.trim()).map(([name]) => name);
  if (missing.length) {
    throw new Error(`Missing Cloudflare Worker configuration: ${missing.join(", ")}`);
  }

  const baseUrl = env.BASE_URL!.replace(/\/+$/, "");
  return {
    API_ID: env.API_ID!,
    API_HASH: env.API_HASH!,
    BOT_TOKEN: env.BOT_TOKEN!,
    DATABASE_URL: env.DATABASE_URL!,
    DB_NAME: env.DB_NAME || "telegram_cloud",
    ENCRYPTION_KEY: env.ENCRYPTION_KEY!,
    ADMIN_IDS: env.ADMIN_IDS || env.OWNER_ID!,
    STORAGE_CHANNEL_ID: env.STORAGE_CHANNEL_ID!,
    BASE_URL: baseUrl,
    DEPLOYMENT_MODE: env.DEPLOYMENT_MODE || "polling",
    WEBHOOK_URL: `${baseUrl}/telegram/webhook`,
    PORT: String(PORT),
  };
}

export class PythonContainer extends DurableObject<PythonContainerEnv> {
  private starting: Promise<void> | undefined;

  async fetch(request: Request): Promise<Response> {
    try {
      await this.startAndWaitForPort();
    } catch (error) {
      console.error("Python container unavailable", error instanceof Error ? error.message : "unknown error");
      return Response.json({ status: "unavailable", error: "Python service did not become ready" }, { status: 503 });
    }

    const url = new URL(request.url);
    url.protocol = "http:";
    url.host = "container";
    const forwarded = new Request(url, request);
    forwarded.headers.delete("host");
    return this.ctx.container!.getTcpPort(PORT).fetch(forwarded);
  }

  private async startAndWaitForPort(): Promise<void> {
    this.starting ??= this.startAndWaitForPortOnce().finally(() => {
      this.starting = undefined;
    });
    await this.starting;
  }

  private async startAndWaitForPortOnce(): Promise<void> {
    const container = this.ctx.container;
    if (!container) throw new Error("Python container binding is unavailable");

    await container.setInactivityTimeout(INACTIVITY_TIMEOUT_MS);
    const configVersion = this.env.CONTAINER_CONFIG_VERSION || "1";
    const storedVersion = await this.ctx.storage.get<string>("container-config-version");
    if (container.running && storedVersion !== configVersion) {
      await container.stop();
    }

    if (!container.running) {
      container.start({
        image: container.images.base,
        instance: "standard-1",
        enableInternet: true,
        env: containerEnvironment(this.env),
      });
    }

    const port = container.getTcpPort(PORT);
    let lastError: unknown;
    for (let attempt = 0; attempt < READINESS_ATTEMPTS; attempt += 1) {
      try {
        const response = await port.fetch("http://container/health", {
          signal: AbortSignal.timeout(1000),
        });
        await response.body?.cancel();
        if (!response.ok) throw new Error(`Python health endpoint returned ${response.status}`);
        await this.ctx.storage.put("container-config-version", configVersion);
        return;
      } catch (error) {
        lastError = error;
        await new Promise((resolve) => setTimeout(resolve, READINESS_INTERVAL_MS));
      }
    }
    throw new Error("Python container did not become ready", { cause: lastError });
  }
}
