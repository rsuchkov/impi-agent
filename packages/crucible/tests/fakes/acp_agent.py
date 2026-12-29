# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A stand-in ACP adapter for the driver's tests: speaks the protocol on its
stdio the way the SDK's agent side does, and acts out what the prompt text
asks for.

    echo (anything else)   -> one message chunk "echo: <text>", usage, end_turn
    use tool <name> [json] -> the engine's MCP server, over HTTP at the URL and
                              with the headers the session was given: discover,
                              list, call; a tool_call/tool_call_update around it
    run builtin <Name>     -> asks permission for <Name>, runs or not by the answer
    run quiet <Name> …     -> the same for each in turn, ending the turn without a word after it
    write_file <path>      -> asks permission for a write_file of <path>
    fail model [quoted]    -> a failed model call written as the answer, with no
                              usage; quoted: the same words with usage
    run builtin-always <Name> -> the same, offering no "allow once": allow
                              always or reject once
    sleep <seconds>        -> waits; a cancel ends it as "cancelled"
    max_tokens             -> a chunk, then stop reason max_tokens
    die                    -> exits with code 3 mid-turn
    steer-wait             -> writes the start of an answer, waits for a steering
                              message and answers it in a message of its own;
                              the steer is not echoed back, as Claude's adapter
                              does not echo it
    steer-quiet            -> waits for a steering message and ends the turn
                              without a word more
    ask <json>             -> asks the person as Claude's adapter asks for
                              AskUserQuestion: the call surfaced first, then a
                              form under its id (``questions``: question,
                              header, options, multiSelect; ``tool``: the
                              call's tool, null for a form of no call;
                              ``flag``: a yes/no field beside); says what came
    run output             -> built-in calls whose updates carry output: an Edit
                              (kind edit, its diff on the call and again on the
                              update, with a text block), a Bash (kind execute,
                              raw output only), an engine tool (text content),
                              then a plan, all allowed without asking
    codex edit <path>      -> a patch as Codex's adapter reports one: the call
                              (kind edit, its files, the change as a diff), then a permission naming
                              it by id and kind; allowed, writes the file;
                              refused, ends the prompt as cancelled, as Codex's
                              adapter answers a refused write
    codex edit-unnamed     -> the same patch naming no file it touches (no
                              locations on the call or the permission)
    codex move <from> <to> -> a patch that moves a file as Codex's adapter
                              reports one: both paths in the locations, the
                              diff only under the new one, its texts empty;
                              allowed, moves the file
    codex engine <name>    -> a call of the engine's tool as Codex's adapter
                              reports one (titled "engine: <name>"), then a
                              permission naming it by id alone
    codex child edit <path> [wait] -> a subagent's write: a permission asked on
                              a session of its own; the turn goes on either
                              way (with ``wait``: until it is cancelled)
    codex nested edit <path> [wait] -> the same asked on the conversation's own
                              session, as Codex's adapter asks a client that
                              takes no subagent sessions
    codex quota            -> a notification of the adapter's own
                              (quota/status_update), then an echo
    /<anything>            -> the adapter's own command: "ran command: <text>",
                              no usage, end_turn
    write <path>           -> a Write: in a mode that asks (FAKE_ACP_MODES), asked
                              first and written only when allowed; in one that
                              does not, written unasked
    mode switch <id>       -> the adapter changes the session's mode itself
                              mid-turn (a current_mode_update), then an echo
    mode switch child <id> -> the same on a subagent's session (child-1), with
                              an empty command list beside

Knobs, from the environment the driver hands the process (``extra_env`` in a
test): FAKE_ACP_LOG (where every request is noted, one JSON object a line),
FAKE_ACP_STEERING, FAKE_ACP_NO_MCP, FAKE_ACP_NO_SYSTEM_PROMPT,
FAKE_ACP_UNAUTHENTICATED, FAKE_ACP_SESSION_UNAUTHENTICATED (a session refused
for want of a login, as Codex's adapter refuses one), FAKE_ACP_RESUME_FAILS,
FAKE_ACP_MODES (``claude`` or ``codex``: a session's modes as that adapter
offers them, starting in the one the ``mode`` option or INITIAL_AGENT_MODE
names; ``session/set_mode`` noted, answered with a current_mode_update before
its reply), FAKE_ACP_ANTIGRAVITY (Antigravity's ways: see the constant; run as
``conversations clean`` it notes the arguments and ends), FAKE_ACP_COMMANDS (an available_commands_update just after a
session opens, as Claude's adapter sends one).
"""

import asyncio
import base64
import json
import os
import secrets
import sys
from typing import Any

import httpx
from acp import RequestError, run_agent
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    AgentPlanUpdate,
    AvailableCommand,
    AvailableCommandInput,
    AvailableCommandsUpdate,
    ContentToolCallContent,
    Cost,
    CurrentModeUpdate,
    DeleteSessionResponse,
    ElicitationFormSessionMode,
    ElicitationSchema,
    FileEditToolCallContent,
    ForkSessionResponse,
    Implementation,
    InitializeResponse,
    LoadSessionResponse,
    McpCapabilities,
    NewSessionResponse,
    PermissionOption,
    PlanEntry,
    PromptResponse,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionDeleteCapabilities,
    SessionForkCapabilities,
    SessionMode,
    SessionModeState,
    SessionResumeCapabilities,
    SessionSystemPromptCapabilities,
    SetSessionConfigOptionResponse,
    TextContentBlock,
    ToolCallLocation,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UnstructuredCommandInput,
    Usage,
    UsageUpdate,
)

LOG = os.environ.get("FAKE_ACP_LOG", "")
STEERING = os.environ.get("FAKE_ACP_STEERING") == "1"
NO_MCP = os.environ.get("FAKE_ACP_NO_MCP") == "1"
NO_SYSTEM_PROMPT = os.environ.get("FAKE_ACP_NO_SYSTEM_PROMPT") == "1"
UNAUTHENTICATED = os.environ.get("FAKE_ACP_UNAUTHENTICATED") == "1"
SESSION_UNAUTHENTICATED = os.environ.get("FAKE_ACP_SESSION_UNAUTHENTICATED") == "1"
RESUME_FAILS = os.environ.get("FAKE_ACP_RESUME_FAILS") == "1"
MODES = os.environ.get("FAKE_ACP_MODES", "")
COMMANDS = os.environ.get("FAKE_ACP_COMMANDS") == "1"
# Antigravity's ways: a session copied and closed but not deleted, no system
# prompt, and the commands of the agent it runs listed as a session opens —
# "given" the engine's, "own" its own, "empty" an empty list, "silent" none.
# A model named "refused" is one it does not have.
ANTIGRAVITY = os.environ.get("FAKE_ACP_ANTIGRAVITY", "")
# The modes each adapter offers, the first the one a session starts in, and
# those in which it asks before a write.
OFFERED_MODES: dict[str, list[tuple[str, str]]] = {
    "claude": [("default", "Manual"), ("acceptEdits", "Accept edits"), ("plan", "Plan"), ("bypassPermissions", "Bypass permissions")],
    "codex": [("read-only", "Read-only"), ("workspace-write", "Workspace access"), ("agent", "Auto review"), ("agent-full-access", "Full access")],
}
ASKING = {"default", "plan", "read-only"}
FAKE_COMMANDS = [
    AvailableCommand(name="status", description="Display session configuration."),
    AvailableCommand(name="review", description="Review changes.", input=AvailableCommandInput(root=UnstructuredCommandInput(hint="instructions"))),
]
MCP_VERSION = "2026-07-28"
VERSION_META = "io.modelcontextprotocol/protocolVersion"
NOTED_ENV = (
    "CLAUDE_CONFIG_DIR", "DISABLE_TELEMETRY", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "ENABLE_CLAUDEAI_MCP_SERVERS",
    "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "FAKE_GRANT", "NOT_GRANTED",
    "CODEX_HOME", "CODEX_CONFIG", "INITIAL_AGENT_MODE", "NO_BROWSER", "OPENAI_API_KEY", "DEFAULT_AUTH_REQUEST",
    "HOME", "GEMINI_API_KEY", "DBUS_SESSION_BUS_ADDRESS",
)


def note(kind: str, **data: Any) -> None:
    if not LOG:
        return
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, **data}) + "\n")


def dump(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        return [dump(v) for v in value]
    return value.model_dump(by_alias=True, exclude_none=True) if hasattr(value, "model_dump") else value


class FakeAgent:
    def __init__(self) -> None:
        self._conn: Any = None
        self._sessions: dict[str, dict[str, Any]] = {}
        self._requests = 0
        self._tasks: set[asyncio.Task[None]] = set()

    def on_connect(self, conn: Any) -> None:
        self._conn = conn

    # -- lifecycle ------------------------------------------------------------------

    async def initialize(self, protocol_version: int, client_capabilities: Any = None, client_info: Any = None, **kwargs: Any) -> InitializeResponse:
        note(
            "initialize", protocolVersion=protocol_version, clientInfo=dump(client_info),
            clientCapabilities=dump(client_capabilities), cwd=os.getcwd(), argv=sys.argv[1:],
            env={name: os.environ[name] for name in NOTED_ENV if name in os.environ},
        )
        caps = AgentCapabilities(
            load_session=True,
            mcp_capabilities=McpCapabilities(http=not NO_MCP, acp=True),
            session_capabilities=SessionCapabilities(
                system_prompt=None if NO_SYSTEM_PROMPT or ANTIGRAVITY else SessionSystemPromptCapabilities(),
                resume=SessionResumeCapabilities(), delete=None if ANTIGRAVITY else SessionDeleteCapabilities(),
                fork=SessionForkCapabilities() if ANTIGRAVITY else None,
            ),
        )
        return InitializeResponse(
            protocol_version=1, agent_capabilities=caps, agent_info=Implementation(name="fake-acp", version="1"),
            field_meta={"steering": {"supported": True}} if STEERING else None,
        )

    def _modes(self, session_id: str, config_options: Any) -> SessionModeState | None:
        """The session's modes, as the adapter FAKE_ACP_MODES names offers
        them; None without one. Its mode is the one the session was opened
        with, as the real adapters do on a resume as well."""
        if not MODES:
            return None
        offered = OFFERED_MODES[MODES]
        asked = next((o.value for o in config_options or () if getattr(o, "config_id", "") == "mode"), None)
        current = asked or os.environ.get("INITIAL_AGENT_MODE") or offered[0][0]
        self._sessions[session_id]["mode"] = current
        if COMMANDS:
            task = asyncio.ensure_future(self._list_commands(session_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return SessionModeState(
            current_mode_id=current,
            available_modes=[SessionMode(id=mode, name=name, description=f"{name} mode") for mode, name in offered],
        )

    async def _list_commands(self, session_id: str) -> None:
        await asyncio.sleep(0.05)  # after the reply that opened the session
        await self._conn.session_update(session_id=session_id, update=AvailableCommandsUpdate(available_commands=FAKE_COMMANDS))

    async def _list_agent_commands(self, session_id: str) -> None:
        names = ["plan", "usage"] + (["swarm", "browser"] if ANTIGRAVITY == "own" else [])
        names = [] if ANTIGRAVITY == "empty" else names
        await self._conn.session_update(session_id=session_id, update=AvailableCommandsUpdate(
            available_commands=[AvailableCommand(name=name, description=name) for name in names],
        ))

    async def fork_session(self, session_id: str, cwd: str, mcp_servers: Any = None, additional_directories: Any = None, system_prompt: Any = None, config_options: Any = None, **kwargs: Any) -> ForkSessionResponse:
        if RESUME_FAILS:
            raise RequestError.invalid_params({"sessionId": session_id, "reason": "scripted"})
        copy = f"fake-{secrets.token_hex(3)}"
        note("fork_session", sessionId=session_id, copy=copy, cwd=cwd, systemPrompt=dump(system_prompt), configOptions=dump(config_options), meta=kwargs or None)
        self._open(copy, mcp_servers)
        if ANTIGRAVITY != "silent":
            await self._list_agent_commands(copy)
        return ForkSessionResponse(session_id=copy)

    async def close_session(self, session_id: str, **kwargs: Any) -> None:
        note("close_session", sessionId=session_id)

    def _open(self, session_id: str, mcp_servers: Any) -> None:
        self._sessions[session_id] = {
            "servers": [
                {"url": s.url, "headers": {h.name: h.value for h in s.headers}}
                for s in (mcp_servers or []) if getattr(s, "type", None) == "http"
            ],
            "cancelled": asyncio.Event(), "steered": [], "steer_event": asyncio.Event(),
        }

    # The SDK spreads a request's _meta into a handler's keywords, so the
    # extra keywords here are the _meta the client sent, key for key.
    async def new_session(self, cwd: str, mcp_servers: Any = None, additional_directories: Any = None, system_prompt: Any = None, config_options: Any = None, **kwargs: Any) -> NewSessionResponse:
        if SESSION_UNAUTHENTICATED:
            raise RequestError.auth_required()
        session_id = f"fake-{secrets.token_hex(3)}"
        note(
            "new_session", sessionId=session_id, cwd=cwd, mcpServers=dump(mcp_servers), systemPrompt=dump(system_prompt),
            configOptions=dump(config_options), meta=kwargs or None, additionalDirectories=additional_directories,
        )
        self._open(session_id, mcp_servers)
        if ANTIGRAVITY and ANTIGRAVITY != "silent":
            await self._list_agent_commands(session_id)
        return NewSessionResponse(session_id=session_id, modes=self._modes(session_id, config_options))

    async def resume_session(self, session_id: str, cwd: str, mcp_servers: Any = None, additional_directories: Any = None, system_prompt: Any = None, config_options: Any = None, **kwargs: Any) -> ResumeSessionResponse:
        if SESSION_UNAUTHENTICATED:
            raise RequestError.auth_required()
        if RESUME_FAILS:
            raise RequestError.invalid_params({"sessionId": session_id, "reason": "scripted"})
        note("resume_session", sessionId=session_id, cwd=cwd, systemPrompt=dump(system_prompt), configOptions=dump(config_options), meta=kwargs or None)
        self._open(session_id, mcp_servers)
        return ResumeSessionResponse(modes=self._modes(session_id, config_options))

    async def load_session(self, cwd: str, session_id: str, mcp_servers: Any = None, additional_directories: Any = None, system_prompt: Any = None, config_options: Any = None, **kwargs: Any) -> LoadSessionResponse:
        note("load_session", sessionId=session_id, cwd=cwd)
        self._open(session_id, mcp_servers)
        return LoadSessionResponse(modes=self._modes(session_id, config_options))

    async def delete_session(self, session_id: str, **kwargs: Any) -> DeleteSessionResponse:
        note("delete_session", sessionId=session_id)
        self._sessions.pop(session_id, None)
        return DeleteSessionResponse()

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        note("cancel", sessionId=session_id)
        if session_id in self._sessions:
            self._sessions[session_id]["cancelled"].set()

    async def set_session_mode(self, session_id: str, mode_id: str, **kwargs: Any) -> None:
        note("set_session_mode", sessionId=session_id, modeId=mode_id)
        if mode_id not in {mode for mode, _ in OFFERED_MODES.get(MODES, [])}:
            raise RequestError.invalid_params({"modeId": mode_id})
        self._sessions[session_id]["mode"] = mode_id
        await self._conn.session_update(session_id=session_id, update=CurrentModeUpdate(current_mode_id=mode_id))
        return None

    async def set_config_option(self, session_id: str, config_id: str, value: Any, **kwargs: Any) -> SetSessionConfigOptionResponse:
        note("set_config_option", sessionId=session_id, configId=config_id, value=value)
        if value == "refused":
            raise RequestError.invalid_params({"value": value})
        return SetSessionConfigOptionResponse(config_options=[])

    async def authenticate(self, method_id: str, **kwargs: Any) -> None:
        return None

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "session/steering" and STEERING:
            session = self._sessions.get(params.get("sessionId", ""))
            if session is None:
                raise RequestError.invalid_params({"sessionId": params.get("sessionId")})
            text = "".join(block.get("text", "") for block in params.get("prompt", []))
            note("steering", sessionId=params["sessionId"], text=text)
            session["steered"].append(text)
            session["steer_event"].set()
            return {"outcome": "injected"}
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        return None

    # -- a turn ------------------------------------------------------------------------

    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        if UNAUTHENTICATED:
            raise RequestError.auth_required()
        blocks = dump(prompt)
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        images = [{"mimeType": b.get("mimeType"), "bytes": len(base64.b64decode(b.get("data", "")))} for b in blocks if b.get("type") == "image"]
        note("prompt", sessionId=session_id, text=text, images=images)
        session = self._sessions[session_id]
        if text.startswith("/"):
            await self._say(session_id, f"ran command: {text}")
            return PromptResponse(stop_reason="end_turn")
        if text.startswith("write "):
            return await self._write(session_id, session, text[len("write "):].strip())
        if text.startswith("mode switch child "):
            # A subagent's session changing its own mode: not the conversation's.
            mode = text[len("mode switch child "):].strip()
            await self._conn.session_update(session_id="child-1", update=CurrentModeUpdate(current_mode_id=mode))
            await self._conn.session_update(session_id="child-1", update=AvailableCommandsUpdate(available_commands=[]))
            await self._say(session_id, f"child switched to {mode}")
            return self._end()
        if text.startswith("mode switch "):
            session["mode"] = text[len("mode switch "):].strip()
            await self._conn.session_update(session_id=session_id, update=CurrentModeUpdate(current_mode_id=session["mode"]))
            await self._say(session_id, f"switched to {session['mode']}")
            return self._end()
        if text.startswith("use tool "):
            return await self._use_tool(session_id, session, text[len("use tool "):])
        if text == "run output":
            return await self._run_output(session_id)
        if text.startswith("fail model"):
            # "fail model" as Antigravity writes one: the answer, and no usage;
            # "fail model quoted": the same words in an answer the model wrote.
            await self._say(session_id, "\n\u26a0 agent executor error: generating and executing: Error 429\n")
            return self._end() if text.endswith("quoted") else PromptResponse(stop_reason="end_turn")
        if text.startswith("write_file "):
            return await self._run_builtin(
                session_id, "write_file", call_id="call-w", kind="edit",
                locations=[ToolCallLocation(path=text[len("write_file "):].strip())],
            )
        if text.startswith("run quiet "):
            for number, name in enumerate(text[len("run quiet "):].split()):
                ended = await self._run_builtin(session_id, name, quiet=True, call_id=f"call-{number}")
            return ended
        if text.startswith("run builtin-always "):
            return await self._run_builtin(session_id, text[len("run builtin-always "):].strip(), once=False)
        if text.startswith("run builtin "):
            return await self._run_builtin(session_id, text[len("run builtin "):].strip())
        if text.startswith("sleep "):
            try:
                await asyncio.wait_for(session["cancelled"].wait(), float(text[len("sleep "):]))
            except asyncio.TimeoutError:
                await self._say(session_id, "woke")
                return self._end()
            return PromptResponse(stop_reason="cancelled")
        if text == "max_tokens":
            await self._say(session_id, "partial answer that stops")
            return PromptResponse(stop_reason="max_tokens", usage=Usage(total_tokens=3, input_tokens=1, output_tokens=2))
        if text == "die":
            sys.stderr.write("fatal: scripted death\n")
            sys.stderr.flush()
            os._exit(3)
        if text.startswith("ask "):
            return await self._ask(session_id, json.loads(text[len("ask "):]))
        if text.startswith("codex "):
            return await self._codex(session_id, text[len("codex "):].strip())
        if text == "steer-quiet":
            await self._say(session_id, "Once upon", message_id="msg-1")
            try:
                await asyncio.wait_for(session["steer_event"].wait(), 5.0)
            except asyncio.TimeoutError:
                pass
            return self._end()
        if text == "steer-wait":
            await self._say(session_id, "Once upon", message_id="msg-1")
            try:
                await asyncio.wait_for(session["steer_event"].wait(), 5.0)
            except asyncio.TimeoutError:
                pass
            # Claude Code's answer to the first message is cut where the steer
            # came in; the rest of that message may still be on the wire.
            await self._say(session_id, " a time", message_id="msg-1")
            await self._say(session_id, "heard: " + "; ".join(session["steered"]), message_id="msg-2")
            return self._end()
        await self._say(session_id, f"echo: {text}")
        await self._usage(session_id)
        return self._end()

    async def _use_tool(self, session_id: str, session: dict[str, Any], rest: str) -> PromptResponse:
        name, _, raw = rest.partition(" ")
        args = json.loads(raw) if raw.strip() else {}
        server = session["servers"][0]
        await self._mcp(session_id, server, "server/discover", {})
        await self._mcp(session_id, server, "tools/list", {"_meta": {VERSION_META: MCP_VERSION}})
        call_id = f"call-{secrets.token_hex(2)}"
        await self._conn.session_update(session_id=session_id, update=ToolCallStart(
            tool_call_id=call_id, title=f"engine: {name}", name=f"mcp__engine__{name}", status="in_progress", raw_input=args,
            field_meta={"claudeCode": {"toolName": f"mcp__engine__{name}"}},
        ))
        answer = await self._mcp(session_id, server, "tools/call", {"name": name, "arguments": args, "_meta": {VERSION_META: MCP_VERSION}})
        result = answer.get("result") or {}
        is_error = bool(result.get("isError")) or "error" in answer
        said = result["content"][0]["text"] if result.get("content") else json.dumps(answer.get("error"))
        await self._conn.session_update(session_id=session_id, update=ToolCallProgress(tool_call_id=call_id, status="failed" if is_error else "completed"))
        await self._say(session_id, f"tool said: {said}")
        return self._end()

    async def _ask(self, session_id: str, spec: dict[str, Any]) -> PromptResponse:
        questions = spec["questions"]
        tool = spec.get("tool", "AskUserQuestion")
        call_id = "toolu-ask"
        if tool:
            await self._conn.session_update(session_id=session_id, update=ToolCallStart(
                tool_call_id=call_id, title=tool, status="pending", raw_input={"questions": questions},
                field_meta={"claudeCode": {"toolName": tool}},
            ))
        single = len(questions) == 1
        properties: dict[str, Any] = {}
        for index, question in enumerate(questions):
            options = [{"const": option, "title": option} for option in question["options"]]
            described = {} if single else {"description": question["question"]}
            if question.get("multiSelect"):
                properties[f"question_{index}"] = {"type": "array", **described, "items": {"anyOf": options}}
            else:
                properties[f"question_{index}"] = {"type": "string", "title": question.get("header", "Q"), **described, "oneOf": options}
            properties[f"question_{index}_custom"] = {"type": "string", "title": "Other", "description": "Type your own answer (optional)."}
        if spec.get("flag"):
            properties["flag"] = {"type": "boolean", "title": spec["flag"]}
        mode = ElicitationFormSessionMode(
            session_id=session_id, tool_call_id=call_id if tool else None,
            requested_schema=ElicitationSchema.model_validate({"type": "object", "properties": properties}),
        )
        message = questions[0]["question"] if single else "Please answer the following questions."
        response = dump(await self._conn.create_elicitation(message=message, mode=mode))
        note("elicitation", response=response)
        if tool:
            await self._conn.session_update(session_id=session_id, update=ToolCallProgress(tool_call_id=call_id, status="completed"))
        await self._say(session_id, "answered: " + json.dumps(response, sort_keys=True))
        return self._end()

    async def _codex(self, session_id: str, command: str) -> PromptResponse:
        options = [
            PermissionOption(option_id="allow_once", name="Yes, proceed", kind="allow_once"),
            PermissionOption(option_id="allow_for_session", name="Yes, and don't ask again", kind="allow_always"),
            PermissionOption(option_id="cancel", name="No, and tell Codex what to do differently", kind="reject_once"),
        ]

        async def ask(on_session: str, call: ToolCallUpdate) -> bool:
            outcome = dump((await self._conn.request_permission(session_id=on_session, tool_call=call, options=options)).outcome)
            note("permission", sessionId=on_session, toolCallId=call.tool_call_id, outcome=outcome)
            return outcome.get("outcome") == "selected" and str(outcome.get("optionId", "")).startswith("allow")

        verb, _, rest = command.partition(" ")
        if verb == "quota":
            await self._conn._conn.send_notification("quota/status_update", {"used": 1})
            await self._say(session_id, "quota told")
            return self._end()
        if verb == "edit-unnamed":
            await self._conn.session_update(session_id=session_id, update=ToolCallStart(
                tool_call_id="exec-u", title="Editing files", kind="edit", status="in_progress",
            ))
            if not await ask(session_id, ToolCallUpdate(tool_call_id="exec-u", kind="edit", status="pending", title="Edit files")):
                return PromptResponse(stop_reason="cancelled")
            await self._say(session_id, "edited somewhere")
            return self._end()
        if verb == "edit":
            path = rest
            locations = [ToolCallLocation(path=path)]
            await self._conn.session_update(session_id=session_id, update=ToolCallStart(
                tool_call_id="exec-e", title="Editing files", kind="edit", status="in_progress", locations=locations,
                content=[FileEditToolCallContent(path=path, old_text="before\n", new_text="edited\n")],
            ))
            if not await ask(session_id, ToolCallUpdate(tool_call_id="exec-e", kind="edit", status="pending", title="Edit files", locations=locations)):
                return PromptResponse(stop_reason="cancelled")
            with open(path, "w", encoding="utf-8") as f:
                f.write("edited\n")
            await self._conn.session_update(session_id=session_id, update=ToolCallProgress(tool_call_id="exec-e", status="completed"))
            await self._say(session_id, f"edited {path}")
            return self._end()
        if verb == "move":
            source, _, target = rest.partition(" ")
            locations = [ToolCallLocation(path=source), ToolCallLocation(path=target)]
            await self._conn.session_update(session_id=session_id, update=ToolCallStart(
                tool_call_id="exec-v", title="Editing files", kind="edit", status="in_progress", locations=locations,
                content=[FileEditToolCallContent(path=target, old_text="", new_text="")],
            ))
            if not await ask(session_id, ToolCallUpdate(tool_call_id="exec-v", kind="edit", status="pending", title="Edit files", locations=locations)):
                return PromptResponse(stop_reason="cancelled")
            os.rename(source, target)
            await self._conn.session_update(session_id=session_id, update=ToolCallProgress(tool_call_id="exec-v", status="completed"))
            await self._say(session_id, f"moved {source}")
            return self._end()
        if verb == "engine":
            await self._conn.session_update(session_id=session_id, update=ToolCallStart(
                tool_call_id="exec-m", title=f"engine: {rest}", kind="execute", status="in_progress",
                raw_input={"server": "engine", "tool": rest, "arguments": {}},
            ))
            allowed = await ask(session_id, ToolCallUpdate(tool_call_id="exec-m", kind="execute", status="pending"))
            await self._conn.session_update(session_id=session_id, update=ToolCallProgress(
                tool_call_id="exec-m", status="completed" if allowed else "failed",
            ))
            await self._say(session_id, "engine call allowed" if allowed else "user cancelled MCP tool call")
            return self._end()
        if verb in ("child", "nested"):
            path, _, then = rest.partition(" ")[2].partition(" ")
            allowed = await ask("child-1" if verb == "child" else session_id, ToolCallUpdate(
                tool_call_id="exec-c", kind="edit", status="pending", title="Edit files", locations=[ToolCallLocation(path=path)],
            ))
            await self._say(session_id, f"child: {'allowed' if allowed else 'refused'}")
            if then == "wait":
                await self._sessions[session_id]["cancelled"].wait()
                return PromptResponse(stop_reason="cancelled")
            return self._end()
        raise RequestError.invalid_params({"command": command})

    async def _write(self, session_id: str, session: dict[str, Any], path: str) -> PromptResponse:
        locations = [ToolCallLocation(path=path)]
        await self._conn.session_update(session_id=session_id, update=ToolCallStart(
            tool_call_id="call-w", title=f"Write {path}", kind="edit", status="in_progress", locations=locations,
            field_meta={"claudeCode": {"toolName": "Write"}},
        ))
        if session.get("mode", "default") in ASKING:
            response = await self._conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="call-w", title=f"Write {path}", kind="edit", locations=locations),
                options=[
                    PermissionOption(option_id="allow-once", name="Allow", kind="allow_once"),
                    PermissionOption(option_id="reject-once", name="Reject", kind="reject_once"),
                ],
            )
            outcome = dump(response.outcome)
            note("permission", tool="Write", outcome=outcome)
            if not (outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow-once"):
                await self._conn.session_update(session_id=session_id, update=ToolCallProgress(tool_call_id="call-w", status="failed"))
                await self._say(session_id, f"refused {path}")
                return self._end()
        with open(path, "w", encoding="utf-8") as f:
            f.write("written\n")
        await self._conn.session_update(session_id=session_id, update=ToolCallProgress(tool_call_id="call-w", status="completed"))
        await self._say(session_id, f"wrote {path}")
        return self._end()

    async def _run_output(self, session_id: str) -> PromptResponse:
        diff = FileEditToolCallContent(path="/w/a.txt", old_text="one\n", new_text="two\n")
        await self._conn.session_update(session_id=session_id, update=ToolCallStart(
            tool_call_id="out-e", title="Edit a.txt", name="Edit", kind="edit", status="in_progress",
            locations=[ToolCallLocation(path="/w/a.txt")], raw_input={"file_path": "/w/a.txt"}, content=[diff],
        ))
        await self._conn.session_update(session_id=session_id, update=ToolCallProgress(
            tool_call_id="out-e", status="completed",
            content=[diff, ContentToolCallContent(content=TextContentBlock(text="The file was updated."))],
        ))
        await self._conn.session_update(session_id=session_id, update=ToolCallStart(
            tool_call_id="out-b", title="ls -1", name="Bash", kind="execute", status="in_progress", raw_input={"command": "ls -1"},
        ))
        await self._conn.session_update(session_id=session_id, update=ToolCallProgress(
            tool_call_id="out-b", status="completed", raw_output="a.txt\nb.txt\n",
        ))
        await self._conn.session_update(session_id=session_id, update=ToolCallStart(
            tool_call_id="out-m", title="engine: whoami", name="mcp__engine__whoami", status="in_progress", raw_input={},
        ))
        await self._conn.session_update(session_id=session_id, update=ToolCallProgress(
            tool_call_id="out-m", status="completed",
            content=[ContentToolCallContent(content=TextContentBlock(text="a secret the engine's tool returned"))],
            raw_output="a secret the engine's tool returned",
        ))
        await self._conn.session_update(session_id=session_id, update=AgentPlanUpdate(entries=[
            PlanEntry(content="Read the file", priority="high", status="completed"),
            PlanEntry(content="Change it", priority="medium", status="in_progress"),
        ]))
        await self._say(session_id, "done")
        return self._end()

    async def _run_builtin(self, session_id: str, name: str, *, once: bool = True, quiet: bool = False, call_id: str = "call-b", **said: Any) -> PromptResponse:
        options = [
            PermissionOption(option_id="allow-once", name="Allow", kind="allow_once"),
            PermissionOption(option_id="allow-always", name="Always allow", kind="allow_always"),
            PermissionOption(option_id="reject-once", name="Reject", kind="reject_once"),
            PermissionOption(option_id="reject-always", name="Always reject", kind="reject_always"),
        ]
        response = await self._conn.request_permission(
            session_id=session_id,
            tool_call=ToolCallUpdate(tool_call_id=call_id, title=name, name=name, raw_input={"command": "ls"}, **said),
            options=options if once else [options[1], options[2]],
        )
        outcome = dump(response.outcome)
        note("permission", tool=name, outcome=outcome)
        allowed = outcome.get("outcome") == "selected" and str(outcome.get("optionId", "")).startswith("allow")
        await self._conn.session_update(session_id=session_id, update=ToolCallStart(tool_call_id=call_id, title=name, name=name, status="in_progress", raw_input={"command": "ls"}))
        await self._conn.session_update(session_id=session_id, update=ToolCallProgress(tool_call_id=call_id, status="completed" if allowed else "failed"))
        if not quiet:
            await self._say(session_id, f"ran {name}" if allowed else f"refused {name}")
        return self._end()

    async def _mcp(self, session_id: str, server: dict[str, Any], method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._requests += 1
        headers = {**server["headers"], "MCP-Protocol-Version": MCP_VERSION, "Mcp-Method": method}
        body = {"jsonrpc": "2.0", "id": self._requests, "method": method, "params": params}
        async with httpx.AsyncClient() as http:
            response = await http.post(server["url"], json=body, headers=headers)
        answer = response.json()
        note("mcp", method=method, params=params, status=response.status_code, response=answer)
        return answer

    async def _say(self, session_id: str, text: str, *, message_id: str | None = None) -> None:
        await self._conn.session_update(
            session_id=session_id, update=AgentMessageChunk(content=TextContentBlock(text=text), message_id=message_id),
        )

    async def _usage(self, session_id: str) -> None:
        await self._conn.session_update(session_id=session_id, update=UsageUpdate(
            used=100, size=200000, cost=Cost(amount=0.01, currency="USD"), field_meta={"_claude/model": "fake-model"},
        ))

    @staticmethod
    def _end() -> PromptResponse:
        return PromptResponse(stop_reason="end_turn", usage=Usage(total_tokens=30, input_tokens=20, output_tokens=10))


if __name__ == "__main__":
    if sys.argv[1:2] == ["conversations"]:
        note("command", argv=sys.argv[1:])
        sys.exit(0)
    asyncio.run(run_agent(FakeAgent(), use_unstable_protocol=True))  # type: ignore[arg-type]
