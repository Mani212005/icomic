"""Exercise every comic service using strict, hermetic Meta HTTP responses."""

import base64
import hashlib
import json
import struct
import zlib
from io import BytesIO
from uuid import uuid4

import httpx
import jsonschema
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.adapters.factory import build_adapters_from_env
from app.adapters.image.meta import MetaImageAdapter
from app.adapters.language.fake import FakeLanguageAdapter
from app.adapters.language.meta import MetaLanguageAdapter
from app.adapters.language.port import Message
from app.adapters.vision.meta import MetaVisionAdapter
from app.costs import GENERATION_POLICIES
from app.main import create_app
from app.provider_costs import ProviderCostLedger
from app.provider_diagnostics import ProviderDiagnostics


def webp_with_provenance():
    output = BytesIO()
    Image.new("RGB", (3, 2), (20, 60, 90)).save(output, "WEBP", lossless=True)
    data = output.getvalue() + b"JUMB" + struct.pack("<I", 4) + b"c2pa"
    return data[:4] + struct.pack("<I", len(data) - 8) + data[8:]


def test_entire_meta_service_flow_with_webp_and_moderation_costs(tmp_path):
    webp = webp_with_provenance()
    calls = []
    raw_user = str(uuid4())
    hashed_user = hashlib.sha256(raw_user.encode()).hexdigest()

    def respond(request):
        if request.url.path.endswith("/responses/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 100})
        payload = json.loads(request.content)
        assert raw_user.encode() not in request.content
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/chat/completions"):
            assert payload.get("user") in (None, hashed_user)
            assert any(m["role"] in {"user", "tool"} for m in payload["messages"])
            assert payload["max_tokens"] >= 1024 + 32
            content = payload["messages"][-1]["content"]
            stage = (
                {"characters": "analysis", "outline": "outline", "panels": "panels"}.get(
                    json.loads(content).get("operation")
                )
                if content.startswith("{")
                else "moderation"
            )
            policy = GENERATION_POLICIES[stage]
            assert payload["max_tokens"] == policy.answer_tokens + policy.reasoning_reserve
            assert payload["reasoning_effort"] == policy.effort
            answer = FakeLanguageAdapter().complete(
                "fake",
                [Message(role=m["role"], content=m["content"]) for m in payload["messages"]],
            )
            operation = json.loads(content).get("operation") if content.startswith("{") else None
            if operation in {"characters", "outline", "panels"}:
                output_format = payload["response_format"]
                assert output_format["type"] == "json_schema"
                assert output_format["json_schema"]["name"] == operation
                jsonschema.validate(json.loads(answer), output_format["json_schema"]["schema"])
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 50,
                        "completion_tokens_details": {"reasoning_tokens": 20},
                    },
                },
            )
        assert request.url.path.endswith("/responses")
        assert payload["user"] == hashed_user
        assert payload["input"][0]["role"] == "user"
        for part in payload["input"][0]["content"]:
            if part["type"] == "input_image":
                assert (
                    part["image_url"] == "data:image/webp;base64," + base64.b64encode(webp).decode()
                )
        return httpx.Response(
            200,
            json={
                "output": [
                    {"type": "image_generation_call", "result": base64.b64encode(webp).decode()}
                ]
            },
        )

    ledger = ProviderCostLedger(
        2, prior="0.017006", reserve="0.0196245", path=tmp_path / "costs.json"
    )
    kwargs = {
        "api_key": "mock-key",
        "base_url": "http://mock.meta.internal/v1",
        "transport": httpx.MockTransport(respond),
        "cost_ledger": ledger,
    }
    adapters = build_adapters_from_env()
    adapters.language = MetaLanguageAdapter(**kwargs, cost_stage="language")
    adapters.image = MetaImageAdapter(**kwargs, cost_stage="image")
    adapters.cost_ledger = ledger
    app = create_app(adapters)
    client = TestClient(app)
    project, character, chapter, page = [str(uuid4()) for _ in range(4)]
    common = {"hashed_user_id": hashed_user, "project_id": project}

    def post(operation, **payload):
        request = {**common, "job_id": str(uuid4()), **payload}
        response = client.post("/internal/v1/" + operation, json=request)
        assert response.status_code == 200, response.text
        return response.json(), request

    moderation, req = post("moderate-prompt", prompt="A bird returns home.")
    status = client.get(f"/internal/v1/job/{req['job_id']}/status").json()
    assert status["actual_cost"] == 0.0003375
    # Redelivery does not invoke or bill the provider again.
    before = len(calls)
    assert client.post("/internal/v1/moderate-prompt", json=req).json() == moderation
    assert len(calls) == before
    blocked, blocked_req = post("moderate-prompt", prompt="nsfw")
    assert blocked["blocked"] is True
    assert client.get(f"/internal/v1/job/{blocked_req['job_id']}/status").json()["actual_cost"] == 0

    analysis, _ = post("analyze-script", script="A bird returns home.", target_chapter_count=1)
    reference, _ = post(
        "generate-character-reference",
        character_id=character,
        character_name="Nia",
        prompt="An explorer",
        style="storybook",
    )
    outline, _ = post(
        "generate-chapter-outline",
        script="A bird returns home.",
        chapter_count=1,
        approved_characters=analysis["character_profiles"],
    )
    panels, _ = post(
        "generate-panel-text",
        chapter_id=chapter,
        chapter_number=1,
        chapter_title=outline["chapters"][0]["title"],
        chapter_summary="A safe return",
        characters=["Nia"],
    )
    draft, _ = post(
        "generate-draft-sketch",
        page_id=page,
        page_number=1,
        panels=panels["panels"],
        style="storybook",
        character_reference_image_urls=[reference["image_url"]],
    )
    painted, _ = post(
        "generate-painted-page",
        page_id=page,
        page_number=1,
        variant="draft-conditioned",
        draft_image_url=draft["image_url"],
        panels=panels["panels"],
        style="storybook",
        character_reference_image_urls=[reference["image_url"]],
    )
    for result in (reference, draft, painted):
        assert result["image_url"].endswith(".webp")
        assert adapters.storage.get(result["image_url"]) == webp
        assert adapters.storage.get_content_type(result["image_url"]) == "image/webp"
    assert len([p for p in calls[-1][1]["input"][0]["content"] if p["type"] == "input_image"]) == 2
    exported, _ = post(
        "assemble-pdf",
        title="Bird & Sea",
        page_size="A4",
        include_ai_disclosure=True,
        pages=[
            {
                "page_number": 1,
                "image_url": painted["image_url"],
                "provenance_metadata": painted["provenance_metadata"],
            }
        ],
    )
    pdf = adapters.storage.get(exported["pdf_url"])
    assert pdf.startswith(b"%PDF-")
    assert exported["page_count"] == 2
    assert b"/EmbeddedFiles" in pdf and webp in pdf
    assert b"Bird &amp; Sea" in pdf
    rgb = zlib.compress(bytes((20, 60, 90)) * 6)
    assert rgb in pdf
    report = ledger.report()
    assert len(report["calls"]) == 7
    assert report["unpriced_calls"] == 0
    assert abs(report["actual_spend_usd"] - (4 * 0.0003375 + 3 * 0.01)) < 1e-12
    saved = (tmp_path / "costs.json").read_text()
    assert "A bird" not in saved and "mock-key" not in saved


def test_vision_uses_hashed_attribution_with_mock_transport():
    raw_user = str(uuid4())
    hashed_user = hashlib.sha256(raw_user.encode()).hexdigest()
    requests = []

    def respond(request):
        requests.append(request)
        assert json.loads(request.content)["user"] == hashed_user
        assert raw_user.encode() not in request.content
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}
        )

    vision = MetaVisionAdapter(
        api_key="fixture-vision-credential",
        base_url="https://vision.invalid/v1",
        transport=httpx.MockTransport(respond),
    )
    assert vision.review("", webp_with_provenance(), "Review", hashed_user_id=hashed_user) == "OK"
    assert len(requests) == 1


@pytest.mark.parametrize("interrupted", [False, True])
def test_worker_correlates_safe_errors_with_opt_in_diagnostics(tmp_path, caplog, interrupted):
    secret = "fixture-provider-credential"
    raw_user = str(uuid4())
    prompt = "private prompt sentinel"
    response_text = f"provider story sentinel; user={raw_user}; secret={secret}".encode()

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield response_text
            raise httpx.RemoteProtocolError("fixture stream interrupted")

    def respond(request):
        assert request.headers["authorization"] == f"Bearer {secret}"
        if interrupted:
            return httpx.Response(200, stream=Interrupted())
        return httpx.Response(400, json={"error": {"message": response_text.decode()}})

    adapters = build_adapters_from_env()
    adapters.diagnostics = ProviderDiagnostics(tmp_path / "diagnostics")
    adapters.image = MetaImageAdapter(
        api_key=secret,
        base_url="https://image.invalid/v1",
        transport=httpx.MockTransport(respond),
        diagnostics=adapters.diagnostics,
        max_retries=0,
    )
    job_id = str(uuid4())
    with caplog.at_level("INFO"):
        response = TestClient(create_app(adapters)).post(
            "/internal/v1/generate-character-reference",
            json={
                "job_id": job_id,
                "project_id": str(uuid4()),
                "hashed_user_id": hashlib.sha256(raw_user.encode()).hexdigest(),
                "character_id": str(uuid4()),
                "character_name": "Nia",
                "prompt": prompt,
                "style": "storybook",
            },
        )
    assert response.status_code >= 400
    code = response.json()["code"]
    assert code == ("OUTCOME_UNKNOWN" if interrupted else "UPSTREAM_ERROR")
    logs = [r.getMessage() for r in caplog.records if r.name == "app.services.worker"]
    assert len(logs) == 1 and f"job_id={job_id}" in logs[0] and f"code={code}" in logs[0]
    for forbidden in (secret, prompt, raw_user, "provider story sentinel"):
        assert forbidden not in caplog.text and forbidden not in response.text

    [file] = (tmp_path / "diagnostics").glob("*.json")
    record = json.loads(file.read_text())
    assert record["job_id"] == job_id
    assert file.stat().st_mode & 0o777 == 0o600
    assert secret not in file.read_text() and prompt not in file.read_text()
    if interrupted:
        assert record["body_saved"] is False and "body" not in record
        assert raw_user not in file.read_text()
    else:
        assert "provider story sentinel" in record["body"]


def test_multicall_script_job_reports_all_observed_provider_usage(tmp_path):
    def respond(request):
        if request.url.path.endswith("/responses/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 100})
        payload = json.loads(request.content)
        answer = FakeLanguageAdapter().complete(
            "fake", [Message(role=m["role"], content=m["content"]) for m in payload["messages"]]
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )

    ledger = ProviderCostLedger(2, path=tmp_path / "costs.json")
    adapters = build_adapters_from_env()
    adapters.language = MetaLanguageAdapter(
        api_key="mock-key",
        base_url="http://mock.meta.internal/v1",
        transport=httpx.MockTransport(respond),
        cost_ledger=ledger,
    )
    adapters.cost_ledger = ledger
    client = TestClient(create_app(adapters))
    job_id = str(uuid4())
    response = client.post(
        "/internal/v1/analyze-script",
        json={
            "job_id": job_id,
            "project_id": str(uuid4()),
            "hashed_user_id": "hash",
            "script": "story " * 1001,
        },
    )
    assert response.status_code == 200, response.text
    status = client.get(f"/internal/v1/job/{job_id}/status").json()
    assert len(ledger.report()["calls"]) == 3
    assert abs(status["actual_cost"] - 3 * 0.0003375) < 1e-12


def test_schema_echo_stops_chunked_analysis_and_retains_failed_job_cost(tmp_path):
    generated = []

    def respond(request):
        if request.url.path.endswith("/responses/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 100})
        payload = json.loads(request.content)
        generated.append(payload)
        answer = FakeLanguageAdapter().complete(
            "fake", [Message(role=m["role"], content=m["content"]) for m in payload["messages"]]
        )
        if len(generated) == 2:
            # A provider can still violate its contract. Never accept a schema
            # document as story data or make another paid call to repair it.
            answer = json.dumps(payload["response_format"]["json_schema"]["schema"])
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )

    ledger = ProviderCostLedger(2, path=tmp_path / "costs.json")
    adapters = build_adapters_from_env()
    adapters.language = MetaLanguageAdapter(
        api_key="mock-key",
        base_url="http://mock.meta.internal/v1",
        transport=httpx.MockTransport(respond),
        cost_ledger=ledger,
    )
    adapters.cost_ledger = ledger
    client = TestClient(create_app(adapters))
    payload = {
        "job_id": str(uuid4()),
        "project_id": str(uuid4()),
        "hashed_user_id": "hash",
        "script": "story " * 1001,
    }
    response = client.post("/internal/v1/analyze-script", json=payload)
    assert response.status_code == 502
    assert response.json()["code"] == "INVALID_PROVIDER_OUTPUT"
    assert "schema_echo" not in response.text
    status = client.get(f"/internal/v1/job/{payload['job_id']}/status").json()
    assert status["status"] == "failed"
    assert status["error_code"] == "INVALID_PROVIDER_OUTPUT"
    assert status["actual_cost"] == ledger.report()["actual_spend_usd"] == 2 * 0.0003375
    assert ledger.report()["unpriced_calls"] == 0
    # Neither a later source chunk nor a redelivery repeats generation.
    assert client.post("/internal/v1/analyze-script", json=payload).status_code == 502
    assert len(generated) == 2
