import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from fastapi import HTTPException
from openai import BadRequestError

from api.endpoints.resume import MAX_RESUME_BYTES, upload_resume
from api.endpoints.sessions import start_session
from database.schemas import StartSessionRequest
from utility.llm import (
    PROVIDER_DEEPSEEK,
    PROVIDER_GEMINI,
    PROVIDER_OPENAI,
    filter_and_sort_models,
    generate_json,
    generate_text,
    resolve_provider,
    stream_text,
)


def _make_bad_request(message: str) -> BadRequestError:
    request = httpx.Request("POST", "https://api.example.com/v1/responses")
    response = httpx.Response(400, request=request, json={"error": {"message": message}})
    return BadRequestError(message=message, response=response, body={"error": {"message": message}})


class ProviderResolutionAndModelFilteringTests(unittest.TestCase):
    def test_resolve_provider_priority(self):
        self.assertEqual(resolve_provider("deepseek", "gpt-6.2-sol", "AIza123"), PROVIDER_DEEPSEEK)
        self.assertEqual(resolve_provider(None, "deepseek-flash", "sk-123"), PROVIDER_DEEPSEEK)
        self.assertEqual(
            resolve_provider(None, "models/gemini-4-carbon", "sk-123"), PROVIDER_GEMINI
        )
        self.assertEqual(resolve_provider(None, None, "AIzaSyTestKey"), PROVIDER_GEMINI)
        self.assertEqual(resolve_provider(None, "gpt-6.2-sol", "sk-proj-123"), PROVIDER_OPENAI)

    def test_openai_model_filter_includes_gpt_6_2_sol_and_future_versions(self):
        raw = [
            "gpt-3.5-turbo",
            "gpt-4o",
            "gpt-4o-audio-preview",
            "gpt-4o-realtime-preview",
            "gpt-5.4-mini",
            "gpt-5.6-terra",
            "gpt-6.2-sol",
            "gpt-6.2-astra",
            "gpt-10.0-nova",
            "ft:gpt-6.2-sol:org:custom:123",
            "text-embedding-3-large",
            "o4-mini",
        ]
        filtered = filter_and_sort_models(raw, PROVIDER_OPENAI)
        self.assertIn("gpt-6.2-sol", filtered)
        self.assertIn("gpt-6.2-astra", filtered)
        self.assertIn("gpt-5.6-terra", filtered)
        self.assertIn("gpt-10.0-nova", filtered)
        self.assertIn("o4-mini", filtered)
        self.assertNotIn("gpt-3.5-turbo", filtered)
        self.assertNotIn("gpt-4o-audio-preview", filtered)
        self.assertNotIn("gpt-4o-realtime-preview", filtered)
        self.assertNotIn("ft:gpt-6.2-sol:org:custom:123", filtered)
        self.assertNotIn("text-embedding-3-large", filtered)
        # Natural numeric descending order: gpt-10 > gpt-6.2-sol > gpt-5.6-terra > gpt-4o
        self.assertLess(filtered.index("gpt-10.0-nova"), filtered.index("gpt-6.2-sol"))
        self.assertLess(filtered.index("gpt-6.2-sol"), filtered.index("gpt-5.6-terra"))
        self.assertLess(filtered.index("gpt-5.6-terra"), filtered.index("gpt-4o"))

    def test_deepseek_model_filter_and_priority(self):
        raw = [
            SimpleNamespace(id="deepseek-v4-pro", output_modalities=["text"]),
            SimpleNamespace(id="deepseek-flash", output_modalities=["text"]),
            SimpleNamespace(id="deepseek-chat", output_modalities=["text"]),
            SimpleNamespace(id="deepseek-audio", output_modalities=["audio"]),
        ]
        filtered = filter_and_sort_models(raw, PROVIDER_DEEPSEEK)
        self.assertEqual(filtered, ["deepseek-flash", "deepseek-v4-pro", "deepseek-chat"])

    def test_gemini_model_filter_strips_prefix_and_sorts(self):
        raw = [
            "models/gemini-2.5-flash",
            "models/gemini-2.5-pro",
            "models/gemini-3.8-flash",
            "models/gemini-4-carbon",
            "models/gemini-deep-research-pro",
            "models/gemini-embedding-2",
            "models/imagen-3.0-generate-002",
            "models/gemini-2.5-flash-tts",
            "models/veo-3.1-generate-preview",
        ]
        filtered = filter_and_sort_models(raw, PROVIDER_GEMINI)
        self.assertEqual(
            filtered,
            ["gemini-4-carbon", "gemini-3.8-flash", "gemini-2.5-pro", "gemini-2.5-flash"],
        )


class UnifiedLlmInvocationTests(unittest.TestCase):
    @patch("utility.llm.create_client")
    def test_openai_gpt_6_2_sol_omits_sampling_params(self, mock_create_client):
        mock_client = MagicMock()
        mock_client.responses.create.return_value = SimpleNamespace(output_text="Explain Raft.")
        mock_create_client.return_value = mock_client

        result = generate_text(
            api_key="sk-test",
            api_provider=PROVIDER_OPENAI,
            model="gpt-6.2-sol",
            instructions="You are an interviewer.",
            prompt="Ask a question.",
            max_output_tokens=500,
            temperature=0.75,
            top_p=0.95,
        )

        self.assertEqual(result, "Explain Raft.")
        call_kwargs = mock_client.responses.create.call_args.kwargs
        self.assertNotIn("temperature", call_kwargs)
        self.assertNotIn("top_p", call_kwargs)
        self.assertEqual(call_kwargs["reasoning"], {"effort": "low"})
        self.assertGreaterEqual(call_kwargs["max_output_tokens"], 2048)

    @patch("utility.llm.create_client")
    def test_openai_retries_without_sampling_params_on_400(self, mock_create_client):
        mock_client = MagicMock()
        mock_client.responses.create.side_effect = [
            _make_bad_request(
                "Unsupported parameter: 'temperature' is not supported with this model"
            ),
            SimpleNamespace(output_text="What is MVCC?"),
        ]
        mock_create_client.return_value = mock_client

        result = generate_text(
            api_key="sk-test",
            api_provider=PROVIDER_OPENAI,
            model="gpt-5.4-mini",
            instructions="Interviewer",
            prompt="Ask",
            max_output_tokens=500,
            temperature=0.7,
            top_p=0.95,
        )

        self.assertEqual(result, "What is MVCC?")
        self.assertEqual(mock_client.responses.create.call_count, 2)
        second_kwargs = mock_client.responses.create.call_args_list[1].kwargs
        self.assertNotIn("temperature", second_kwargs)
        self.assertNotIn("top_p", second_kwargs)

    @patch("utility.llm.create_client")
    def test_deepseek_streaming_ignores_reasoning_and_empty_chunks(self, mock_create_client):
        mock_client = MagicMock()
        chunks = [
            SimpleNamespace(
                id="chatcmpl-1",
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, reasoning_content="thinking...")
                    )
                ],
            ),
            SimpleNamespace(
                id="chatcmpl-1",
                choices=[SimpleNamespace(delta=SimpleNamespace(content="How does "))],
            ),
            SimpleNamespace(
                id="chatcmpl-1",
                choices=[SimpleNamespace(delta=SimpleNamespace(content="epoll work?"))],
            ),
            SimpleNamespace(id="chatcmpl-1", choices=[]),
        ]
        mock_client.chat.completions.create.return_value = iter(chunks)
        mock_create_client.return_value = mock_client

        received: list[str] = []
        full_text, response_id = stream_text(
            api_key="sk-ds",
            api_provider=PROVIDER_DEEPSEEK,
            model="deepseek-flash",
            instructions="Interviewer",
            prompt="Ask",
            max_output_tokens=500,
            on_delta=received.append,
        )

        self.assertEqual(full_text, "How does epoll work?")
        self.assertEqual(received, ["How does ", "epoll work?"])
        self.assertEqual(response_id, "chatcmpl-1")

    @patch("utility.llm.create_client")
    def test_deepseek_json_mode_retries_blank_output(self, mock_create_client):
        mock_client = MagicMock()
        mock_client.chat.completions.create.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="   "))]),
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"score": 88}'))]
            ),
        ]
        mock_create_client.return_value = mock_client

        raw = generate_json(
            api_key="sk-ds",
            api_provider=PROVIDER_DEEPSEEK,
            model="deepseek-flash",
            instructions="Evaluate in JSON",
            prompt="Grade answer",
            schema_name="answer_evaluation",
            json_schema={"type": "object", "properties": {"score": {"type": "integer"}}},
            max_output_tokens=2000,
        )

        self.assertEqual(json.loads(raw), {"score": 88})
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)
        kwargs = mock_client.chat.completions.create.call_args.kwargs
        self.assertEqual(kwargs["response_format"], {"type": "json_object"})

    @patch("utility.llm.create_client")
    def test_gemini_json_schema_falls_back_to_json_object_on_400(self, mock_create_client):
        mock_client = MagicMock()
        mock_client.chat.completions.create.side_effect = [
            _make_bad_request("response_format json_schema strict is not supported"),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='```json\n{"projects": []}\n```')
                    )
                ]
            ),
        ]
        mock_create_client.return_value = mock_client

        raw = generate_json(
            api_key="AIzaTest",
            api_provider=PROVIDER_GEMINI,
            model="gemini-4-carbon",
            instructions="Extract projects",
            prompt="Resume text",
            schema_name="resume_projects",
            json_schema={"type": "object", "properties": {"projects": {"type": "array"}}},
            max_output_tokens=1800,
        )

        self.assertEqual(json.loads(raw), {"projects": []})
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)
        second_kwargs = mock_client.chat.completions.create.call_args_list[1].kwargs
        self.assertEqual(second_kwargs["response_format"], {"type": "json_object"})


class SessionAndResumeEndpointTests(unittest.TestCase):
    def test_start_session_missing_user_returns_404_not_500(self):
        class FakeResult:
            def scalar_one_or_none(self):
                return None

        class FakeDB:
            async def execute(self, _stmt):
                return FakeResult()

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                start_session(
                    StartSessionRequest(user_id=999999, position="backend"),
                    db=FakeDB(),  # type: ignore[arg-type]
                )
            )
        self.assertEqual(ctx.exception.status_code, 404)

    def test_resume_max_bytes_allows_over_5mb_and_rejects_over_20mb(self):
        self.assertEqual(MAX_RESUME_BYTES, 20 * 1024 * 1024)

        class FakeUploadFile:
            filename = "big_resume.txt"

            def __init__(self, size: int):
                self._data = b"a" * size

            async def read(self) -> bytes:
                return self._data

        class FakeDB:
            async def scalar(self, _stmt):
                return SimpleNamespace(id=1)

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                upload_resume(
                    user_id=1,
                    openai_api_key="sk-test",
                    openai_model="gpt-6.2-sol",
                    api_provider="openai",
                    language="en",
                    file=FakeUploadFile(MAX_RESUME_BYTES + 1),  # type: ignore[arg-type]
                    db=FakeDB(),  # type: ignore[arg-type]
                )
            )
        self.assertEqual(ctx.exception.status_code, 413)

    @patch("utility.llm.create_client")
    def test_gemini_stream_passes_low_reasoning_effort_and_retries_on_400(self, mock_create_client):
        mock_client = MagicMock()
        mock_client.chat.completions.create.side_effect = [
            _make_bad_request("Unsupported parameter: reasoning_effort is not supported"),
            iter(
                [
                    SimpleNamespace(
                        id="gem-1",
                        choices=[
                            SimpleNamespace(delta=SimpleNamespace(content="Explain attention."))
                        ],
                    )
                ]
            ),
        ]
        mock_create_client.return_value = mock_client

        deltas: list[str] = []
        content, resp_id = stream_text(
            api_key="AIzaTest",
            api_provider=PROVIDER_GEMINI,
            model="gemini-4-carbon",
            instructions="Interviewer",
            prompt="Ask",
            max_output_tokens=500,
            on_delta=deltas.append,
        )

        self.assertEqual(content, "Explain attention.")
        self.assertEqual(deltas, ["Explain attention."])
        self.assertEqual(resp_id, "gem-1")
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)
        first_kwargs = mock_client.chat.completions.create.call_args_list[0].kwargs
        second_kwargs = mock_client.chat.completions.create.call_args_list[1].kwargs
        self.assertEqual(first_kwargs.get("reasoning_effort"), "low")
        self.assertNotIn("reasoning_effort", second_kwargs)

    def test_sse_event_stream_emits_keepalive_heartbeat_while_waiting(self):
        from api.endpoints.questions import _GenerationState, _sse_event_stream

        state = _GenerationState()

        async def _collect():
            events: list[str] = []

            async def _finish_later():
                await asyncio.sleep(0.12)
                state.add_delta("Hello?")
                state.mark_done("Hello?", "resp-1")

            asyncio.create_task(_finish_later())
            async for chunk in _sse_event_stream(
                "q-1",
                state,
                lambda content, resp_id: {
                    "question_id": "q-1",
                    "content": content,
                    "response_id": resp_id,
                },
                heartbeat_interval=0.05,
            ):
                events.append(chunk)
            return events

        events = asyncio.run(_collect())
        self.assertTrue(events[0].startswith("event: init"))
        self.assertIn(": keep-alive\n\n", events)
        self.assertTrue(any(e.startswith("event: final") for e in events))
        self.assertEqual(events[-1], "event: end\ndata: {}\n\n")


if __name__ == "__main__":
    unittest.main()
