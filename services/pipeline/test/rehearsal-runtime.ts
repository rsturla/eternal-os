import { readdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { generateKeyPairSync, randomBytes } from "node:crypto";
import { build } from "esbuild";
import {
  convertV4MiniflareOptions,
  Miniflare,
  type V4MiniflareOptions,
  type V4WorkerOptions,
} from "miniflare";
import { exportSPKI, generateKeyPair, SignJWT } from "jose";
import {
  recordKey,
  type Admission,
  type Proof,
  type Trust,
} from "../src/evidence.ts";
import { buildReplicas, type ArtifactBucket } from "../src/build-replicas.ts";
import type { WriterService } from "../src/one-change.ts";
import {
  channelWorker,
  channelClient,
  tickPublisher,
} from "./channel-runtime.ts";
import type Validator from "../src/validator.ts";

const scope = "test/eternal/main";

type ScheduledWorker = {
  scheduled(event: {
    scheduledTime: Date;
    cron: string;
  }): Promise<{ outcome: string }>;
};

type RehearsalWriter = WriterService & {
  initialize(): Promise<void>;
};

function bundle(
  entryPoint: string,
  external: string[] = ["cloudflare:workers"],
) {
  return build({
    entryPoints: [entryPoint],
    bundle: true,
    write: false,
    format: "esm",
    platform: "browser",
    external,
  });
}

export async function rehearsalRuntime(
  github: (request: Request) => Promise<Response>,
  target = {
    repository: "owner/repo",
    branch: "main",
    nodeId: "R_exact",
    policy: "a".repeat(64),
  },
) {
  const { policy } = target;
  const [writerBundle, validatorBundle, gitWorkerBundle] = await Promise.all([
    bundle("src/writer.ts"),
    bundle("src/validator.ts"),
    bundle("src/git-entry.ts", ["cloudflare:workers", "node:crypto"]),
  ]);

  const channel = await channelWorker();
  const review = await generateKeyPair("ES256");
  const verifier = await generateKeyPair("ES256");
  const trust: Trust = {
    SCOPE: scope,
    POLICY: policy,
    REVIEW_KEY: await exportSPKI(review.publicKey),
    VERIFIER_KEY: await exportSPKI(verifier.publicKey),
  };
  const { privateKey: githubPrivateKey } = generateKeyPairSync("rsa", {
    modulusLength: 2048,
    publicKeyEncoding: { type: "spki", format: "pem" },
    privateKeyEncoding: { type: "pkcs8", format: "pem" },
  });
  const gitSecret = randomBytes(32).toString("hex");

  let mf: Miniflare | undefined;
  try {
    const workers: V4WorkerOptions[] = [
      {
        name: "driver",
        r2Buckets: ["BUILDS", "BACKUP"],
        modules: true,
        compatibilityDate: "2026-06-01",
        serviceBindings: {
          WRITER: "writer",
          VALIDATOR: "validator",
          PUBLISHER: "publisher",
          READER: { name: "publisher", entrypoint: "ReleaseReader" },
        },
        script: `export default {async fetch(req,env){
        if(req.method==="GET")return env.READER.fetch(req);
        const [method,...args]=await req.json();
        if(method.startsWith("channel.")){try{return Response.json((await env.PUBLISHER[method.slice(8)](...args))??null)}catch(e){return new Response(e.message,{status:409})}}
        return Response.json((await (["stage","ready"].includes(method)?env.VALIDATOR:env.WRITER)[method](...args))??null);
      }}`,
      },
      channel.worker,
      {
        name: "writer",
        modules: true,
        script: writerBundle.outputFiles[0]!.text,
        compatibilityDate: "2026-06-01",
        durableObjects: {
          QUEUE: { className: "MergeQueue", useSQLite: true },
        },
        bindings: { ...trust, GIT_SECRET: gitSecret },
        serviceBindings: {
          VALIDATOR: "validator",
          GIT: "git",
        },
      },
      {
        name: "validator",
        modules: true,
        script: validatorBundle.outputFiles[0]!.text,
        compatibilityDate: "2026-06-01",
        durableObjects: {
          VALIDATIONS: { className: "Validation", useSQLite: true },
        },
        bindings: { ...trust },
        r2Buckets: ["PRIMARY", "MIRROR"],
      },
      {
        name: "git",
        modules: true,
        script: gitWorkerBundle.outputFiles[0]!.text,
        compatibilityDate: "2026-06-01",
        compatibilityFlags: ["nodejs_compat"],
        cronTriggers: ["* * * * *"],
        durableObjects: {
          CREDENTIAL: { className: "Credential", useSQLite: true },
        },
        bindings: {
          ...trust,
          GIT_SECRET: gitSecret,
          GITHUB_REPOSITORY: target.repository,
          GITHUB_BRANCH: target.branch,
          GITHUB_REPOSITORY_NODE_ID: target.nodeId,
          GITHUB_APP_CLIENT_ID: "Iv1.rehearsal",
          GITHUB_INSTALLATION_ID: "1",
          GITHUB_REPOSITORY_ID: "1",
          GITHUB_APP_PRIVATE_KEY: githubPrivateKey,
          REQUIRED_CHECKS: "[]",
        },
        outboundService: async (request: Request) => github(request),
      },
    ];
    const options: V4MiniflareOptions = { workers };
    mf = new Miniflare(convertV4MiniflareOptions(options));

    async function call<T>(method: string, ...args: unknown[]): Promise<T> {
      const response = await mf!.dispatchFetch("http://driver/", {
        method: "POST",
        body: JSON.stringify([method, ...args]),
      });
      if (!response.ok) throw new Error(await response.text());
      return (await response.json()) as T;
    }
    const writer: RehearsalWriter = {
      initialize: () => call("initialize"),
      status: () => call("status"),
      propose: (v, p) => call("propose", v, p),
      invalidate: (a) => call("invalidate", a),
      admit: (a) => call("admit", a),
    };
    const validator: Pick<Validator, "stage" | "ready"> = {
      stage: (a, p) => call("stage", a, p),
      ready: (a) => call("ready", a),
    };
    const gitWorker = (await mf.getWorker("git")) as unknown as ScheduledWorker;
    await gitWorker.scheduled({
      scheduledTime: new Date(),
      cron: "* * * * *",
    });

    async function signed(
      admission: Admission,
      issuer: string,
      key: CryptoKey,
    ) {
      return new SignJWT({ admission })
        .setProtectedHeader({ alg: "ES256" })
        .setIssuer(issuer)
        .setAudience(scope)
        .setIssuedAt()
        .setExpirationTime("5m")
        .sign(key);
    }

    const sign = async (admission: Admission): Promise<Proof> => ({
      review: await signed(admission, "review", review.privateKey),
      verification: await signed(admission, "verifier", verifier.privateKey),
    });

    async function record(commit: string): Promise<Proof> {
      const key = recordKey(trust, commit);
      const [primary, mirror] = await Promise.all([
        (await mf!.getR2Bucket("PRIMARY", "validator")).get(key),
        (await mf!.getR2Bucket("MIRROR", "validator")).get(key),
      ]);
      const primaryRecord = primary && (await primary.text());
      const mirrorRecord = mirror && (await mirror.text());
      if (!primaryRecord || primaryRecord !== mirrorRecord) {
        throw new Error("landing records do not match");
      }
      return JSON.parse(primaryRecord) as Proof;
    }

    async function artifactBucket(name: string): Promise<ArtifactBucket> {
      const bucket = await mf!.getR2Bucket(name, "driver");
      return {
        async create(path, body) {
          await bucket.put(path, body, { onlyIf: { etagDoesNotMatch: "*" } });
        },
        async read(path) {
          const object = await bucket.get(path);
          return object ? object.text() : null;
        },
      };
    }
    const replicas = buildReplicas(
      await artifactBucket("BUILDS"),
      await artifactBucket("BACKUP"),
    );
    let disposed = false;
    return {
      replicas,
      channel: channelClient(call),
      tick: () => tickPublisher(mf!),
      releaseKey: channel.publicKey,
      reader: {
        fetch: async (url: RequestInfo | URL, init?: RequestInit) => {
          const req = new Request(url, init);
          const res = await mf!.dispatchFetch(req.url, { redirect: "manual" });
          return new Response(await res.arrayBuffer(), { status: res.status });
        },
      },
      writer,
      validator,
      policy,
      sign,
      record,
      dispose: async () => {
        if (disposed) return;
        disposed = true;
        await mf?.dispose();
      },
    };
  } catch (error) {
    await mf?.dispose();
    throw error;
  }
}

export async function repositoryFiles(destination: string) {
  return Promise.all(
    (await readdir(destination, { recursive: true, withFileTypes: true }))
      .filter((f) => f.isFile())
      .map(async (f) => {
        const file = join(f.parentPath, f.name);
        return {
          path: file.slice(destination.length + 1),
          body: (await readFile(file)).toString("base64"),
        };
      }),
  );
}
