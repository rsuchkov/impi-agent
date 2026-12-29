// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// The fallback extension's own rules, without a runtime: node --test, Node's
// own type stripping. The runtime's classifier is imported where the runtime is.
import assert from "node:assert/strict";
import { test } from "node:test";

import { namedFailure, readPatterns } from "./fallback.ts";

test("the named failures come from the variable as a JSON list of patterns; anything else is none", () => {
  assert.equal(readPatterns('["There are no healthy deployments", "^upstream.*down$"]').length, 2);
  assert.equal(readPatterns('["ok", 5, "", "("]').length, 1); // not a string, empty, not a pattern: dropped
  assert.deepEqual(readPatterns(undefined), []);
  assert.deepEqual(readPatterns(""), []);
  assert.deepEqual(readPatterns("not json"), []);
  assert.deepEqual(readPatterns('"a string"'), []);
  assert.deepEqual(readPatterns('{"a": 1}'), []);
});

test("a failure whose text matches a named pattern moves the turn on; a reply, a refusal or another error does not", () => {
  const patterns = readPatterns('["There are no healthy deployments"]');
  const gateway = {
    stopReason: "error",
    errorMessage: '400: {"message":"litellm.BadRequestError: You passed in model=x. There are no healthy deployments for this model"}',
  };
  assert.equal(namedFailure(gateway, patterns), true);
  assert.equal(namedFailure({ stopReason: "error", errorMessage: "401: invalid api key" }, patterns), false);
  assert.equal(namedFailure({ stopReason: "stop", errorMessage: "There are no healthy deployments" }, patterns), false);
  assert.equal(namedFailure({ stopReason: "error", errorMessage: "" }, patterns), false);
  assert.equal(namedFailure(undefined, patterns), false);
  assert.equal(namedFailure(gateway, []), false);
});
