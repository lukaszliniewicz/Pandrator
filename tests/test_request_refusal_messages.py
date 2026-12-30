"""Refused requests name the field and the reason, never the sent value."""

from __future__ import annotations

import tempfile
import unittest

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from pandrator.web.api import create_app
from pandrator.web.http.request_errors import validation_error_message


class _Sample(BaseModel):
    name: str = Field(max_length=255)
    cues: list[dict]

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        if value == "forbidden":
            raise ValueError("That name is already used.")
        return value


class ValidationMessageTests(unittest.TestCase):
    def test_names_at_most_three_fields_with_one_based_positions(self):
        try:
            _Sample.model_validate(
                {
                    "name": "x" * 400,
                    "cues": [{"text": "ok"}, "bad", "bad", "bad"],
                }
            )
        except ValidationError as error:
            message = validation_error_message(error)
        else:
            self.fail("expected a ValidationError")
        self.assertEqual(
            "name: should have at most 255 characters; "
            "cues.2: should be a valid dictionary; "
            "cues.3: should be a valid dictionary",
            message,
        )

    def test_keeps_our_validator_sentence_and_drops_value_error_prefix(self):
        with self.assertRaises(ValidationError) as caught:
            _Sample.model_validate({"name": "forbidden", "cues": []})
        self.assertEqual(
            "name: That name is already used.",
            validation_error_message(caught.exception),
        )

    def test_error_without_location_returns_reason_alone(self):
        class Root(BaseModel):
            a: int

            @model_validator(mode="after")
            def check(self):
                raise ValueError("Root value is not allowed.")

        with self.assertRaises(ValidationError) as caught:
            Root.model_validate({"a": 1})
        self.assertEqual("Root value is not allowed.", validation_error_message(caught.exception))

    def test_never_repeats_the_sent_value(self):
        secret = "sk-very-secret-key-value"
        with self.assertRaises(ValidationError) as caught:
            _Sample.model_validate({"name": secret, "cues": [secret]})
        self.assertNotIn(secret, validation_error_message(caught.exception))


class RefusalRouteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.app = create_app(
            data_root=self.temporary.name,
            testing=False,
            background_maintenance=False,
        )
        self.services = self.app.extensions["pandrator"]
        # Windows removes no file that is still open.
        self.addCleanup(self.services["database"].dispose)
        self.session_id = self.services["sessions"].create("Refusal project").id
        issued = self.services["auth"].create_api_token(
            "tester", scopes=["app.read", "app.write", "app.run"]
        )
        token = (
            issued
            if isinstance(issued, str)
            else next(item for item in issued if isinstance(item, str) and len(item) > 20)
        )
        self.headers = {"Authorization": "Bearer " + token}
        self.client = self.app.test_client()

    def test_global_handler_names_the_field_and_keeps_details(self):
        response = self.client.post(
            "/api/v1/sessions",
            json={"name": "x" * 400, "workflow_kind": "audiobook"},
            headers=self.headers,
        )
        body = response.get_json()["error"]
        self.assertEqual(422, response.status_code)
        self.assertEqual("validation_error", body["code"])
        self.assertEqual("name: should have at most 255 characters", body["message"])
        self.assertEqual(["name"], body["details"][0]["loc"])

    def test_local_mappers_name_the_field_without_echoing_input(self):
        cases = [
            (
                "recast preview",
                "POST",
                f"/api/v1/sessions/{self.session_id}/generation-recast/preview",
                {"nonsense": "SECRET-INPUT"},
                "nonsense",
            ),
            (
                "recast start",
                "POST",
                f"/api/v1/sessions/{self.session_id}/generation-recast",
                {"nonsense": "SECRET-INPUT"},
                "nonsense",
            ),
            (
                "project folder create",
                "POST",
                "/api/v1/project-folders",
                {"name": "x" * 900},
                "name",
            ),
            (
                "performance preview",
                "POST",
                f"/api/v1/sessions/{self.session_id}/performance-plans/plan-1/preview",
                {"nonsense": "SECRET-INPUT"},
                "nonsense",
            ),
            (
                "generation controls",
                "PUT",
                f"/api/v1/sessions/{self.session_id}/generation-controls",
                {"nonsense": "SECRET-INPUT"},
                "nonsense",
            ),
            (
                "speech selection",
                "POST",
                f"/api/v1/sessions/{self.session_id}/speech-plan/selection-preview",
                {"nonsense": "SECRET-INPUT"},
                "revision_id",
            ),
            (
                "source change preview",
                "POST",
                f"/api/v1/sessions/{self.session_id}/sources/change-preview",
                {"nonsense": "SECRET-INPUT"},
                "nonsense",
            ),
        ]
        for label, method, url, body, field in cases:
            with self.subTest(route=label):
                response = self.client.open(url, method=method, json=body, headers=self.headers)
                answer = response.get_json()
                if answer is None:
                    self.fail(f"{label}: non-JSON answer {response.status_code}")
                error = answer["error"]
                self.assertEqual(422, response.status_code)
                self.assertEqual("validation_error", error["code"])
                self.assertIn(field, error["message"])
                self.assertNotIn("SECRET-INPUT", error["message"])
                self.assertNotIn("1 validation error for", error["message"])


if __name__ == "__main__":
    unittest.main()
