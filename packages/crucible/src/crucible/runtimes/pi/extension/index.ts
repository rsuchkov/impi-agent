// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Generic bridge: registers whatever tools the engine advertises for THIS agent,
// then forwards each call to the engine's local tool server. It never changes as
// tools are added — the tool set is the single source of truth in the engine.
//
// The engine writes a per-agent manifest file (name/description/JSON-Schema) and
// passes its path + a per-agent secret + the server URL into this agent's pi env:
//   TOOL_MANIFEST  — path to the manifest JSON (read synchronously at load)
//   TOOL_URL       — http://127.0.0.1:<port>
//   TOOL_TOKEN     — per-agent secret; authenticates AND identifies the caller
//   RUNTIME_SESSION_ID — the store's session key for the current conversation
//   TOOL_SESSION_PROOF — a secret for THIS session; sent beside the id so the
//                        engine believes the id (the token alone names only the agent)
//   TOOL_CONFIRM       — built-ins a person is asked about before each call (CSV);
//                        the engine answers through its confirm route (confirm.ts)
//
// Type.Unsafe wraps the raw JSON Schema into a typebox schema so pi is happy
// whether or not it relies on typebox metadata.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { readFileSync } from "node:fs";

import { askEngine, toolsToConfirm } from "./confirm.ts";
import { NotLoadedYetAnswers, type ResultMessage } from "./deferred.ts";
import { postJson } from "./request.ts";

const TOOL_URL = process.env.TOOL_URL || "";
const TOOL_TOKEN = process.env.TOOL_TOKEN || "";
const MANIFEST_PATH = process.env.TOOL_MANIFEST || "";
// Manifest tools whose declaration is held back until the model asks for them
// (CSV; the engine sets it per conversation). Such a tool is registered as
// deferred and taken off the declared set when the session starts, so the
// runtime's tool_search can find and declare it; a tool named in --tools is
// otherwise declared on registration, whatever its exposure.
const DEFERRED = new Set((process.env.TOOL_DEFERRED || "").split(",").filter((n) => n.length > 0));
const SESSION_ID = process.env.RUNTIME_SESSION_ID || "";
const SESSION_PROOF = process.env.TOOL_SESSION_PROOF || "";
const TO_CONFIRM = toolsToConfirm(process.env.TOOL_CONFIRM || "");

interface ManifestEntry {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
  // Declared by the tool; the engine has already appended the matching sentence
  // to `description`, so nothing here has to act on it. Named so the shape of
  // the manifest stays readable next to what the engine writes.
  speaks_to_user?: boolean;
  // Likewise: the engine wraps such a tool's result itself.
  returns_untrusted?: boolean;
}

async function callTool(
  name: string,
  params: Record<string, unknown>,
  signal: AbortSignal | undefined,
): Promise<string> {
  if (!TOOL_URL || !TOOL_TOKEN) {
    return "tool error: tool server is not configured for this agent";
  }
  const args: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null) args[k] = v;
  }
  try {
    // The runtime's abort signal travels with the call: when the turn is
    // aborted, the connection closes and the engine knows the caller is gone —
    // a confirmation still waiting on a person is then abandoned instead of
    // running later for a turn that no longer exists. Not by fetch: the
    // runtime's own request timeout would end a call a card keeps waiting
    // (request.ts).
    const resp = await postJson(
      `${TOOL_URL}/tool/${name}`,
      {
        "X-Tool-Token": TOOL_TOKEN,
        "X-Runtime-Session": SESSION_ID,
        "X-Session-Proof": SESSION_PROOF,
      },
      JSON.stringify(args),
      signal,
    );
    const body = JSON.parse(resp.body) as { result?: unknown; error?: string; note?: string };
    if (resp.status < 200 || resp.status >= 300) return `tool error: ${body.error || `HTTP ${resp.status}`}`;
    // A tool that speaks to the user for itself sends a note beside its result,
    // saying so. It goes to the model as part of what it reads back, because
    // this is the moment it decides whether to write anything more.
    const out = JSON.stringify(body.result ?? null);
    return body.note ? `${out}\n\n${body.note}` : out;
  } catch (e) {
    if (signal?.aborted) return "tool error: the call was cancelled";
    return `tool error: ${(e as Error).message}`;
  }
}

function text(s: string) {
  return { content: [{ type: "text", text: s }], details: {} };
}

function loadManifest(): ManifestEntry[] {
  if (!MANIFEST_PATH) return [];
  try {
    return JSON.parse(readFileSync(MANIFEST_PATH, "utf8")) as ManifestEntry[];
  } catch {
    return [];
  }
}

// A blocking confirmation. Unlike the HTTP-forwarding tools above, this uses pi's
// own UI channel: ctx.ui.confirm emits an extension_ui_request and BLOCKS this
// turn until the engine's UI bridge (Mattermost buttons) sends the answer back.
// It is NOT in the manifest (not an engine HTTP tool); the agent's --tools
// allowlist must still name it (agent.yaml). A dismissal/timeout resolves false.
type UiConfirmCtx = { ui: { confirm(title: string, message: string): Promise<boolean> } };

export default function (pi: ExtensionAPI) {
  const manifest = loadManifest();
  const held = new Set(manifest.map((t) => t.name).filter((n) => DEFERRED.has(n)));
  for (const t of manifest) {
    pi.registerTool({
      name: t.name,
      label: t.name,
      description: t.description,
      parameters: Type.Unsafe(t.parameters) as never,
      exposure: held.has(t.name) ? "deferred" : "direct",
      async execute(_id: string, params: Record<string, unknown>, signal?: AbortSignal) {
        return text(await callTool(t.name, params, signal));
      },
    });
  }
  if (held.size > 0) {
    pi.on("session_start", async () => {
      pi.setActiveTools(pi.getActiveTools().filter((n) => !held.has(n)));
    });
    // A held tool called before tool_search loaded it: declared now, and the
    // model told to call again (deferred.ts).
    const answers = new NotLoadedYetAnswers(held);
    pi.on("agent_start", async () => answers.startRun());
    pi.on("turn_start", async () => answers.startTurn());
    pi.on("message_end", async (event) => {
      const answer = answers.answer(event.message as unknown as ResultMessage, pi.getActiveTools());
      if (answer === undefined) return undefined;
      pi.setActiveTools(answer.active);
      return { message: answer.message as unknown as typeof event.message };
    });
  }

  // A tool that must be confirmed is confirmed by the engine, inside the tool
  // server, before it runs — there is no gate here, so nothing in this
  // process (or anything else holding the token) can be the one that asked.
  // A built-in the profile asks about runs in this process, so the hook below
  // is where it waits: on the engine's answer, the turn's abort signal with
  // it, and blocked short of a yes.
  if (TO_CONFIRM.size > 0) {
    pi.on("tool_call", async (event, ctx) => {
      if (!TO_CONFIRM.has(event.toolName)) return undefined;
      return await askEngine(
        postJson,
        TOOL_URL && TOOL_TOKEN ? TOOL_URL : "",
        {
          "X-Tool-Token": TOOL_TOKEN,
          "X-Runtime-Session": SESSION_ID,
          "X-Session-Proof": SESSION_PROOF,
        },
        event.toolName,
        event.input as Record<string, unknown>,
        (ctx as { signal?: AbortSignal }).signal,
      );
    });
  }

  pi.registerTool({
    name: "ask_user_confirm",
    label: "ask_user_confirm",
    description:
      "Ask the user a yes/no question and WAIT for their answer (blocks this turn " +
      "until they click). Returns \"confirmed\" or \"declined\". Use before a " +
      "consequential action when you need an inline go-ahead; for non-blocking " +
      "choices use ask_user_buttons instead.",
    parameters: Type.Object({
      prompt: Type.String({ description: "The yes/no question to show the user" }),
    }) as never,
    async execute(
      _id: string,
      params: Record<string, unknown>,
      _signal: unknown,
      _onUpdate: unknown,
      ctx: UiConfirmCtx,
    ) {
      const prompt = String((params as { prompt?: unknown }).prompt ?? "");
      const ok = await ctx.ui.confirm(prompt, "");
      return text(ok ? "confirmed" : "declined");
    },
  });
}
