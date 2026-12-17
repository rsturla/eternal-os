import {
  createServer,
  type IncomingMessage,
  type Server,
  type ServerResponse,
} from "node:http";
import { timingSafeEqual } from "node:crypto";
import { Buffer } from "node:buffer";
import { gitOrigin } from "./git-contract.ts";

const maximumBytes = 16 * 1024;
const paths = new Set(["/read", "/push", "/verify"]);
const secretPattern = /^[0-9a-f]{64}$/;

export function gitServer(
  handler: (request: Request) => Promise<Response>,
  secret: string,
): Server {
  if (!secretPattern.test(secret)) {
    throw new Error("invalid git server secret");
  }

  const expectedAuthorization = Buffer.from(`Bearer ${secret}`);

  return createServer((request, response) => {
    void serve(request, response, expectedAuthorization, handler).catch(() => {
      if (response.headersSent) response.destroy();
      else {
        response.writeHead(500);
        response.end();
      }
    });
  });
}

async function serve(
  request: IncomingMessage,
  response: ServerResponse,
  expectedAuthorization: Buffer,
  handler: (request: Request) => Promise<Response>,
) {
  const authorization = request.headers.authorization;
  if (typeof authorization !== "string") return reject(response, 401);
  const providedAuthorization = Buffer.from(authorization);
  if (
    providedAuthorization.length !== expectedAuthorization.length ||
    !timingSafeEqual(providedAuthorization, expectedAuthorization)
  ) {
    return reject(response, 401);
  }
  if (request.method !== "POST") return reject(response, 405);
  const path = request.url;
  if (path === undefined || !paths.has(path)) return reject(response, 404);

  const contentLength = request.headers["content-length"];
  if (
    typeof contentLength === "string" &&
    (!/^\d+$/.test(contentLength) || Number(contentLength) > maximumBytes)
  ) {
    return reject(response, 413);
  }

  const chunks: Buffer[] = [];
  let received = 0;
  try {
    for await (const chunk of request.iterator({ destroyOnReturn: false })) {
      const part = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      received += part.byteLength;
      if (received > maximumBytes) return reject(response, 413);
      chunks.push(part);
    }
  } catch {
    return reject(response, 400);
  }

  const body = Buffer.concat(chunks, received);
  const reply = await handler(
    new Request(gitOrigin + path, { method: "POST", body }),
  );
  const output = Buffer.from(await reply.arrayBuffer());
  response.writeHead(reply.status, { "content-type": "application/json" });
  response.end(output);
}

function reject(response: ServerResponse, status: number) {
  response.writeHead(status, { connection: "close" });
  response.end();
}
