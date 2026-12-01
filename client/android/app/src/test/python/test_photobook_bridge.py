from __future__ import annotations

import base64
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import photobook_bridge
from instaloader.exceptions import (
    AbortDownloadException,
    BadResponseException,
    ConnectionException,
    LoginRequiredException,
    PrivateProfileNotFollowedException,
    QueryReturnedBadRequestException,
    QueryReturnedNotFoundException,
    TooManyRequestsException,
)
from requests import Response, Session
from requests.exceptions import SSLError, Timeout


class _FakeContext:
    def __init__(self) -> None:
        self.username = None
        self.iphone_support = True
        self.cookies: dict[str, str] = {}
        self.errors: list[str] = []
        self.metadata_response: dict[str, object] = {}
        self.iphone_response: dict[str, object] = {"items": []}
        self.metadata_calls: list[tuple[str, dict[str, object]]] = []
        self.iphone_calls: list[tuple[str, dict[str, object]]] = []

    def error(self, message: str) -> None:
        self.errors.append(message)

    @property
    def is_logged_in(self) -> bool:
        return self.username is not None

    def doc_id_graphql_query(
        self,
        doc_id: str,
        variables: dict[str, object],
        referer: str | None = None,
        web_api: bool = False,
    ) -> dict[str, object]:
        del referer, web_api
        self.metadata_calls.append((doc_id, variables))
        return self.metadata_response

    def get_iphone_json(
        self,
        path: str,
        params: dict[str, object],
    ) -> dict[str, object]:
        self.iphone_calls.append((path, params))
        return self.iphone_response


class _FakeLoader:
    def __init__(self) -> None:
        self.context = _FakeContext()
        self.loaded_session: tuple[str, dict[str, str]] | None = None

    def load_session(self, username: str, cookies: dict[str, str]) -> None:
        self.context.username = username
        self.context.cookies = dict(cookies)
        self.loaded_session = (username, dict(cookies))

    def save_session(self) -> dict[str, str]:
        return {
            **self.context.cookies,
            "sessionid": "refreshed-session",
            "csrftoken": "refreshed-csrf",
        }


class PinnedWheelIntegrationTest(unittest.TestCase):
    """Exercise the actual wheel parser, not a mocked Post.from_shortcode."""

    def _fetch_page(self, page, shortcode="PublicPost"):
        loader = photobook_bridge.instaloader.Instaloader(
            max_connection_attempts=1, request_timeout=30.0, quiet=True, sleep=False,
        )
        self.addCleanup(loader.close)
        with (
            patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
            patch.object(loader.context, "get_page_data", return_value=page) as read_page,
            patch.object(Session, "send") as unexpected_request,
            patch.object(loader, "load_session") as read_session,
        ):
            try:
                return json.loads(photobook_bridge.fetch_post(shortcode))
            finally:
                read_session.assert_not_called()
                unexpected_request.assert_not_called()
                read_page.assert_called_once_with(f"p/{shortcode}/")

    def test_real_anonymous_parser_serializes_public_media(self) -> None:
        for media in (_iphone_media(is_private=False), _iphone_reel(), _iphone_sidecar()):
            for caption in (None, {}, {"text": None}, {"text": "caption"}):
                with self.subTest(code=media["code"], caption=caption):
                    result = self._fetch_page(_page({**media, "caption": caption}), media["code"])
                    self.assertIsNone(result["refreshedSession"])
                    post = result["post"]
                    self.assertEqual(post["caption"], "caption" if caption and caption.get("text") else "")
                    self.assertEqual(post["authorAvatarUrl"], media["user"]["profile_pic_url"])
                    self.assertEqual(post["locationName"], "Shanghai")
                    self.assertEqual(post["sourceUrl"],
                                     f"https://www.instagram.com/{'reel' if media['media_type'] == 2 else 'p'}/{media['code']}/")
                    self.assertEqual([item["mediaType"] for item in post["media"]],
                                     ["image", "video"] if media["media_type"] == 8 else
                                     ["video" if media["media_type"] == 2 else "image"])

    def test_only_explicit_page_gate_can_request_session(self) -> None:
        self.assertEqual(self._fetch_page(_page(None)), {"sessionProbeRequired": True})
        for page in ([], [{"other": {}}], [{"xig_polaris_media": None}],
                     [{"xig_polaris_media": {"future_gate": True}}],
                     *(_page(value) for value in (False, [], {}, "unexpected"))):
            with self.subTest(page=page):
                with self.assertRaises(RuntimeError) as caught:
                    self._fetch_page(page)
                self.assertEqual(json.loads(str(caught.exception))["code"], "UNSUPPORTED_RESPONSE")

    def test_embedded_privacy_must_be_explicit_without_profile_lookup(self) -> None:
        media = _iphone_media(is_private=False)
        for private in (True, None, "false", 0):
            with self.subTest(private=private):
                user = {**media["user"], "is_private": private}
                if private is None:
                    del user["is_private"]
                with self.assertRaises(RuntimeError) as caught:
                    self._fetch_page(_page({**media, "user": user}))
                self.assertEqual(json.loads(str(caught.exception))["code"],
                                 "PRIVATE_POST" if private is True else "UNSUPPORTED_RESPONSE")

    def test_polaris_source_does_not_trust_conflicting_internal_fields(self) -> None:
        private = _iphone_media(is_private=True)
        private["iphone_struct"] = _iphone_media(is_private=False)
        with self.assertRaises(RuntimeError) as caught:
            self._fetch_page(_page(private), private["code"])
        self.assertIn(json.loads(str(caught.exception))["code"], {"PRIVATE_POST", "UNSUPPORTED_RESPONSE"})

    def test_unrecognized_media_fields_cannot_be_archived_as_valid(self) -> None:
        media = _iphone_reel()
        sidecar = _iphone_sidecar()
        for malformed in ({**media, "video_versions": []},
                          {**media, "media_type": True},
                          {**media, "user": {**media["user"], "username": []}},
                          {**sidecar, "carousel_media": [{**sidecar["carousel_media"][0], "media_type": 99}]}):
            with self.subTest(code=malformed["code"]):
                with self.assertRaises(RuntimeError) as caught:
                    self._fetch_page(_page(malformed), malformed["code"])
                self.assertEqual(json.loads(str(caught.exception))["code"], "UNSUPPORTED_RESPONSE")

    def test_real_authenticated_parser_forwards_web_api_and_captures_envelopes(self) -> None:
        for response, expected in (
            (_html_media_error_response(), "probe"),
            (_shortcode_web_info_execution_error_response(), "probe"),
            ({"data": None, "errors": [{"message": "future error"}]}, "probe"),
            ({"data": None, "errors": [{"code": 404}, {"message": "future"}]}, "probe"),
            ({"data": None, "errors": [{"code": 429}]}, "RATE_LIMITED"),
            ({"data": None, "errors": [{"code": 503}]}, "NETWORK_ERROR"),
            ({"data": None, "errors": [{"code": 404}]}, "POST_UNAVAILABLE"),
            ({"data": None, "errors": []}, "UNSUPPORTED_RESPONSE"),
            ({"data": None, "errors": [None]}, "UNSUPPORTED_RESPONSE"),
            ({"data": {"unknown": {}}}, "UNSUPPORTED_RESPONSE"),
        ):
            with self.subTest(response=response):
                loader = photobook_bridge.instaloader.Instaloader(
                    max_connection_attempts=1, request_timeout=30.0, quiet=True,
                )
                self.addCleanup(loader.close)
                with (
                    patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
                    patch.object(loader.context, "doc_id_graphql_query", return_value=response) as query,
                    patch.object(Session, "send") as unexpected_request,
                ):
                    if expected == "probe":
                        result = json.loads(photobook_bridge.fetch_post("PublicPost", _session_json()))
                        self.assertEqual(result, {"mediaInfoRequired": True})
                    else:
                        with self.assertRaises(RuntimeError) as caught:
                            photobook_bridge.fetch_post("PublicPost", _session_json())
                        self.assertEqual(json.loads(str(caught.exception))["code"], expected)
                    self.assertEqual(query.call_count, 1)
                    self.assertTrue(query.call_args.kwargs["web_api"])
                    unexpected_request.assert_not_called()


class BridgePayloadTest(unittest.TestCase):
    def test_health_check_reports_pinned_runtime(self) -> None:
        payload = json.loads(photobook_bridge.health_check())

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["instaloaderVersion"], "4.16.1")
        self.assertEqual(
            payload["upstreamCommit"],
            "1edcfb49130506d222d53ea283ae94334f99252c",
        )

    def test_serializes_sidecar_without_downloading_media(self) -> None:
        media = _iphone_sidecar()
        media["code"] = "Abc_123"
        media["carousel_media"][1]["video_duration"] = 3.25
        post = photobook_bridge.instaloader.Post.from_iphone_struct(_FakeContext(), media)

        payload = photobook_bridge._post_payload(post, expected_shortcode="Abc_123", from_media_info=True)

        self.assertEqual(payload["sourcePostId"], "Abc_123")
        self.assertEqual(payload["authorUsername"], "author")
        self.assertEqual(payload["authorDisplayName"], "Author")
        self.assertEqual(payload["locationName"], "Shanghai")
        self.assertEqual([item["mediaType"] for item in payload["media"]], ["image", "video"])
        self.assertEqual(payload["media"][1]["durationMs"], 3250)

    def test_rejects_mismatched_shortcode(self) -> None:
        post = SimpleNamespace(shortcode="Other")
        with self.assertRaises(RuntimeError) as caught:
            photobook_bridge._post_payload(post, expected_shortcode="Expected")
        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "SOURCE_MISMATCH")

    def test_missing_optional_location_does_not_abort_payload(self) -> None:
        media = _iphone_media(is_private=False)
        del media["location"]
        post = photobook_bridge.instaloader.Post.from_iphone_struct(_FakeContext(), media)
        payload = photobook_bridge._post_payload(post, expected_shortcode="PublicPost", from_media_info=True)

        self.assertIsNone(payload["locationName"])


class SessionBridgeTest(unittest.TestCase):
    def test_parses_complete_cookie_header_without_exposing_secret(self) -> None:
        cookies = photobook_bridge._cookies_from_header(
            "sessionid=session-secret; csrftoken=csrf-value; ds_user_id=123; rur=ASH"
        )

        self.assertEqual(cookies["sessionid"], "session-secret")
        self.assertEqual(cookies["csrftoken"], "csrf-value")
        self.assertEqual(cookies["rur"], "ASH")

        with self.assertRaises(RuntimeError) as caught:
            photobook_bridge._cookies_from_header(
                "sessionid=must-not-leak; ds_user_id=123"
            )
        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "LOGIN_INCOMPLETE")
        self.assertNotIn("must-not-leak", str(caught.exception))

    def test_validates_browser_session_with_authenticated_current_user(self) -> None:
        def respond(request, **kwargs):
            del kwargs
            response = Response()
            response.url = request.url
            response.request = request
            response.headers["Content-Type"] = "application/json"
            authorization = request.headers.get("authorization", "")
            credentials = (
                json.loads(base64.b64decode(authorization.removeprefix("Bearer IGT:2:")))
                if authorization.startswith("Bearer IGT:2:")
                else None
            )
            authenticated = (
                request.url == "https://i.instagram.com/api/v1/accounts/current_user/"
                and credentials == {"ds_user_id": "123", "sessionid": "session-value"}
                and request.headers.get("ig-intended-user-id") == "123"
            )
            response.status_code = 200 if authenticated else 401
            response._content = json.dumps(
                {"status": "ok", "user": {"pk": 123, "username": "verified_user"}}
                if authenticated else {"status": "fail", "message": "login_required"}
            ).encode()
            return response

        with (
            patch.object(Session, "send", side_effect=respond),
            patch.object(photobook_bridge.instaloader.InstaloaderContext, "do_sleep"),
        ):
            payload = json.loads(photobook_bridge.validate_session(
                "sessionid=session-value; csrftoken=csrf-value; ds_user_id=123; mid=device-value"
            ))

        self.assertEqual(payload["username"], "verified_user")
        self.assertEqual(payload["cookies"]["sessionid"], "session-value")
        self.assertEqual(payload["cookies"]["mid"], "device-value")

    def test_validation_rejects_missing_account_cookie_before_request(self) -> None:
        with patch.object(Session, "send") as send:
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.validate_session("sessionid=session-value; csrftoken=csrf-value")
        self.assertEqual(json.loads(str(caught.exception))["code"], "LOGIN_INCOMPLETE")
        send.assert_not_called()

    def test_validation_rejects_unverified_or_mismatched_identity(self) -> None:
        for user in (None, [], {}, {"pk": 456, "username": "other_user"},
                     {"pk": 123, "username": " "}, {"pk": 123, "username": True}):
            with self.subTest(user=user):
                with self.assertRaises(RuntimeError) as caught:
                    self._validate_http_response(200, {"status": "ok", "user": user})
                self.assertEqual(json.loads(str(caught.exception))["code"], "UNSUPPORTED_RESPONSE")

    def test_validation_classifies_http_failures_without_exposing_credentials(self) -> None:
        cases = (
            (429, {"status": "fail", "message": "slow down"}, "RATE_LIMITED"),
            (400, {"status": "fail", "message": "feedback_required"}, "RATE_LIMITED"),
            (401, {"status": "fail", "message": "login_required"}, "LOGIN_VALIDATION_FAILED"),
            (403, {"status": "fail"}, "LOGIN_VALIDATION_FAILED"),
            (400, {"status": "fail", "message": "challenge_required"}, "LOGIN_VALIDATION_FAILED"),
            (503, {"status": "fail", "message": "unavailable"}, "NETWORK_ERROR"),
            (404, {"status": "fail"}, "UNSUPPORTED_RESPONSE"),
            (200, "<html>homepage</html>", "UNSUPPORTED_RESPONSE"),
        )
        for status, response, expected_code in cases:
            with self.subTest(status=status, response=response):
                with self.assertRaises(RuntimeError) as caught:
                    self._validate_http_response(status, response)
                self.assertEqual(json.loads(str(caught.exception))["code"], expected_code)
                self.assertNotIn("session-value", str(caught.exception))

    def test_validation_preserves_transport_errors_without_logging_secrets(self) -> None:
        for failure in (Timeout("session-value"), SSLError("session-value")):
            with self.subTest(failure=type(failure).__name__):
                captured = io.StringIO()
                with (
                    patch.object(Session, "send", side_effect=failure),
                    patch.object(photobook_bridge.instaloader.InstaloaderContext, "do_sleep"),
                    redirect_stdout(captured), redirect_stderr(captured),
                ):
                    with self.assertRaises(RuntimeError) as caught:
                        photobook_bridge.validate_session(
                            "sessionid=session-value; csrftoken=csrf-value; ds_user_id=123"
                        )
                self.assertEqual(json.loads(str(caught.exception))["code"], "NETWORK_ERROR")
                self.assertNotIn("session-value", str(caught.exception) + captured.getvalue())

    def _validate_http_response(self, status, payload):
        def respond(request, **kwargs):
            del kwargs
            response = Response()
            response.status_code = status
            response.reason = "Fixture"
            response.url = request.url
            response.request = request
            response._content = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            response.headers["Content-Type"] = "application/json"
            return response

        with (
            patch.object(Session, "send", side_effect=respond),
            patch.object(photobook_bridge.instaloader.InstaloaderContext, "do_sleep"),
        ):
            return json.loads(photobook_bridge.validate_session(
                "sessionid=session-value; csrftoken=csrf-value; ds_user_id=123"
            ))

    def test_fetch_returns_no_session_for_anonymous_request(self) -> None:
        loader = _FakeLoader()
        post = _post(is_private=False)
        with (
            patch.object(
                photobook_bridge.instaloader, "Instaloader", return_value=loader
            ) as loader_factory,
            patch.object(
                photobook_bridge.instaloader.Post,
                "from_shortcode",
                return_value=post,
            ),
        ):
            payload = json.loads(photobook_bridge.fetch_post("PublicPost"))

        self.assertEqual(payload["post"]["sourcePostId"], "PublicPost")
        self.assertIsNone(payload["refreshedSession"])
        self.assertIsNone(loader.loaded_session)
        loader_factory.assert_called_once_with(
            max_connection_attempts=1,
            request_timeout=30.0,
            quiet=True,
        )

    def test_authenticated_fetch_loads_and_refreshes_session(self) -> None:
        loader = _FakeLoader()
        post = _post(is_private=False)
        session = json.dumps(
            {
                "username": "archive_user",
                "cookies": {
                    "sessionid": "old-session",
                    "csrftoken": "old-csrf",
                },
            }
        )
        with (
            patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
            patch.object(
                photobook_bridge.instaloader.Post,
                "from_shortcode",
                return_value=post,
            ),
        ):
            payload = json.loads(photobook_bridge.fetch_post("PublicPost", session))

        self.assertEqual(loader.loaded_session[0], "archive_user")
        self.assertEqual(payload["refreshedSession"]["cookies"]["sessionid"], "refreshed-session")

    def test_anonymous_auth_http_status_requests_session_probe(self) -> None:
        for status, reason in ((401, "Unauthorized"), (403, "Forbidden")):
            with self.subTest(status=status):
                loader = _FakeLoader()
                with (
                    patch.object(
                        photobook_bridge.instaloader,
                        "Instaloader",
                        return_value=loader,
                    ),
                    patch.object(
                        photobook_bridge.instaloader.Post,
                        "from_shortcode",
                        side_effect=_wrapped_http_error(status, reason),
                    ),
                ):
                    payload = json.loads(photobook_bridge.fetch_post("PublicPost"))

                self.assertEqual(payload, {"sessionProbeRequired": True})

    def test_anonymous_login_wall_requests_session_probe(self) -> None:
        loader = _FakeLoader()
        with (
            patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
            patch.object(
                photobook_bridge.instaloader.Post,
                "from_shortcode",
                side_effect=LoginRequiredException("Redirected to login page"),
            ),
        ):
            payload = json.loads(photobook_bridge.fetch_post("PublicPost"))

        self.assertEqual(payload, {"sessionProbeRequired": True})

    def test_authenticated_shortcode_web_info_execution_error_stages_media_info(self) -> None:
        loader = _FakeLoader()
        loader.context.metadata_response = _shortcode_web_info_execution_error_response()
        with (
            patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
            patch.object(
                photobook_bridge.instaloader.Post,
                "from_shortcode",
                side_effect=_raise_metadata_failure,
            ),
        ):
            payload = json.loads(
                photobook_bridge.fetch_post("PublicPost", _session_json())
            )

        self.assertEqual(len(loader.context.metadata_calls), 1)
        self.assertEqual(loader.context.iphone_calls, [])
        self.assertEqual(payload, {"mediaInfoRequired": True})

    def test_authenticated_media_info_fetches_post(self) -> None:
        loader = _FakeLoader()
        loader.context.iphone_response = {"items": [_iphone_media(is_private=False)]}
        with patch.object(
            photobook_bridge.instaloader,
            "Instaloader",
            return_value=loader,
        ):
            payload = json.loads(
                photobook_bridge.fetch_post_media_info(
                    "PublicPost",
                    _session_json(),
                )
            )

        self.assertEqual(len(loader.context.iphone_calls), 1)
        self.assertEqual(payload["post"]["sourcePostId"], "PublicPost")
        self.assertEqual(payload["post"]["locationName"], "Shanghai")
        self.assertEqual(payload["post"]["media"][0]["width"], 1080)
        self.assertEqual(payload["post"]["media"][0]["height"], 1350)

    def test_authenticated_media_info_still_rejects_private_profile(self) -> None:
        loader = _FakeLoader()
        loader.context.iphone_response = {"items": [_iphone_media(is_private=True)]}
        with patch.object(
            photobook_bridge.instaloader,
            "Instaloader",
            return_value=loader,
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post_media_info(
                    "PrivatePost",
                    _session_json(),
                )

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "PRIVATE_POST")
        self.assertIn("私密", error["message"])

    def test_authenticated_media_info_requires_explicit_privacy_status(self) -> None:
        loader = _FakeLoader()
        media = _iphone_media(is_private=False)
        del media["user"]["is_private"]
        loader.context.iphone_response = {"items": [media]}
        with patch.object(
            photobook_bridge.instaloader,
            "Instaloader",
            return_value=loader,
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post_media_info(
                    "PublicPost",
                    _session_json(),
                )

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "UNSUPPORTED_RESPONSE")
        self.assertIn("隐私状态", error["message"])

    def test_authenticated_media_info_with_empty_items_is_unavailable(self) -> None:
        loader = _FakeLoader()
        with patch.object(
            photobook_bridge.instaloader,
            "Instaloader",
            return_value=loader,
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post_media_info(
                    "MissingPost",
                    _session_json(),
                )

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "POST_INACCESSIBLE")
        self.assertIn("登录后仍无法访问", error["message"])
        self.assertEqual(len(loader.context.iphone_calls), 1)

    def test_authenticated_media_info_with_malformed_items_is_unsupported(self) -> None:
        cases = ({}, {"items": None}, {"items": ["not-an-object"]})
        for response in cases:
            with self.subTest(response=response):
                loader = _FakeLoader()
                loader.context.iphone_response = response
                with patch.object(
                    photobook_bridge.instaloader,
                    "Instaloader",
                    return_value=loader,
                ):
                    with self.assertRaises(RuntimeError) as caught:
                        photobook_bridge.fetch_post_media_info(
                            "PublicPost",
                            _session_json(),
                        )

                error = json.loads(str(caught.exception))
                self.assertEqual(error["code"], "UNSUPPORTED_RESPONSE")

    def test_media_info_without_session_never_starts_request(self) -> None:
        loader = _FakeLoader()
        with patch.object(
            photobook_bridge.instaloader,
            "Instaloader",
            return_value=loader,
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post_media_info("PublicPost")

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "LOGIN_REQUIRED")
        self.assertEqual(loader.context.iphone_calls, [])

    def test_media_info_maps_wrapped_login_required_to_expired_session(self) -> None:
        loader = _FakeLoader()
        bad_request = QueryReturnedBadRequestException(
            "400 Bad Request - login_required"
        )
        wrapped = ConnectionException("JSON Query failed: login_required")
        wrapped.__cause__ = bad_request
        with (
            patch.object(
                photobook_bridge.instaloader,
                "Instaloader",
                return_value=loader,
            ),
            patch.object(
                loader.context,
                "get_iphone_json",
                side_effect=wrapped,
            ),
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post_media_info(
                    "PublicPost",
                    _session_json(),
                )

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "LOGIN_REQUIRED")
        self.assertIsNotNone(loader.loaded_session)

    def test_authenticated_media_info_forbidden_is_inaccessible(self) -> None:
        loader = _FakeLoader()
        with (
            patch.object(
                photobook_bridge.instaloader,
                "Instaloader",
                return_value=loader,
            ),
            patch.object(
                loader.context,
                "get_iphone_json",
                side_effect=_wrapped_http_error(403, "Forbidden"),
            ),
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post_media_info(
                    "PublicPost",
                    _session_json(),
                )

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "POST_INACCESSIBLE")

    def test_media_info_media_not_found_is_inaccessible(self) -> None:
        loader = _FakeLoader()
        with (
            patch.object(
                photobook_bridge.instaloader,
                "Instaloader",
                return_value=loader,
            ),
            patch.object(
                loader.context,
                "get_iphone_json",
                side_effect=QueryReturnedBadRequestException(
                    '400 Bad Request - "fail" status, message "Media not found or '
                    'unavailable" when accessing '
                    "https://i.instagram.com/api/v1/media/123/info/"
                ),
            ),
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post_media_info(
                    "PublicPost",
                    _session_json(),
                )

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "POST_INACCESSIBLE")
        self.assertIn("登录后仍无法访问", error["message"])

    def test_authenticated_media_info_serializes_reel(self) -> None:
        loader = _FakeLoader()
        loader.context.iphone_response = {"items": [_iphone_reel()]}
        with patch.object(
            photobook_bridge.instaloader,
            "Instaloader",
            return_value=loader,
        ):
            payload = json.loads(
                photobook_bridge.fetch_post_media_info(
                    "ReelPost",
                    _session_json(),
                )
            )["post"]

        self.assertEqual(payload["sourceUrl"], "https://www.instagram.com/reel/ReelPost/")
        self.assertEqual(payload["media"][0]["mediaType"], "video")
        self.assertEqual(payload["media"][0]["url"], "https://cdn.example/reel.mp4")
        self.assertEqual(payload["media"][0]["durationMs"], 4500)

    def test_authenticated_media_info_serializes_sidecar(self) -> None:
        loader = _FakeLoader()
        loader.context.iphone_response = {"items": [_iphone_sidecar()]}
        with patch.object(
            photobook_bridge.instaloader,
            "Instaloader",
            return_value=loader,
        ):
            payload = json.loads(
                photobook_bridge.fetch_post_media_info(
                    "SidecarPost",
                    _session_json(),
                )
            )["post"]

        self.assertEqual(
            [media["mediaType"] for media in payload["media"]],
            ["image", "video"],
        )
        self.assertEqual(payload["media"][0]["url"], "https://cdn.example/sidecar.jpg")
        self.assertEqual(payload["media"][1]["url"], "https://cdn.example/sidecar.mp4")

    def test_other_graphql_execution_error_stages_media_info_without_fingerprint(self) -> None:
        loader = _FakeLoader()
        loader.context.metadata_response = {
            "status": "ok",
            "data": None,
            "errors": [
                {
                    "message": "execution error",
                    "path": ["other_graphql_query"],
                    "severity": "CRITICAL",
                }
            ],
        }
        with (
            patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
            patch.object(
                photobook_bridge.instaloader.Post,
                "from_shortcode",
                side_effect=_raise_metadata_failure,
            ),
        ):
            payload = json.loads(
                photobook_bridge.fetch_post("MissingPost", _session_json())
            )

        self.assertEqual(payload, {"mediaInfoRequired": True})
        self.assertEqual(loader.context.iphone_calls, [])

    def test_rejects_private_profile_even_with_session(self) -> None:
        loader = _FakeLoader()
        session = json.dumps(
            {
                "username": "archive_user",
                "cookies": {
                    "sessionid": "session-value",
                    "csrftoken": "csrf-value",
                },
            }
        )
        with (
            patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
            patch.object(
                photobook_bridge.instaloader.Post,
                "from_shortcode",
                return_value=_post(is_private=True),
            ),
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post("PrivatePost", session)

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "PRIVATE_POST")
        self.assertIn("私密", error["message"])

    def test_no_secondary_requests_for_authenticated_media_info(self) -> None:
        # Extra video variants must not cause HEAD requests or a second media-info.
        original = _iphone_reel()
        for media, expected in (
            ({**original, "video_versions": [*original["video_versions"], {"url": "https://cdn.example/alternate.mp4"}]}, None),
            ({**original, "video_versions": []}, "UNSUPPORTED_RESPONSE"),
            ({**original, "code": "Other"}, "SOURCE_MISMATCH"),
        ):
            with self.subTest(expected=expected):
                loader = photobook_bridge.instaloader.Instaloader(sleep=False, quiet=True)
                self.addCleanup(loader.close)
                with (
                    patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
                    patch.object(loader.context, "get_iphone_json", return_value={"items": [media]}) as info,
                    patch.object(Session, "send") as unexpected_request,
                ):
                    if expected:
                        with self.assertRaises(RuntimeError) as caught:
                            photobook_bridge.fetch_post_media_info("ReelPost", _session_json())
                        self.assertEqual(json.loads(str(caught.exception))["code"], expected)
                    else:
                        self.assertTrue(json.loads(photobook_bridge.fetch_post_media_info("ReelPost", _session_json()))["post"])
                    self.assertEqual(info.call_count, 1)
                    unexpected_request.assert_not_called()

    def test_direct_json_envelope_from_requested_page_preserves_decisions(self) -> None:
        for envelope, expected in (
            (_html_media_error_response(), "probe"),
            (_shortcode_web_info_execution_error_response(), "probe"),
            ({"data": None, "errors": [{"future": True}]}, "probe"),
            ({"data": None, "errors": [{"code": 404}, {"future": True}]}, "probe"),
            ({"data": None, "errors": [{"code": 404}]}, "POST_UNAVAILABLE"),
            ({"data": None, "errors": [{"code": 429}]}, "RATE_LIMITED"),
            ({"data": None, "errors": [{"code": 500}]}, "NETWORK_ERROR"),
            ({"errors": [{"message": "login_required"}]}, "UNSUPPORTED_RESPONSE"),
            ({"data": {"unexpected": True}, "errors": [{"code": 404}]}, "UNSUPPORTED_RESPONSE"),
            ({"data": None, "errors": [{"code": 404}, []]}, "UNSUPPORTED_RESPONSE"),
        ):
            with self.subTest(envelope=envelope):
                response = Response()
                response.status_code = 200
                response.headers["Content-Type"] = "application/json; charset=utf-8"
                response.url = "https://www.instagram.com/p/PublicPost/"
                response._content = json.dumps(envelope).encode()
                with (patch.object(Session, "send", return_value=response) as send,
                      patch.object(photobook_bridge.instaloader.InstaloaderContext, "do_sleep")):
                    if expected == "probe":
                        self.assertEqual(json.loads(photobook_bridge.fetch_post("PublicPost")),
                                         {"sessionProbeRequired": True})
                    else:
                        with self.assertRaises(RuntimeError) as caught:
                            photobook_bridge.fetch_post("PublicPost")
                        self.assertEqual(json.loads(str(caught.exception))["code"], expected)
                    send.assert_called_once()

    def test_unknown_values_never_request_session_through_exception_text(self) -> None:
        for error, expected in ((KeyError("login_required"), "UNSUPPORTED_RESPONSE"),
                                (Timeout("accounts/login"), "NETWORK_ERROR")):
            self.assertEqual(photobook_bridge._classify_error(error, authenticated=False)[0], expected)

    def test_classifies_real_login_network_and_access_errors(self) -> None:
        cases = (
            (LoginRequiredException("login required"), False, "LOGIN_REQUIRED"),
            (
                PrivateProfileNotFollowedException("private profile"),
                True,
                "PRIVATE_POST",
            ),
            (TooManyRequestsException("429 Too Many Requests"), False, "RATE_LIMITED"),
            (QueryReturnedNotFoundException("404 Not Found"), False, "POST_UNAVAILABLE"),
            (
                QueryReturnedBadRequestException(
                    '400 Bad Request - "fail" status, message "Media not found or '
                    'unavailable" when accessing '
                    "https://i.instagram.com/api/v1/media/123/info/"
                ),
                True,
                "POST_UNAVAILABLE",
            ),
            (
                QueryReturnedBadRequestException(
                    '400 Bad Request - "fail" status, message "invalid parameter" '
                    "when accessing https://i.instagram.com/api/v1/media/123/info/"
                ),
                True,
                "UNSUPPORTED_RESPONSE",
            ),
            (ConnectionException("connection failed"), False, "NETWORK_ERROR"),
            (ValueError("unexpected"), False, "UNSUPPORTED_RESPONSE"),
        )

        for error, authenticated, expected_code in cases:
            with self.subTest(exception_name=type(error).__name__):
                code, message = photobook_bridge._classify_error(
                    error,
                    authenticated=authenticated,
                )

                self.assertEqual(code, expected_code)
                self.assertTrue(message)

    def test_classifies_wrapped_rate_limit_from_pinned_fork(self) -> None:
        rate_limit = TooManyRequestsException("429 Too Many Requests")
        wrapped = ConnectionException("JSON Query failed")
        wrapped.__cause__ = rate_limit

        code, _ = photobook_bridge._classify_error(wrapped, authenticated=False)

        self.assertEqual(code, "RATE_LIMITED")

    def test_classifies_requests_transport_errors_as_retryable_network_error(self) -> None:
        errors = (
            SSLError("SSL: UNEXPECTED_EOF_WHILE_READING"),
            Timeout("request timed out"),
        )

        for error in errors:
            with self.subTest(exception_name=type(error).__name__):
                code, message = photobook_bridge._classify_error(
                    error,
                    authenticated=False,
                )

                self.assertEqual(code, "NETWORK_ERROR")
                self.assertTrue(message)

    def test_classifies_authenticated_abort_as_expired_login(self) -> None:
        login_redirect = AbortDownloadException(
            "Redirected to login page. You've been logged out, please wait some time"
        )
        challenge = AbortDownloadException("400 Bad Request - challenge_required")

        for error in (login_redirect, challenge):
            with self.subTest(message=str(error)):
                authenticated_code, _ = photobook_bridge._classify_error(
                    error,
                    authenticated=True,
                )
                anonymous_code, _ = photobook_bridge._classify_error(
                    error,
                    authenticated=False,
                )

                self.assertEqual(authenticated_code, "LOGIN_REQUIRED")
                self.assertEqual(anonymous_code, "LOGIN_REQUIRED")

    def test_classifies_wrapped_authenticated_login_required_as_expired_login(self) -> None:
        bad_request = QueryReturnedBadRequestException(
            "400 Bad Request - login_required"
        )
        wrapped = ConnectionException("JSON Query failed: login_required")
        wrapped.__cause__ = bad_request

        authenticated_code, _ = photobook_bridge._classify_error(
            wrapped,
            authenticated=True,
        )
        anonymous_code, _ = photobook_bridge._classify_error(
            wrapped,
            authenticated=False,
        )

        self.assertEqual(authenticated_code, "LOGIN_REQUIRED")
        self.assertEqual(anonymous_code, "LOGIN_REQUIRED")

    def test_classifies_feedback_required_as_rate_limit(self) -> None:
        error = AbortDownloadException("400 Bad Request - feedback_required")

        code, _ = photobook_bridge._classify_error(error, authenticated=True)

        self.assertEqual(code, "RATE_LIMITED")

    def test_authenticated_fetch_maps_logged_out_abort_to_login_required(self) -> None:
        loader = _FakeLoader()
        session = json.dumps(
            {
                "username": "archive_user",
                "cookies": {
                    "sessionid": "session-value",
                    "csrftoken": "csrf-value",
                },
            }
        )
        with (
            patch.object(photobook_bridge.instaloader, "Instaloader", return_value=loader),
            patch.object(
                photobook_bridge.instaloader.Post,
                "from_shortcode",
                side_effect=AbortDownloadException(
                    "Redirected to login page. You've been logged out"
                ),
            ),
        ):
            with self.assertRaises(RuntimeError) as caught:
                photobook_bridge.fetch_post("PublicPost", session)

        error = json.loads(str(caught.exception))
        self.assertEqual(error["code"], "LOGIN_REQUIRED")


def _page(media):
    return [{"xig_polaris_media": {"if_not_gated_logged_out": media}}]


def _post(*, is_private: bool):
    node = photobook_bridge.instaloader.Post._normalize_post_data(_iphone_media(is_private=is_private))
    return photobook_bridge.instaloader.Post(_FakeContext(), node)


def _raise_metadata_failure(context: _FakeContext, shortcode: str):
    context.doc_id_graphql_query(
        "27128499623469141",
        {
            "shortcode": shortcode,
            "__relay_internal__pv__PolarisAIGMMediaWebLabelEnabledrelayprovider": False,
        },
    )
    raise BadResponseException("Fetching Post metadata failed.")


def _wrapped_http_error(status: int, reason: str) -> ConnectionException:
    inner = ConnectionException(
        f"{status} {reason} when accessing https://www.instagram.com/graphql/query"
    )
    outer = ConnectionException(f"JSON Query to graphql/query: {inner}")
    outer.__cause__ = inner
    return outer


def _html_media_error_response() -> dict[str, object]:
    return {
        "status": "ok",
        "data": None,
        "errors": [
            {
                "code": 4630001,
                "description": "Media should not be an HtmlResponse",
            }
        ],
    }


def _shortcode_web_info_execution_error_response() -> dict[str, object]:
    return {
        "status": "ok",
        "data": None,
        "errors": [
            {
                "message": "execution error",
                "path": ["xdt_api__v1__media__shortcode__web_info"],
                "severity": "CRITICAL",
            }
        ],
    }


def _session_json() -> str:
    return json.dumps(
        {
            "username": "archive_user",
            "cookies": {
                "sessionid": "session-value",
                "csrftoken": "csrf-value",
            },
        }
    )


def _iphone_media(*, is_private: bool) -> dict[str, object]:
    return {
        "code": "PrivatePost" if is_private else "PublicPost",
        "pk": "123",
        "media_type": 1,
        "taken_at": 1735776000,
        "caption": {"text": "兼容帖子"},
        "has_liked": False,
        "like_count": 1,
        "comment_count": 0,
        "product_type": "feed",
        "original_width": 1080,
        "original_height": 1350,
        "image_versions2": {
            "candidates": [
                {
                    "url": "https://cdn.example/image.jpg",
                    "width": 1080,
                    "height": 1350,
                }
            ]
        },
        "location": {"name": "Shanghai"},
        "user": {
            "pk": "456",
            "username": "author",
            "is_private": is_private,
            "full_name": "Author",
            "profile_pic_url": "https://cdn.example/avatar.jpg",
        },
    }


def _iphone_reel() -> dict[str, object]:
    media = _iphone_media(is_private=False)
    media.update(
        {
            "code": "ReelPost",
            "media_type": 2,
            "product_type": "clips",
            "video_duration": 4.5,
            "view_count": 10,
            "video_versions": [{"url": "https://cdn.example/reel.mp4"}],
        }
    )
    return media


def _iphone_sidecar() -> dict[str, object]:
    media = _iphone_media(is_private=False)
    media.update(
        {
            "code": "SidecarPost",
            "media_type": 8,
            "carousel_media": [
                {
                    "media_type": 1,
                    "image_versions2": {
                        "candidates": [{"url": "https://cdn.example/sidecar.jpg"}]
                    },
                },
                {
                    "media_type": 2,
                    "image_versions2": {
                        "candidates": [{"url": "https://cdn.example/sidecar-video.jpg"}]
                    },
                    "video_versions": [{"url": "https://cdn.example/sidecar.mp4"}],
                },
            ],
        }
    )
    return media


if __name__ == "__main__":
    unittest.main()
