"""
Thin client for Ollama's local REST API.

Ollama runs as a background service on localhost:11434.
All calls stay on the machine — nothing leaves the air-gap.
"""

import json
import requests
from typing import Optional

OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL = "llama3.2:3b"
REQUEST_TIMEOUT = 120  # CPU inference on a 3B model can take 20-60s, give it room


def is_ollama_running() -> bool:
    try:
        resp = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=5)
        return resp.status_code == 200
    except requests.ConnectionError:
        return False


def list_available_models() -> list:
    try:
        resp = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=5)
        resp.raise_for_status()
        return [m["name"] for m in resp.json().get("models", [])]
    except Exception:
        return []


def generate(prompt: str, model: str = DEFAULT_MODEL, system_prompt: Optional[str] = None) -> str:
    """
    Sends a prompt to Ollama and returns the response as a plain string.
    Uses the non-streaming endpoint so we get the full response in one shot.
    """
    if not is_ollama_running():
        raise ConnectionError(
            "Ollama is not running. Start it with: ollama serve "
            "(or open the Ollama desktop app)"
        )

    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": {
            "temperature": 0.3,    # low temperature for consistent, structured output
            "num_predict": 1024,   # enough tokens for a detailed step-by-step plan
        }
    }

    if system_prompt:
        payload["system"] = system_prompt

    resp = requests.post(
        f"{OLLAMA_BASE_URL}/api/generate",
        json=payload,
        timeout=REQUEST_TIMEOUT
    )
    resp.raise_for_status()

    return resp.json().get("response", "").strip()


def generate_structured_json(prompt: str, model: str = DEFAULT_MODEL, system_prompt: Optional[str] = None) -> dict:
    """
    Asks Ollama to return JSON and parses the result.
    Falls back gracefully if the model returns malformed JSON.
    """
    json_system = (
        (system_prompt or "") +
        "\n\nCRITICAL: Your response must be valid JSON only. "
        "Do not include any text, explanation, or markdown fences outside the JSON object."
    )

    raw = generate(prompt, model=model, system_prompt=json_system)

    # models sometimes wrap in ```json ... ``` despite being told not to
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # return a safe fallback structure rather than crashing the pipeline
        return {
            "explanation": raw,
            "steps": [],
            "rollback_plan": "Manual rollback required — see raw explanation.",
            "risk_level": "medium",
            "parse_error": True
        }


if __name__ == "__main__":
    print("Checking Ollama status...")
    if is_ollama_running():
        print("Ollama is running.")
        models = list_available_models()
        print(f"Available models: {models}")
        test = generate("Explain BGP in one sentence.", model=DEFAULT_MODEL)
        print(f"Test response: {test}")
    else:
        print("Ollama is NOT running. Start it before proceeding.")
