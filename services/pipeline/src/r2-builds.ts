import { createHash } from "node:crypto";
import { AwsClient } from "aws4fetch";
import { z } from "zod";
import {
  buildReplicas,
  maxObjectBytes,
  type ArtifactBucket,
} from "./build-replicas.ts";
import { requireState } from "./evidence.ts";

const bucketName = z.string().regex(/^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/);
const config = z.object({
  CLOUDFLARE_ACCOUNT_ID: z.string().regex(/^[a-f0-9]{32}$/),
  PREVIEW_R2_PRIMARY: bucketName,
  PREVIEW_R2_MIRROR: bucketName,
  PREVIEW_R2_ACCESS_KEY_ID: z.string().regex(/^\S+$/),
  PREVIEW_R2_SECRET_ACCESS_KEY: z.string().regex(/^\S+$/),
});

export function r2Builds(
  env: NodeJS.ProcessEnv,
  request: typeof fetch = fetch,
) {
  const settings = config.safeParse(env);
  requireState(settings.success, "invalid preview R2 configuration");
  const {
    CLOUDFLARE_ACCOUNT_ID: account,
    PREVIEW_R2_PRIMARY: primary,
    PREVIEW_R2_MIRROR: mirror,
    PREVIEW_R2_ACCESS_KEY_ID: accessKeyId,
    PREVIEW_R2_SECRET_ACCESS_KEY: secretAccessKey,
  } = settings.data;
  requireState(primary !== mirror, "distinct build buckets required");
  const client = new AwsClient({
    accessKeyId,
    secretAccessKey,
    service: "s3",
    region: "auto",
  });
  function bucket(name: string): ArtifactBucket {
    const origin =
      "https://" + account + ".r2.cloudflarestorage.com/" + name + "/";
    async function send(path: string, body?: string) {
      const signed = await client.sign(origin + path, {
        ...(body === undefined
          ? { method: "GET", headers: { "Accept-Encoding": "identity" } }
          : {
              method: "PUT",
              headers: {
                "If-None-Match": "*",
                "x-amz-content-sha256": createHash("sha256")
                  .update(body)
                  .digest("hex"),
              },
              body,
            }),
        redirect: "manual",
        signal: AbortSignal.timeout(10000),
      });
      return request(signed);
    }
    return {
      async create(path, body) {
        const reply = await send(path, body);
        await reply.body?.cancel();
        requireState(
          reply.status === 200 || reply.status === 412,
          "R2 preview write failed",
        );
      },
      async read(path) {
        const reply = await send(path);
        if (reply.status !== 200) await reply.body?.cancel();
        if (reply.status === 404) return null;
        requireState(reply.status === 200, "R2 preview read failed");
        const size = Number(reply.headers.get("content-length"));
        requireState(
          size > 0 &&
            size <= maxObjectBytes &&
            !reply.headers.has("content-encoding"),
          "invalid R2 preview size",
        );
        const body = await reply.text();
        requireState(Buffer.byteLength(body) === size, "incomplete R2 preview");
        return body;
      },
    };
  }
  return buildReplicas(bucket(primary), bucket(mirror));
}
