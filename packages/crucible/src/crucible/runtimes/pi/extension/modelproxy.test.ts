// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// The model proxy extension's own reading of its variable: node --test.
import assert from "node:assert/strict";
import { test } from "node:test";

import { readRoute } from "./modelproxy.ts";

test("the route is the variable's url and provider; anything else is no route", () => {
  assert.deepEqual(readRoute('{"url":"http://engine:8422/models/openai","provider":"openai"}'), {
    url: "http://engine:8422/models/openai",
    provider: "openai",
  });
  assert.equal(readRoute(undefined), null);
  assert.equal(readRoute(""), null);
  assert.equal(readRoute("not json"), null);
  assert.equal(readRoute('{"url":"http://x"}'), null);
  assert.equal(readRoute('{"url":"","provider":"openai"}'), null);
  assert.equal(readRoute('["http://x","openai"]'), null);
});

import { PROXIED_SUFFIX, proxiedModels } from "./modelproxy.ts";

test("the proxied models keep the catalog's ids and limits and lose where they were called", () => {
  const copied = proxiedModels([
    { id: "gpt-5", api: "openai-responses", provider: "openai", baseUrl: "https://api.openai.com/v1", headers: { a: "b" }, contextWindow: 400000, cost: { input: 1 } },
  ]);
  assert.deepEqual(copied, [{ id: "gpt-5", api: "openai-responses", contextWindow: 400000, cost: { input: 1 } }]);
  assert.equal(PROXIED_SUFFIX, "-via-engine");
});
