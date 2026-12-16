import pytest

from src.vacancies import antifraud


@pytest.fixture(autouse=True)
def _disable_groq_throttle_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero out inter-request Groq sleep during tests while preserving retry logic."""
    monkeypatch.setattr(antifraud, "GROQ_MIN_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(antifraud, "_GROQ_LAST_CALL_MONOTONIC", 0.0)
    antifraud._GROQ_LAST_CALL_MONOTONIC_BY_MODEL.clear()
