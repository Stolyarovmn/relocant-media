import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

import httpx
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_gpt_fallback_service import seed_fallback

from relocant_media.ai.openai_responses import MODEL, OpenAIResponsesProvider
from relocant_media.ai.provider import StructuredOutputError
from relocant_media.ops.hosted_gpt_fallback import run_hosted_fallback
from relocant_media.ops.server_cycle import ServerAI, prepare_reviewed
from relocant_media.services.editorial import _document
from relocant_media.services.material_lifecycle import adopt_fallback_request
from relocant_media.storage.models import Base


def main():
    key = os.environ["OPENAI_API_KEY"]
    started = monotonic()
    now = datetime.now(UTC)
    starts = (now + timedelta(days=1)).strftime("%d.%m.%Y.")
    usage = []
    repair_failures = []

    def record_usage(response):
        if response.request.url.path != "/v1/responses":
            return
        response.read()
        response_format = json.loads(response.request.content)["text"]["format"]
        counts = response.json().get("usage") if response.is_success else None
        usage.append({
            "task": response_format["name"],
            "strict": response_format["strict"],
            "http_status": response.status_code,
            "input": counts["input_tokens"] if counts else 0,
            "cached": counts["input_tokens_details"]["cached_tokens"] if counts else 0,
            "output": counts["output_tokens"] if counts else 0,
            "has_usage": bool(counts),
        })

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        raw, run = seed_fallback(session)
        raw.title = "Planirano isključenje vode na Zvezdari"
        raw.body = (
            f"Zbog planiranih radova na vodovodnoj mreži u Beogradu, na Zvezdari, "
            f"dana {starts} od 08.00 do 18.00 bez vode će biti potrošači u "
            "Dimitrija Tucovića, od broja 141 do broja 149. "
            "Za najnužnije potrebe za pijaćom vodom obezbeđena je autocisterna."
        )
        raw.published_at = raw.ingested_at = now - timedelta(minutes=5)
        run.scheduled_for = run.started_at = run.finished_at = now - timedelta(minutes=4)
        assert adopt_fallback_request(session, raw.id, now=now)
        session.commit()
        snapshot, cycle_id = _document(raw), run.id

    with TemporaryDirectory() as output_folder:
        output = Path(output_folder)
        with httpx.Client(
            trust_env=False, event_hooks={"response": [record_usage]},
        ) as client, patch(
            "relocant_media.ops.server_cycle.fetch_documents", return_value=(snapshot,),
        ):
            reserve = OpenAIResponsesProvider(client, key)
            provider = ServerAI(reserve, provider_name="openai", model_id=MODEL)

            def prepare(raw_id):
                try:
                    return prepare_reviewed(engine, raw_id, provider, output, public_only=True)
                except StructuredOutputError as error:
                    cause = error.__cause__
                    repair_failures.append({
                        "reason": str(error),
                        "fields": [{"field": list(item["loc"]), "error": item["type"]}
                                   for item in cause.errors(include_input=False)
                                   ] if isinstance(cause, ValidationError) else [],
                    })
                    raise

            outcome = run_hosted_fallback(
                engine, cycle_id, check_access=reserve.check_access,
                can_start=reserve.can_start, clock=lambda: now,
                prepare=prepare,
            )
    engine.dispose()
    totals = Counter()
    for row in usage:
        for field in ("input", "cached", "output"):
            totals[field] += row[field]
    print(json.dumps({
        "measurement": "single_fixture_editorial_cycle",
        "model": MODEL,
        "status": outcome["status"],
        "materials": [{key: value for key, value in item.items()
                       if key in {"status", "reason", "error_type"}}
                      for item in outcome["materials"]],
        "responses": usage,
        "format_errors": repair_failures,
        "totals": dict(totals),
        "wall_seconds": round(monotonic() - started, 1),
    }, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
