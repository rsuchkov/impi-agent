"""Where an impi deployment's agents come from, and what a runtime is told
about the model — shared by the engine's composition root and the CLI, so a
command that reasons about an agent sees the same profiles, defaults and env
the engine would give it.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from crucible.config import RUNTIME_KINDS
from crucible.profiles import FsProfileStore
from crucible.skills import SkillLibrary
from impi.config import ImpiSettings

# Engine-owned agent profiles (e.g. `support`) ship WITH impi, under the package.
BUILTIN_AGENTS_PATH = Path(__file__).parent / "builtin_agents"
# The engine's own checkout root (packages/impi/src/impi/profiles.py -> repo root):
# forwarded to engine agents so support can read the engine source/docs to diagnose.
IMPI_ROOT = Path(__file__).resolve().parents[4]
# The library the engine is built on, where this environment has it installed
# (the package's own directory): its source, and its pages in `docs/`. It is
# not in the checkout — it comes from the package index — so an engine agent
# is told where it is rather than left to guess a site-packages path.
CRUCIBLE_ROOT = Path(str(resources.files("crucible"))).resolve()


def engine_agent_env(agents_path: str) -> dict[str, str]:
    """The variables the engine gives its own agents (``support``) to say
    where things are: the agents they edit, the engine they read, the library
    under it."""
    return {"AGENTS_PATH": agents_path, "IMPI_ROOT": str(IMPI_ROOT), "CRUCIBLE_ROOT": str(CRUCIBLE_ROOT)}


def build_model_env(settings: ImpiSettings, agent: str = "") -> dict[str, str]:
    """The model endpoint forwarded into every runtime process — and, with
    ``agent``, into that agent's: the deployment's endpoint with the agent's own
    (``AGENTS_LLM_*__<AGENT>``, ``Settings.model_env_for``) in place of it, key
    by key. ``LLM_*`` is the engine's one spelling; each driver puts the key
    under the name its runtime reads.

    Empty when a subscription is used — the runtime then authenticates from its
    own login; for pi, LLM_* only feed the optional custom provider extension.
    """
    env: dict[str, str] = {}
    if settings.llm_base_url:
        env["LLM_BASE_URL"] = settings.llm_base_url
    if settings.llm_api_key:
        env["LLM_API_KEY"] = settings.llm_api_key
    if settings.llm_model:
        env["LLM_MODEL"] = settings.llm_model
    if not settings.llm_verify_ssl:
        env["NODE_TLS_REJECT_UNAUTHORIZED"] = "0"
    if agent:
        env.update(settings.model_env_for(agent))
    return env


def open_profile_stores(
    settings: ImpiSettings, library: SkillLibrary, *, agents_path: str | None = None
) -> tuple[FsProfileStore, FsProfileStore]:
    """The user's agents and the engine's own, as two stores.

    Engine-owned agents (support) are always enumerated (not subject to the user
    AGENTS_ENABLED list); the token gate still skips them without a token. Their
    provider/model override the global default so a public checkout still runs.
    """
    user_store = FsProfileStore(
        agents_path or settings.agents_path,
        default_timeout=settings.runtime_timeout,
        default_provider=settings.default_provider,
        default_model=settings.default_model,
        runtimes=RUNTIME_KINDS,
        default_runtime=settings.default_runtime,
        skills_override=settings.skills_for,
        inherit_override=settings.inherited_env_for,
        confinement_override=settings.confinement_for,
        default_fallback_models=settings.default_fallback_model_refs(),
        fallback_models_override=settings.fallback_models_for,
        library=library.path_if_present,
        app_secret_prefixes=settings.APP_SECRET_PREFIXES,
        app_gateways=settings.app_gateway_kinds(),
    )
    engine_store = FsProfileStore(
        str(BUILTIN_AGENTS_PATH),
        default_timeout=settings.runtime_timeout,
        default_provider=settings.support_provider or settings.default_provider,
        default_model=settings.support_model or settings.default_model,
        runtimes=RUNTIME_KINDS,
        default_runtime=settings.default_runtime,
        skills_override=settings.skills_for,
        inherit_override=settings.inherited_env_for,
        confinement_override=settings.confinement_for,
        default_fallback_models=settings.default_fallback_model_refs(),
        fallback_models_override=settings.fallback_models_for,
        library=library.path_if_present,
        app_secret_prefixes=settings.APP_SECRET_PREFIXES,
        app_gateways=settings.app_gateway_kinds(),
    )
    return user_store, engine_store
