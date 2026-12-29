"""The application's own settings: what it adds to the engine's."""

import pytest
from pydantic import ValidationError

from impi.config import ImpiSettings


def test_a_support_provider_needs_a_model_from_somewhere() -> None:
    def impi(**over) -> ImpiSettings:
        return ImpiSettings(_env_file=None, integrations_port=8423, **over)  # pyright: ignore[reportCallIssue]

    with pytest.raises(ValidationError, match="SUPPORT_PROVIDER is set .* but SUPPORT_MODEL is not"):
        impi(support_provider="openai-codex", default_model="")
    assert impi(support_provider="openai-codex", support_model="gpt-5.5").support_model == "gpt-5.5"
    # Each falls back on its own: the default model completes it.
    assert impi(support_provider="openai-codex", default_model="gpt-5.5").support_provider == "openai-codex"
