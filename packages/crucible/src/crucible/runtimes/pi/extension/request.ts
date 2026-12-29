// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// A JSON post to the engine's tool server, by node:http rather than fetch.
//
// The runtime installs one HTTP client for the whole process and gives it its
// httpIdleTimeoutMs as the time a response may take to begin: right for the
// model, wrong for a tool call, which waits on a person as long as a card is
// up. fetch would end such a call at the runtime's setting — the engine sees
// the caller gone and the card abandoned, and a click after that does nothing.
// node:http is not that client. A call ends when the engine answers — a card
// unanswered is refused at INTEGRATIONS_UI_TIMEOUT — when the turn is aborted,
// or at CALL_DEADLINE_MS, whichever comes first.
import { request as httpRequest } from "node:http";
import { request as httpsRequest } from "node:https";

// The engine's TOOL_CALL_DEADLINE_S (crucible/config/tools.py), which a card's
// window must end well before; the two move together.
export const CALL_DEADLINE_MS = 300_000;

export interface ToolServerReply {
  status: number;
  body: string;
}

export function postJson(
  url: string,
  headers: Record<string, string>,
  body: string,
  signal: AbortSignal | undefined,
  deadlineMs: number = CALL_DEADLINE_MS,
): Promise<ToolServerReply> {
  const target = new URL(url);
  const send = target.protocol === "https:" ? httpsRequest : httpRequest;
  return new Promise((resolve, reject) => {
    const req = send(
      target,
      {
        method: "POST",
        headers: { ...headers, "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) },
        // Aborted with the turn: the connection closes, and the engine knows
        // the caller is gone.
        signal,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (chunk: Buffer) => chunks.push(chunk));
        res.on("end", () => {
          clearTimeout(deadline);
          resolve({ status: res.statusCode ?? 0, body: Buffer.concat(chunks).toString("utf8") });
        });
        res.on("error", fail);
      },
    );
    // Past it the call has failed: the connection closes, so the engine knows
    // the caller is gone and a card still up is withdrawn.
    const deadline = setTimeout(
      () => req.destroy(new Error(`the tool server did not answer within ${deadlineMs / 1000}s`)),
      deadlineMs,
    );
    deadline.unref();  // the connection keeps the process up; the timer need not
    function fail(err: Error) {
      clearTimeout(deadline);
      reject(err);
    }
    req.on("error", fail);
    req.end(body);
  });
}
