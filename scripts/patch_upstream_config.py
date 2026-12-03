"""Apply cloud-safe XHS settings to the upstream config at image build time."""
from pathlib import Path
import sys

target = Path(sys.argv[1])
source = target.read_text(encoding="utf-8")

# Append overrides after upstream imports so they take precedence over defaults.
overrides = """

# Railway deployment overrides (maintained by mediacrawler-xhs).
import os as _railway_os
PLATFORM = "xhs"
XHS_INTERNATIONAL = True
HEADLESS = True
ENABLE_CDP_MODE = False
CDP_CONNECT_EXISTING = False
AUTO_CLOSE_BROWSER = True
ENABLE_IP_PROXY = False
COOKIES = _railway_os.environ.get("XHS_COOKIES", "")
KEYWORDS = _railway_os.environ.get("XHS_KEYWORDS", KEYWORDS)
CRAWLER_MAX_NOTES_COUNT = int(_railway_os.environ.get("XHS_MAX_NOTES", "10"))
MAX_CONCURRENCY_NUM = 1
ENABLE_GET_COMMENTS = False
ENABLE_GET_SUB_COMMENTS = False
ENABLE_GET_MEDIA = False
CRAWLER_MAX_SLEEP_SEC = 3
SAVE_DATA_OPTION = "jsonl"
SAVE_DATA_PATH = _railway_os.environ.get("XHS_JOB_OUTPUT_DIR", "/data/output")
USER_DATA_DIR = "/data/browser/%s_user_data_dir"
"""

if "Railway deployment overrides (maintained by mediacrawler-xhs)." not in source:
    target.write_text(source.rstrip() + "\n" + overrides, encoding="utf-8")

# Patch upstream cookie login: load all supplied cookies, not only web_session.
login_file = target.parent.parent / "media_platform" / "xhs" / "login.py"
login_source = login_file.read_text(encoding="utf-8")
old_login = """        for key, value in utils.convert_str_cookie_to_dict(self.cookie_str).items():
            if key != "web_session":  # Only set web_session cookie attribute
                continue
            await self.browser_context.add_cookies([{
                'name': key,
                'value': value,
                'domain': ".rednote.com" if config.XHS_INTERNATIONAL else ".xiaohongshu.com",
                'path': "/"
            }])"""
new_login = """        # Import the full cookie set so XHS signing can access a1 as well as
        # the web_session used for login-state detection. Preserve '=' in values.
        cookie_dict = {}
        for item in self.cookie_str.split(";"):
            item = item.strip()
            if not item or "=" not in item:
                continue
            key, value = item.split("=", 1)
            key, value = key.strip(), value.strip()
            if key and value:
                cookie_dict[key] = value

        cookie_domain = ".rednote.com" if config.XHS_INTERNATIONAL else ".xiaohongshu.com"
        cookies = [
            {
                "name": key,
                "value": value,
                "domain": cookie_domain,
                "path": "/",
            }
            for key, value in cookie_dict.items()
        ]
        if cookies:
            await self.browser_context.add_cookies(cookies)

        # Safe diagnostics: log cookie names only, never cookie values.
        imported_cookies = await self.browser_context.cookies()
        imported_names = sorted({item.get("name", "") for item in imported_cookies if item.get("name")})
        utils.logger.info(
            "[XHS cookie diagnostic] Supplied names=%s; browser-context names=%s; "
            "a1_imported=%s; web_session_imported=%s",
            sorted(cookie_dict.keys()),
            imported_names,
            "a1" in imported_names,
            "web_session" in imported_names,
        )"""
if old_login in login_source:
    login_file.write_text(login_source.replace(old_login, new_login), encoding="utf-8")
elif new_login in login_source:
    pass
else:
    raise SystemExit("Could not locate the expected upstream XHS cookie login block; refusing to build with an unapplied patch.")

# Merge supplied session cookies when Playwright's URL-filtered cookie
# export omits them. Values are used only in-memory and never logged.
cookie_merge = """        # Preserve supplied XHS session cookies if URL filtering omitted them.
        supplied_cookie_dict = {}
        for item in __import__("os").environ.get("XHS_COOKIES", "").split(";"):
            item = item.strip()
            if "=" not in item:
                continue
            key, value = item.split("=", 1)
            key, value = key.strip(), value.strip()
            if key and value:
                supplied_cookie_dict[key] = value
        for key, value in supplied_cookie_dict.items():
            cookie_dict.setdefault(key, value)
        cookie_str = ";".join(f"{key}={value}" for key, value in cookie_dict.items())"""

# Ensure the initial HTTP client also receives the supplied session cookies.
core_file = target.parent.parent / "media_platform" / "xhs" / "core.py"
core_source = core_file.read_text(encoding="utf-8")
old_core = """        cookie_str, cookie_dict = await utils.convert_browser_context_cookies(
            self.browser_context,
            urls=self.cookie_urls,
        )"""
new_core = """        cookie_str, cookie_dict = await utils.convert_browser_context_cookies(
            self.browser_context,
            urls=self.cookie_urls,
        )
""" + cookie_merge + """
        # Safe diagnostics: names only; never log cookie values.
        utils.logger.info(
            "[XHS cookie diagnostic] HTTP-header cookie names=%s; a1_present=%s; web_session_present=%s",
            sorted(cookie_dict.keys()),
            "a1" in cookie_dict,
            "web_session" in cookie_dict,
        )"""
if old_core in core_source:
    core_file.write_text(core_source.replace(old_core, new_core, 1), encoding="utf-8")
elif new_core not in core_source:
    raise SystemExit("Could not locate the expected XHS client cookie conversion block; refusing to build without the session-cookie merge.")

# Keep refreshed cookies synchronized after the browser login step as well.
client_file = target.parent.parent / "media_platform" / "xhs" / "client.py"
client_source = client_file.read_text(encoding="utf-8")
old_client = """        cookie_str, cookie_dict = await utils.convert_browser_context_cookies(
            browser_context,
            urls=urls or self.cookie_urls,
        )
        self.headers["Cookie"] = cookie_str"""
new_client = """        cookie_str, cookie_dict = await utils.convert_browser_context_cookies(
            browser_context,
            urls=urls or self.cookie_urls,
        )
""" + cookie_merge + """
        self.headers["Cookie"] = cookie_str"""
if old_client in client_source:
    client_file.write_text(client_source.replace(old_client, new_client, 1), encoding="utf-8")
elif new_client not in client_source:
    raise SystemExit("Could not locate the expected XHS client cookie update block; refusing to build without the session-cookie merge.")



# Log structured XHS rejection details without exposing request secrets.
client_source = client_file.read_text(encoding="utf-8")
old_error = """        else:
            err_msg = data.get("msg", None) or f"{response.text}"
            raise DataFetchError(err_msg)"""
new_error = """        else:
            err_msg = data.get("msg", None) or f"{response.text}"

            # Safe response diagnostics: never log headers, cookies, signatures,
            # query parameters, or the raw response body.
            try:
                from urllib.parse import urlsplit as _xhs_urlsplit
                _xhs_url = _xhs_urlsplit(str(url))
                _xhs_request_target = f"{_xhs_url.netloc}{_xhs_url.path}"
            except Exception:
                _xhs_request_target = "<unavailable>"
            _xhs_error_code = data.get("code")
            _xhs_error_message = str(data.get("msg") or err_msg).replace(chr(13), " ").replace(chr(10), " ")[:240]
            utils.logger.warning(
                "[XHS response diagnostic] HTTP status=%s; response_code=%s; "
                "message=%r; request=%s %s; content_type=%s",
                response.status_code,
                _xhs_error_code,
                _xhs_error_message,
                str(method).upper(),
                _xhs_request_target,
                response.headers.get("content-type", "<missing>"),
            )
            raise DataFetchError(err_msg)"""
if old_error in client_source:
    client_file.write_text(client_source.replace(old_error, new_error, 1), encoding="utf-8")
elif new_error not in client_source:
    raise SystemExit("Could not locate XHS DataFetchError block; refusing to build without response diagnostics.")

# Diagnose non-ASCII HTTP header values before HTTPX encodes them.
client_file = target.parent.parent / "media_platform" / "xhs" / "client.py"
client_source = client_file.read_text(encoding="utf-8")
old_request = """        return_response = kwargs.pop(\"return_response\", False)
        async with make_async_client(proxy=self.proxy) as client:"""
new_request = """        return_response = kwargs.pop(\"return_response\", False)
        request_headers = kwargs.get(\"headers\") or self.headers
        for header_name, header_value in request_headers.items():
            header_text = str(header_value)
            bad_positions = [
                (index, char) for index, char in enumerate(header_text)
                if ord(char) > 127
            ]
            if not bad_positions:
                continue
            if str(header_name).lower() == \"cookie\":
                cookie_name = \"<unknown>\"
                for cookie_part in header_text.split(\";\"):
                    cookie_part = cookie_part.strip()
                    if \"=\" not in cookie_part:
                        continue
                    name, value = cookie_part.split(\"=\", 1)
                    if any(ord(char) > 127 for char in value):
                        cookie_name = name.strip() or \"<unknown>\"
                        break
                detail = f\"header=Cookie cookie_name={cookie_name}\"
            else:
                detail = f\"header={header_name}\"
            positions = [
                f\"index={index} codepoint=U+{ord(char):04X}\"
                for index, char in bad_positions[:5]
            ]
            utils.logger.error(
                \"[XHS header diagnostic] Non-ASCII header detected: %s; %s\",
                detail,
                ", ".join(positions),
            )
            raise ValueError(
                f\"Non-ASCII character in HTTP header ({detail}); \"
                \"refresh/export the affected value from the browser. \"
                \"Header contents were not logged.\"
            )
        async with make_async_client(proxy=self.proxy) as client:"""
if old_request in client_source:
    client_file.write_text(client_source.replace(old_request, new_request, 1), encoding="utf-8")
elif new_request not in client_source:
    raise SystemExit("Could not locate request() insertion point; refusing to build without header diagnostics.")


# Diagnose the self-info login check separately from search requests.
client_source = client_file.read_text(encoding="utf-8")
old_query_self = """        async with make_async_client(proxy=self.proxy) as client:
            response = await client.get(f"{self._host}{uri}", headers=headers)
            if response.status_code == 200:
                return response.json()
        return None"""
new_query_self = """        async with make_async_client(proxy=self.proxy) as client:
            response = await client.get(f"{self._host}{uri}", headers=headers)
            _self_info = None
            try:
                _self_info = response.json()
            except (TypeError, ValueError):
                pass

            _self_data = _self_info.get("data") if isinstance(_self_info, dict) else None
            _self_result = _self_data.get("result") if isinstance(_self_data, dict) else None
            _self_logged_in = (
                _self_result.get("success")
                if isinstance(_self_result, dict)
                else None
            )
            utils.logger.info(
                "[XHS selfinfo diagnostic] endpoint=%s; international_mode=%s; "
                "HTTP status=%s; response_code=%s; message=%r; login_result=%s; "
                "guest=%s; top_level_keys=%s",
                f"{self._host}{uri}",
                config.XHS_INTERNATIONAL,
                response.status_code,
                _self_info.get("code") if isinstance(_self_info, dict) else None,
                str(_self_info.get("msg") or "")[:160] if isinstance(_self_info, dict) else "",
                _self_logged_in,
                _self_data.get("guest") if isinstance(_self_data, dict) else None,
                sorted(_self_info.keys()) if isinstance(_self_info, dict) else [],
            )
            if response.status_code == 200 and isinstance(_self_info, dict):
                return _self_info
        return None"""
if old_query_self in client_source:
    client_file.write_text(client_source.replace(old_query_self, new_query_self, 1), encoding="utf-8")
elif new_query_self not in client_source:
    raise SystemExit("Could not locate query_self block; refusing to build without selfinfo diagnostics.")


# RedNote's current identity check is /api/sns/web/v2/user/me.
# XHS_INTERNATIONAL=True above selects webapi.rednote.com and .rednote.com.
client_source = client_file.read_text(encoding="utf-8")
old_self_uri = '        uri = "/api/sns/web/v1/user/selfinfo"'
new_self_uri = '        uri = "/api/sns/web/v2/user/me"'
if old_self_uri in client_source:
    client_source = client_source.replace(old_self_uri, new_self_uri, 1)
elif new_self_uri not in client_source:
    raise SystemExit("Could not locate query_self URI; refusing to build with an unknown RedNote identity endpoint.")

# The v2 identity response reports login state as data.guest == false,
# rather than data.result.success.
old_login_check = 'if self_info and self_info.get("data", {}).get("result", {}).get("success"):'
new_login_check = 'if self_info and self_info.get("data", {}).get("guest") is False:'
if old_login_check in client_source:
    client_source = client_source.replace(old_login_check, new_login_check, 1)
elif new_login_check not in client_source:
    raise SystemExit("Could not locate pong() login-state check; refusing to build with unknown response semantics.")

old_diag_state = '''            _self_data = _self_info.get("data") if isinstance(_self_info, dict) else None
            _self_result = _self_data.get("result") if isinstance(_self_data, dict) else None
            _self_logged_in = (
                _self_result.get("success")
                if isinstance(_self_result, dict)
                else None
            )'''
new_diag_state = '''            _self_data = _self_info.get("data") if isinstance(_self_info, dict) else None
            _self_logged_in = (
                _self_data.get("guest") is False
                if isinstance(_self_data, dict) and "guest" in _self_data
                else None
            )'''
if old_diag_state in client_source:
    client_source = client_source.replace(old_diag_state, new_diag_state, 1)
elif new_diag_state not in client_source:
    raise SystemExit("Could not update self-info diagnostic for the v2 identity response.")
client_file.write_text(client_source, encoding="utf-8")


# Pass a parsed cookie dictionary to xhshow.
# Its SimpleCookie parser can silently drop a1 when another cookie has an
# unusual value. Parse the HTTP Cookie header by semicolon instead, preserving
# each value verbatim and splitting only on the first '='.
sign_file = target.parent.parent / "media_platform" / "xhs" / "playwright_sign.py"
sign_source = sign_file.read_text(encoding="utf-8")
old_sign_setup = """    from xhshow import Xhshow
    xhshow_client = Xhshow()

    if method.upper() == "POST":"""
new_sign_setup = """    from xhshow import Xhshow
    xhshow_client = Xhshow()

    cookie_dict = {}
    for cookie_part in cookie_str.split(";"):
        cookie_part = cookie_part.strip()
        if not cookie_part or "=" not in cookie_part:
            continue
        cookie_name, cookie_value = cookie_part.split("=", 1)
        cookie_name = cookie_name.strip()
        cookie_value = cookie_value.strip()
        if cookie_name and cookie_value:
            cookie_dict[cookie_name] = cookie_value

    if "a1" not in cookie_dict:
        raise ValueError(
            "Missing 'a1' in parsed HTTP Cookie header; "
            f"available cookie names: {sorted(cookie_dict.keys())}"
        )

    if method.upper() == "POST":"""
if old_sign_setup in sign_source:
    sign_source = sign_source.replace(old_sign_setup, new_sign_setup, 1)
elif new_sign_setup not in sign_source:
    raise SystemExit("Could not locate xhshow setup in playwright_sign.py; refusing to build without the cookie parser fix.")

old_cookie_arg = "            cookies=cookie_str,"
new_cookie_arg = "            cookies=cookie_dict,"
if old_cookie_arg in sign_source:
    sign_source = sign_source.replace(old_cookie_arg, new_cookie_arg)
elif sign_source.count(new_cookie_arg) < 2:
    raise SystemExit("Could not locate both xhshow cookie arguments; refusing to build with a partial signing fix.")

sign_file.write_text(sign_source, encoding="utf-8")


# Do not automatically retry XHS CAPTCHA/verification responses.
client_file = target.parent.parent / "media_platform" / "xhs" / "client.py"
client_source = client_file.read_text(encoding="utf-8")
old_captcha = """        if response.status_code == 471 or response.status_code == 461:
            # someday someone maybe will bypass captcha
            verify_type = response.headers["Verifytype"]
            verify_uuid = response.headers["Verifyuuid"]
            msg = f"CAPTCHA appeared, request failed, Verifytype: {verify_type}, Verifyuuid: {verify_uuid}, Response: {response}"
            utils.logger.error(msg)
            raise Exception(msg)"""
new_captcha = """        if response.status_code == 471 or response.status_code == 461:
            # Verification is an explicit stop condition. PlatformAccessError is
            # excluded from the tenacity retry policy above.
            verify_type = response.headers.get("Verifytype", "unknown")
            utils.logger.error(
                "[XHS verification required] HTTP status=%s; verify_type=%s; "
                "automatic retries disabled.",
                response.status_code,
                verify_type,
            )
            raise PlatformAccessError(
                f"XHS requires interactive verification (HTTP {response.status_code}); "
                "crawl stopped without retry."
            )"""
if old_captcha in client_source:
    client_file.write_text(client_source.replace(old_captcha, new_captcha, 1), encoding="utf-8")
elif new_captcha not in client_source:
    raise SystemExit("Could not locate the upstream CAPTCHA response handler; refusing to build without disabling CAPTCHA retries.")
