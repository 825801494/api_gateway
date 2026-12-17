"""Check the running demo with python tests/test_simple.py."""

import os
from pathlib import Path
from uuid import UUID

import httpx
from dotenv import load_dotenv


def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    api_key = os.environ.get("API_KEY")
    if not api_key:
        raise SystemExit("Set API_KEY in .env to the same key used by the server.")

    port = int(os.environ.get("DEMO_PORT", "8000"))
    url = f"http://127.0.0.1:{port}/process"
    payload = {"request_id": "smoke-test", "message": "hello"}

    response = httpx.post(
        url,
        headers={"X-API-Key": api_key},
        json=payload,
        timeout=5,
        trust_env=False,
    )
    response.raise_for_status()
    assert response.status_code == 200, "Expected HTTP 200."
    assert response.json() == payload, "Response must match the submitted JSON."
    assert UUID(response.headers["X-Request-ID"]).version == 4
    assert response.headers["Cache-Control"] == "no-store"

    print("Smoke test passed:", response.json())


if __name__ == "__main__":
    main()
