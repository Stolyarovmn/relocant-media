"""Fixed, non-content failure coordinates shared by worker and projection."""


class ReviewEvidenceChanged(ValueError):
    """Live source differs from the immutable evidence of one draft."""


REVIEW_FORMAT_CODES = (
    "json_invalid", "missing", "extra_forbidden", "literal_error", "model_type",
    "string_type", "int_type", "list_type", "tuple_type", "string_too_short",
    "too_short", "too_long", "greater_than_equal", "less_than_equal", "greater_than",
    "other",
)


def review_format_summary(value: object) -> dict[str, dict[str, str]]:
    """Публичная диагностика содержит только роль и код из фиксированных списков."""
    if not isinstance(value, dict):
        return {}
    stage, code = value.get("stage"), value.get("code")
    if stage not in ("independent_facts", "independent_utility") or code not in REVIEW_FORMAT_CODES:
        return {}
    return {"review_format": {"stage": stage, "code": code}}


AI_PHASES = frozenset({
    "import_sdk", "initialize_client", "sdk_call", "close_client",
    "http_request", "http_connect", "http_tls", "http_send",
    "http_wait_headers", "http_read_body", "http_body_received",
    "http_error_429", "http_error_4xx", "http_error_5xx", "quota_cooldown",
})
