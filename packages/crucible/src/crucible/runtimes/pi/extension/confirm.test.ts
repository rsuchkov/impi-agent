// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Asking the engine before a built-in call runs, without a runtime: node --test.
import assert from "node:assert/strict";
import { test } from "node:test";

import { askEngine, describeCall, toolsToConfirm, type Post } from "./confirm.ts";

const headers = { "X-Tool-Token": "t", "X-Runtime-Session": "s", "X-Session-Proof": "p" };

function answering(status: number, body: string, seen: unknown[] = []): Post {
  return async (url, sent, payload) => {
    seen.push({ url, sent, payload: JSON.parse(payload) });
    return { status, body };
  };
}

test("the built-ins to confirm are read from the CSV, blanks left out", () => {
  assert.deepEqual([...toolsToConfirm(" bash, ,edit ")], ["bash", "edit"]);
  assert.equal(toolsToConfirm("").size, 0);
});

test("an edit is described by its changes, a write as the file written whole, a command by its line", () => {
  assert.deepEqual(describeCall("edit", { path: "a.txt", edits: [{ oldText: "x", newText: "y" }, { oldText: 1 }] }), {
    args: { path: "a.txt", edits: [{ oldText: "x", newText: "y" }, { oldText: 1 }] },
    locations: ["a.txt"],
    changes: [{ path: "a.txt", old: "x", new: "y" }],
    command: "",
  });
  assert.deepEqual(describeCall("write", { path: "b.txt", content: "hello" }).changes, [{ path: "b.txt", old: null, new: "hello" }]);
  const bash = describeCall("bash", { command: "rm -rf build" });
  assert.equal(bash.command, "rm -rf build");
  assert.deepEqual(bash.locations, []);
  assert.deepEqual(bash.changes, []);
});

test("a yes lets the call run, and the call is posted to the confirm route with the door's headers", async () => {
  const seen: unknown[] = [];
  const answer = await askEngine(answering(200, '{"result": null}', seen), "http://e", headers, "bash", { command: "ls" }, undefined);
  assert.equal(answer, undefined);
  assert.deepEqual(seen, [{
    url: "http://e/confirm/bash", sent: headers,
    payload: { args: { command: "ls" }, locations: [], changes: [], command: "ls" },
  }]);
});

test("anything but a yes blocks the call with the engine's words", async () => {
  assert.deepEqual(
    await askEngine(answering(403, '{"error": "declined by the user"}'), "http://e", headers, "bash", {}, undefined),
    { block: true, reason: "tool error: declined by the user" },
  );
  assert.deepEqual(
    await askEngine(answering(500, "not json"), "http://e", headers, "bash", {}, undefined),
    { block: true, reason: "tool error: HTTP 500" },
  );
});

test("with no tool server to ask, or one that cannot be reached, the call is blocked", async () => {
  const none = await askEngine(answering(200, "{}"), "", headers, "edit", {}, undefined);
  assert.equal(none?.block, true);
  assert.match(none?.reason ?? "", /cannot be confirmed here/);
  const failing: Post = async () => {
    throw new Error("connection refused");
  };
  const down = await askEngine(failing, "http://e", headers, "edit", {}, undefined);
  assert.deepEqual(down, { block: true, reason: "tool error: edit cannot be confirmed here: connection refused" });
  const aborted = new AbortController();
  aborted.abort();
  assert.deepEqual(
    await askEngine(failing, "http://e", headers, "edit", {}, aborted.signal),
    { block: true, reason: "tool error: the call was cancelled" },
  );
});
