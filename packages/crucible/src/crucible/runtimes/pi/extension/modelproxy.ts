// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

// The model proxy, on the agent's side: a process started with RUNTIME_MODEL_PROXY
// (crucible.model_proxy) calls that model provider through the engine instead of
// at the provider, with its session and its proof on every request — the engine
// signs the request with the person's own account and the key never comes here.
//
// The proxied models are registered under a provider of their own,
// `<provider>-via-engine`, with the built-in catalog copied: pi would otherwise
// prefer a login stored for the provider itself (the deployment's own account,
// in the agent directory) over anything an extension says about its key, and
// the person's model would be called on the deployment's account. The engine
// starts the process on the suffixed provider, so a process this extension did
// not reach fails to start rather than call the provider itself.
// Loaded only for such a process; inert without the variable.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export type Route = { url: string; provider: string };
export const PROXIED_SUFFIX = "-via-engine";

export function readRoute(raw: string | undefined): Route | null {
  if (!raw) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null) return null;
  const { url, provider } = parsed as Record<string, unknown>;
  if (typeof url !== "string" || typeof provider !== "string" || !url || !provider) return null;
  return { url, provider };
}

type CatalogModel = Record<string, unknown> & { id: string; api?: string };

/** The built-in models as the proxied provider's own: the same ids, apis and
 * limits; where they are called and with what is the provider's to say. */
export function proxiedModels(models: readonly CatalogModel[]): Record<string, unknown>[] {
  return models.map(({ provider: _provider, baseUrl: _baseUrl, headers: _headers, ...model }) => ({ ...model }));
}

export default async function (pi: ExtensionAPI) {
  const route = readRoute(process.env.RUNTIME_MODEL_PROXY);
  if (!route) return;
  const proof = process.env.TOOL_SESSION_PROOF || "";
  const { getBuiltinModels } = await import("@earendil-works/pi-ai/providers/all");
  const catalog = getBuiltinModels(route.provider as never) as unknown as CatalogModel[];
  if (catalog.length === 0) {
    throw new Error(`model proxy: ${route.provider} has no built-in models to proxy`);
  }
  const models = proxiedModels(catalog);
  // The proof stands as the key — the proxy reads the headers, not whatever
  // the protocol's own auth header carries.
  pi.registerProvider(`${route.provider}${PROXIED_SUFFIX}`, {
    name: `${route.provider} (through the engine)`,
    baseUrl: route.url,
    apiKey: proof || "proxy",
    api: catalog[0].api as never,
    headers: {
      "X-Tool-Token": process.env.TOOL_TOKEN || "",
      "X-Runtime-Session": process.env.RUNTIME_SESSION_ID || "",
      "X-Session-Proof": proof,
    },
    models: models as never,
  });
}
