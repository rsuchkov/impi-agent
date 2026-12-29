// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// Asking the engine before a built-in call runs: for the built-ins the agent's
// profile names in runtime.confirm (TOOL_CONFIRM, CSV), the bridge's tool_call
// hook posts the call to the tool server's confirm route — the same token,
// session and proof as a tool call — and waits while the engine puts a card to
// the person. A yes lets the call run; anything else blocks it, with the
// engine's words for why as what the model reads. Nothing here decides: with
// no tool server to ask, or an answer that is not a yes, the call is blocked.
//
// The call is described for the card in neutral words the engine reads (the
// files, the changes, the command): what pi's built-ins take as arguments is
// known here, not in the engine.
import type { ToolServerReply } from "./request.ts";

export const CONFIRM_PATH = "/confirm";

export interface FileChange {
  path: string;
  // null: the file is written whole (made, or overwritten with `new`).
  old: string | null;
  new: string;
}

export interface CallDescription {
  args: Record<string, unknown>;
  locations: string[];
  changes: FileChange[];
  command: string;
}

export interface Blocked {
  block: true;
  reason: string;
}

export type Post = (
  url: string,
  headers: Record<string, string>,
  body: string,
  signal: AbortSignal | undefined,
) => Promise<ToolServerReply>;

// The built-ins a person is asked about, from TOOL_CONFIRM.
export function toolsToConfirm(csv: string): Set<string> {
  return new Set(csv.split(",").map((name) => name.trim()).filter((name) => name.length > 0));
}

function text(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

// A built-in call as the engine's card reads it. The same reading of an edit's
// edits[] and a write's content gives the call's output once it ran:
// builtin_outputs in runtimes/pi/builtins.py — change one, change the other.
export function describeCall(toolName: string, input: Record<string, unknown>): CallDescription {
  const path = text(input.path);
  const changes: FileChange[] = [];
  if (toolName === "edit" && path) {
    const edits = Array.isArray(input.edits) ? input.edits : [input];
    for (const edit of edits) {
      const pair = (edit ?? {}) as Record<string, unknown>;
      const oldText = text(pair.oldText);
      const newText = text(pair.newText);
      if (oldText !== undefined && newText !== undefined) changes.push({ path, old: oldText, new: newText });
    }
  } else if (toolName === "write" && path && text(input.content) !== undefined) {
    changes.push({ path, old: null, new: text(input.content) as string });
  }
  return {
    args: input,
    locations: path ? [path] : [],
    changes,
    command: toolName === "bash" ? (text(input.command) ?? "") : "",
  };
}

// Ask the engine whether the call may run: undefined for a yes, else the block
// with the reason the model reads.
export async function askEngine(
  post: Post,
  url: string,
  headers: Record<string, string>,
  toolName: string,
  input: Record<string, unknown>,
  signal: AbortSignal | undefined,
): Promise<Blocked | undefined> {
  if (!url) {
    return { block: true, reason: `tool error: ${toolName} cannot be confirmed here: there is no tool server to ask` };
  }
  try {
    const reply = await post(
      `${url}${CONFIRM_PATH}/${toolName}`,
      headers,
      JSON.stringify(describeCall(toolName, input)),
      signal,
    );
    if (reply.status >= 200 && reply.status < 300) return undefined;
    let error = `HTTP ${reply.status}`;
    try {
      error = (JSON.parse(reply.body) as { error?: string }).error || error;
    } catch {
      // the status says it
    }
    return { block: true, reason: `tool error: ${error}` };
  } catch (e) {
    if (signal?.aborted) return { block: true, reason: "tool error: the call was cancelled" };
    return { block: true, reason: `tool error: ${toolName} cannot be confirmed here: ${(e as Error).message}` };
  }
}
