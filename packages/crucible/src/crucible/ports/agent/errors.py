# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Runtime-agnostic agent errors + the user-facing text shown when a run fails.

A concrete runtime subclasses these so flows can catch the generic types without
depending on the runtime. Two of them exist only to be told apart in chat: the
engine being out of capacity and the runtime being unreachable are not the
model's fault, and saying "the model is unavailable" sends somebody to look in
the wrong place.
"""

import re


class AgentError(Exception):
    """Base class for any agent-runtime failure."""


class AgentTimeout(AgentError):
    """A turn did not produce a final result within the allotted time."""


class AgentOverBudget(AgentTimeout):
    """A turn spent more than its token budget and was stopped — after the
    model had been told once to round off. A limit of the agent's own, not a
    failure of the runtime's."""


class AgentStalled(AgentTimeout):
    """The runtime stopped reporting anything mid-turn — no text, no reasoning,
    no tool activity — for longer than the turn's idle limit, while no tool was
    running and nobody was being waited on. Told apart from the time limit
    because a stall is a model or a process that hung, not a turn that worked
    long."""


class AgentBusy(AgentTimeout):
    """No capacity to start a turn — every slot is taken. A timeout in the sense
    the caller cares about (nothing ran, try later), but nothing is wrong with
    the model or the runtime."""


class AgentUnavailable(AgentError):
    """Whatever runs the agent could not be reached or started. A deployment
    fault, not a model one: the fix is bringing something back up."""


# Texts surfaced to the user when the runtime fails or has nothing.
TIMEOUT_MESSAGE = (
    "This turn ran past its time limit and was stopped. What it had done by then "
    "is kept; ask me to go on."
)
STALLED_MESSAGE = (
    "The model stopped responding in the middle of this turn, so I stopped it. "
    "Ask again."
)
OVER_BUDGET_MESSAGE = (
    "This turn used more than its token budget and was stopped. What it did "
    "stands; ask again for what is left, in a smaller step."
)
INTERNAL_ERROR_MESSAGE = "Sorry, something broke on my side. Please try again later."
STOPPED_MESSAGE = "Stopped at your request. What was done so far stays."
QUOTA_MESSAGE = (
    "The model refused this turn: the usage limit for this deployment is spent. "
    "It will answer again once the quota resets or somebody tops it up."
)
CREDENTIALS_MESSAGE = (
    "The model would not accept this deployment's credentials — somebody has to "
    "sign in again before I can answer."
)
CONTEXT_MESSAGE = (
    "This conversation has grown past what the model will accept in one go. "
    "Start a new one and I will have room again."
)
BUSY_MESSAGE = (
    "I am at capacity right now — every runtime slot is busy with another "
    "conversation. Try again in a minute."
)
UNAVAILABLE_MESSAGE = (
    "The runtime that answers for me is not reachable, so nothing ran. This one "
    "is for whoever looks after the deployment."
)
MODEL_UNAVAILABLE_MESSAGE = (
    "The model's service is not answering right now — nothing is wrong with "
    "your request. Try again in a minute."
)

# What a provider's own wording looks like. Matching text is a heuristic and is
# meant to be: the string comes from somebody else's API and nobody versions it.
# Getting a match wrong costs a less specific sentence, never a wrong action —
# every branch here says "this turn did not happen" and differs only in what to
# do about it, so the fallback below is always a safe answer.
_QUOTA = re.compile(
    r"usage limit|quota|rate.?limit|too many requests|\b429\b|insufficient_quota|"
    r"credit balance|billing",
    re.I,
)
_CREDENTIALS = re.compile(
    r"no api key|api key|unauthor|\b401\b|authentication|invalid[_ ]api|"
    r"not logged in|/login|expired token",
    re.I,
)
_CONTEXT = re.compile(
    r"context[_ ]length|maximum context|context window|too many tokens|"
    r"prompt is too long",
    re.I,
)
# The model's service failing or out of reach: a 5xx it answered with (a
# status at the start of the provider's message), its words for one, or a
# connection that never completed. Checked after the kinds above, which a
# 5xx-shaped body may also name. The connection words (fetch failed, socket
# hang up, ECONNREFUSED…) are how today's runtime, on Node, reports a
# transport failure: a runtime in another language says it in its own words,
# and its driver would add them here or map them to these.
_MODEL_UNAVAILABLE = re.compile(
    r"(?:^|:\s*)5\d\d\b|service unavailable|bad gateway|gateway time-?out|overloaded|"
    r"internal server error|connection error|request timed out|fetch failed|socket hang up|"
    r"econnrefused|econnreset|etimedout|enotfound|eai_again",
    re.I,
)


# The kinds of failure a notice can report, as codes a client may act on: a
# chat gateway shows the sentence, a program on the other end of an API reads
# the code and words it itself (a banner, a retry, a "sign in again" button).
# Stable names, not the sentences — the sentences may be reworded.
NOTICE_RUNTIME_UNAVAILABLE = "runtime_unavailable"
NOTICE_BUSY = "busy"
NOTICE_QUOTA = "quota"
NOTICE_CREDENTIALS = "credentials"
NOTICE_CONTEXT = "context"
NOTICE_TIMEOUT = "timeout"
NOTICE_STALLED = "stalled"
NOTICE_OVER_BUDGET = "over_budget"
NOTICE_MODEL_UNAVAILABLE = "model_unavailable"
# The application entitled the conversation to a model the agent's profile
# does not allow (``ports.entitlement.ModelNotAllowed``): nothing ran.
NOTICE_MODEL_NOT_ALLOWED = "model_not_allowed"
NOTICE_AGENT_ERROR = "agent_error"
# Not a failure: a person stopped the turn. Listed with the codes a client acts
# on because that is what it is for the client — the turn ended early, by request.
NOTICE_STOPPED = "stopped"
# Not failures either: the turn ran and ended with nothing said, or with an
# answer the model's length limit cut.
NOTICE_EMPTY_ANSWER = "empty_answer"
NOTICE_TRUNCATED = "truncated"
# Every code above: the notices that say how a turn ended — the engine's own,
# a closed set. A notice with any other code is something else said in the
# conversation: a turn that was not admitted, a tool's note about the turn.
TURN_END_NOTICES = frozenset({
    NOTICE_RUNTIME_UNAVAILABLE, NOTICE_BUSY, NOTICE_QUOTA, NOTICE_CREDENTIALS, NOTICE_CONTEXT, NOTICE_TIMEOUT,
    NOTICE_STALLED, NOTICE_OVER_BUDGET, NOTICE_MODEL_UNAVAILABLE, NOTICE_MODEL_NOT_ALLOWED, NOTICE_AGENT_ERROR,
    NOTICE_STOPPED, NOTICE_EMPTY_ANSWER, NOTICE_TRUNCATED,
})


def notice_for(error: Exception) -> tuple[str, str]:
    """The (code, sentence) a person — or a program — should get for this failure.

    The cause is never shown verbatim. A notice is an ordinary message in the
    conversation, so everyone present reads it, and a provider's error carries
    model names, account identifiers and whatever the runtime left on stderr.
    The detail belongs in the log, where the operator is; what belongs here is
    which KIND of thing went wrong, because that is what decides who fixes it.
    """
    if isinstance(error, AgentUnavailable):
        return NOTICE_RUNTIME_UNAVAILABLE, UNAVAILABLE_MESSAGE
    if isinstance(error, AgentBusy):
        return NOTICE_BUSY, BUSY_MESSAGE
    text = str(error)
    if _QUOTA.search(text):
        return NOTICE_QUOTA, QUOTA_MESSAGE
    if _CREDENTIALS.search(text):
        return NOTICE_CREDENTIALS, CREDENTIALS_MESSAGE
    if _CONTEXT.search(text):
        return NOTICE_CONTEXT, CONTEXT_MESSAGE
    if _MODEL_UNAVAILABLE.search(text):
        return NOTICE_MODEL_UNAVAILABLE, MODEL_UNAVAILABLE_MESSAGE
    if isinstance(error, AgentOverBudget):
        return NOTICE_OVER_BUDGET, OVER_BUDGET_MESSAGE
    if isinstance(error, AgentStalled):
        return NOTICE_STALLED, STALLED_MESSAGE
    if isinstance(error, AgentTimeout):
        return NOTICE_TIMEOUT, TIMEOUT_MESSAGE
    return NOTICE_AGENT_ERROR, INTERNAL_ERROR_MESSAGE


def message_for(error: Exception) -> str:
    """The sentence alone — see ``notice_for``."""
    return notice_for(error)[1]
