// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// The tool server's request, without a runtime: node --test, Node's own type stripping.
import assert from "node:assert/strict";
import { createServer, type IncomingMessage, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { test } from "node:test";

import { postJson } from "./request.ts";

function serve(handle: (req: IncomingMessage, body: string, res: import("node:http").ServerResponse) => void): Promise<{ server: Server; url: string }> {
  const server = createServer((req, res) => {
    let body = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => handle(req, body, res));
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => {
    resolve({ server, url: `http://127.0.0.1:${(server.address() as AddressInfo).port}` });
  }));
}

test("a call carries its headers and body and returns the status and the body, however long the answer takes", async () => {
  let seen: { headers: IncomingMessage["headers"]; body: string; path?: string } | undefined;
  const { server, url } = await serve((req, body, res) => {
    seen = { headers: req.headers, body, path: req.url };
    // Slower than a client with a short request timeout would wait.
    setTimeout(() => { res.writeHead(403, { "Content-Type": "application/json" }); res.end('{"error": "no"}'); }, 300);
  });
  try {
    const answer = await postJson(`${url}/tool/get_issue`, { "X-Tool-Token": "t" }, '{"key": "A-1"}', undefined);
    assert.deepEqual(answer, { status: 403, body: '{"error": "no"}' });
    assert.equal(seen?.path, "/tool/get_issue");
    assert.equal(seen?.headers["x-tool-token"], "t");
    assert.equal(seen?.headers["content-type"], "application/json");
    assert.equal(seen?.body, '{"key": "A-1"}');
  } finally {
    server.close();
  }
});

test("an aborted call closes its connection, so the engine knows the caller has gone", async () => {
  let closed!: () => void;
  const gone = new Promise<void>((resolve) => (closed = resolve));
  const { server, url } = await serve((req, _body, res) => { res.on("close", () => closed()); });
  const abort = new AbortController();
  try {
    const call = postJson(`${url}/tool/ask`, {}, "{}", abort.signal);
    setTimeout(() => abort.abort(), 100);
    await assert.rejects(call);
    await gone;
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test("a server that is not there is an error, not a hang", async () => {
  const { server, url } = await serve(() => {});
  server.close();
  await assert.rejects(postJson(`${url}/tool/x`, {}, "{}", undefined));
});

test("a call the tool server does not answer within the deadline fails and closes its connection", async () => {
  let closed = false;
  const { server, url } = await serve((_req, _body, res) => {
    res.on("close", () => { closed = true; });  // never answered
  });
  try {
    const call = postJson(`${url}/tool/slow`, {}, "{}", undefined, 200).then(
      () => "answered",
      (err: Error) => err.message,
    );
    const outcome = await Promise.race([call, new Promise((r) => setTimeout(() => r("still waiting"), 2000))]);
    assert.match(String(outcome), /did not answer within 0.2s/);
    for (let i = 0; i < 50 && !closed; i++) await new Promise((r) => setTimeout(r, 10));
    assert.equal(closed, true);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});
