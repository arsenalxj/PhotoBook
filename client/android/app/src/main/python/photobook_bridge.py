from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import urljoin, urlsplit

import instaloader
from instaloader import exceptions as instaloader_exceptions
from requests import Response, exceptions as requests_exceptions


_SHORTCODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_HTTP_RESPONSE_STATUS_PATTERN = re.compile(
    r"(?:^|:\s)([1-5]\d{2})\s+[^\r\n]*?\s+when accessing https?://",
    re.IGNORECASE,
)
_UPSTREAM_COMMIT = "1edcfb49130506d222d53ea283ae94334f99252c"
_POST_METADATA_DOC_ID = "27128499623469141"
_MEDIA_INFO_REQUIRED = object()
_SESSION_PROBE_REQUIRED = object()


class _BridgeFailure(RuntimeError):
    """Only these sanitized errors may cross the Python boundary verbatim."""


def _unsupported() -> _BridgeFailure:
    return _BridgeFailure(_error_json(
        "UNSUPPORTED_RESPONSE", "Instagram 元数据结构已变化，当前版本暂时无法解析，请检查 PhotoBook 更新"
    ))


def _reject_redirect(response: Response) -> None:
    # Never follow a redirect with credentials or classify a generic 3xx as a login wall.
    if 300 <= response.status_code < 400:
        target = urlsplit(urljoin(response.url, response.headers.get("Location", "")))
        if (response.is_redirect and target.scheme == "https"
                and target.netloc in {"www.instagram.com", "i.instagram.com"}
                and target.path in {"/accounts/login", "/accounts/login/"}):
            raise instaloader_exceptions.LoginRequiredException("Redirected to login page")
        raise _unsupported()


def _check_public_page_status(response: Response) -> None:
    # 4.16.1 _get_page calls this hook before trying to format an arbitrary HTTP
    # body as JSON. Use the actual status even if the body is scalar/misleading.
    _reject_redirect(response)
    status = response.status_code
    if status == 200:
        # A top-level JSON response to this exact post is attributable; errors in
        # unrelated queries embedded inside HTML never authorize a session probe.
        if response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() == "application/json":
            _check_metadata_envelope(response.json())
            raise instaloader_exceptions.LoginRequiredException()
        return
    if status in (401, 403):
        raise instaloader_exceptions.LoginRequiredException()
    if status == 404:
        raise instaloader_exceptions.QueryReturnedNotFoundException()
    if status == 429:
        raise instaloader_exceptions.TooManyRequestsException()
    if 500 <= status <= 599:
        raise instaloader_exceptions.ConnectionException()
    raise _unsupported()


def _no_redirects(session, response, host, path, params, use_post):
    # get_json would otherwise loop on same-host redirects (also for media-info).
    _reject_redirect(response)
    # A non-object error body can otherwise make _response_error raise TypeError
    # before get_json preserves the HTTP status in its exception chain.
    status = response.status_code
    if status == 429:
        raise instaloader_exceptions.TooManyRequestsException()
    if 500 <= status <= 599:
        raise instaloader_exceptions.ConnectionException()
    if status == 404:
        raise instaloader_exceptions.QueryReturnedNotFoundException()
    if status in (401, 403):
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("message") in (
            "login_required", "challenge_required", "checkpoint_required",
        ):
            raise instaloader_exceptions.LoginRequiredException()
        raise instaloader_exceptions.QueryReturnedForbiddenException()
    return response


def _server_arguments(payload: Any, module: str, method: str):
    calls = payload.get("require") if isinstance(payload, dict) else None
    if not isinstance(calls, list):
        return
    for call in calls:
        if (isinstance(call, list) and len(call) >= 4 and call[:2] == [module, method]
                and isinstance(call[3], list) and call[3] and isinstance(call[3][0], dict)):
            yield call[3][0]


def _initial_route(html: str) -> dict[str, Any] | None:
    """Extract one navigation target, ignoring preloads and resource lists."""
    route = None
    for script in re.finditer(r'<script type="application/json"[^>]*>(.*?)</script>', html, re.DOTALL):
        if "initialRouteInfo" not in script[1]:
            continue
        try:
            payload = json.loads(script[1])
        except ValueError:
            return None
        for handler in _server_arguments(payload, "ScheduledServerJS", "handle"):
            for init in _server_arguments(handler.get("__bbox"), "CometPlatformRootClient", "initialize"):
                info = init.get("initialRouteInfo")
                if route is not None or not isinstance(info, dict) or not isinstance(info.get("route"), dict):
                    return None
                route = info["route"]
    return route


def _is_ambiguous_post_route(route: dict[str, Any] | None, shortcode: str) -> bool:
    # Layout flags and component names are not access decisions. An explicit
    # restriction, missing evidence or conflicting views must never enable login.
    if (not route or route.get("url") != f"/p/{shortcode}/"
            or route.get("canonicalRouteName") != "comet.igweb.PolarisErrorRoute"):
        return False
    config = route.get("polarisRouteConfig", {})
    if (not isinstance(config, dict) or config.get("pageID", "httpErrorPage") != "httpErrorPage"
            or route.get("tracePolicy", "polaris.httpErrorPage") != "polaris.httpErrorPage"):
        return False
    for key in ("rootView", "hostableView"):
        if key == "hostableView" and key not in route:
            continue
        view = route.get(key)
        props = view.get("props") if isinstance(view, dict) else None
        if not (isinstance(props, dict) and props.get("page_type") == "MEDIA"
                and "failure_reason" in props and props["failure_reason"] is None
                and "restricted_age" in props and props["restricted_age"] is None):
            return False
    return True


class _MetadataResponseContext:
    def __init__(self, context: Any, shortcode: str) -> None:
        self._context = context
        self._shortcode = shortcode
        self.response: dict[str, Any] | None = None
        self._public_page: Response | None = None

    def check_public_page(self, response: Response) -> None:
        _check_public_page_status(response)
        if (response.url == f"https://www.instagram.com/p/{self._shortcode}/"
                and response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() == "text/html"):
            self._public_page = response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._context, name)

    def get_page_data(self, path: str) -> Any:
        try:
            page = self._context.get_page_data(path)
            # Only inspect the same HTML on an empty parse. An actual post or
            # malformed query must not be overridden by an error-page marker.
            if page == [] and self._public_page is not None:
                route = _initial_route(self._public_page.text)
                if _is_ambiguous_post_route(route, self._shortcode):
                    raise instaloader_exceptions.LoginRequiredException()
        finally:
            self._public_page = None
        # Mirror the pinned parser's selection, but never conflate missing keys,
        # malformed falsey media and the explicit logged-out gate (JSON null).
        polaris = next((d["xig_polaris_media"] for d in page if d.get("xig_polaris_media")), None)
        if not isinstance(polaris, dict) or "if_not_gated_logged_out" not in polaris:
            raise _unsupported()
        media = polaris["if_not_gated_logged_out"]
        if media is not None and not (isinstance(media, dict) and media):
            raise _unsupported()
        return page

    def doc_id_graphql_query(
        self,
        doc_id: str,
        variables: dict[str, Any],
        referer: str | None = None,
        web_api: bool = False,
    ) -> dict[str, Any]:
        response = self._context.doc_id_graphql_query(
            doc_id, variables, referer, web_api=web_api,
        )
        if doc_id == _POST_METADATA_DOC_ID and variables.get("shortcode") == self._shortcode:
            self.response = response
        return response


def health_check() -> str:
    return json.dumps(
        {
            "ok": instaloader.__version__ == "4.16.1",
            "instaloaderVersion": instaloader.__version__,
            "upstreamCommit": _UPSTREAM_COMMIT,
        },
        separators=(",", ":"),
    )


def validate_session(cookie_header: str) -> str:
    try:
        cookies = _cookies_from_header(cookie_header)
        user_id = cookies.get("ds_user_id", "")
        if not re.fullmatch(r"[1-9][0-9]*", user_id):
            raise _BridgeFailure(_error_json(
                "LOGIN_INCOMPLETE", "Instagram 登录信息不完整，请完成登录或提供完整 Cookie"
            ))
        loader = instaloader.Instaloader(
            max_connection_attempts=1,
            request_timeout=30.0,
            quiet=True,
        )
        loader.context._follow_redirects = _no_redirects
        loader.context.update_cookies(cookies)
        # 固定 wheel 的 test_login 使用已失效的 GraphQL 查询；只替换会话校验。
        loader.context.user_id = user_id
        token = base64.b64encode(json.dumps(
            {"ds_user_id": user_id, "sessionid": cookies["sessionid"]},
            separators=(",", ":"),
        ).encode("utf-8")).decode("ascii")
        loader.context.iphone_headers["authorization"] = f"Bearer IGT:2:{token}"
        response = loader.context.get_iphone_json("api/v1/accounts/current_user/", {})
        user = response.get("user") if isinstance(response, dict) else None
        username = user.get("username") if isinstance(user, dict) else None
        if (not isinstance(username, str) or not username.strip()
                or str(user.get("pk")) != user_id or response.get("status") != "ok"):
            raise _BridgeFailure(_error_json(
                "UNSUPPORTED_RESPONSE", "Instagram 登录验证返回了无法确认的账号信息，请检查 PhotoBook 更新"
            ))
        username = username.strip()
        loader.context.username = username
        return json.dumps(
            _session_payload(username, loader.save_session()),
            ensure_ascii=False,
            separators=(",", ":"),
        )
    except _BridgeFailure:
        raise
    except Exception as error:
        code, message = _classify_validation_error(error)
        raise _BridgeFailure(_error_json(code, message)) from None


def fetch_post(shortcode: str, session_json: str | None = None) -> str:
    normalized = str(shortcode).strip()
    if not _SHORTCODE_PATTERN.fullmatch(normalized):
        raise _BridgeFailure(_error_json("INVALID_URL", "Instagram 帖子编号无效"))

    session = None
    try:
        loader, session = _loader_with_session(session_json)
        post = _fetch_post_metadata(
            loader,
            normalized,
            authenticated=session is not None,
        )
        if post is _SESSION_PROBE_REQUIRED:
            return json.dumps({"sessionProbeRequired": True}, separators=(",", ":"))
        if post is _MEDIA_INFO_REQUIRED:
            return json.dumps({"mediaInfoRequired": True}, separators=(",", ":"))
        return _fetch_result_json(loader, session, post, normalized)
    except _BridgeFailure:
        raise
    except Exception as error:
        code, message = _classify_error(error, authenticated=session is not None)
        if session is None and code == "LOGIN_REQUIRED":
            return json.dumps({"sessionProbeRequired": True}, separators=(",", ":"))
        raise _BridgeFailure(_error_json(code, message)) from None


def fetch_post_media_info(shortcode: str, session_json: str | None = None) -> str:
    normalized = str(shortcode).strip()
    if not _SHORTCODE_PATTERN.fullmatch(normalized):
        raise _BridgeFailure(_error_json("INVALID_URL", "Instagram 帖子编号无效"))

    session = None
    try:
        loader, session = _loader_with_session(session_json)
        if session is None:
            raise _BridgeFailure(_error_json("LOGIN_REQUIRED", "Instagram 要求登录"))
        post = _post_from_media_info(loader.context, normalized)
        return _fetch_result_json(loader, session, post, normalized, from_media_info=True)
    except _BridgeFailure:
        raise
    except Exception as error:
        code, message = _classify_error(error, authenticated=session is not None)
        if code == "POST_UNAVAILABLE":
            code = "POST_INACCESSIBLE"
            message = (
                "Instagram 登录后仍无法访问该帖子；帖子可能已删除、当前账号无权访问，"
                "或存在地区/年龄限制"
            )
        raise _BridgeFailure(_error_json(code, message)) from None


def _loader_with_session(session_json: str | None) -> tuple[Any, dict[str, Any] | None]:
    loader = instaloader.Instaloader(
        max_connection_attempts=1,
        request_timeout=30.0,
        quiet=True,
    )
    loader.context._follow_redirects = _no_redirects
    session = _session_from_json(session_json)
    if session is not None:
        loader.load_session(session["username"], session["cookies"])
    return loader, session


def _fetch_result_json(
    loader: Any,
    session: dict[str, Any] | None,
    post: Any,
    shortcode: str,
    *, from_media_info: bool = False,
) -> str:
    return json.dumps(
        {
            "post": _post_payload(post, expected_shortcode=shortcode, from_media_info=from_media_info),
            "refreshedSession": (
                _session_payload(session["username"], loader.save_session())
                if session is not None
                else None
            ),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _post_payload(post: Any, *, expected_shortcode: str, from_media_info: bool = False) -> dict[str, Any]:
    shortcode = _required_text(getattr(post, "shortcode", None), "帖子编号")
    if shortcode != expected_shortcode:
        raise _BridgeFailure(_error_json("SOURCE_MISMATCH", "Instagram 返回了不同的帖子编号"))

    raw = post._node
    media_data = raw["iphone_struct"] if from_media_info else raw
    user = media_data.get("user")
    _require_public_user(user)
    _validate_media_types(media_data)
    username = _required_text(user.get("username"), "博主用户名")
    display_name = _optional_text(user.get("full_name")) or username
    # The public page's normalized `owner` drops privacy/avatar. Read the original
    # `user`, not lazy owner_profile properties that fetch an unrelated profile.
    avatar = _optional_text(user.get("profile_pic_url"))

    if post.typename == "GraphSidecar":
        # from_iphone_struct may omit malformed children; never let a lazy
        # access turn that into another authenticated metadata request.
        nodes = [edge["node"] for edge in raw["edge_sidecar_to_children"]["edges"]]
        if len(nodes) != len(media_data["carousel_media"]):
            raise _unsupported()
        media = [_media_payload(node, i, media_data["carousel_media"][i]) for i, node in enumerate(nodes)]
    else:
        media = [_media_payload(raw, 0, media_data)]

    return {
        "sourcePlatform": "instagram",
        "sourcePostId": shortcode,
        "sourceUrl": f"https://www.instagram.com/{_post_kind(post, media_data)}/{shortcode}/",
        "authorUsername": username,
        "authorDisplayName": display_name,
        "authorProfileUrl": f"https://www.instagram.com/{username}/",
        "authorAvatarUrl": avatar,
        "caption": _post_caption(post, raw),
        "publishedAt": _timestamp_ms(getattr(post, "date_utc", None)),
        "locationName": _location_name(media_data.get("location")),
        "media": media,
    }


def _post_caption(post: Any, raw: Any) -> str:
    # The pinned parser preserves the web_info caption object, but Post.caption passes an
    # empty object to unicodedata.normalize. Only handle that known empty shape.
    if isinstance(raw, dict) and isinstance(raw.get("caption"), dict):
        caption = raw["caption"]
        if not caption or ("text" in caption and caption["text"] is None):
            return ""
    return str(getattr(post, "caption", None) or "")


def _fetch_post_metadata(loader: Any, shortcode: str, *, authenticated: bool) -> Any:
    context = _MetadataResponseContext(loader.context, shortcode)
    if not authenticated:
        loader.context._raise_if_login_redirect = context.check_public_page
    try:
        return instaloader.Post.from_shortcode(context, shortcode)
    except instaloader_exceptions.QueryReturnedForbiddenException:
        return _MEDIA_INFO_REQUIRED if authenticated else _SESSION_PROBE_REQUIRED
    except instaloader_exceptions.PostChangedException:
        raise _BridgeFailure(_error_json("SOURCE_MISMATCH", "Instagram 返回了不同的帖子编号")) from None
    except instaloader_exceptions.BadResponseException:
        _check_metadata_envelope(context.response)
        return _MEDIA_INFO_REQUIRED if authenticated else _SESSION_PROBE_REQUIRED


def _check_metadata_envelope(response: Any) -> None:
    if not _is_ambiguous_metadata_response(response):
        raise _unsupported() from None
    failure = _metadata_explicit_failure(response)
    if failure is not None:
        raise _BridgeFailure(_error_json(*failure)) from None


def _post_from_media_info(context: Any, shortcode: str) -> Any:
    media_id = instaloader.Post.shortcode_to_mediaid(shortcode)
    response = context.get_iphone_json(
        path=f"api/v1/media/{media_id}/info/",
        params={},
    )
    if not isinstance(response, dict) or not isinstance(response.get("items"), list):
        raise _BridgeFailure(
            _error_json(
                "UNSUPPORTED_RESPONSE",
                "Instagram 帖子详情结构已变化，当前版本暂时无法解析，请检查 PhotoBook 更新",
            )
        )
    items = response["items"]
    if not items:
        raise _BridgeFailure(
            _error_json(
                "POST_INACCESSIBLE",
                "Instagram 登录后仍无法访问该帖子；帖子可能已删除、当前账号无权访问，"
                "或存在地区/年龄限制",
            )
        )
    if not isinstance(items[0], dict):
        raise _BridgeFailure(
            _error_json(
                "UNSUPPORTED_RESPONSE",
                "Instagram 帖子详情结构已变化，当前版本暂时无法解析，请检查 PhotoBook 更新",
            )
        )
    media = items[0]
    code = _required_text(media.get("code"), "帖子编号")
    if code != shortcode:
        raise _BridgeFailure(_error_json("SOURCE_MISMATCH", "Instagram 返回了不同的帖子编号"))
    _require_public_user(media.get("user"))
    _validate_media_types(media)
    return instaloader.Post.from_iphone_struct(context, media)


def _require_public_user(user: Any) -> None:
    if not isinstance(user, dict) or not isinstance(user.get("is_private"), bool):
        raise _BridgeFailure(_error_json(
            "UNSUPPORTED_RESPONSE", "Instagram 未返回明确的账号隐私状态，请检查 PhotoBook 更新"
        ))
    if user["is_private"]:
        raise _BridgeFailure(_error_json("PRIVATE_POST", "发布账号为私密账号，PhotoBook 只归档公开帖子"))


def _validate_media_types(media: dict[str, Any]) -> None:
    # The wheel treats True as image type 1 and unrecognized carousel types as images.
    kind = media.get("media_type")
    if type(kind) is not int or kind not in (1, 2, 8):
        raise _unsupported()
    if kind == 8:
        children = media.get("carousel_media")
        if not isinstance(children, list) or not children or not all(
            isinstance(child, dict) and type(child.get("media_type")) is int
            and child["media_type"] in (1, 2) for child in children
        ):
            raise _unsupported()


def _is_ambiguous_metadata_response(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    if "data" not in response or response["data"] is not None:
        return False
    errors = response.get("errors")
    return (
        isinstance(errors, list)
        and bool(errors)
        and all(isinstance(error, dict) and bool(error) for error in errors)
    )


def _metadata_explicit_failure(response: Any) -> tuple[str, str] | None:
    if not isinstance(response, dict):
        return None
    errors = response.get("errors")
    if not isinstance(errors, list) or not errors:
        return None
    codes: list[int] = []
    errors_with_http_code = 0
    for error in errors:
        if not isinstance(error, dict):
            continue
        error_codes: list[int] = []
        for field in ("code", "status", "status_code", "http_status"):
            value = error.get(field)
            if isinstance(value, bool):
                continue
            try:
                code = int(str(value))
            except (TypeError, ValueError):
                continue
            if 100 <= code <= 599:
                error_codes.append(code)
        if error_codes:
            errors_with_http_code += 1
            codes.extend(error_codes)
    if 429 in codes:
        return "RATE_LIMITED", "Instagram 请求过于频繁，请稍后重试"
    if any(500 <= code <= 599 for code in codes):
        return "NETWORK_ERROR", "Instagram 服务暂时不可用，请稍后重试"
    if (
        errors_with_http_code == len(errors)
        and codes
        and all(code == 404 for code in codes)
    ):
        return "POST_UNAVAILABLE", "帖子不存在、已失效或当前不可访问"
    return None


def _cookies_from_header(cookie_header: str) -> dict[str, str]:
    header = str(cookie_header or "").strip()
    if not header:
        raise _BridgeFailure(_error_json("LOGIN_INCOMPLETE", "Instagram 登录尚未完成"))
    parsed = SimpleCookie()
    try:
        parsed.load(header)
    except Exception:
        raise _BridgeFailure(_error_json("LOGIN_INCOMPLETE", "Instagram Cookie 格式无效")) from None
    return _validated_cookies({name: morsel.value for name, morsel in parsed.items()})


def _session_from_json(session_json: str | None) -> dict[str, Any] | None:
    raw = str(session_json or "").strip()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
        username = str(payload["username"]).strip()
        cookies = _validated_cookies(payload["cookies"])
    except _BridgeFailure:
        raise
    except Exception:
        raise _BridgeFailure(_error_json("LOGIN_REQUIRED", "Instagram Session 无效")) from None
    if not username:
        raise _BridgeFailure(_error_json("LOGIN_REQUIRED", "Instagram Session 无效"))
    return {"username": username, "cookies": cookies}


def _validated_cookies(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise _BridgeFailure(_error_json("LOGIN_INCOMPLETE", "Instagram Cookie 格式无效"))
    cookies = {
        str(name).strip(): str(cookie_value)
        for name, cookie_value in value.items()
        if str(name).strip()
    }
    if not cookies.get("sessionid") or not cookies.get("csrftoken"):
        raise _BridgeFailure(
            _error_json("LOGIN_INCOMPLETE", "Instagram 登录尚未完成，请继续登录")
        )
    return cookies


def _session_payload(username: str, cookies: dict[str, str]) -> dict[str, Any]:
    return {
        "username": str(username).strip(),
        "cookies": _validated_cookies(cookies),
    }


def _media_payload(node: dict[str, Any], index: int, raw: dict[str, Any]) -> dict[str, Any]:
    is_video = node["is_video"]
    # Prefer the URL selected by the real wheel, not its lazy Post.video_url
    # property (which would HEAD multiple CDN candidates), or a video thumbnail.
    url = node.get("video_url" if is_video else "display_url")
    width, height = _dimensions(raw)
    return {
        "sortIndex": index,
        "logicalIndex": index,
        "mediaRole": "primary",
        "mediaType": "video" if is_video else "image",
        "url": _required_text(url, f"第 {index + 1} 个媒体地址"),
        "width": width,
        "height": height,
        "durationMs": _duration_ms(raw) if is_video else None,
    }


def _dimensions(media: Any) -> tuple[int | None, int | None]:
    if not isinstance(media, dict):
        return None, None
    dimensions = media.get("dimensions")
    if isinstance(dimensions, dict):
        return _positive_int(dimensions.get("width")), _positive_int(dimensions.get("height"))
    width = _positive_int(media.get("original_width"))
    height = _positive_int(media.get("original_height"))
    if width is not None or height is not None:
        return width, height
    candidates = (media.get("image_versions2") or {}).get("candidates")
    first = candidates[0] if isinstance(candidates, list) and candidates else None
    if not isinstance(first, dict):
        return None, None
    return _positive_int(first.get("width")), _positive_int(first.get("height"))


def _duration_ms(media: Any) -> int | None:
    if not isinstance(media, dict):
        return None
    value = media.get("video_duration")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return round(float(value) * 1000)


def _post_kind(post: Any, media: Any) -> str:
    product_type = str(media.get("product_type", "")) if isinstance(media, dict) else ""
    if getattr(post, "typename", "") == "GraphVideo" and product_type == "clips":
        return "reel"
    return "p"


def _location_name(location: Any) -> str | None:
    if location is None:
        return None
    if isinstance(location, dict):
        return _optional_text(location.get("name"))
    return _optional_text(getattr(location, "name", None))


def _timestamp_ms(value: Any) -> int:
    if not isinstance(value, datetime):
        raise _BridgeFailure(
            _error_json(
                "UNSUPPORTED_RESPONSE",
                "Instagram 未返回有效发布时间，请检查 PhotoBook 更新",
            )
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return round(value.timestamp() * 1000)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _required_text(value: Any, field: str) -> str:
    normalized = _optional_text(value)
    if normalized is None:
        raise _BridgeFailure(
            _error_json(
                "UNSUPPORTED_RESPONSE",
                f"Instagram 未返回{field}，请检查 PhotoBook 更新",
            )
        )
    return normalized


def _optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _classify_error(error: Exception, *, authenticated: bool) -> tuple[str, str]:
    chain = _exception_chain(error)
    message = "\n".join(str(item).lower() for item in chain)
    http_status = _http_status_from_exception_chain(chain)

    if any(isinstance(item, (requests_exceptions.ConnectionError, requests_exceptions.Timeout)) for item in chain):
        return "NETWORK_ERROR", "连接 Instagram 失败，请检查系统网络或 VPN"
    if any(isinstance(item, instaloader_exceptions.TooManyRequestsException) for item in chain) or http_status == 429:
        return "RATE_LIMITED", "Instagram 请求过于频繁，请稍后重试"
    if http_status is not None and 500 <= http_status <= 599:
        return "NETWORK_ERROR", "Instagram 服务暂时不可用，请稍后重试"
    # Parser exceptions can contain arbitrary field names. Only explicit wheel
    # auth exceptions or recognized API failures can carry a login fingerprint.
    api_failure = any(isinstance(item, (instaloader_exceptions.QueryReturnedBadRequestException,
                                        instaloader_exceptions.AbortDownloadException)) for item in chain)
    has_login_error = any(
        isinstance(item, instaloader_exceptions.LoginRequiredException) for item in chain
    ) or (api_failure and any(
        marker in message
        for marker in (
            "redirected to login page",
            "accounts/login",
            "logged out",
            "login_required",
            "checkpoint_required",
            "challenge_required",
        )
    ))
    if has_login_error:
        if authenticated:
            return "LOGIN_REQUIRED", "Instagram 登录已失效，请重新登录"
        return "LOGIN_REQUIRED", "Instagram 要求登录"
    if api_failure and "feedback_required" in message:
        return "RATE_LIMITED", "Instagram 请求过于频繁，请稍后重试"
    if any(
        isinstance(item, instaloader_exceptions.PrivateProfileNotFollowedException)
        for item in chain
    ):
        return "PRIVATE_POST", "发布账号为私密账号，PhotoBook 只归档公开帖子"
    if any(
        isinstance(item, instaloader_exceptions.QueryReturnedNotFoundException)
        for item in chain
    ) or http_status == 404:
        return "POST_UNAVAILABLE", "帖子不存在、已失效或当前不可访问"
    if (
        any(
            isinstance(item, instaloader_exceptions.QueryReturnedBadRequestException)
            for item in chain
        )
        and http_status == 400
        and 'message "media not found or unavailable"' in message
    ):
        return "POST_UNAVAILABLE", "帖子不存在、已失效或当前不可访问"
    if any(
        isinstance(item, instaloader_exceptions.QueryReturnedForbiddenException)
        for item in chain
    ) or http_status in {401, 403}:
        if authenticated:
            return "POST_INACCESSIBLE", "Instagram 登录后仍无法访问该帖子"
        return "LOGIN_REQUIRED", "Instagram 要求登录以确认帖子状态"
    if http_status is not None or any(
        isinstance(item, (json.JSONDecodeError, requests_exceptions.JSONDecodeError)) for item in chain
    ):
        return "UNSUPPORTED_RESPONSE", "Instagram 返回了当前版本无法识别的数据，请检查 PhotoBook 更新"
    if any(
        isinstance(
            item,
            (
                instaloader_exceptions.ConnectionException,
                requests_exceptions.ConnectionError,
                requests_exceptions.Timeout,
            ),
        )
        for item in chain
    ):
        return "NETWORK_ERROR", "连接 Instagram 失败，请检查系统网络或 VPN"
    return (
        "UNSUPPORTED_RESPONSE",
        "Instagram 返回了当前版本无法识别的数据，请检查 PhotoBook 更新",
    )


def _classify_validation_error(error: Exception) -> tuple[str, str]:
    chain = _exception_chain(error)
    message = "\n".join(str(item).lower() for item in chain)
    http_status = _http_status_from_exception_chain(chain)
    if any(
        isinstance(item, instaloader_exceptions.TooManyRequestsException)
        for item in chain
    ) or http_status == 429 or "feedback_required" in message:
        return "RATE_LIMITED", "Instagram 请求过于频繁，请稍后重试"
    if any(marker in message for marker in ("checkpoint_required", "challenge_required")):
        return "LOGIN_VALIDATION_FAILED", "Instagram 要求安全验证，请在登录页面完成验证后重试"
    if http_status in {401, 403} or any(
        isinstance(item, (instaloader_exceptions.LoginRequiredException,
                          instaloader_exceptions.QueryReturnedForbiddenException)) for item in chain
    ) or any(marker in message for marker in ("login_required", "accounts/login", "logged out")):
        return "LOGIN_VALIDATION_FAILED", "Instagram 登录已失效，请重新登录"
    if http_status is not None and 500 <= http_status <= 599:
        return "NETWORK_ERROR", "Instagram 服务暂时不可用，请稍后重试"
    if http_status is not None or any(
        isinstance(item, (instaloader_exceptions.QueryReturnedNotFoundException,
                          json.JSONDecodeError, requests_exceptions.JSONDecodeError))
        for item in chain
    ):
        return "UNSUPPORTED_RESPONSE", "Instagram 登录验证接口返回异常，请检查 PhotoBook 更新"
    if any(
        isinstance(
            item,
            (
                instaloader_exceptions.ConnectionException,
                requests_exceptions.ConnectionError,
                requests_exceptions.Timeout,
            ),
        )
        for item in chain
    ):
        return "NETWORK_ERROR", "连接 Instagram 失败，请检查系统网络或 VPN"
    return "UNSUPPORTED_RESPONSE", "Instagram 登录验证返回了无法识别的数据，请检查 PhotoBook 更新"


def _exception_chain(error: BaseException) -> list[BaseException]:
    pending = [error]
    seen: set[int] = set()
    chain: list[BaseException] = []
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        chain.append(current)
        if current.__context__ is not None:
            pending.append(current.__context__)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
    return chain


def _http_status_from_exception_chain(chain: list[BaseException]) -> int | None:
    for error in chain:
        if not isinstance(error, instaloader_exceptions.InstaloaderException):
            continue
        match = _HTTP_RESPONSE_STATUS_PATTERN.search(str(error))
        if match is not None:
            return int(match.group(1))
    return None


def _error_json(code: str, message: str) -> str:
    return json.dumps({"code": code, "message": message}, ensure_ascii=False, separators=(",", ":"))
