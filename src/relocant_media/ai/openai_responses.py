"""Ограниченный HTTP-адаптер GPT для редакционного резерва."""

import json
import time
from copy import deepcopy
from typing import Any

import httpx

from relocant_media.ai.provider import StructuredOutputError

API = "https://api.openai.com/v1"
MODEL = "gpt-5.4-mini"
MAX_CALLS = 24
MIN_CALLS_TO_START = 6
MAX_INPUT_BYTES = 192 * 1024
MAX_OUTPUT_TOKENS = 8_192
MAX_SECONDS = 420


class OpenAIReserveError(RuntimeError):
    """Безопасная причина, пригодная для журнала Actions."""


class OpenAICycleBudgetExceeded(OpenAIReserveError):
    """The next request was stopped locally, before contacting the provider."""


class OpenAIQuotaUnavailable(OpenAIReserveError):
    """Лимит провайдера приостановил автоматический резерв."""


def _strict_extraction_schema(response_schema: dict[str, Any]) -> dict[str, Any]:
    """Схемы RankingResult и ClaimSet с обязательными полями и исходными enum ссылок."""
    schema = deepcopy(response_schema)
    for obj in (schema, *schema.get("$defs", {}).values()):
        properties = obj.setdefault("properties", {})
        obj["required"] = list(properties)
        obj["additionalProperties"] = False
        for field in properties.values():
            field.pop("default", None)
    return schema


def _bind_public_rank_retry(schema: dict[str, Any], prompt: str) -> bool:
    """№25113. Только коррекция отбора одной статьи с уже закреплённым источником."""
    definitions = schema.get("$defs", {})
    citation = definitions.get("SelectionCitation", {}).get("properties", {})
    fields = schema["properties"]
    if ("SelectionBrief" not in definitions or "selection" not in fields
            or "should_process" not in fields
            or not all(len(citation.get(key, {}).get("enum", [])) == 1
                       for key in ("source_id", "url"))):
        return False
    try:
        request = json.loads(prompt)
    except ValueError:
        return False
    if (not isinstance(request, dict) or not request.get("correction")
            or not request.get("city_profile") or request.get("content_type")):
        return False
    del fields["selection"], fields["should_process"]
    fields["decision"] = {"anyOf": [
        {"type": "object", "properties": {"process": {"$ref": "#/$defs/SelectionBrief"}},
         "required": ["process"], "additionalProperties": False},
        {"type": "string", "enum": ["reject"]},
    ]}
    schema["required"] = list(fields)
    return True


def _unpack_rank_retry(answer: str, *, reconsidered: bool) -> str:
    """Восстановить обычный RankingResult без догадок о решении или его основании."""
    try:
        data = json.loads(answer)
    except ValueError:
        data = None
    fields = {"relevance", "confidence", "category", "rationale", "decision"}
    if reconsidered:
        fields.add("objection")
    if (isinstance(data, dict) and set(data) == fields
            and (not reconsidered or data["objection"] in ("action_only", "other"))):
        decision = data.pop("decision")
        if decision == "reject":
            return json.dumps({**data, "should_process": False, "selection": None})
        if (isinstance(decision, dict) and set(decision) == {"process"}
                and isinstance(decision["process"], dict)):
            return json.dumps({**data, "should_process": True, "selection": decision["process"]})
    raise StructuredOutputError("Нет однозначного решения при повторном отборе",
                                stage="rank", invalid_fields=("selection",))


class OpenAIResponsesProvider:
    def __init__(self, client: httpx.Client, key: str) -> None:
        self._client = client
        self._headers = {"Authorization": f"Bearer {key}"}
        self._deadline = time.monotonic() + MAX_SECONDS
        self.calls = 0
        self.call_limit = MAX_CALLS
        self.unavailable = False
        self.stop_reason: str | None = None

    def _request(
        self, method: str, path: str, *, payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        remaining = self._deadline - time.monotonic()
        if self.unavailable:
            raise OpenAIReserveError("Срок или доступность резерва исчерпаны")
        if remaining < 1:
            self.stop_reason = "time_budget"
            raise OpenAICycleBudgetExceeded(self.stop_reason)
        if method == "POST":
            self.calls += 1
        try:
            reply = self._client.request(
                method, f"{API}/{path}", headers=self._headers, json=payload,
                timeout=min(40, remaining),
            )
        except httpx.HTTPError:
            self.unavailable = True
            raise OpenAIReserveError("Сбой соединения с OpenAI") from None
        if reply.status_code != 200:
            code = reply.status_code
            self.unavailable = code in {401, 403, 404, 429} or code >= 500
            if code == 429:
                raise OpenAIQuotaUnavailable("OpenAI HTTP 429")
            raise OpenAIReserveError(f"OpenAI HTTP {reply.status_code}")
        try:
            result = reply.json()
        except ValueError:
            raise OpenAIReserveError("Некорректный JSON OpenAI") from None
        if not isinstance(result, dict):
            raise OpenAIReserveError("Некорректная структура ответа OpenAI")
        return result

    def check_access(self) -> None:
        """Проверить авторизацию до получения попытки материала."""
        self._request("GET", "models/" + MODEL)

    def share_unused_calls(self, previous: int, remaining: int) -> None:
        """Только для остатка дополнительного прохода. Таймер не перезапускается."""
        if (type(previous) is int and 0 < previous < MAX_CALLS
                and type(remaining) is int and 1 <= remaining <= 5
                and self.call_limit == MAX_CALLS and 5 <= self.calls <= MAX_CALLS
                and not self.unavailable and self.stop_reason is None):
            self.call_limit += min(MAX_CALLS - previous, MIN_CALLS_TO_START * remaining)

    def can_start(self) -> bool:
        """Запомнить причину отказа в момент проверки, до следующего обращения к часам."""
        if self.unavailable:
            self.stop_reason = "provider_unavailable"
        elif self.calls + MIN_CALLS_TO_START > self.call_limit:
            self.stop_reason = "call_budget"
        elif time.monotonic() + 40 >= self._deadline:
            self.stop_reason = "time_budget"
        else:
            self.stop_reason = None
        return self.stop_reason is None

    def generate_json(self, *, task: str, system_instruction: str, prompt: str,
                      response_schema: dict[str, Any]) -> str:
        if self.unavailable:
            raise OpenAIReserveError("Срок или доступность резерва исчерпаны")
        if self.calls >= self.call_limit:
            self.stop_reason = "call_budget"
            raise OpenAICycleBudgetExceeded(self.stop_reason)
        # При извлечении фактов из одной открытой статьи схема уже привязана к
        # её source_id и URL. Дословность цитат отдельно проверяет конвейер.
        strict_extraction = task in {"rank", "claims"}
        if strict_extraction:
            response_schema = _strict_extraction_schema(response_schema)
        rank_retry = task == "rank" and _bind_public_rank_retry(response_schema, prompt)
        if rank_retry:
            system_instruction += (
                "\nФормат повторной оценки. Решение укажи только в decision. "
                "При should_process=true верни в decision объект с единственным ключом "
                "process и полным обоснованием selection в его значении. "
                "При should_process=false укажи в decision строку reject. "
                "Если доказательств недостаточно, откажи. Не выдумывай факты или цитаты."
            )
        payload = {
            "model": MODEL, "instructions": system_instruction, "input": prompt,
            "store": False, "max_output_tokens": MAX_OUTPUT_TOKENS,
            "text": {"format": {"type": "json_schema", "name": task,
                                "schema": response_schema,
                                "strict": strict_extraction or task == "repair_draft"}},
        }
        if len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_INPUT_BYTES:
            raise OpenAIReserveError("Слишком большой вход GPT")
        result = self._request("POST", "responses", payload=payload)
        if result.get("status") != "completed" or not isinstance(result.get("output"), list):
            raise OpenAIReserveError("OpenAI не завершил структурированный ответ")
        output = [part for item in result["output"] if isinstance(item, dict)
                  and item.get("type") == "message" and isinstance(item.get("content"), list)
                  for part in item["content"] if isinstance(part, dict)]
        if (len(output) != 1 or output[0].get("type") != "output_text"
                or not isinstance(answer := output[0].get("text"), str) or not answer.strip()):
            raise OpenAIReserveError("OpenAI не вернул один текстовый результат")
        return (_unpack_rank_retry(
            answer, reconsidered="objection" in response_schema["properties"],
        ) if rank_retry else answer)
