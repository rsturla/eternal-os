import { open } from "node:fs/promises";
import type { Server } from "node:http";
import { isAbsolute } from "node:path";
import process from "node:process";
import { z } from "zod";
import { gitServer } from "./git-server.ts";
import { safeBranch, safeRepository } from "./git.ts";
import { installationToken, type GithubAppConfig } from "./github-app.ts";
import { githubService } from "./git-service.ts";
import { withInstallationToken } from "./git-handler.ts";

const adapterHost = "127.0.0.1";
const adapterPort = 8789;

const absolutePath = z.string().refine(isAbsolute);
const id = z
  .string()
  .regex(/^[1-9][0-9]*$/)
  .transform(Number)
  .pipe(z.int().positive());
const environment = z.object({
  GIT_DIR_PATH: absolutePath,
  GITHUB_REPOSITORY: z.string().refine(safeRepository),
  GIT_BRANCH: z.string().refine(safeBranch),
  REQUIRED_CHECKS: z.string(),
  GITHUB_CLIENT_ID: z.string().trim().min(1),
  GITHUB_INSTALLATION_ID: id,
  GITHUB_REPOSITORY_ID: id,
  GITHUB_PRIVATE_KEY_FILE: absolutePath,
  GIT_SECRET_FILE: absolutePath,
});
const checks = z.array(
  z.strictObject({
    name: z.string().trim().min(1),
    appId: z.int().positive().nullable(),
  }),
);

interface SignalHost {
  once(signal: "SIGTERM", listener: () => void | Promise<void>): void;
  off(signal: "SIGTERM", listener: () => void | Promise<void>): void;
}

export interface StartAdapterOptions {
  env?: NodeJS.ProcessEnv;
  readFile?: (path: string) => Promise<string>;
  loadToken?: (
    config: GithubAppConfig,
  ) => Promise<{ token: string; expiresAt: number }>;
  makeService?: typeof githubService;
  makeServer?: typeof gitServer;
  listen?: (server: Server) => Promise<void>;
  close?: (server: Server) => Promise<void>;
  report?: (message: string) => void;

  signals?: SignalHost;
}

export interface RunningAdapter {
  stop(): Promise<void>;
}

async function readCredential(path: string) {
  const file = await open(path, "r");
  try {
    const info = await file.stat();
    if (!info.isFile() || (info.mode & 0o077) !== 0)
      throw new Error("credential file must be private");
    return await file.readFile("utf8");
  } finally {
    await file.close();
  }
}

export function parseAdapterConfig(env: NodeJS.ProcessEnv) {
  try {
    const value = environment.parse(env);
    return {
      gitDir: value.GIT_DIR_PATH,
      repository: value.GITHUB_REPOSITORY,
      branch: value.GIT_BRANCH,
      requiredChecks: checks.parse(JSON.parse(value.REQUIRED_CHECKS)),
      clientId: value.GITHUB_CLIENT_ID,
      installationId: value.GITHUB_INSTALLATION_ID,
      repositoryId: value.GITHUB_REPOSITORY_ID,
      privateKeyFile: value.GITHUB_PRIVATE_KEY_FILE,
      secretFile: value.GIT_SECRET_FILE,
    };
  } catch {
    throw new Error("invalid adapter environment");
  }
}

async function listenOnLoopback(server: Server) {
  await new Promise<void>((resolve, reject) => {
    const onError = (error: Error) => reject(error);
    server.once("error", onError);
    server.listen(
      { host: adapterHost, port: adapterPort, exclusive: true },
      () => {
        server.off("error", onError);
        resolve();
      },
    );
  });
}

async function closeServer(server: Server) {
  server.closeIdleConnections?.();
  await new Promise<void>((resolve, reject) => {
    server.close((error) => {
      if (error) reject(error);
      else resolve();
    });
  });
}

export async function startAdapter({
  env = process.env,
  readFile: read = readCredential,
  loadToken = installationToken,
  makeService = githubService,
  makeServer = gitServer,
  listen = listenOnLoopback,
  close = closeServer,
  report = (message) => console.error(message),
  signals = process,
}: StartAdapterOptions = {}): Promise<RunningAdapter> {
  const config = parseAdapterConfig(env);
  if (!config.requiredChecks.length)
    report("REQUIRED_CHECKS is empty. No GitHub checks will be enforced.");
  const [privateKey, secretFileContents] = await Promise.all([
    read(config.privateKeyFile),
    read(config.secretFile),
  ]);
  const secret = secretFileContents.trim();
  if (privateKey.trim() === "" || !/^[0-9a-f]{64}$/.test(secret))
    throw new Error("invalid adapter credentials");

  const target = {
    gitDir: config.gitDir,
    branch: config.branch,
    repository: config.repository,
    requiredChecks: config.requiredChecks,
  };
  const githubAppConfig = {
    clientId: config.clientId,
    installationId: config.installationId,
    repositoryId: config.repositoryId,
    privateKey,
  };
  const handler = withInstallationToken(
    () => loadToken(githubAppConfig),
    (credential) => makeService(target, credential),
  );
  const server = makeServer(handler, secret);
  await listen(server);

  let stopping: Promise<void> | undefined;
  const stop = async () => {
    stopping ??= (async () => {
      signals.off("SIGTERM", stop);
      await close(server);
    })();
    return stopping;
  };
  signals.once("SIGTERM", stop);
  return { stop };
}

if (import.meta.main) {
  void startAdapter().catch(() => {
    console.error("adapter startup failed");
    process.exitCode = 1;
  });
}
