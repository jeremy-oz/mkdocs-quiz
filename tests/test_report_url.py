"""Playwright tests for the experimental report_url submission-reporting hook.

The docs site is served without ``report_url`` configured, which the plugin
renders as ``reportUrl: null`` in the injected config script. The positive
tests rewrite that to a real endpoint via route interception, so the reporting
code runs exactly as it would on a site built with ``report_url`` set.

``navigator.sendBeacon`` is stubbed to return ``false`` so reports go through
the ``fetch`` fallback, which Playwright route interception can capture.

To run locally:
    pip install -e ".[dev,docs]"
    playwright install chromium
    mkdocs serve --dev-addr 127.0.0.1:8765 &
    pytest tests/test_report_url.py -v
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from playwright.sync_api import Page, Route

BASE_URL = "http://127.0.0.1:8765/mkdocs-quiz"
REPORT_URL = "http://127.0.0.1:8765/api/event"


@pytest.fixture(autouse=True)
def clear_local_storage(page: Page) -> None:
    """Clear localStorage before each test to avoid persisted quiz state."""
    page.goto(BASE_URL)
    page.evaluate("window.localStorage.clear()")


def enable_reporting(page: Page, page_url: str) -> list[dict[str, Any]]:
    """Set up reporting on a docs page and return the list of captured events.

    Rewrites ``reportUrl: null`` in the served HTML to point at REPORT_URL,
    stubs sendBeacon to force the fetch fallback, and captures every JSON
    payload POSTed to the report endpoint.
    """
    events: list[dict[str, Any]] = []

    def serve_with_report_url(route: Route) -> None:
        response = route.fetch()
        body = response.text().replace("reportUrl: null", f'reportUrl: "{REPORT_URL}"')
        assert body != response.text(), "Expected reportUrl: null in the served page"
        route.fulfill(response=response, body=body)

    def capture_event(route: Route) -> None:
        events.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=204)

    page.add_init_script("Object.defineProperty(navigator, 'sendBeacon', { value: () => false });")
    page.route(page_url, serve_with_report_url)
    page.route(REPORT_URL, capture_event)
    return events


def get_question_text(quiz: Any) -> str:
    """Get the question text of a quiz element the same way quiz.js does."""
    return quiz.locator(".quiz-question").evaluate("(el) => el.textContent.trim()")


class TestReportUrlEnabled:
    """One POST per fresh submission, payload matching the edbase event contract."""

    def test_single_choice_payload(self, page: Page) -> None:
        """Auto-submitted single-choice quiz reports a contract-shaped payload."""
        page_url = f"{BASE_URL}/multiple-choice/"
        events = enable_reporting(page, page_url)
        page.goto(page_url)
        page.wait_for_selector(".quiz")
        page.evaluate("window.localStorage.setItem('edbase-handle', 'test-student')")

        quiz = page.locator(".quiz").first
        correct_input = quiz.locator('input[data-correct="true"]')
        answer_value = correct_input.get_attribute("value")

        with page.expect_request(REPORT_URL):
            correct_input.click()

        assert len(events) == 1
        payload = events[0]
        assert payload == {
            "handle": "test-student",
            "source": "mkdocs",
            "lesson": None,
            "context": "/mkdocs-quiz/multiple-choice/",
            "type": "quiz",
            "question": get_question_text(quiz),
            "answer": answer_value,
            "correct": True,
            "ts": payload["ts"],
        }
        assert isinstance(payload["ts"], int)

    def test_multi_choice_answers_joined(self, page: Page) -> None:
        """Multi-choice answers are joined with ' | '; missing handle is null."""
        page_url = f"{BASE_URL}/multiple-choice/"
        events = enable_reporting(page, page_url)
        page.goto(page_url)
        page.wait_for_selector(".quiz")

        checkbox_quiz = None
        for q in page.locator(".quiz").all():
            if q.locator('input[type="checkbox"]').count() > 0:
                checkbox_quiz = q
                break
        assert checkbox_quiz is not None, "No checkbox quiz found on the page"

        correct_inputs = checkbox_quiz.locator('input[data-correct="true"]').all()
        assert len(correct_inputs) > 1, "Need multiple correct answers for this test"
        values = [inp.get_attribute("value") for inp in correct_inputs]
        for inp in correct_inputs:
            inp.check()

        with page.expect_request(REPORT_URL):
            checkbox_quiz.locator('button[type="submit"]').click()

        assert len(events) == 1
        payload = events[0]
        assert payload["handle"] is None
        assert payload["type"] == "quiz"
        assert payload["answer"] == " | ".join(values)
        assert payload["correct"] is True

    def test_fill_in_blank_wrong_answer(self, page: Page) -> None:
        """Fill-in-the-blank reports the typed values with correct: false."""
        page_url = f"{BASE_URL}/fill-in-blank/"
        events = enable_reporting(page, page_url)
        page.goto(page_url)
        page.wait_for_selector(".quiz")

        quiz = page.locator(".quiz").first
        quiz.locator(".quiz-blank-input").first.fill("definitely_wrong_answer_xyz")

        with page.expect_request(REPORT_URL):
            quiz.locator('button[type="submit"]').click()

        assert len(events) == 1
        payload = events[0]
        assert payload["source"] == "mkdocs"
        assert payload["context"] == "/mkdocs-quiz/fill-in-blank/"
        assert payload["question"] == get_question_text(quiz)
        assert payload["answer"] == "definitely_wrong_answer_xyz"
        assert payload["correct"] is False

    def test_no_report_on_local_storage_restore(self, page: Page) -> None:
        """Reloading a page with saved quiz state must not fire another report."""
        page_url = f"{BASE_URL}/multiple-choice/"
        events = enable_reporting(page, page_url)
        page.goto(page_url)
        page.wait_for_selector(".quiz")

        quiz = page.locator(".quiz").first
        with page.expect_request(REPORT_URL):
            quiz.locator('input[data-correct="true"]').click()
        assert len(events) == 1

        # Reload: state is restored from localStorage, no submit happens
        page.reload()
        page.wait_for_selector(".quiz")
        feedback = page.locator(".quiz").first.locator(".quiz-feedback")
        feedback.wait_for(state="visible", timeout=3000)
        page.wait_for_timeout(500)

        assert len(events) == 1, "Restoring saved state must not report an event"


class TestReportUrlDisabled:
    """With report_url unset (the default), submitting fires no network request."""

    def test_no_request_on_submit(self, page: Page) -> None:
        posts: list[str] = []
        page.on(
            "request",
            lambda request: posts.append(request.url) if request.method == "POST" else None,
        )

        page.goto(f"{BASE_URL}/multiple-choice/")
        page.wait_for_selector(".quiz")

        quiz = page.locator(".quiz").first
        quiz.locator('input[data-correct="true"]').click()
        quiz.locator(".quiz-feedback").wait_for(state="visible", timeout=3000)
        page.wait_for_timeout(500)

        assert posts == [], f"Expected no POST requests on submit, got: {posts}"
