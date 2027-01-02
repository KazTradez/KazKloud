import assert from "node:assert/strict";
import {
  createServer,
  type IncomingMessage,
  type ServerResponse,
} from "node:http";
import { once } from "node:events";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { CloudroomClient, CloudroomConnectionError, CloudroomError, UPLOAD_PART } from "./client.ts";
import * as clientSdk from "./client.ts";

test("the SDK advertises only reviewed patched Node LTS lines", () => {
  const manifest = JSON.parse(readFileSync(new URL("./package.json", import.meta.url), "utf8"));
  assert.equal(manifest.engines.node, ">=22.24.0 <23 || >=24.24.0 <25");
});

async function fixture(
  handler: (
    req: IncomingMessage,
    res: ServerResponse,
    body: Record<string, unknown>,
  ) => void | Promise<void>,
  timeoutMs = 5000,
) {
  const requests: string[] = [];
  const server = createServer(async (req, res) => {
    requests.push(`${req.method} ${req.url}`);
    assert.equal(req.headers.authorization, "Bearer test-token");
    let input = "";
    for await (const chunk of req) input += chunk;
    await handler(req, res, input ? JSON.parse(input) : {});
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert(address && typeof address !== "string");
  const url = `http://127.0.0.1:${address.port}`;
  return {
    client: new CloudroomClient({ url, token: "test-token", timeoutMs }),
    url,
    requests,
    async close() {
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}

function sendJson(res: ServerResponse, value: unknown, status = 200) {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(value));
}

test("routes Cursor account operations and rejects off-domain login links", async (t) => {
  let url = "https://cursor.com/loginDeepControl?challenge=fixture";
  const bodies: Record<string, unknown>[] = [];
  const service = await fixture((req, res, body) => {
    bodies.push(body);
    sendJson(res, { state: "waiting", email: null, plan: null, message: null, login_id: "login", verification_url: url, user_code: null }, req.method === "POST" ? 202 : 200);
  });
  t.after(() => service.close());
  assert.equal((await service.client.cursorAuth()).verification_url, url);
  await service.client.cursorAuth("login", "login");
  await service.client.cursorAuth("cancel", "login");
  await service.client.cursorAuth("key", "key", "synthetic-key");
  assert.deepEqual(bodies, [{}, { request_id: "login" }, { request_id: "login" }, { request_id: "key", api_key: "synthetic-key" }]);
  assert.deepEqual(service.requests, ["GET /v1/accounts/cursor", "POST /v1/accounts/cursor/login", "POST /v1/accounts/cursor/cancel", "POST /v1/accounts/cursor/key"]);
  for (url of ["https://cursor.com.evil.invalid/loginDeepControl?challenge=fixture", "https://user:pass@cursor.com/loginDeepControl", "https://cursor.com/other", "http://cursor.com/loginDeepControl"]) {
    await assert.rejects(service.client.cursorAuth(), /Unexpected Cursor sign-in URL/);
  }
});

test("reports allowlisted rejections, keeps temporary conflicts retryable, and shows unknown core errors", async (t) => {
  let body: unknown;
  const service = await fixture((_req, res) => sendJson(res, body, 409));
  t.after(() => service.close());
  for (const [value, code, retryable] of [
    [{ code: "invalid_reasoning_effort", error: "SECRET-CANARY" }, "invalid_reasoning_effort", false],
    [{ error: "invalid reasoning effort" }, "invalid_reasoning_effort", false],
    [{ code: "invalid_model" }, "invalid_model", false],
    [{ code: "invalid_provider" }, "invalid_provider", false],
    [{ code: "request_conflict" }, "request_conflict", false],
    [{ code: "storage_blocked" }, "storage_blocked", true],
    [{ error: "storage unsafe; new execution is blocked" }, "storage_blocked", true],
    [{ code: "service_stopping" }, "service_stopping", true],
    [{ code: "model_catalog_unavailable" }, "model_catalog_unavailable", true],
    [{ code: "SECRET-CANARY", error: "SECRET-CANARY" }, null, true],
    [{ code: "constructor", error: "SECRET-CANARY" }, null, true],
    [{ code: "invalid_model", padding: "SECRET-CANARY".repeat(1000) }, null, true],
  ] as const) {
    body = value;
    await assert.rejects(service.client.start("rejected", "codex", { reasoning: "max" }), (error: unknown) => {
      assert(error instanceof CloudroomError);
      assert.equal(error.status, 409);
      assert.equal(error.code, code);
      assert.equal(error.retryable, retryable);
      // Allowlisted codes keep their friendly text; unknown rejections show the core's own error (ADR 0123).
      const shown = code === null && typeof (value as { error?: unknown }).error === "string";
      assert.equal(error.message.includes("SECRET-CANARY"), shown);
      return true;
    });
  }
  assert.equal(service.requests.length, 12);
});

test("attachment failures distinguish permissions and size without disclosing server details or retrying", async (t) => {
  let code = "";
  const service = await fixture((req, res) => {
    assert(req.url?.startsWith("/v1/sessions/s1/attachments?"));
    sendJson(res, { code, error: "EACCES /private/SECRET-CANARY test-token" }, 409);
  });
  t.after(() => service.close());
  for (const [rejection, message] of [
    ["attachment_permission_denied", "Cloud folder permission denied"],
    ["attachment_too_large", "The attachment exceeds the Cloud size limit (10 MiB per image, 25 MiB per file)."],
    ["invalid_attachment", "The attachment could not be stored on Cloud."],
  ]) {
    code = rejection;
    const bytes = new TextEncoder().encode("{}");
    const body = new ReadableStream<Uint8Array>({ start(controller) { controller.enqueue(bytes); controller.close(); } });
    await assert.rejects(service.client.attach("s1", "upload", "image.png", "image", { body, length: bytes.length }), (error: unknown) => {
      assert(error instanceof CloudroomError);
      assert.equal(error.status, 409);
      assert.equal(error.code, rejection);
      assert.equal(error.message, message);
      assert.equal(error.retryable, false);
      return true;
    });
  }
  assert.equal(service.requests.length, 3);
});

function event(sequence: number, data: unknown = {}, session_id = "s1") {
  return { sequence, session_id, kind: "native", data };
}

function frame(sequence: number, data: unknown = {}) {
  return `id: ${sequence}\r\nevent: record\r\ndata: ${JSON.stringify(event(sequence, data))}\r\n\r\n`;
}

function snapshot(last_sequence: number) {
  return {
    session: {
      session_id: "s1",
      harness: "codex",
      state: "idle",
      native_id: "native-1",
      current_request: null,
      last_sequence,
      queue: [],
      receipts: {},
    },
  };
}

test("requires secure explicit connection settings", () => {
  for (const url of [
    "http://example.com",
    "https://user:password@example.com",
    "https://example.com?token=secret",
    "https://example.com#secret",
    "file:///tmp/core",
  ]) {
    assert.throws(
      () => new CloudroomClient({ url, token: "test-token" }),
      CloudroomError,
    );
  }
  for (const token of ["", "   ", "secret\nheader", "test-token\t", " test-token", "test-token ", "test\u0000token", "test\u007ftoken", "tést-token"]) {
    assert.throws(
      () => new CloudroomClient({ url: "https://example.com", token }),
      CloudroomError,
    );
  }
  const client = new CloudroomClient({
    url: "https://example.com",
    token: "never-serialize-this",
  });
  assert.equal(JSON.stringify(client), "{}");
});

test("keeps the gate token in a cookie for commands and SSE, never in URLs or errors", async (t) => {
  const gateToken = "gate-fixture-secret";
  const service = await fixture((req, res, body) => {
    assert.equal(req.headers.cookie, `_port_auth=${gateToken}`);
    assert.ok(!req.url!.includes(gateToken));
    if (req.url === "/v1/ready") return sendJson(res, { ready: true });
    if (req.url === "/v1/sessions") return sendJson(res, { session_id: "s1", receipt: { request_id: body.request_id, command: "start", state: "accepted", input: {} }, saving: {} }, 202);
    res.writeHead(200, { "Content-Type": "text/event-stream" }); res.end(frame(1));
  });
  t.after(() => service.close());
  const client = new CloudroomClient({ url: service.url, token: "test-token", gateToken });
  assert.deepEqual(await client.ready(), { ready: true });
  await client.start("gate-start");
  const records = [];
  for await (const record of client.stream("s1", { signal: AbortSignal.timeout(1000) })) records.push(record);
  assert.equal(records.length, 1);
  assert.equal(JSON.stringify(client), "{}");
  for (const invalid of ["", "token;other=secret", "secret\r\nInjected: yes", "a".repeat(4097)]) assert.throws(() => new CloudroomClient({ url: service.url, token: "test-token", gateToken: invalid }), CloudroomError);
});

test("rejects each authentication layer independently and replays through the gate after reconnect", async (t) => {
  const gateToken = "gate-secret";
  const paths: string[] = [];
  const server = createServer((req, res) => {
    paths.push(req.url!);
    if (req.headers.cookie !== `_port_auth=${gateToken}`) return sendJson(res, { error: gateToken }, 403);
    if (req.headers.authorization !== "Bearer test-token") return sendJson(res, { error: "test-token" }, 401);
    if (req.url === "/v1/ready") return sendJson(res, { ready: true });
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(req.url?.endsWith("after=0") ? frame(9) : frame(18));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
  });
  const address = server.address();
  assert(address && typeof address !== "string");
  const url = `http://127.0.0.1:${address.port}`;
  for (const [token, gate, status] of [["test-token", undefined, 403], ["test-token", "wrong-gate", 403], ["wrong-core", gateToken, 401]] as const) {
    const client = new CloudroomClient({ url, token, gateToken: gate });
    const rejected = (error: unknown) => error instanceof CloudroomError && error.status === status && error.message === `Cloudroom authentication failed (HTTP ${status})`;
    await assert.rejects(client.ready(), rejected);
    await assert.rejects(client.start("rejected"), rejected);
    await assert.rejects(async () => {
      for await (const _ of client.stream("s1", { signal: AbortSignal.timeout(1000) })) assert.fail("unauthorized stream");
    }, rejected);
  }
  const before = paths.length;
  assert.throws(() => new CloudroomClient({ url, token: "", gateToken }), CloudroomError);
  assert.equal(paths.length, before);
  const client = new CloudroomClient({ url, token: "test-token", gateToken });
  const seen: number[] = [];
  for (const after of [0, 9]) {
    for await (const record of client.stream("s1", { after, signal: AbortSignal.timeout(1000) })) seen.push(record.sequence);
  }
  assert.deepEqual(seen, [9, 18]);
  assert.deepEqual(paths.slice(-2), ["/v1/sessions/s1/stream?after=0", "/v1/sessions/s1/stream?after=9"]);
});

test("never forwards either credential to a redirect destination", async (t) => {
  let redirected = false;
  const destination = await fixture(() => { redirected = true; });
  const service = await fixture((_req, res) => { res.writeHead(307, { Location: destination.url }); res.end(); });
  t.after(() => Promise.all([service.close(), destination.close()]));
  const client = new CloudroomClient({ url: service.url, token: "test-token", gateToken: "gate-secret" });
  await assert.rejects(client.ready(), /unreachable/);
  await assert.rejects(client.start("redirected"), /unreachable/);
  await assert.rejects(async () => {
    for await (const _ of client.stream("s1", { signal: AbortSignal.timeout(1000) })) assert.fail("redirected stream");
  }, /unreachable/);
  assert.equal(redirected, false);
  assert.deepEqual(destination.requests, []);
});

test("routes commands, preserves caller request IDs, and never treats acceptance as completion", async (t) => {
  const prompts: unknown[] = [];
  const service = await fixture((req, res, body) => {
    if (req.url?.endsWith("/prompts")) prompts.push(body);
    const command =
      req.url === "/v1/sessions"
        ? "start"
        : req.url?.endsWith("/prompts")
          ? "prompt"
          : req.url?.split("/").at(-1);
    sendJson(
      res,
      {
        session_id: "s1",
        receipt: {
          request_id: body.request_id,
          command,
          input: body,
          state: "accepted",
        },
        saving: "pending",
      },
      202,
    );
  });
  t.after(() => service.close());
  const accepted = await service.client.start("create_1", "pi", { provider: "openai-codex", model: "gpt-6-astra" });
  assert.deepEqual(accepted.receipt.input, { request_id: "create_1", harness: "pi", provider: "openai-codex", model: "gpt-6-astra" });
  assert.equal(accepted.receipt.state, "accepted");
  assert.equal(accepted.saving, "pending");
  await service.client.prompt("s1", "message_1", "hello");
  await service.client.prompt("s1", "message_1", "hello");
  await service.client.prompt("s1", "level", "next", "high");
  await service.client.interrupt("s1", "stop_1", "message_1");
  await service.client.close("s1", "close_1");
  assert.deepEqual(prompts[0], { request_id: "message_1", text: "hello" });
  assert.deepEqual(prompts.at(-1), { request_id: "level", text: "next", reasoning: "high" });
  assert.deepEqual(service.requests, [
    "POST /v1/sessions",
    "POST /v1/sessions/s1/prompts",
    "POST /v1/sessions/s1/prompts",
    "POST /v1/sessions/s1/prompts",
    "POST /v1/sessions/s1/interrupt",
    "POST /v1/sessions/s1/close",
  ]);
});

test("posts edit, cancel, steer, compact, and rewind commands", async (t) => {
  const bodies: object[] = [];
  const service = await fixture((req, res, body) => {
    bodies.push({ url: req.url, ...body });
    sendJson(res, {
      session_id: "s1",
      receipt: { request_id: body.request_id, command: String(req.url).split("/").pop(), input: body, state: "accepted" },
      saving: {},
    }, 202);
  });
  t.after(() => service.close());
  await service.client.edit("s1", "e1", "p1", 1, "newer", { service_tier: "fast" });
  await service.client.cancel("s1", "c1", "p1");
  await service.client.steer("s1", "s1-steer", "p1", "turn left");
  await service.client.compact("s1", "k1");
  await service.client.rewind("s1", "r1", "turn-1");
  assert.deepEqual(service.requests, [
    "POST /v1/sessions/s1/edit",
    "POST /v1/sessions/s1/cancel",
    "POST /v1/sessions/s1/steer",
    "POST /v1/sessions/s1/compact",
    "POST /v1/sessions/s1/rewind",
  ]);
  assert.equal((bodies[0] as { expected_revision?: number }).expected_revision, 1);
  assert.equal((bodies[2] as { text?: string }).text, "turn left");
  assert.equal((bodies[4] as { before?: string }).before, "turn-1");
});

test("rejects invalid requests before network access", async (t) => {
  const service = await fixture(() =>
    assert.fail("request must not reach server"),
  );
  t.after(() => service.close());
  await assert.rejects(service.client.start("bad/id"), /request_id/);
  assert.throws(() => service.client.prompt("s1", "p1", " "), /Prompt/);
  assert.throws(
    () => service.client.prompt("s1", "p1", "🟠".repeat(9000)),
    /bytes/,
  );
  assert.throws(
    () => service.client.interrupt("s1", "stop", "bad/id"),
    /request_id/,
  );
  assert.deepEqual(service.requests, []);
});

test("rejects a receipt for another request or session", async (t) => {
  const service = await fixture((_req, res) =>
    sendJson(
      res,
      {
        session_id: "other-session",
        receipt: {
          request_id: "other-request",
          command: "prompt",
          state: "completed",
          input: {},
        },
        saving: true,
      },
      202,
    ),
  );
  t.after(() => service.close());
  await assert.rejects(
    service.client.prompt("s1", "p1", "hello"),
    /does not match/,
  );
});

test("authentication failures and redirects do not leak tokens or retry commands", async (t) => {
  const service = await fixture((req, res) => {
    if (req.url === "/v1/health")
      return sendJson(res, { error: "secret-from-server" }, 401);
    res.writeHead(307, { Location: "/stolen" });
    res.end();
  });
  t.after(() => service.close());
  await assert.rejects(
    service.client.health(),
    (error: unknown) =>
      error instanceof CloudroomError &&
      error.status === 401 &&
      !error.message.includes("secret-from-server"),
  );
  await assert.rejects(service.client.start("p1"), /unreachable/);
  assert.deepEqual(service.requests, ["GET /v1/health", "POST /v1/sessions"]);
});

test("replay supports noncontiguous sequences and rejects wrong-session or unordered records", async (t) => {
  let variant = 0;
  const service = await fixture((req, res) => {
    if (req.url === "/v1/sessions/s1") return sendJson(res, snapshot(18));
    const events =
      variant === 0
        ? [event(9), event(18)]
        : variant === 1
          ? [event(9, {}, "other")]
          : [event(9), event(8)];
    if (req.url === "/v1/sessions/s1/events?after=5")
      return sendJson(res, { events });
    assert.equal(req.url, "/v1/sessions/s1/stream?after=5");
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(
      events
        .map(
          (item) =>
            `id: ${item.sequence}\nevent: record\ndata: ${JSON.stringify(item)}\n\n`,
        )
        .join(""),
    );
  });
  t.after(() => service.close());
  assert.deepEqual(
    (await service.client.events("s1", 5)).map((item) => item.sequence),
    [9, 18],
  );
  variant = 1;
  await assert.rejects(service.client.events("s1", 5), /session mismatch/);
  variant = 2;
  await assert.rejects(service.client.events("s1", 5), /out of order/);
});

test("replays more than 16 MiB and 256 records, stopping at the snapshot without closing the session", async (t) => {
  const records = Array.from({ length: 300 }, (_, i) =>
    event((i + 1) * 2, { text: "x".repeat(64 * 1024) }),
  );
  const service = await fixture(async (req, res) => {
    if (req.url === "/v1/sessions/s1") return sendJson(res, snapshot(600));
    if (req.url === "/v1/sessions/s1/events?after=0")
      return sendJson(res, { events: records.slice(0, 256) });
    assert.equal(req.url, "/v1/sessions/s1/stream?after=0");
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    for (const item of records) {
      if (!res.write(frame(item.sequence, item.data))) await once(res, "drain");
    }
    res.write(frame(602, { text: "new output after the snapshot" }));
  });
  t.after(() => service.close());
  const client = new CloudroomClient({
    url: service.url,
    token: "test-token",
    timeoutMs: 5000,
  });
  assert.deepEqual(await client.events("s1"), records);
  assert.deepEqual(service.requests, [
    "GET /v1/sessions/s1",
    "GET /v1/sessions/s1/stream?after=0",
  ]);
});

test("replay handles caught-up cursors and rejects incomplete or cancelled history", async (t) => {
  let last = 0;
  let mode = "incomplete";
  const service = await fixture((req, res) => {
    if (req.url === "/v1/sessions/s1") return sendJson(res, snapshot(last));
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    if (mode === "cancel") return res.flushHeaders();
    res.end(frame(9) + (mode === "past-snapshot" ? frame(21) : ""));
  });
  t.after(() => service.close());
  assert.deepEqual(await service.client.events("s1"), []);
  last = 18;
  assert.deepEqual(await service.client.events("s1", 18), []);
  assert.deepEqual(await service.client.events("s1", 20), []);
  assert(
    service.requests.every((request) => request === "GET /v1/sessions/s1"),
  );
  await assert.rejects(
    service.client.events("s1"),
    /Incomplete Cloudroom history/,
  );
  mode = "past-snapshot";
  await assert.rejects(
    service.client.events("s1"),
    /Incomplete Cloudroom history/,
  );
  mode = "cancel";
  await assert.rejects(
    service.client.events("s1", 0, AbortSignal.timeout(50)),
    /abort|cancel|timeout/i,
  );
  assert(service.requests.every((request) => request.startsWith("GET ")));
});

test("preserves nested JSON payloads and rejects nonfinite nested numbers", async (t) => {
  const data = {
    items: [null, false, 0, "", { output: ["🟠", { text: "tool result" }] }],
  };
  let invalid = false;
  const service = await fixture((req, res) => {
    if (req.url === "/v1/sessions/s1") return sendJson(res, snapshot(9));
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(
      invalid
        ? frame(9, { items: ["overflow"] }).replace('"overflow"', "1e999")
        : frame(9, data),
    );
  });
  t.after(() => service.close());
  assert.deepEqual((await service.client.events("s1"))[0].data, data);
  invalid = true;
  await assert.rejects(
    service.client.events("s1"),
    /Invalid Cloudroom response/,
  );
});

test("reports idle connections, distinguishes transport from replay failures, and keeps diagnostics safe", async (t) => {
  let mode = "idle";
  let stream: ServerResponse | undefined;
  const service = await fixture((_req, res) => {
    if (mode === "unauthorized") return sendJson(res, { error: "SECRET-CANARY" }, 401);
    if (mode === "invalid-type") return sendJson(res, {});
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    if (mode === "invalid-record") return void res.end("id: 1\nevent: record\ndata: invalid-json\n\n");
    res.write(": keep-alive\n\n");
    stream = res;
  });
  t.after(() => service.close());
  let connections = 0;
  const connected = Promise.withResolvers<void>();
  const consume = async () => {
    for await (const _ of service.client.stream("s1", {
      signal: AbortSignal.timeout(2000),
      onConnected: () => { connections++; connected.resolve(); },
    })) assert.fail("idle stream must not invent records");
  };
  const disconnected = assert.rejects(consume(), (error: unknown) => {
    assert(error instanceof CloudroomConnectionError);
    assert.equal(error.networkCode, "UND_ERR_SOCKET");
    assert.equal(error.message, "Cloudroom event stream disconnected");
    return true;
  });
  await connected.promise;
  assert.equal(connections, 1);
  stream!.destroy();
  await disconnected;
  for (mode of ["unauthorized", "invalid-type"]) {
    await assert.rejects(consume(), CloudroomError);
    assert.equal(connections, 1);
  }
  mode = "invalid-record";
  await assert.rejects(consume(), (error: unknown) => error instanceof CloudroomError && !(error instanceof CloudroomConnectionError));
  assert.equal(connections, 2);
  const diagnostic = new CloudroomConnectionError("Disconnected", new Error("SECRET-CANARY", { cause: { code: "SECRET-CANARY" } }));
  assert.equal(diagnostic.networkCode, null);
  assert(!JSON.stringify(diagnostic).includes("SECRET-CANARY"));
  assert(!diagnostic.stack?.includes("SECRET-CANARY"));
});

test("streams fragmented UTF-8 and CRLF frames, ignores heartbeat/duplicates, and detaches without closing the session", async (t) => {
  const service = await fixture((req, res) => {
    assert.equal(req.url, "/v1/sessions/s1/stream?after=5");
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    const bytes = Buffer.from(
      `: heartbeat\r\n\r\n${frame(5)}${frame(9, { text: "hello 🟠" })}${frame(9)}${frame(12)}`,
    );
    let i = 0;
    const timer = setInterval(() => {
      if (i >= bytes.length) {
        clearInterval(timer);
        res.end();
      } else res.write(bytes.subarray(i, ++i));
    }, 1);
    res.on("close", () => clearInterval(timer));
  });
  t.after(() => service.close());
  const found = [];
  for await (const item of service.client.stream("s1", {
    after: 5,
    signal: AbortSignal.timeout(5000),
  })) {
    found.push(item);
    if (found.length === 2) break;
  }
  assert.deepEqual(
    found.map((item) => item.sequence),
    [9, 12],
  );
  assert.deepEqual(found[0].data, { text: "hello 🟠" });
  assert.deepEqual(service.requests, ["GET /v1/sessions/s1/stream?after=5"]);
});

test("rejects invalid stream cursors and mismatched event bodies", async (t) => {
  const service = await fixture((_req, res) => {
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.end(`id: 20\nevent: record\ndata: ${JSON.stringify(event(21))}\n\n`);
  });
  t.after(() => service.close());
  await assert.rejects(async () => {
    for await (const _ of service.client.stream("s1", {
      signal: AbortSignal.timeout(1000),
    })) {
    }
  }, /cursor mismatch/);
});

test("times out a stalled command without resubmitting", async (t) => {
  const service = await fixture(() => {}, 150);
  t.after(() => service.close());
  await assert.rejects(service.client.start("once"), /cancelled or timed out/);
  assert.equal(service.requests.length, 1);
});

test("reads core status without exposing private fields as client configuration", async (t) => {
  const service = await fixture((_req, res) =>
    sendJson(res, {
      session: {
        session_id: "s1",
        harness: "codex",
        state: "idle",
        native_id: "native-1",
        current_request: null,
        last_sequence: 42,
        queue: ["p2"],
        receipts: {
          p2: {
            request_id: "p2",
            command: "prompt",
            state: "accepted",
            input: { text: "next" },
          },
        },
      },
    }),
  );
  t.after(() => service.close());
  const state = await service.client.session("s1");
  assert.equal(state.native_id, "native-1");
  assert.equal(state.receipts.p2.state, "accepted");
  assert.deepEqual(state.queue, ["p2"]);
});

test("saved history coverage separates configuration, acknowledgement and call outcome", () => {
  const project = clientSdk.projectHistorySaving;
  const legacy = { locally_recorded_through: 20, externally_saved_through: 0,
    pending_records: 20, last_upload_succeeded: false };
  assert.deepEqual(project(legacy), { mode: "unknown", status: "unknown", localThrough: 20,
    externalThrough: null, pendingExternal: null, lastRemoteAttempt: "unknown" });
  const local = { ...legacy, history_mode: "local_only", external_pending_records: null,
    last_remote_upload_succeeded: null };
  assert.deepEqual(project(local), { mode: "local_only", status: "local_only", localThrough: 20,
    externalThrough: null, pendingExternal: null, lastRemoteAttempt: "not_applicable" });
  assert.equal(project({ ...local, external_pending_records: 0 }).status, "inconsistent");
  const external = { ...legacy, history_mode: "external", externally_saved_through: 17,
    external_pending_records: 3, last_remote_upload_succeeded: true };
  Object.freeze(external);
  assert.deepEqual(project(external), { mode: "external", status: "reported_pending", localThrough: 20,
    externalThrough: 17, pendingExternal: 3, lastRemoteAttempt: "succeeded" });
  assert.equal(project({ ...external, last_remote_upload_succeeded: null }).lastRemoteAttempt, "not_attempted");
  assert.equal(project({ ...external, last_remote_upload_succeeded: false }).lastRemoteAttempt, "failed");
  const caughtUp = project({ ...external, externally_saved_through: 20, external_pending_records: 0,
    last_remote_upload_succeeded: false });
  assert.equal(caughtUp.status, "reported_caught_up");
  assert.equal(caughtUp.lastRemoteAttempt, "failed");
  for (const invalid of [{ external_pending_records: 2 }, { external_pending_records: -1 },
    { externally_saved_through: 21 }, { locally_recorded_through: Number.MAX_SAFE_INTEGER + 1 },
    { last_remote_upload_succeeded: "yes" }]) {
    const result = project({ ...external, ...invalid });
    assert.equal(result.status, "inconsistent");
    assert.equal(result.pendingExternal, null);
  }
  assert.equal(project({ ...external, external_pending_records: undefined }).status, "unknown");
  assert.equal(project({ ...external, last_remote_upload_succeeded: undefined }).lastRemoteAttempt, "unknown");
  assert.equal(project(null).status, "unknown");
});

test("rejects duplicate queue order before a command reaches Core", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; throw new Error("fixture must not be called"); });
  await assert.rejects(async () => client.reorder("s1", "move", ["p1", "p1"]), /Duplicate Cloudroom queue request ID/);
  assert.equal(calls, 0);
});

test("a session snapshot never exposes duplicate actionable queue entries", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  let queue = ["p2", "p1"];
  const receipts = Object.fromEntries(["p1", "p2"].map(id => [id, {
    request_id: id, command: "prompt", state: "accepted", input: {},
  }]));
  t.mock.method(globalThis, "fetch", async () => Response.json({
    session: { ...snapshot(0).session, receipts, queue },
  }));
  assert.deepEqual((await client.session("s1")).queue, ["p2", "p1"]);
  queue = ["p2", "p1", "p2"];
  await assert.rejects(client.session("s1"), /Duplicate Cloudroom queue request ID/);
  queue = [];
  assert.deepEqual((await client.session("s1")).queue, []);
});

test("session receipts preserve matching request IDs and reject mismatched keys", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  const row = { request_id: "first", command: "enqueue", state: "queued", input: {} };
  let rows: Record<string, typeof row> = {};
  t.mock.method(globalThis, "fetch", async () => Response.json({
    session: { ...snapshot(0).session, receipts: rows },
  }));
  assert.deepEqual((await client.session("s1")).receipts, {});
  rows = { first: row };
  assert.deepEqual((await client.session("s1")).receipts.first, row);
  rows = { second: row };
  await assert.rejects(client.session("s1"), /receipt does not match its request ID/);
});

test("session list returns only documented summary fields and keeps total independent of the page", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  const simple = { session_id: "s1", harness: "hermes", model: null, provider: null, state: "idle",
    workspace: null, parent_session: null, current_request: null, queued: 0, last_sequence: 0, last_activity_ms: null };
  const active = { ...simple, session_id: "s2", harness: "codex", model: "fixture", state: "working",
    workspace: { id: "w", path: "/fixture", parent: "p" }, parent_session: "s1",
    current_request: "r", queued: 2, last_sequence: 6, last_activity_ms: 800 };
  let response: unknown = { total: 0, sessions: [] };
  t.mock.method(globalThis, "fetch", async () => Response.json(response));
  assert.deepEqual(await client.listSessions(), response);
  response = { total: 1020, sessions: [{ ...active, history: "not-summary",
    workspace: { ...active.workspace, extra: "not-summary" } }, simple] };
  assert.deepEqual(await client.listSessions(), { total: 1020, sessions: [active, simple] });
  for (const invalid of [{ queued: -1 }, { last_sequence: "6" }, { last_activity_ms: 1.5 },
    { state: undefined }, { workspace: { id: "w" } }, { harness: "unknown" }, { parent_session: {} }]) {
    response = { total: 1, sessions: [{ ...active, ...invalid }] };
    await assert.rejects(client.listSessions(), CloudroomError);
  }
  for (const invalid of [{ total: 0, sessions: [simple] }, { total: 1001, sessions: Array(1001).fill(simple) }]) {
    response = invalid;
    await assert.rejects(client.listSessions(), /Invalid Cloudroom session count/);
  }
});

test("session picker rejects ambiguous or unaddressable session identities without guessing", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  const row = { session_id: "s1", harness: "codex", model: null, provider: null, state: "idle",
    workspace: null, parent_session: null, current_request: null, queued: 0, last_sequence: 0, last_activity_ms: null };
  let response: unknown;
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; return Response.json(response); });
  for (const sessions of [[row, row], [row, { ...row, state: "running", current_request: "r2" }]]) {
    response = { total: 2, sessions };
    await assert.rejects(client.listSessions(), /Duplicate Cloudroom session ID/);
  }
  for (const session_id of ["", " ", "a/b", "s1\n", "a".repeat(129)]) {
    response = { total: 1, sessions: [{ ...row, session_id }] };
    await assert.rejects(client.listSessions(), /valid Cloudroom session ID/);
  }
  response = { total: 1020, sessions: [row, { ...row, session_id: "cr_child_2-3" }] };
  assert.deepEqual(await client.listSessions(), response);
  assert.equal(calls, 8);
});

test("both attachment paths apply the per-kind ceiling before transfer", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    return Response.json({ session_id: "s1", receipt: {
      request_id: "a1", command: "attach", state: "accepted", input: {},
    }, saving: null }, { status: 202 });
  });
  const stream = () => new ReadableStream<Uint8Array>({ start(c) { c.close(); } });
  for (const [kind, mib] of [["image", 10], ["file", 25]] as const) {
    const max = mib * 1024 * 1024;
    const before = calls;
    const isTooLarge = (e: unknown) => e instanceof CloudroomError
      && e.code === "attachment_too_large" && e.retryable === false;
    await assert.rejects(client.attach("s1", "a1", "sample", kind,
      { body: stream(), length: max + 1 }), isTooLarge);
    await assert.rejects(client.attachInParts("s1", "a1", "sample", kind,
      new Uint8Array(max + 1)), isTooLarge);
    assert.equal(calls, before);
    await client.attach("s1", "a1", "sample", kind, { body: stream(), length: max });
    // The fake core already has a receipt for this request.
    await client.attachInParts("s1", "a1", "sample", kind, new Uint8Array(max));
    assert.equal(calls, before + 2);
  }
});

test("chunked uploads continue only after compatible cumulative progress or a matching receipt", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  const data = new Uint8Array(2 * UPLOAD_PART + 1);
  const saved = { session_id: "s1", receipt: { command: "attach",
    request_id: "a1", state: "accepted", input: {} }, saving: null };
  let responses: unknown[] = [];
  const offsets: number[] = [];
  t.mock.method(globalThis, "fetch", async (url: URL | string) => {
    offsets.push(Number(new URL(url).searchParams.get("offset")));
    return Response.json(responses.shift(), { status: 202 });
  });
  const send = () => client.attachInParts("s1", "a1", "sample", "file", data);
  for (const received of [undefined, 0, UPLOAD_PART - 1, String(UPLOAD_PART), UPLOAD_PART + 0.5, data.length, data.length + 1]) {
    offsets.length = 0;
    responses = [{ received }, saved];
    await assert.rejects(send(), /Invalid Cloudroom attachment progress/);
    assert.deepEqual(offsets, [0]);
  }
  for (const first of [UPLOAD_PART, 2 * UPLOAD_PART]) {
    offsets.length = 0;
    responses = [{ received: first }, { received: 2 * UPLOAD_PART }, saved];
    assert.equal((await send()).receipt.request_id, "a1");
    assert.deepEqual(offsets, [0, UPLOAD_PART, 2 * UPLOAD_PART]);
  }
  offsets.length = 0;
  responses = [saved];
  assert.equal((await send()).receipt.command, "attach");
  assert.deepEqual(offsets, [0]);
});

test("session snapshots retain the core's recorded reason for a failed receipt", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  const row = { request_id: "r1", command: "prompt", state: "failed", input: {} };
  let detail: Record<string, unknown> = { error: "Practice runner stopped", internal_note: "not part of receipt" };
  t.mock.method(globalThis, "fetch", async () => Response.json({
    session: { ...snapshot(0).session, receipts: { r1: { ...row, ...detail } } },
  }));
  assert.deepEqual((await client.session("s1")).receipts.r1, { ...row, error: "Practice runner stopped" });
  detail = {};
  assert.deepEqual((await client.session("s1")).receipts.r1, row);
  detail = { error: { message: "not the core schema" } };
  await assert.rejects(client.session("s1"), /Invalid Cloudroom response/);
});

test("every transfer operation rejects another transfer's snapshot without retrying", async (t) => {
  const view = {
    request_id: "other", session_id: "other-session", phase: "complete", output_started: true,
    error: null, workspace: "/fixture", files: [{ index: 0, offset: 2, complete: true, path: "/fixture/history" }],
  };
  const service = await fixture((req, res) => sendJson(res, view, req.method === "GET" ? 200 : 202));
  t.after(() => service.close());
  const manifest = {
    request_id: "wanted", harness: "codex" as const, native_id: "fixture", model: "fixture",
    provider: null, reasoning: null, workspace: "demo", workspace_name: "demo", handoff: "fixture", queued: [],
    files: [{ path: "history", size: 2, sha256: "0".repeat(64), kind: "native" as const, executable: false }],
  };
  const calls = [
    () => service.client.prepareTeleport(manifest), () => service.client.teleportStatus("wanted"),
    () => service.client.activateTeleport("wanted", "retry-id"), () => service.client.cancelTeleport("wanted"),
    () => service.client.uploadTeleport("wanted", 0, 0, "0".repeat(64), new TextEncoder().encode("{}")),
  ];
  for (const call of calls) await assert.rejects(call, /transfer mismatch/);
  assert.equal(service.requests.length, calls.length);
  Object.assign(view, { request_id: "wanted" });
  for (const call of calls) assert.deepEqual(await call(), view);
});

test("transfer status reports resumable progress, diagnostics and genuine completion only", async (t) => {
  const partial = { index: 0, offset: 2, complete: false, path: null };
  const saved = { index: 0, offset: 3, complete: true, path: "/fixture/installed" };
  const base = { request_id: "wanted", phase: "uploading", session_id: null, output_started: false,
    files: [partial], error: null, workspace: "/fixture" };
  let view: unknown = base;
  const service = await fixture((req, res) => sendJson(res, view, req.method === "GET" ? 200 : 202));
  t.after(() => service.close());
  const read = () => service.client.teleportStatus("wanted");
  const running = { ...base, phase: "running", session_id: "s1", error: "paused_before_output", error_detail: "fixture reason" };
  for (const valid of [base, { ...base, phase: "cancelled" }, running, { ...running, phase: "complete", output_started: true, error: null, files: [saved] }]) {
    view = valid; assert.deepEqual(await read(), valid);
  }
  for (const invalid of [
    { ...base, phase: "done" }, { ...base, files: [] }, { ...base, files: [partial, partial] },
    { ...base, files: [{ ...partial, offset: -1 }] }, { ...base, files: [{ ...partial, offset: 1.5 }] },
    { ...base, files: [{ ...partial, complete: true }] }, { ...base, phase: "running" },
    { ...base, session_id: "s1" }, { ...base, output_started: true },
    { ...running, phase: "complete", output_started: false, files: [saved] },
    { ...running, phase: "complete", output_started: true }, { ...base, error: {} }, { ...running, error_detail: 7 },
  ]) { view = invalid; await assert.rejects(read, CloudroomError); }
  view = base;
  await assert.rejects(service.client.uploadTeleport("wanted", 0, 2, "0".repeat(64), new TextEncoder().encode("{}")), /confirm transfer progress/);
  await assert.rejects(service.client.uploadTeleport("wanted", 1, 0, "0".repeat(64), new TextEncoder().encode("{}")), /confirm transfer progress/);
});

test("prepare binds the reply to the manifest actually sent, including its file count", async (t) => {
  const file = { path: "history", size: 2, sha256: "0".repeat(64), kind: "native" as const, executable: false };
  const manifest = {
    request_id: "original", harness: "codex" as const, native_id: "fixture", model: "fixture", provider: null,
    reasoning: null, workspace: "demo", workspace_name: "demo", handoff: "fixture", queued: [], files: [file],
  };
  let omit = false;
  const service = await fixture((_req, res, body) => sendJson(res, {
    request_id: body.request_id, phase: "uploading", session_id: null, output_started: false,
    error: null, workspace: "/fixture", files: omit ? [] : [{ index: 0, offset: 0, complete: false, path: null }],
  }, 202));
  t.after(() => service.close());
  const pending = service.client.prepareTeleport(manifest);
  manifest.request_id = "subsequent";
  manifest.files.push({ ...file, path: "another" });
  assert.equal((await pending).request_id, "original");
  // A well-formed but short report cannot silently drop the second file.
  await assert.rejects(service.client.prepareTeleport(manifest), /transfer files/);
  omit = true;
  await assert.rejects(service.client.prepareTeleport(manifest), /transfer files/);
});

test("JSON responses match the media type, not its case or parameters", async (t) => {
  let contentType = "Application/JSON; charset=UTF-8";
  t.mock.method(globalThis, "fetch", async () => new Response(
    new TextEncoder().encode('{"state":"ready"}'), { headers: { "Content-Type": contentType } },
  ));
  const client = new CloudroomClient({ url: "http://127.0.0.1:1", token: "fixture" });
  assert.deepEqual(await client.health(), { state: "ready" });
  for (contentType of ["application/json-seq", 'text/plain; note="application/json"']) {
    await assert.rejects(client.health(), /Expected a Cloudroom JSON response/);
  }
});

test("session streams match the media type, not its case or parameters", async (t) => {
  let contentType = "Text/Event-Stream; charset=utf-8";
  t.mock.method(globalThis, "fetch", async () => new Response(
    new TextEncoder().encode(": heartbeat\n\n"), { headers: { "Content-Type": contentType } },
  ));
  const client = new CloudroomClient({ url: "http://127.0.0.1:1", token: "fixture" });
  const first = () => client.stream("s1", { signal: new AbortController().signal }).next();
  assert.equal((await first()).done, true);
  for (contentType of ["text/event-stream-legacy", 'text/plain; note="text/event-stream"']) {
    await assert.rejects(first(), /Expected a Cloudroom event stream/);
  }
});

test("temporary dashboard refusals promise no automatic retry or sandbox wake", async () => {
  // Stub transport completely: no HTTP server, connection, actual token or core.
  const originalFetch = globalThis.fetch;
  const client = new CloudroomClient({ url: "https://fixture.invalid", token: "fixture-only" });
  try {
    for (const [code, expected] of [
    ["storage_blocked", "Cloud storage is blocking new work. Retry when storage permits work."],
    ["service_stopping", "Cloud service is stopping. Retry when the service is available again."],
    ["service_draining", "The cloud sandbox is going to sleep. Retry when the sandbox is available again."],
    ["model_catalog_unavailable", "Cloud model discovery is unavailable. Retry when discovery is available again."],
    ] as const) {
      let calls = 0;
      globalThis.fetch = async () => {
        calls += 1;
        return Response.json({ code }, { status: 409 });
      };
      await assert.rejects(client.dashboard(), (error: unknown) => {
        assert(error instanceof CloudroomError);
        assert.equal(error.status, 409);
        assert.equal(error.code, code);
        assert.equal(error.retryable, true);
        assert.equal(error.message, expected);
        assert.doesNotMatch(error.message, /will (?:retry|wake)/i);
        return true;
      });
      assert.equal(calls, 1, "the SDK has not retried or woken anything");
    }
  } finally {
    globalThis.fetch = originalFetch;
  }
});

// Pure, synthetic dashboard display tests. No client instantiation or fetch.
function dashboardCoverage(snapshot: unknown, nowMs = 1_000_000) {
  assert.equal(typeof clientSdk.projectDashboardCoverage, "function", "SDK supplies a passive display projection");
  return clientSdk.projectDashboardCoverage(snapshot, nowMs);
}
const syntheticRows = (count: number) => Array.from({ length: count }, (_, n) => ({ id: `cr_fixture_${n}` }));

test("dashboard coverage distinguishes reported complete and truly empty local lists", () => {
  const p = dashboardCoverage({ version: 1, sessionCount: 2, sessions: syntheticRows(2) });
  assert.deepEqual(p.sessions, { kind: "reported_complete", totalLocal: 2, shownLocal: 2, notShownLocal: 0 });
  const empty = dashboardCoverage({ version: 1, sessionCount: 0, sessions: [] });
  assert.deepEqual(empty.sessions, { kind: "reported_complete", totalLocal: 0, shownLocal: 0, notShownLocal: 0 });
});

test("dashboard coverage identifies the exact 1000-row cap without exposing rows", () => {
  const p = dashboardCoverage({ version: 1, sessionCount: 1320, sessions: syntheticRows(1000) });
  assert.deepEqual(p.sessions, { kind: "reported_capped", totalLocal: 1320, shownLocal: 1000, notShownLocal: 320 });
  assert(!JSON.stringify(p).includes("cr_fixture_"));
  const atCap = dashboardCoverage({ version: 1, sessionCount: 1000, sessions: syntheticRows(1000) });
  assert.equal(atCap.sessions.kind, "reported_complete");
});

test("dashboard coverage never mistakes an unexpectedly short or unknown list for empty", () => {
  for (const [total, shown] of [[5, 0], [1020, 2], [10, 2]]) {
    const p = dashboardCoverage({ version: 1, sessionCount: total, sessions: syntheticRows(shown) });
    assert.deepEqual(p.sessions, { kind: "reported_partial", totalLocal: total, shownLocal: shown, notShownLocal: total - shown });
  }
  const countMissing = dashboardCoverage({ version: 1, sessions: [] });
  assert.deepEqual(countMissing.sessions, { kind: "unknown", totalLocal: null, shownLocal: 0, notShownLocal: null });
  const listMissing = dashboardCoverage({ version: 1, sessionCount: 0 });
  assert.deepEqual(listMissing.sessions, { kind: "unknown", totalLocal: 0, shownLocal: null, notShownLocal: null });
});

test("dashboard coverage refuses a contradictory count or duplicate/malformed summary IDs", () => {
  const invalid = [
    { sessionCount: 1, sessions: syntheticRows(2) },
    { sessionCount: 2, sessions: [{ id: "same" }, { id: "same" }] },
    { sessionCount: 1, sessions: [{ id: "  " }] },
    { sessionCount: 1, sessions: [null] },
    { sessionCount: 1001, sessions: syntheticRows(1001) },
    { sessionCount: -1, sessions: [] },
    { sessionCount: 0.5, sessions: [] },
    { sessionCount: "0", sessions: [] },
    { sessionCount: 0, sessions: {} },
  ];
  for (const payload of invalid) {
    const p = dashboardCoverage({ version: 1, ...payload });
    assert.equal(p.sessions.kind, "inconsistent");
    assert.equal(p.sessions.notShownLocal, null);
  }
});

test("dashboard coverage keeps unmeasured and missing resource data unknown, not zero", () => {
  const unknown = { cpu: null, memory: null, disk: null };
  const unmeasured = dashboardCoverage({ version: 1, sampledAt: null, resources: unknown });
  assert.deepEqual(unmeasured.resourceSample, { freshness: "not_sampled", sampledAtMs: null, ageMs: null, values: "none", reportedPercent: unknown });
  const missing = dashboardCoverage({ version: 1, resources: { cpu: 0, memory: 0, disk: 0 } });
  assert.equal(missing.resourceSample.freshness, "age_unknown");
  assert.deepEqual(missing.resourceSample.reportedPercent, unknown);
  const contradictory = dashboardCoverage({ version: 1, sampledAt: null, resources: { cpu: 0, memory: null, disk: null } });
  assert.equal(contradictory.resourceSample.freshness, "inconsistent");
  assert.deepEqual(contradictory.resourceSample.reportedPercent, unknown);
  const zero = dashboardCoverage({ version: 1, sampledAt: 990_000, resources: { cpu: 0, memory: 0, disk: 0 } });
  assert.equal(zero.resourceSample.values, "all");
  assert.deepEqual(zero.resourceSample.reportedPercent, { cpu: 0, memory: 0, disk: 0 });
});

test("dashboard coverage validates resource values independently without clamping measured cgroup CPU", () => {
  const partial = dashboardCoverage({ version: 1, sampledAt: 990_000, resources: { cpu: 110, memory: 101, disk: 0 } });
  assert.equal(partial.resourceSample.values, "partial");
  assert.deepEqual(partial.resourceSample.reportedPercent, { cpu: 110, memory: null, disk: 0 });
  const unusable = dashboardCoverage({ version: 1, sampledAt: 990_000, resources: { cpu: Infinity, memory: -1, disk: "0" } });
  assert.equal(unusable.resourceSample.values, "none");
  assert.deepEqual(unusable.resourceSample.reportedPercent, { cpu: null, memory: null, disk: null });
  // A recent sampling attempt can itself report no usable metric values.
  assert.equal(unusable.resourceSample.freshness, "recent_sample");
});

test("dashboard coverage separates sample age from fresh reads and clock uncertainty", () => {
  const snapshot = { version: 1, sampledAt: 970_000, resources: { cpu: 4, memory: 50, disk: 20 } };
  const recent = dashboardCoverage(snapshot, 1_000_000);
  assert.equal(recent.resourceSample.freshness, "recent_sample");
  assert.equal(recent.resourceSample.ageMs, 30_000);
  const stale = dashboardCoverage(snapshot, 1_000_001);
  assert.equal(stale.resourceSample.freshness, "stale_sample");
  assert.equal(stale.resourceSample.sampledAtMs, 970_000);
  assert.deepEqual(stale.resourceSample.reportedPercent, recent.resourceSample.reportedPercent);
  for (const clock of [969_999, -1, NaN, Infinity]) {
    const p = dashboardCoverage(snapshot, clock);
    assert.equal(p.resourceSample.freshness, "age_unknown");
    assert.equal(p.resourceSample.ageMs, null);
    assert.equal(p.resourceSample.reportedPercent.cpu, 4);
  }
  const invalidStamp = dashboardCoverage({ ...snapshot, sampledAt: "970000" });
  assert.equal(invalidStamp.resourceSample.freshness, "inconsistent");
  assert.equal(invalidStamp.resourceSample.reportedPercent.cpu, null);
});

test("dashboard coverage is an inert display view, does not copy unrecognized schema or payload text", () => {
  const fixture = Object.freeze({ version: 1, sessionCount: 1, sessions: Object.freeze([
    Object.freeze({ id: "cr_fixture", title: "synthetic private title", unexpected: "synthetic credential marker" }),
  ]), runtime: { ready: true }, agents: { working: 999 }, resources: { cpu: 0, memory: 0, disk: 0 }, sampledAt: 1_000_000 });
  const before = JSON.stringify(fixture);
  const p = dashboardCoverage(fixture);
  assert.equal(JSON.stringify(fixture), before);
  const display = JSON.stringify(p);
  for (const field of ["synthetic private title", "synthetic credential marker", "cr_fixture", "runtime", "agents"]) assert(!display.includes(field));
  for (const bad of [null, [], {}, { ...fixture, version: 2 }]) {
    const unknown = dashboardCoverage(bad);
    assert.equal(unknown.schema, "unknown");
    assert.equal(unknown.sessions.kind, "unknown");
    assert.equal(unknown.resourceSample.freshness, "age_unknown");
    assert.deepEqual(unknown.resourceSample.reportedPercent, { cpu: null, memory: null, disk: null });
  }
});

// Pure receipt display fixture. Pass only a state; no client, connection,
// request ID, private input, operation or provider is involved.
function receiptPresentation(state: unknown) {
  assert.equal(typeof clientSdk.projectReceiptPresentation, "function", "SDK supplies a passive receipt display helper");
  const display = clientSdk.projectReceiptPresentation(state);
  assert.deepEqual(Object.keys(display), ["kind", "label", "detail"]);
  return display;
}

test("receipt presentation separates local acceptance, delivery, legacy activity and recorded completion", () => {
  const accepted = receiptPresentation("accepted");
  assert.equal(accepted.kind, "accepted");
  assert.equal(accepted.label, "Accepted locally");
  assert.match(accepted.detail, /not delivery or completion/);
  const delivered = receiptPresentation("delivered");
  assert.equal(delivered.kind, "delivered");
  assert.match(delivered.detail, /outcome is not yet reported/);
  const running = receiptPresentation("running");
  assert.equal(running.kind, "running");
  assert.match(running.detail, /not a final outcome/);
  const completed = receiptPresentation("completed");
  assert.equal(completed.kind, "completed");
  assert.equal(completed.label, "Command completed");
  assert.match(completed.detail, /does not verify the task result or external effects/);
});

test("receipt presentation distinguishes failed and interrupted receipts from unknown outcomes without inferring rollback", () => {
  assert.equal(receiptPresentation("failed").kind, "failed");
  assert.match(receiptPresentation("failed").detail, /does not establish whether external effects occurred/);
  assert.equal(receiptPresentation("interrupted").kind, "interrupted");
  assert.match(receiptPresentation("interrupted").detail, /does not establish that earlier effects were undone/);
  const uncertain = receiptPresentation("unknown");
  assert.equal(uncertain.kind, "uncertain");
  assert.match(uncertain.detail, /Neither success nor failure is confirmed/);
  const restart = receiptPresentation("unknown_after_restart");
  assert.equal(restart.kind, "uncertain");
  assert.equal(restart.label, "Outcome unknown after restart");
});

test("receipt presentation never repeats unsupported receipt state or private metadata", () => {
  const fallback = receiptPresentation(undefined);
  assert.deepEqual(fallback, { kind: "unrecognized", label: "Receipt state unavailable", detail: "No recognized receipt state to display." });
  for (const state of [null, "", "completed ", "COMPLETED", "private-fixture-marker", "__proto__", "toString",
    ["completed"], { state: "completed", input: "private-fixture-marker" }, 202, true]) {
    const display = receiptPresentation(state);
    assert.deepEqual(display, fallback);
    assert(!JSON.stringify(display).includes("private-fixture-marker"));
  }
  const fresh = receiptPresentation("accepted");
  fresh.label = "local mutated fixture";
  assert.equal(receiptPresentation("accepted").label, "Accepted locally");
});

test("VM command receipts validate both output streams without accepting auth or malformed responses", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  let response: Response;
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; return response; });
  const valid = { code: 0, stdout: "6162", stderr: "", truncated: false };
  for (const value of [valid, { ...valid, code: null, truncated: true }, { ...valid, code: 255 }]) {
    response = Response.json({ ...value, ignored: "not-receipt" });
    assert.deepEqual(await client.runOnVm({ command: "fixture" }), value);
  }
  for (const value of [[], {}, { ...valid, code: "0" }, { ...valid, code: 256 },
    { ...valid, stdout: "0" }, { ...valid, stderr: "zz" }, { ...valid, truncated: 0 }]) {
    response = Response.json(value);
    await assert.rejects(client.runOnVm({ command: "fixture" }), CloudroomError);
  }
  response = new Response(JSON.stringify(valid), { headers: { "Content-Type": "text/html" } });
  await assert.rejects(client.runOnVm({ command: "fixture" }), /Expected a Cloudroom VM JSON response/);
  for (const status of [401, 403]) {
    response = Response.json({ error: "synthetic-credential-canary" }, { status });
    await assert.rejects(client.runOnVm({ command: "fixture" }), (error: unknown) => {
      assert(error instanceof CloudroomError);
      assert.equal(error.status, status);
      assert.doesNotMatch(error.message, /synthetic-credential-canary/);
      return true;
    });
  }
  assert.equal(calls, 13);
});

test("VM receipt stream is capped and cancelled before consuming unlimited output", async (t) => {
  const client = new CloudroomClient({ url: "https://example.invalid", token: "fixture" });
  const chunk = new Uint8Array(1024 * 1024);
  let pulls = 0;
  let cancelled = false;
  t.mock.method(globalThis, "fetch", async () => new Response(new ReadableStream({
    pull(controller) {
      if (++pulls <= 66) controller.enqueue(chunk);
      else controller.close();
    },
    cancel() { cancelled = true; },
  }), { headers: { "Content-Type": "application/json" } }));
  await assert.rejects(client.runOnVm({ command: "fixture" }), /size limit/);
  assert.equal(cancelled, true);
  assert(pulls <= 66);
});


test("malformed UTF-8 is not accepted as a repaired JSON receipt", async (t) => {
  const service = await fixture((_req, res) => {
    const body = JSON.stringify(snapshot(3)).replace("native-1", "native-BYTE");
    const parts = body.split("BYTE");
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(Buffer.concat([Buffer.from(parts[0]), Buffer.from([0xff]), Buffer.from(parts[1])]));
  });
  t.after(() => service.close());
  await assert.rejects(service.client.session("s1"), /Incomplete or invalid Cloudroom response/);
  assert.equal(service.requests.length, 1);
});

for (const truncated of [false, true]) {
  test(`${truncated ? "truncated" : "malformed"} UTF-8 event bytes never become successful history`, async (t) => {
    const service = await fixture((_req, res) => {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      if (truncated) {
        res.end(Buffer.concat([Buffer.from('id: 1\nevent: record\ndata: {"text":"'), Buffer.from([0xf0, 0x9f])]));
      } else {
        const parts = frame(1, { text: "BYTE" }).split("BYTE");
        res.end(Buffer.concat([Buffer.from(parts[0]), Buffer.from([0xff]), Buffer.from(parts[1])]));
      }
    });
    t.after(() => service.close());
    const found = [];
    await assert.rejects(async () => {
      for await (const item of service.client.stream("s1", { signal: AbortSignal.timeout(1000) })) found.push(item);
    }, /Invalid Cloudroom event UTF-8/);
    assert.equal(found.length, 0);
    assert.equal(service.requests.length, 1);
  });
}
