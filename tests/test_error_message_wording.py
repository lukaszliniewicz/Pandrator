"""Server error answers say project, not session, outside sign-in flows."""

from __future__ import annotations

import ast
import logging
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandrator.web.sessions.session_routes as session_routes
from pandrator.web.api import create_app
from pandrator.web.http.request_errors import IMPOSSIBLE_RESPONSE_MESSAGE

WEB = Path(__file__).resolve().parents[1] / "pandrator" / "web"

# Sign-in, account and sharing-of-sign-in flows legitimately speak of browser
# and visitor sessions.
ALLOWED_MODULES = frozenset(
    {
        "auth.py",
        "account_routes.py",
        "accounts/browser_auth.py",
        "accounts/browser_sessions.py",
        "accounts/actor_authorization.py",
        "accounts/administration.py",
        "accounts/job_authorization.py",
        "accounts/commands.py",
        "accounts/execution_actor.py",
        "credentials.py",
        "public_link_routes.py",
        "public_link_http.py",
        "public_links/authorization.py",
        "public_links/reviews.py",
        "public_links/service.py",
        "projects/sharing_contracts.py",
        "projects/sharing_queries.py",
        "projects/sharing_routes.py",
        "project_sharing_routes.py",
    }
)

ERROR_ANSWER_CALLS = frozenset({"error_response", "DispatchError", "not_found_response"})
SESSION_WORD = re.compile(r"\bsessions?\b", re.I)
TECHNICAL_CONTEXT = re.compile(r"sign|visitor|database|SQL", re.I)


def string_parts(node: ast.AST) -> list[tuple[str, int]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [(node.value, node.lineno)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return string_parts(node.left) + string_parts(node.right)
    return []


def message_nodes(call: ast.Call) -> list[ast.AST]:
    name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
    if name == "error_response":
        args = call.args[1:3]
        keywords = [item.value for item in call.keywords if item.arg in {"message", "description"}]
        return args + keywords
    if name in {"DispatchError", "not_found_response"}:
        return list(call.args[1:2])
    if name == "__init__" and any(
        isinstance(node, ast.Call) and getattr(node.func, "id", None) == "super"
        for node in ast.walk(call)
    ):
        return list(call.args)
    return []


class ErrorWordingTests(unittest.TestCase):
    def test_error_answer_messages_do_not_call_a_project_a_session(self):
        offenders: list[str] = []
        for path in sorted(WEB.rglob("*.py")):
            relative = str(path.relative_to(WEB))
            if relative in ALLOWED_MODULES or "migrations/versions" in relative:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                for argument in message_nodes(node):
                    for text, line in string_parts(argument):
                        if SESSION_WORD.search(text) and not TECHNICAL_CONTEXT.search(text):
                            offenders.append(f"{relative}:{line} {text!r}")
        self.assertEqual([], offenders)

    def test_impossible_state_answer_is_one_shared_sentence(self):
        self.assertEqual(
            "Something went wrong. Reload the page; details are in Activity & logs.",
            IMPOSSIBLE_RESPONSE_MESSAGE,
        )

    def test_unexpected_error_returns_shared_sentence_and_logs_detail(self):
        with tempfile.TemporaryDirectory() as root:
            app = create_app(
                data_root=root,
                testing=False,
                background_maintenance=False,
            )
            database = app.extensions["pandrator"]["database"]
            issued = app.extensions["pandrator"]["auth"].create_api_token(
                "tester", scopes=["app.read"]
            )
            token = (
                issued
                if isinstance(issued, str)
                else next(item for item in issued if isinstance(item, str) and len(item) > 20)
            )
            records: list[logging.LogRecord] = []

            class Collector(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    records.append(record)

            collector = Collector()
            app.logger.addHandler(collector)
            self.addCleanup(app.logger.removeHandler, collector)

            def broken(*args, **kwargs):
                raise RuntimeError("Internal handle marker mismatch 731")

            with patch.object(session_routes, "list_session_records", broken):
                response = app.test_client().get(
                    "/api/v1/sessions",
                    headers={"Authorization": "Bearer " + token},
                )
            self.assertEqual(500, response.status_code)
            body = response.get_json()["error"]
            self.assertEqual("internal_error", body["code"])
            self.assertEqual(IMPOSSIBLE_RESPONSE_MESSAGE, body["message"])
            self.assertNotIn("Internal handle marker mismatch 731", body["message"])
            technical = [
                record
                for record in records
                if "Internal handle marker mismatch 731" in record.getMessage()
            ]
            self.assertTrue(technical)
            self.assertEqual(logging.ERROR, technical[0].levelno)
            # Windows removes no file that is still open.
            database.dispose()


if __name__ == "__main__":
    unittest.main()
