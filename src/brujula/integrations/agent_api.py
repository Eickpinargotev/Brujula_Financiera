"""Acceso a OpenAI Responses y ElevenLabs Scribe."""

import json
from pathlib import Path
from typing import Any

import httpx

from .agent_tools import REVIEW, REVIEW_TOOL, TOOLS
from .agent_usage import MODEL, openai_usage, record

PROMPT = Path(__file__).with_name("telegram-agent.md")
STT_MODEL = "scribe_v2"


class ProviderError(RuntimeError):
    """Error acotado que no revela credenciales, mensajes ni transcripciones."""


def response_request(
    prompt: str, context: str, history: list[dict[str, Any]], *,
    max_output_tokens: int = 2400, review: bool = False,
) -> dict[str, Any]:
    return {
        "model": MODEL, "reasoning": {"effort": "none"}, "service_tier": "default",
        "store": False, "max_output_tokens": max_output_tokens,
        "prompt_cache_key": "brujula-telegram-agent",
        "prompt_cache_options": {"mode": "explicit", "ttl": "30m"},
        "tools": [REVIEW_TOOL] if review else TOOLS,
        "parallel_tool_calls": not review,
        "tool_choice": {"type": "function", "name": REVIEW} if review else "auto",
        "input": [
            {"role": "developer", "content": [{
                "type": "input_text", "text": prompt,
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }]},
            {"role": "developer", "content": "Catálogo y fecha actuales:\n" + context},
            *history,
        ],
    }


class AgentAPI:
    def __init__(
        self, client: httpx.AsyncClient, openai_key: str, elevenlabs_key: str, usage_path: Path
    ) -> None:
        self.client = client
        self.openai_key = openai_key
        self.elevenlabs_key = elevenlabs_key
        self.usage_path = usage_path

    async def respond(
        self, context: str, history: list[dict[str, Any]], *, review: bool = False
    ) -> list[dict[str, Any]]:
        if not self.openai_key:
            raise ProviderError("Falta configurar OPENAI_API_KEY en Brújula.")
        try:
            response = await self.client.post(
                "https://api.openai.com/v1/responses",
                headers={"Authorization": f"Bearer {self.openai_key}"},
                json=response_request(PROMPT.read_text(encoding="utf-8"), context, history,
                                      review=review),
            )
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            entry = openai_usage({"status": f"http_{status}"}, error.response.headers.get(
                "x-request-id"
            ))
            record(self.usage_path, entry)
            raise ProviderError(f"OpenAI devolvió un error HTTP {status}.") from None
        except httpx.HTTPError:
            record(self.usage_path, openai_usage({"status": "connection_error"}, None))
            raise ProviderError("No pude consultar OpenAI. Intenta de nuevo.") from None
        except (ValueError, OSError):
            raise ProviderError("No pude consultar OpenAI. Intenta de nuevo.") from None
        record(self.usage_path, openai_usage(body, response.headers.get("x-request-id")))
        if body.get("status") != "completed":
            raise ProviderError(
                "La respuesta de OpenAI quedó incompleta. Divide el pedido y reintenta."
            )
        return list(body["output"])

    async def review(
        self, context: str, history: list[dict[str, Any]], summary: str
    ) -> list[str]:
        output = await self.respond(
            context, [*history, {"role": "developer", "content": (
                "Revisa el resumen que aparece abajo contra todos los pedidos de esta "
                "conversación. Incluye transcripciones y aclaraciones. Una aclaración de un "
                "campo conserva las demás operaciones. Revisa también si falta un ingreso "
                "del mismo tipo que otro ya incluido. Responde con las diferencias.\n\n"
                + summary
            )}], review=True,
        )
        calls = [item for item in output if item.get("type") == "function_call"]
        try:
            if len(calls) == 1 and calls[0].get("name") == REVIEW:
                differences = json.loads(calls[0]["arguments"])["diferencias"]
                if isinstance(differences, list) and all(
                    isinstance(item, str) and item.strip() for item in differences
                ):
                    return differences
        except (KeyError, TypeError, ValueError):
            pass
        raise ProviderError("No pude verificar que el resumen esté completo. Intenta de nuevo.")

    async def transcribe(
        self, audio: bytes, *, name: str, mime: str, seconds: int
    ) -> str:
        if not self.elevenlabs_key:
            raise ProviderError("Falta configurar ELEVENLABS_API_KEY. Puedes escribir tu mensaje.")
        try:
            response = await self.client.post(
                "https://api.elevenlabs.io/v1/speech-to-text",
                headers={"xi-api-key": self.elevenlabs_key},
                data={"model_id": STT_MODEL, "language_code": "es"},
                files={"file": (name, audio, mime)},
                timeout=90,
            )
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as error:
            raise ProviderError(
                f"ElevenLabs devolvió un error HTTP {error.response.status_code}. "
                "Puedes escribir el mensaje."
            ) from None
        except (httpx.HTTPError, ValueError):
            raise ProviderError(
                "No pude transcribir el audio. Puedes escribir el mensaje."
            ) from None
        credits = response.headers.get("character-cost", "")
        record(self.usage_path, {
            "provider": "elevenlabs", "model": STT_MODEL, "seconds": seconds,
            "request_id": response.headers.get("request-id"),
            "transcription_id": body.get("transcription_id"),
            "reported_credits": int(credits) if credits.isdecimal() else None,
        })
        return str(body.get("text") or "").strip()
