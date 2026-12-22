from __future__ import annotations

import base64
import json
import unittest
from http.cookies import SimpleCookie
from unittest.mock import patch

from requests import Response
from requests.adapters import HTTPAdapter
from requests.exceptions import SSLError, Timeout

import photobook_bridge
from instaloader import Instaloader, InstaloaderContext, Post, RateController


SHORTCODE = "PublicPost"
PAGE_URL = f"https://www.instagram.com/p/{SHORTCODE}/"
GATE = "if_not_gated_logged_out"
COOKIES = {"sessionid": "fixture-session", "csrftoken": "fixture-csrf", "ds_user_id": "123"}
SESSION = json.dumps({"username": "archive_user", "cookies": COOKIES})


class InstaloaderTransportTest(unittest.TestCase):
    """Actual pinned wheel and requests preparation; only synthetic HTTP, never Instagram."""

    def setUp(self):
        # No machine-local credentials. Skip the wheel's pre-request delays but
        # not its retry logic, real loader configuration, parser, or HTTP methods.
        for target in (patch("requests.sessions.get_netrc_auth", return_value=None),
                       patch.object(InstaloaderContext, "do_sleep"),
                       patch.object(RateController, "sleep")):
            target.start()
            self.addCleanup(target.stop)

    def _request(self, fetch, payload, *, status=200, location=None, error=None):
        def send(request, **kwargs):
            if transport.call_count > 1:
                # Don't let a regressed upstream redirect loop hang the suite.
                raise AssertionError("Unexpected second fixture request")
            if error is not None:
                raise error
            response = _response(request, status, payload)
            if location is not None:
                response.headers["Location"] = location
            return response

        # Intercept below Session.send so response hooks and redirect policy run.
        with patch.object(HTTPAdapter, "send", side_effect=send) as transport:
            try:
                result = json.loads(fetch())
            except RuntimeError as exc:
                result = json.loads(str(exc))
                self.assertEqual(set(result), {"code", "message"})
                for value in (COOKIES["sessionid"], COOKIES["csrftoken"]):
                    self.assertNotIn(value, str(exc))

        # Assert after bridge classification: an unexpected request or retry
        # cannot be swallowed by the bridge and pass a negative fixture.
        transport.assert_called_once()
        request, = transport.call_args.args
        self.assertEqual(request.method, "GET")
        self.assertIsNone(request.body)
        self.assertEqual(transport.call_args.kwargs["timeout"], 30.0)
        return result, request

    def _anonymous(self, page, **kwargs):
        with patch.object(Instaloader, "load_session") as load, \
                patch.object(Instaloader, "save_session") as save:
            result, request = self._request(lambda: photobook_bridge.fetch_post(SHORTCODE), page, **kwargs)
        load.assert_not_called()
        save.assert_not_called()
        self.assertEqual(request.url, PAGE_URL)  # the initial page, never an additional permalink probe
        for key, value in (("Accept", "text/html"), ("Sec-Fetch-Dest", "document"),
                           ("Sec-Fetch-Mode", "navigate"), ("Sec-Fetch-Site", "none")):
            self.assertEqual(request.headers.get(key), value)
        self.assertNotIn("authorization", request.headers)
        cookies = SimpleCookie(request.headers.get("Cookie", ""))
        for key in COOKIES:
            self.assertFalse(key in cookies and cookies[key].value)
        return result

    def _authenticated(self, response, **kwargs):
        result, request = self._request(
            lambda: photobook_bridge.fetch_post_media_info(SHORTCODE, SESSION), response, **kwargs,
        )
        media_id = Post.shortcode_to_mediaid(SHORTCODE)
        self.assertEqual(request.url, f"https://i.instagram.com/api/v1/media/{media_id}/info/")
        self.assertEqual(request.headers.get("ig-intended-user-id"), COOKIES["ds_user_id"])
        bearer = request.headers.get("authorization", "")
        self.assertTrue(bearer.startswith("Bearer IGT:2:"))
        token = json.loads(base64.b64decode(bearer.removeprefix("Bearer IGT:2:"), validate=True))
        self.assertEqual(token, {key: COOKIES[key] for key in ("ds_user_id", "sessionid")})
        self.assertNotIn("Cookie", request.headers)
        return result

    def test_public_post_parsed_from_initial_page_only(self):
        result = self._anonymous(_post_page({GATE: _media()}))
        self.assertIsNone(result["refreshedSession"])
        post = result["post"]
        self.assertEqual(post["sourcePostId"], SHORTCODE)
        self.assertEqual(post["authorUsername"], "author")
        self.assertEqual(post["caption"], "public caption")
        self.assertEqual(post["media"][0]["url"], "https://cdn.example/image.jpg")

    def test_explicit_null_gate_or_login_redirect_requests_session_decision(self):
        expected = {"sessionProbeRequired": True}
        self.assertEqual(self._anonymous(_post_page({GATE: None})), expected)
        for location in ("https://www.instagram.com/accounts/login/?next=/p/PublicPost/", "/accounts/login/"):
            with self.subTest(location=location):
                self.assertEqual(self._anonymous("", status=302, location=location), expected)

    def test_non_login_redirect_does_not_trigger_session(self):
        for location in ("https://www.instagram.com/accounts/login-help/", "https://example.org/accounts/login/"):
            with self.subTest(location=location):
                self.assertEqual(self._anonymous("", status=302, location=location)["code"], "UNSUPPORTED_RESPONSE")

    def test_ambiguous_post_error_page_allows_one_public_media_confirmation(self):
        self.assertEqual(self._anonymous(_error_page()), {"sessionProbeRequired": True})
        # Kotlin owns the cancellation check and supplies a ready session separately.
        result = self._authenticated({"status": "ok", "items": [_media()]})
        self.assertEqual(result["post"]["sourcePostId"], SHORTCODE)
        self.assertEqual(result["post"]["media"][0]["url"], "https://cdn.example/image.jpg")
        private = _media()
        private["user"]["is_private"] = True
        self.assertEqual(self._authenticated({"items": [private]})["code"], "PRIVATE_POST")
        self.assertEqual(self._anonymous(_error_page(), status=404)["code"], "POST_UNAVAILABLE")

    def test_error_page_decision_does_not_depend_on_presentation(self):
        for page in (
            _error_page(),
            _error_page(props={"show_lox_redesigned_404_page": True}),
            _error_page(props={"show_lox_redesigned_404_page": False}),
            _error_page(props={"layout_variant": "next"}, component="NewErrorLayout.react"),
            _error_page(host_props={"display_mode": "compact"}),
        ):
            with self.subTest(page=page):
                self.assertEqual(self._anonymous(page), {"sessionProbeRequired": True})

    def test_only_the_requested_posts_initial_error_route_is_recognized(self):
        for page in (
            _error_page(path="/p/DifferentPost/"),
            _error_page(props={"page_type": "PROFILE"}),
            _error_page(route_name="comet.igweb.UnknownRoute"),
            _error_page(props={"failure_reason": "unknown"}),
            _error_page(omit="failure_reason"),
            _error_page(omit="restricted_age"),
            _error_page(props={"restricted_age": 18}),
            _error_page(props={"restricted_age": False}),
            _error_page(host_props={"restricted_age": 18}),
            _error_page(host_props={"failure_reason": "blocked"}),
            _error_page(trace="polaris.challenge"),
            _error_page(page_id="challengePage"),
            _error_page() + _post_page(None),
            _error_page() + _post_page({GATE: False}),
            _error_page() + _post_page({"unknown": None}),
            _error_page() + _error_page(path="/p/AnotherPost/"),
            _error_page().replace('"initialize"', '"preload"'),
            _error_page().replace('"rootView": {', '"rootView": null, "unused": {'),
            '<script type="application/json">{"name":"comet.igweb.PolarisErrorRoute"}</script>',
        ):
            with self.subTest(page=page):
                self.assertEqual(self._anonymous(page)["code"], "UNSUPPORTED_RESPONSE")
        # An error marker must never override actual post data or an explicit gate.
        public = _post_page({GATE: _media()}) + _error_page()
        self.assertEqual(self._anonymous(public)["post"]["sourcePostId"], SHORTCODE)
        gated = _post_page({GATE: None}) + _error_page()
        self.assertEqual(self._anonymous(gated), {"sessionProbeRequired": True})

    def test_unknown_page_or_malformed_gate_is_not_a_login_wall(self):
        pages = {
            "arbitrary HTML": "<html>Please login to Instagram</html>",
            "broken JSON": '<script type="application/json">{oops}</script>',
            "unrelated page query": _html({"data": {"future": {GATE: None}}}),
            "error without post data": _html({"data": None, "errors": [{"message": "login_required"}]}),
            "gate absent": _post_page({"new_field": None}),
            "unexpected object": _post_page({GATE: {}}),
            "unexpected list": _post_page({GATE: []}),
            "unexpected boolean": _post_page({GATE: False}),
            "unknown media type": _post_page({GATE: {**_media(), "media_type": 99}}),
        }
        for name, page in pages.items():
            with self.subTest(case=name):
                self.assertEqual(self._anonymous(page)["code"], "UNSUPPORTED_RESPONSE")

    def test_private_or_indeterminate_author_is_never_archived(self):
        for privacy, expected in ((True, "PRIVATE_POST"), (None, "UNSUPPORTED_RESPONSE"),
                                  (0, "UNSUPPORTED_RESPONSE"), ("false", "UNSUPPORTED_RESPONSE")):
            with self.subTest(privacy=privacy):
                media = _media()
                media["user"]["is_private"] = privacy
                self.assertEqual(self._anonymous(_post_page({GATE: media}))["code"], expected)
        media = _media()
        del media["user"]["is_private"]
        self.assertEqual(self._anonymous(_post_page({GATE: media}))["code"], "UNSUPPORTED_RESPONSE")

    def test_initial_page_http_status_controls_decision_without_retry(self):
        for status, code in ((401, None), (403, None), (404, "POST_UNAVAILABLE"),
                             (429, "RATE_LIMITED"), (500, "NETWORK_ERROR"), (503, "NETWORK_ERROR"),
                             (400, "UNSUPPORTED_RESPONSE"), (302, "UNSUPPORTED_RESPONSE")):
            with self.subTest(status=status):
                # The generic body must not override definitive/retryable HTTP statuses.
                body = {"status": "fail", "message": "login_required"}
                location = "https://www.instagram.com/unknown/" if status == 302 else None
                result = self._anonymous(body, status=status, location=location)
                if code is None:
                    self.assertEqual(result, {"sessionProbeRequired": True})
                else:
                    self.assertEqual(result["code"], code)

    def test_http_status_survives_unexpected_body(self):
        # The wheel's _response_error assumes an object when resp.json() succeeds.
        self.assertEqual(self._anonymous("null", status=403), {"sessionProbeRequired": True})
        self.assertEqual(self._anonymous("null", status=503)["code"], "NETWORK_ERROR")

    def test_transport_failures_remain_retryable_without_session(self):
        # A transport exception has no HTTP response; its text is not a login wall.
        for error in (Timeout("synthetic timeout while loading accounts/login"), SSLError("synthetic TLS error")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self._anonymous("", error=error)["code"], "NETWORK_ERROR")

    def test_authenticated_media_info_uses_only_synthetic_bearer_on_first_request(self):
        result = self._authenticated({"status": "ok", "items": [_media()]})
        self.assertEqual(result["post"]["sourcePostId"], SHORTCODE)
        self.assertEqual(result["refreshedSession"]["username"], "archive_user")

    def test_authenticated_reel_does_not_probe_multiple_cdn_candidates(self):
        urls = ["https://cdn.example/first.mp4", "https://cdn.example/second.mp4"]
        media = {**_media(), "media_type": 2, "product_type": "clips",
                 "video_versions": [{"url": url} for url in urls], "video_duration": 4.5}
        item = self._authenticated({"status": "ok", "items": [media]})["post"]["media"][0]
        self.assertEqual(item["mediaType"], "video")
        self.assertIn(item["url"], urls)

    def test_authenticated_media_info_does_not_forward_bearer_through_redirect(self):
        media_id = Post.shortcode_to_mediaid(SHORTCODE)
        for location in (f"https://i.instagram.com/api/v1/media/{media_id}/info/",
                         "https://i.instagram.com/unknown/", "https://example.org/unknown/"):
            with self.subTest(location=location):
                result = self._authenticated("", status=302, location=location)
                self.assertEqual(result["code"], "UNSUPPORTED_RESPONSE")

    def test_authenticated_media_info_failures_do_not_probe_or_retry(self):
        for status, message, expected in ((400, "Media not found or unavailable", "POST_INACCESSIBLE"),
                                          (401, "access denied", "POST_INACCESSIBLE"),
                                          (403, "login_required", "LOGIN_REQUIRED"),
                                          (404, "not found", "POST_INACCESSIBLE"),
                                          (429, "login_required", "RATE_LIMITED"),
                                          (503, "service unavailable", "NETWORK_ERROR")):
            with self.subTest(status=status):
                result = self._authenticated({"status": "fail", "message": message}, status=status)
                self.assertEqual(result["code"], expected)
        timeout = Timeout("synthetic timeout while loading accounts/login")
        self.assertEqual(self._authenticated("", error=timeout)["code"], "NETWORK_ERROR")
        self.assertEqual(self._authenticated({"status": "ok", "items": []})["code"], "POST_INACCESSIBLE")
        self.assertEqual(self._authenticated("null", status=503)["code"], "NETWORK_ERROR")
        for payload in ("<html>unknown page</html>", {"status": "fail", "message": "new shape"},
                        {"status": "ok", "items": {}}):
            with self.subTest(payload=payload):
                self.assertEqual(self._authenticated(payload)["code"], "UNSUPPORTED_RESPONSE")


def _error_page(*, path=f"/p/{SHORTCODE}/", props=None, omit=None, host_props=None,
                route_name="comet.igweb.PolarisErrorRoute", component="PolarisErrorRoot.react",
                trace="polaris.httpErrorPage", page_id="httpErrorPage"):
    fields = {"page_type": "MEDIA", "failure_reason": None, "restricted_age": None, **(props or {})}
    if omit:
        del fields[omit]
    route = {
        "url": path, "canonicalRouteName": route_name, "tracePolicy": trace,
        "polarisRouteConfig": {"pageID": page_id},
        "rootView": {"props": fields, "resource": {"__dr": component}},
    }
    if host_props is not None:
        route["hostableView"] = {"props": {**fields, **host_props}}
    init = ["CometPlatformRootClient", "initialize", [], [{"initialRouteInfo": {"route": route}}]]
    handler = ["ScheduledServerJS", "handle", [], [{"__bbox": {"require": [init]}}]]
    return '<script type="application/json" data-sjs>' + json.dumps({"require": [handler]}) + '</script>'


def _html(result):
    # Synthetic wrapper, not a captured Instagram page. Exercise the wheel's
    # actual <script> and recursive __bbox.result.data extraction.
    payload = json.dumps({"require": [["fixture", [{"__bbox": {"result": result}}]]]})
    return f'<!doctype html><script type="application/json" data-sjs>{payload}</script>'


def _post_page(polaris):
    return _html({"data": {"xig_polaris_media": polaris}})


def _response(request, status, payload):
    response = Response()
    response.request = request
    response.url = request.url
    response.status_code = status
    response.reason = "OK" if status == 200 else "Synthetic failure"
    response.headers["Content-Type"] = "application/json" if isinstance(payload, dict) else "text/html"
    response._content = (json.dumps(payload) if isinstance(payload, dict) else payload).encode()
    return response


def _media():
    return {
        "code": SHORTCODE, "pk": "123", "media_type": 1, "taken_at": 1735776000,
        "caption": {"text": "public caption"}, "has_liked": False,
        "like_count": 1, "comment_count": 0, "product_type": "feed",
        "original_width": 1080, "original_height": 1350,
        "image_versions2": {"candidates": [{"url": "https://cdn.example/image.jpg"}]},
        "user": {"pk": "456", "username": "author", "full_name": "Author",
                 "is_private": False, "profile_pic_url": "https://cdn.example/avatar.jpg",
                 "hd_profile_pic_url_info": {"url": "https://cdn.example/avatar.jpg"}},
    }


if __name__ == "__main__":
    unittest.main()
