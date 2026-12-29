# crucible docs

The pages about the library itself.

- **[architecture.md](architecture.md)** — the layers and their boundaries,
  the runtimes, gateways, tools, interactivity, and the request flows end to
  end.
- **[building-an-app.md](building-an-app.md)** — the composition pattern for
  an application of your own: the wiring helpers, a minimal skeleton, notes
  from the field.
- **[ws-gateway.md](ws-gateway.md)** — the WebSocket gateway for your own
  client services: the frame protocol, the working folder, conversation
  isolation, a minimal client.
- **[http-gateway.md](http-gateway.md)** — the request/turn HTTP API for
  programs that cannot hold a socket: turns, journals, busy, idempotent
  submits, cards.
- **[mcp-gateway.md](mcp-gateway.md)** — the engine as an MCP server for an
  agent on the outside: a person signs in and consents, the client's token,
  the application's tools, conversations by handle, tasks.
- **[telemetry.md](telemetry.md)** — what the engine tells about itself, as
  events; the `Telemetry` port and the OTLP trace exporter.
- **[tool-trace.md](tool-trace.md)** — the progress message a turn running
  tools shows, and the list of its calls afterwards.

**These pages were written beside `impi`, the reference application, and
still tell parts of it.** Where one says `impi …` — a command (`impi agent
add`, `impi ws add-service`, `impi http add-caller`), a setting as an
operator writes it in `.env`, the packages of that application's workspace —
that is the application's side: how it exposes what the library offers. An
application of your own composes the same pieces from its own settings and
has commands of its own, or none. The pages about deploying and operating
that application (configuration, connected accounts, MCP servers, storage,
security) are its own, and are linked from here where a page needs them.
