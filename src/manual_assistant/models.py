"""Talks to the language models. ASSISTANT_PROVIDER picks local Ollama (default, free) or Anthropic."""
import base64
import json
import os
import urllib.error
import urllib.request

OLLAMA = "http://127.0.0.1:11434"
CHAT_MODEL = "qwen3:8b"
PHOTO_MODEL = "qwen3-vl:4b"
EMBED_MODEL = "embeddinggemma"
CLAUDE_MODEL = "claude-opus-5-6"


class ModelError(RuntimeError):
    """The model could not give a usable answer. The message is safe to show to the user."""


def _ollama(path: str, body: dict) -> dict:
    request = urllib.request.Request(OLLAMA + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            return json.load(response)
    except (urllib.error.URLError, TimeoutError) as error:
        raise ModelError("The local model is not answering. Check that Ollama is running.") from error


class LocalModels:
    def chat(self, system: str, user: str, schema: dict, image: bytes | None = None) -> str:
        message = {"role": "user", "content": user}
        if image:
            message["images"] = [base64.b64encode(image).decode()]
        data = _ollama("/api/chat", {
            "model": PHOTO_MODEL if image else CHAT_MODEL, "stream": False, "think": False, "format": schema,
            # Ollama silently cuts a prompt that is longer than num_ctx, so leave room for every page.
            "options": {"temperature": 0, "seed": 7, "num_ctx": 8192, "num_predict": 1500},
            "messages": [{"role": "system", "content": system}, message]})
        # With a fixed format, Ollama puts the photo model's whole reply in "thinking" and leaves "content" empty.
        return data["message"]["content"] or data["message"].get("thinking", "")

    def embed(self, texts: list[str]) -> list[list[float]]:
        return _ollama("/api/embed", {"model": EMBED_MODEL, "input": texts, "dimensions": 256})["embeddings"]


class ClaudeModels(LocalModels):
    """Claude writes and reads photos. Search stays local, because the Anthropic API has no embeddings."""

    def chat(self, system: str, user: str, schema: dict, image: bytes | None = None) -> str:
        import anthropic

        content = [{"type": "text", "text": user}]
        if image:
            source = {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(image).decode()}
            content.insert(0, {"type": "image", "source": source})
        try:
            message = anthropic.Anthropic().beta.messages.create(
                model=CLAUDE_MODEL, max_tokens=16000, system=system,
                messages=[{"role": "user", "content": content}],
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
                # If a safety filter declines a normal repair question, another Claude model answers it.
                betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        except anthropic.APIError as error:
            raise ModelError("Claude is not answering. Try again in a minute.") from error
        if message.stop_reason != "end_turn":
            raise ModelError(f"Claude stopped early ({message.stop_reason}). Try rewording the question.")
        return "".join(block.text for block in message.content if block.type == "text")


def from_environment() -> LocalModels:
    provider = os.environ.get("ASSISTANT_PROVIDER", "ollama")
    choices = {"ollama": LocalModels, "anthropic": ClaudeModels}
    if provider not in choices:
        raise ValueError(f"ASSISTANT_PROVIDER must be one of {sorted(choices)}")
    return choices[provider]()
