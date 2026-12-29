// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// A held tool called before it was loaded, without a runtime: node --test.
import assert from "node:assert/strict";
import { test } from "node:test";

import { NotLoadedYetAnswers, notLoadedYet, notLoadedYetText } from "./deferred.ts";

const held = new Set(["mcp__docs__search", "mcp__docs__fetch"]);
const active = ["read", "tool_search"];

function notFound(name: string) {
  return {
    role: "toolResult",
    toolCallId: "c1",
    toolName: name,
    content: [{ type: "text", text: `Tool ${name} not found` }],
    isError: true,
  };
}

test("a not-found answer to a held tool is replaced, the rest of the message kept, and exactly that tool activated", () => {
  const answer = notLoadedYet(notFound("mcp__docs__search"), held, active);
  assert.deepEqual(answer, {
    message: {
      role: "toolResult",
      toolCallId: "c1",
      toolName: "mcp__docs__search",
      content: [{ type: "text", text: notLoadedYetText("mcp__docs__search") }],
      isError: true,
    },
    active: ["read", "tool_search", "mcp__docs__search"],
  });
  assert.deepEqual(active, ["read", "tool_search"]); // the list handed in is not changed
  assert.match(notLoadedYetText("x"), /not loaded yet.*loaded now.*again/);
  // Already active (a second miss): not added twice.
  assert.deepEqual(notLoadedYet(notFound("mcp__docs__search"), held, ["read", "mcp__docs__search"])?.active, ["read", "mcp__docs__search"]);
});

test("a not-found answer to a tool the bridge does not hold is left alone", () => {
  assert.equal(notLoadedYet(notFound("write"), held, active), undefined);
});

test("a held tool's own answer, or another role's message, is left alone", () => {
  const answered = { ...notFound("mcp__docs__search"), content: [{ type: "text", text: "3 pages" }] };
  assert.equal(notLoadedYet(answered, held, active), undefined);
  assert.equal(notLoadedYet({ ...notFound("mcp__docs__search"), role: "assistant" }, held, active), undefined);
  assert.equal(notLoadedYet({ ...notFound("mcp__docs__search"), content: "Tool mcp__docs__search not found" }, held, active), undefined);
});

test("a name is told it was not loaded in one model turn of a run at most", () => {
  const answers = new NotLoadedYetAnswers(held);
  answers.startRun();
  answers.startTurn();
  // Two calls in one message: both told.
  assert.ok(answers.answer(notFound("mcp__docs__search"), active));
  assert.ok(answers.answer(notFound("mcp__docs__search"), active));
  answers.startTurn();
  // A miss in a later turn — the declaration did not take — stays not found.
  assert.equal(answers.answer(notFound("mcp__docs__search"), active), undefined);
  assert.ok(answers.answer(notFound("mcp__docs__fetch"), active)); // another name still is
  answers.startRun();
  answers.startTurn();
  assert.ok(answers.answer(notFound("mcp__docs__search"), active)); // a new run starts over
});

