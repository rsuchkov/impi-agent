// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// A deferred tool called before it was loaded. The runtime answers such a call
// "Tool <name> not found" before any hook sees it, so the call cannot be run in
// place; but the answer passes through message_end, where the bridge may
// replace it. For a tool the bridge holds back (TOOL_DEFERRED), the bridge
// declares the tool and tells the model to make the call again — the next
// request declares it, and the retry runs. Any other not-found is left alone:
// a name the conversation was not given stays unknown. A name is told so in one
// model turn of a run at most (two calls in the same message both are): a miss
// after that — the declaration did not take — stays "not found" rather than
// sending the model round again.

// What the runtime answers a call to a tool it has not declared.
export function notFoundText(name: string): string {
  return `Tool ${name} not found`;
}

// What the model reads instead, for a held tool.
export function notLoadedYetText(name: string): string {
  return `Tool ${name} was not loaded yet. It is loaded now: make the same call again.`;
}

export interface ResultMessage {
  role?: unknown;
  toolName?: unknown;
  content?: unknown;
  [key: string]: unknown;
}

function textOf(content: unknown): string | undefined {
  if (!Array.isArray(content)) return undefined;
  const parts: string[] = [];
  for (const part of content) {
    if (!part || typeof part !== "object" || (part as { type?: unknown }).type !== "text") return undefined;
    parts.push(String((part as { text?: unknown }).text ?? ""));
  }
  return parts.join("");
}

export interface NotLoadedYet {
  message: ResultMessage; // what the model reads in place of the not-found answer
  active: string[]; // the active tools with the held one among them
}

// For a not-found answer to a held tool: the message to put in its place and
// the active tools to set, that tool added (once). Undefined when the message
// is anything else.
export function notLoadedYet(
  message: ResultMessage,
  held: ReadonlySet<string>,
  active: readonly string[],
): NotLoadedYet | undefined {
  if (message.role !== "toolResult" || typeof message.toolName !== "string") return undefined;
  const name = message.toolName;
  if (!held.has(name)) return undefined;
  if (textOf(message.content)?.trim() !== notFoundText(name)) return undefined;
  return {
    message: { ...message, content: [{ type: "text", text: notLoadedYetText(name) }] },
    active: active.includes(name) ? [...active] : [...active, name],
  };
}

// The once-per-run rule over notLoadedYet: a name told in an earlier model turn
// of the run is not told again. startRun at each prompt, startTurn at each model
// turn; answer at each finished message.
export class NotLoadedYetAnswers {
  private readonly held: ReadonlySet<string>;
  private toldBefore = new Set<string>();
  private toldNow = new Set<string>();

  constructor(held: ReadonlySet<string>) {
    this.held = held;
  }

  startRun(): void {
    this.toldBefore.clear();
    this.toldNow.clear();
  }

  startTurn(): void {
    for (const name of this.toldNow) this.toldBefore.add(name);
    this.toldNow.clear();
  }

  answer(message: ResultMessage, active: readonly string[]): NotLoadedYet | undefined {
    const name = typeof message.toolName === "string" ? message.toolName : "";
    if (this.toldBefore.has(name)) return undefined;
    const answer = notLoadedYet(message, this.held, active);
    if (answer !== undefined) this.toldNow.add(name);
    return answer;
  }
}
