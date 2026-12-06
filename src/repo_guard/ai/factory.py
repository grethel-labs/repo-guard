"""Building the client for a stored model endpoint."""

from __future__ import annotations

from repo_guard.ai.anthropic import AnthropicChat
from repo_guard.ai.chat import ChatModel, ModelError
from repo_guard.ai.openai import OpenAIChat

APIS = ("openai", "anthropic")


def build_model(api: str, base_url: str, model: str, *, key: str, ca_pem: str = "") -> ChatModel:
    if not model:
        raise ModelError("no model id is set; repo-guard never picks a model on its own")
    if api == "openai":
        if not base_url:
            raise ModelError("an OpenAI-compatible endpoint needs its address")
        return OpenAIChat(base_url, model, key=key, ca_pem=ca_pem)
    if api == "anthropic":
        if not key:
            raise ModelError("the Claude API needs a key")
        return AnthropicChat(base_url, model, key=key, ca_pem=ca_pem)
    raise ModelError(f"unknown model API: {api}")
