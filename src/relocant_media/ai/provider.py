from typing import Any, Protocol


class StructuredOutputError(RuntimeError):
    def __init__(
        self, message: str, *, stage: str | None = None, invalid_fields: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.invalid_fields = invalid_fields


class StructuredAIProvider(Protocol):
    def generate_json(
        self,
        *,
        task: str,
        system_instruction: str,
        prompt: str,
        response_schema: dict[str, Any],
    ) -> str: ...
