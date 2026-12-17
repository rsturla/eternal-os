import { test } from "node:test";
import assert from "node:assert/strict";
import { connect } from "node:net";
import { gitServer } from "../src/git-server.ts";

const secret = "a".repeat(64);
const maximumBytes = 16 * 1024;

async function listen(handler: (request: Request) => Promise<Response>) {
  const server = gitServer(handler, secret);
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
    server.off("error", reject);
  });
  const address = server.address();
  assert(address && typeof address === "object");
  return { server, origin: `http://127.0.0.1:${address.port}` };
}

function close(server: ReturnType<typeof gitServer>) {
  server.closeIdleConnections();
  return new Promise<void>((resolve, reject) => {
    server.close((error) => {
      if (error) reject(error);
      else resolve();
    });
  });
}

test("rejects a malformed server secret before listening", () => {
  assert.throws(() =>
    gitServer(async () => new Response(null), "a".repeat(63)),
  );
  assert.throws(() =>
    gitServer(async () => new Response(null), "A".repeat(64)),
  );
});

test("maps exact POST paths to the canonical origin", async (testContext) => {
  const requests: Request[] = [];
  const { server, origin } = await listen(async (request) => {
    requests.push(request);
    assert.equal(request.method, "POST");
    assert.equal(await request.text(), "{}");
    return Response.json({ path: new URL(request.url).pathname });
  });
  testContext.after(() => close(server));

  for (const path of ["/read", "/push", "/verify"]) {
    const response = await fetch(origin + path, {
      method: "POST",
      headers: { authorization: `Bearer ${secret}` },
      body: "{}",
    });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { path });
  }

  assert.deepEqual(
    requests.map((request) => new URL(request.url).href),
    [
      "https://git.internal/read",
      "https://git.internal/push",
      "https://git.internal/verify",
    ],
  );

  for (const path of ["/push?x=1", "/push/", "/health"]) {
    const response = await fetch(origin + path, {
      method: "POST",
      headers: { authorization: `Bearer ${secret}` },
      body: "{}",
    });
    assert.equal(response.status, 404);
    assert.equal(await response.text(), "");
  }
  assert.equal(requests.length, 3);
});

test("rejects non-POST requests without invoking the handler", async (testContext) => {
  let calls = 0;
  const { server, origin } = await listen(async () => {
    calls++;
    return new Response(null);
  });
  testContext.after(() => close(server));

  const response = await fetch(origin + "/push", {
    method: "GET",
    headers: { authorization: `Bearer ${secret}` },
  });
  assert.equal(response.status, 405);
  assert.equal(calls, 0);
});

test("authenticates before reading an incomplete request body", async (testContext) => {
  let calls = 0;
  const { server, origin } = await listen(async () => {
    calls++;
    return new Response(null);
  });
  testContext.after(() => close(server));
  const { port } = new URL(origin);

  await new Promise<void>((resolve, reject) => {
    const socket = connect(Number(port), "127.0.0.1");
    socket.on("error", reject);
    socket.on("data", (data) => {
      assert.match(data.toString("utf8"), /^HTTP\/1\.1 401 /);
      socket.destroy();
      resolve();
    });
    socket.write(
      "POST /push HTTP/1.1\r\n" +
        "Host: tunnel.example\r\n" +
        `Authorization: Bearer ${"b".repeat(64)}\r\n` +
        "Content-Length: 100\r\n" +
        "\r\n",
    );
  });
  assert.equal(calls, 0);
});

test("accepts 16 KiB and rejects one byte more without invoking the handler", async (testContext) => {
  let calls = 0;
  const { server, origin } = await listen(async () => {
    calls++;
    return new Response(null);
  });
  testContext.after(() => close(server));

  const accepted = await fetch(origin + "/push", {
    method: "POST",
    headers: { authorization: `Bearer ${secret}` },
    body: "x".repeat(maximumBytes),
  });
  assert.equal(accepted.status, 200);

  const rejected = await fetch(origin + "/push", {
    method: "POST",
    headers: { authorization: `Bearer ${secret}` },
    body: "x".repeat(maximumBytes + 1),
  });
  assert.equal(rejected.status, 413);
  assert.equal(await rejected.text(), "");
  const chunked = await fetch(origin + "/push", {
    method: "POST",
    headers: { authorization: `Bearer ${secret}` },
    body: new ReadableStream({
      start(controller) {
        controller.enqueue(new Uint8Array(maximumBytes + 1));
        controller.close();
      },
    }),
    duplex: "half",
  } as RequestInit);
  assert.equal(chunked.status, 413);
  assert.equal(chunked.headers.get("connection"), "close");
  assert.equal(calls, 1);
});

test("fails closed once and does not expose handler errors", async (testContext) => {
  let calls = 0;
  const { server, origin } = await listen(async () => {
    calls++;
    throw Error("secret failure detail");
  });
  testContext.after(() => close(server));

  const response = await fetch(origin + "/verify", {
    method: "POST",
    headers: { authorization: `Bearer ${secret}` },
    body: "{}",
  });
  assert.equal(response.status, 500);
  assert.equal(await response.text(), "");
  assert.equal(calls, 1);
});
