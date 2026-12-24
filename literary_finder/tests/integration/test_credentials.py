"""Check request isolation without contacting providers."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from langsmith.run_helpers import get_tracing_context

from literary_finder.api import server
from literary_finder.interface.gradio_app_v3 import analyze_author
from literary_finder.orchestration.graph import LiteraryFinderGraph


def test_parallel_requests_keep_their_own_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "default-books")
    ready = Barrier(2)

    def inspect_clients(
        graph: LiteraryFinderGraph,
        author: str,
    ) -> dict[str, object]:
        ready.wait(timeout=10)
        assert get_tracing_context()["enabled"] is False
        agents = graph.historian, graph.cartographer, graph.legacy_connector
        for agent in agents:
            assert agent.llm.openai_api_key is not None
            assert agent.llm.openai_api_key.get_secret_value() == author
        for agent in (graph.historian, graph.legacy_connector):
            assert agent.search_api.client is not None
            assert agent.search_api.client.api_key == author
        assert graph.cartographer.google_books.api_key == author + "-books"
        assert graph.enable_parallel == (author == "first")
        return {"success": True, "final_report": author}

    with patch.object(LiteraryFinderGraph, "process_author", inspect_clients):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                analyze_author,
                "first",
                True,
                " first ",
                "first-books",
            )
            second = pool.submit(
                analyze_author, "second", False, "second", "second-books"
            )
            assert first.result()[1] == "first"
            assert second.result()[1] == "second"
    assert os.environ["OPENAI_API_KEY"] == "local-test-placeholder"
    assert os.environ["GOOGLE_API_KEY"] == "default-books"


def test_empty_key_cannot_reuse_previous_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY")
    with patch.object(LiteraryFinderGraph, "process_author") as process:
        process.return_value = {"success": True, "final_report": "ok"}
        assert analyze_author("Borges", openai_api_key="temporary")[1] == "ok"
        assert "required" in analyze_author("Borges")[0]
        process.assert_called_once()


def test_api_can_start_and_build_a_custom_graph() -> None:
    with TestClient(server.app) as client:
        assert client.get("/health").json()["graph_initialized"]
        with patch.object(LiteraryFinderGraph, "process_author") as process:
            process.return_value = {"success": True, "final_report": "ok"}
            data = {"author_name": "Borges", "enable_parallel": False}
            response = client.post("/analyze", json=data)
            assert response.status_code == 200
            assert response.json()["final_report"] == "ok"
            process.assert_called_once_with("Borges")


def test_provider_failure_does_not_expose_request_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch.object(
        LiteraryFinderGraph,
        "process_author",
        side_effect=ValueError("private-input"),
    ):
        result = analyze_author("Borges", openai_api_key="private-input")
    assert "failed" in result[0]
    assert "private-input" not in repr(result)
    assert "private-input" not in caplog.text
