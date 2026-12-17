import { build } from "esbuild";
import { exportPKCS8, exportSPKI, generateKeyPair } from "jose";
import type { V4WorkerOptions } from "miniflare";
import type { Pointer, Repository } from "../src/channel.ts";

export async function channelWorker() {
  const keys = await generateKeyPair("ES256", { extractable: true });
  const publicKey = await exportSPKI(keys.publicKey);
  const bundle = await build({
    entryPoints: ["src/publisher.ts"],
    bundle: true,
    write: false,
    format: "esm",
    platform: "browser",
    external: ["cloudflare:workers"],
  });
  const worker: V4WorkerOptions = {
    name: "publisher",
    cronTriggers: ["* * * * *"],
    modules: true,
    compatibilityDate: "2026-06-01",
    script: bundle.outputFiles[0]!.text,
    bindings: {
      CHANNEL: "test",
      RELEASE_KEY: await exportPKCS8(keys.privateKey),
      RELEASE_PUBLIC_KEY: publicKey,
    },
    durableObjects: {
      CHANNELS: { className: "ReleaseChannel", useSQLite: true },
    },
    r2Buckets: { PRIMARY: "releases", MIRROR: "releases-mirror" },
    serviceBindings: { GATE: { name: "writer", entrypoint: "ReleaseGate" } },
  };
  return { worker, publicKey };
}

export function channelClient(
  call: <T>(method: string, ...args: unknown[]) => Promise<T>,
) {
  return {
    status: () =>
      call<{
        generation: number;
        pending: Pointer | null;
        current: string | null;
      }>("channel.status"),
    stage: (attempt: number, snapshot: string, files: Repository) =>
      call<void>("channel.stage", attempt, snapshot, files),
    reconcile: () => call<void>("channel.reconcile"),
    begin: (expected: number, attempt: number, files: Repository) =>
      call<string>("channel.begin", expected, attempt, files),
    resume: (id: string) => call<string>("channel.resume", id),
    cancel: (id: string) => call<void>("channel.cancel", id),
    rollback: (expected: number, target: number) =>
      call<string>("channel.rollback", expected, target),
  };
}

export async function tickPublisher(mf: import("miniflare").Miniflare) {
  const worker = (await mf.getWorker("publisher")) as unknown as {
    scheduled(event: {
      scheduledTime: Date;
      cron: string;
    }): Promise<{ outcome: string }>;
  };
  const result = await worker.scheduled({
    scheduledTime: new Date(),
    cron: "* * * * *",
  });
  if (result.outcome !== "ok") throw new Error("publisher cron failed");
}
