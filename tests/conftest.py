"""All tests talk HTTP to a running stack, exactly like the graders do.

BASE_URL points at the local test stack by default. Against the live link run only the contract file:
  BASE_URL=https://... pytest tests/test_contract.py
"""
import os

import httpx
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8090")


@pytest.fixture(scope="session")
def http():
    with httpx.Client(base_url=BASE_URL, timeout=60) as client:
        yield client


@pytest.fixture
def new_team(http):
    """new_team(rpm=3) returns auth headers for a brand new team."""
    def make(**limits):
        response = http.post("/api/eval/team", json=limits)
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['api_key']}"}
    return make


@pytest.fixture
def chat(http):
    """chat(headers, "text", stream=..., tools=...) posts one chat completion."""
    def send(headers, content, extra_headers=None, **body):
        messages = content if isinstance(content, list) else [{"role": "user", "content": content}]
        return http.post("/v1/chat/completions", headers={**headers, **(extra_headers or {})},
                         json={"model": "auto", "messages": messages, **body})
    return send
