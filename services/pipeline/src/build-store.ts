import { createHash } from "node:crypto";
import {
  copyFile,
  lstat,
  mkdir,
  mkdtemp,
  open,
  readFile,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import { basename, isAbsolute, join } from "node:path";
import { z } from "zod";
import { digest, positiveInteger, sha } from "./evidence.ts";
import type { BuildResult, Change } from "./one-change.ts";

export interface BuildKey {
  repositoryId: string;
  branch: string;
  change: Change;
  fixture: string;
  tool: string;
}

const namespace = "release-v1";
const manifestName = "manifest.json";

const keySchema = z.strictObject({
  repositoryId: z.string().regex(/^[1-9][0-9]*$/),
  branch: z.string().min(1),
  change: z.strictObject({
    pr: positiveInteger,
    head: sha,
    parent: sha,
    policy: digest,
  }),
  fixture: sha,
  tool: digest,
});

const resultSchema = z.strictObject({
  root: digest,
  snapshot: digest,
  rpm: z.string().min(1).refine(isAbsolute),
});

const rpmNameSchema = z
  .string()
  .max(255)
  .regex(/^basesystem-[A-Za-z0-9._+~-]+[.]noarch[.]rpm$/);

export const manifestSchema = z.strictObject({
  version: z.literal(namespace),
  key: keySchema,
  root: digest,
  snapshot: digest,
  rpm: rpmNameSchema,
});

type Manifest = z.infer<typeof manifestSchema>;

function canonicalKeyJson(key: BuildKey) {
  return JSON.stringify({
    repositoryId: key.repositoryId,
    branch: key.branch,
    change: {
      pr: key.change.pr,
      head: key.change.head,
      parent: key.change.parent,
      policy: key.change.policy,
    },
    fixture: key.fixture,
    tool: key.tool,
  });
}

export function keyHash(key: BuildKey) {
  return createHash("sha256").update(canonicalKeyJson(key)).digest("hex");
}

export function rpmDigest(bytes: Buffer) {
  return createHash("sha256").update(bytes).digest("hex");
}

function errorCode(error: unknown) {
  if (typeof error !== "object" || error === null || !("code" in error))
    return undefined;
  return String(error.code);
}

function isMissing(error: unknown) {
  return errorCode(error) === "ENOENT";
}

function isRenameCollision(error: unknown) {
  const code = errorCode(error);
  return code === "EEXIST" || code === "ENOTEMPTY";
}

async function ownedDirectory(path: string) {
  const info = await lstat(path);
  if (!info.isDirectory()) throw new Error(`${path} is not a directory`);
  const uid = process.getuid?.();
  if (uid === undefined || info.uid !== uid)
    throw new Error(`${path} is not operator-owned`);
  if (info.mode & 0o077) throw new Error("build store must be private");
}

async function ensureStore(root: string) {
  await mkdir(root, { recursive: true, mode: 0o700 });
  await ownedDirectory(root);
  const storeRoot = join(root, namespace);
  await mkdir(storeRoot, { recursive: true, mode: 0o700 });
  await ownedDirectory(storeRoot);
  return storeRoot;
}

async function syncPath(path: string) {
  const handle = await open(path, "r");
  try {
    await handle.sync();
  } finally {
    await handle.close();
  }
}

function validateManifest(manifest: Manifest, key: BuildKey) {
  if (canonicalKeyJson(manifest.key) !== canonicalKeyJson(key))
    throw new Error("build manifest key conflict");
}

async function validateRpmFile(path: string, snapshot: string) {
  const info = await lstat(path);
  if (!info.isFile())
    throw new Error(`stored RPM is not a regular file: ${path}`);
  const bytes = await readFile(path);
  if (rpmDigest(bytes) !== snapshot) throw new Error("RPM digest mismatch");
}

async function readEntry(entry: string, key: BuildKey) {
  const entryInfo = await lstat(entry).catch((error: unknown) => {
    if (isMissing(error)) return null;
    throw error;
  });
  if (entryInfo === null) return null;
  if (!entryInfo.isDirectory())
    throw new Error("build entry is not a directory");

  const path = join(entry, manifestName);
  if (!(await lstat(path)).isFile()) throw new Error("invalid build manifest");
  const manifestText = await readFile(path, "utf8");
  const manifest = manifestSchema.parse(JSON.parse(manifestText));
  validateManifest(manifest, key);

  const rpm = join(entry, manifest.rpm);
  await validateRpmFile(rpm, manifest.snapshot);
  return { root: manifest.root, snapshot: manifest.snapshot, rpm };
}

function sameOutput(left: BuildResult, right: BuildResult) {
  return (
    left.root === right.root &&
    left.snapshot === right.snapshot &&
    basename(left.rpm) === basename(right.rpm)
  );
}

export function buildStore(dir: string) {
  if (!isAbsolute(dir))
    throw new Error("build store directory is not absolute");
  const root = dir;

  return {
    async load(key: BuildKey): Promise<BuildResult | null> {
      const parsedKey = keySchema.parse(key);
      const storeRoot = await ensureStore(root);
      return readEntry(join(storeRoot, keyHash(parsedKey)), parsedKey);
    },

    async save(key: BuildKey, result: BuildResult): Promise<BuildResult> {
      const parsedKey = keySchema.parse(key);
      const parsedResult = resultSchema.parse(result);
      const storeRoot = await ensureStore(root);
      const id = keyHash(parsedKey);
      const entry = join(storeRoot, id);

      const existing = await readEntry(entry, parsedKey);
      if (existing) {
        await validateRpmFile(parsedResult.rpm, parsedResult.snapshot);
        if (!sameOutput(existing, parsedResult))
          throw new Error("build output conflict");
        return existing;
      }

      const rpmName = rpmNameSchema.parse(basename(parsedResult.rpm));
      const temp = await mkdtemp(join(storeRoot, `.${id}.tmp-`));
      try {
        const rpm = join(temp, rpmName);
        const manifest: Manifest = {
          version: namespace,
          key: parsedKey,
          root: parsedResult.root,
          snapshot: parsedResult.snapshot,
          rpm: rpmName,
        };
        const manifestPath = join(temp, manifestName);

        await copyFile(parsedResult.rpm, rpm);
        await validateRpmFile(rpm, parsedResult.snapshot);
        await writeFile(manifestPath, JSON.stringify(manifest) + "\n", {
          mode: 0o600,
        });

        await syncPath(rpm);
        await syncPath(manifestPath);
        await syncPath(temp);
        try {
          await rename(temp, entry);
        } catch (error) {
          if (!isRenameCollision(error)) throw error;
          const winner = await readEntry(entry, parsedKey);
          if (winner === null) throw new Error("build entry disappeared");
          await validateRpmFile(parsedResult.rpm, parsedResult.snapshot);
          if (!sameOutput(winner, parsedResult))
            throw new Error("build output conflict");
          return winner;
        }

        await syncPath(storeRoot);
        return {
          root: parsedResult.root,
          snapshot: parsedResult.snapshot,
          rpm: join(entry, rpmName),
        };
      } finally {
        await rm(temp, { recursive: true, force: true });
      }
    },
  };
}
