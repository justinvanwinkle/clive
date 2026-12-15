import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import suppress
from datetime import datetime
from datetime import UTC
from http.client import HTTPException
from pathlib import Path
from statistics import median
from typing import NamedTuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import Request

from clive.constants import AGY_CLIENT_ID_HASH
from clive.constants import AGY_CLIENT_SECRET_HASH
from clive.constants import AGY_CLOUDCODE_URL
from clive.constants import AGY_DEFAULT_PROJECT_ID
from clive.constants import AGY_EXPORT_COMMAND
from clive.constants import AGY_OAUTH_TOKEN_URL
from clive.constants import AGY_QUOTA_COMMAND
from clive.constants import AGY_THINKING_SUFFIX_RANK
from clive.constants import AGY_TRIGGER_MODELS
from clive.constants import AGY_USER_AGENT
from clive.constants import AGY_WINDOW_DURATIONS
from clive.constants import ANTHROPIC_PROVIDER
from clive.constants import ANTHROPIC_QUOTA_URL
from clive.constants import ANTHROPIC_RESET_CREDITS_URL
from clive.constants import CODEX_PROVIDER
from clive.constants import CODEX_QUOTA_URL
from clive.constants import CODEX_RESERVE_LIMIT_NAME
from clive.constants import CODEX_RESET_CREDITS_URL
from clive.constants import CYAN
from clive.constants import DEEPSEEK_QUOTA_URL
from clive.constants import ERROR_STYLE
from clive.constants import GREEN
from clive.constants import HEADING_STYLE
from clive.constants import LIGHT_GREY
from clive.constants import META_PROVIDER
from clive.constants import QUOTA_BAR_WIDTH
from clive.constants import QUOTA_EMPTY_BACKGROUND
from clive.constants import QUOTA_LONG_LOOKBACK_SECONDS
from clive.constants import QUOTA_RESET_EMPTY_MARKER
from clive.constants import QUOTA_RESET_FILLED_MARKER
from clive.constants import QUOTA_RESET_JITTER_SECONDS
from clive.constants import QUOTA_USAGE_JITTER_PERCENT
from clive.constants import SECONDARY_STYLE
from clive.constants import SUBSCRIPTION_BILLING
from clive.constants import XAI_PROVIDER
from clive.constants import XAI_QUOTA_AUTH_HEADER
from clive.constants import XAI_QUOTA_AUTH_VALUE
from clive.constants import XAI_QUOTA_URL
from clive.constants import ZAI_QUOTA_URL
from clive.providers.http import external_http_response
from clive.providers.meta_auth import MetaAuth
from clive.session.rendering import style

log = logging.getLogger(__name__)


class QuotaObservation(NamedTuple):
    allowance_id: str | None
    label: str
    duration_seconds: int | float | None
    used_points: float
    reset_at: str | None
    capacity_points: float = 100.0
    reset_times: tuple[str, ...] = ()
    legacy_label: str | None = None

    def as_dict(self):
        item = {
            "label": self.label,
            "used_percent": self.used_points,
            "reset_at": self.reset_at,
        }
        if self.capacity_points != 100:
            item["remaining_percent"] = max(
                0.0, self.capacity_points - self.used_points
            )
        if self.reset_times:
            item["reset_times"] = list(self.reset_times)
        return item


class QuotaResult:
    def __init__(
        self,
        provider,
        status,
        *,
        plan=None,
        windows=(),
        balances=(),
        detail=None,
        reset_credits=None,
    ):
        self.provider = provider
        self.status = status
        self.plan = plan
        self.windows = tuple(windows)
        self.balances = tuple(balances)
        self.detail = detail
        self.reset_credits = reset_credits

    def as_dict(self):
        reset_credits = None
        if self.reset_credits is not None:
            reset_credits = self.reset_credits.as_dict()
        return {
            "provider": self.provider,
            "status": self.status,
            "plan": self.plan,
            "windows": [window.as_dict() for window in self.windows],
            "balances": [
                {"currency": currency, "total": total}
                for currency, total in self.balances
            ],
            "detail": self.detail,
            "reset_credits": reset_credits,
        }


class ResetCredits:
    def __init__(self, summary):
        self.available = _number(summary.get("available_count"))
        self.applicable = _number(summary.get("applicable_available_count"))
        self.entries = ()
        self.detail = None
        self.notice = None

    def as_dict(self):
        return {
            "available": self.available,
            "applicable": self.applicable,
            "entries": [
                {
                    "title": title,
                    "status": status,
                    "expires_at": expires,
                    "supported_by_plan": supported,
                }
                for title, status, expires, supported in self.entries
            ],
            "detail": self.detail,
            "notice": self.notice,
        }

    def load(self, payload):
        credits = payload.get("credits")
        if not isinstance(credits, list):
            message = "reset-credit response has no credits array"
            raise ValueError(message)
        entries = []
        for credit in credits:
            if not isinstance(credit, dict):
                message = "invalid reset-credit entry"
                raise ValueError(message)
            title = _optional_string(credit.get("title"))
            status = _optional_string(credit.get("status"))
            if title is None or status is None:
                message = "reset-credit entry has no title or status"
                raise ValueError(message)
            entries.append((
                title,
                status,
                _reset_time(credit.get("expires_at")),
                credit.get("is_supported_by_plan"),
            ))
        self.entries = tuple(entries)
        available = _number(payload.get("available_count"))
        if available is not None:
            self.available = available

    def load_claude(self, payload):
        status = payload.get("cedar_ember")
        if status is None:
            self.notice = "not reported"
            return
        if not isinstance(status, dict) or not isinstance(
            status.get("eligible"), bool
        ):
            message = "invalid Claude reset eligibility"
            raise ValueError(message)
        if not status["eligible"]:
            reason = _optional_string(status.get("ineligible_reason"))
            self.notice = f"ineligible ({reason})" if reason else "ineligible"
        grants = status.get("grants")
        if grants is None:
            self.notice = self.notice or "not reported"
            return
        if not isinstance(grants, list):
            message = "Claude reset response has no grants array"
            raise ValueError(message)
        entries = []
        available = 0
        applicable = 0
        for grant in grants:
            if not isinstance(grant, dict):
                message = "invalid Claude reset grant"
                raise ValueError(message)
            left = grant.get("resets_left")
            total = grant.get("resets_total")
            if any(
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
                for value in (left, total)
            ):
                message = "Claude reset grant has invalid remaining counts"
                raise ValueError(message)
            title = _optional_string(grant.get("label")) or "Reset grant"
            state = f"{left} of {total} remaining"
            if grant.get("paused") is True:
                state += "; paused"
            elif grant.get("usable_now") is True:
                state += "; usable now"
                applicable += left
            else:
                state += "; not usable now"
            available += left
            entries.append((
                title,
                state,
                _reset_time(grant.get("ends_at")),
                None,
            ))
        self.entries = tuple(entries)
        if status["eligible"] or entries:
            self.available = available
            self.applicable = applicable


class QuotaChecker:
    def __init__(
        self,
        settings,
        *,
        oauth_beta,
        opener=None,
        agy_command=AGY_QUOTA_COMMAND,
        agy_export_command=AGY_EXPORT_COMMAND,
        agy_trigger=None,
    ):
        self._timeout_seconds = settings.timeout_seconds
        self._agy_url = AGY_CLOUDCODE_URL.format(
            version=settings.agy_api_version
        )
        self._xai_url = XAI_QUOTA_URL.format(version=settings.xai_api_version)
        self._oauth_beta = oauth_beta
        self._opener = opener
        self._agy_command = agy_command
        self._agy_export_command = agy_export_command
        self._agy_oauth_cache = None
        if agy_trigger is not None:
            self._agy_trigger = agy_trigger
        elif agy_command == AGY_QUOTA_COMMAND:
            self._agy_trigger = self._trigger_agy_windows
        else:
            self._agy_trigger = None

    def check(self, targets):
        return tuple(self._check(*target) for target in targets)

    def _check(self, provider, auth, provider_config):
        try:
            if provider == "google":
                return self._agy(provider)
            if provider == CODEX_PROVIDER:
                return self._codex(provider, auth)
            if provider == XAI_PROVIDER:
                return self._xai(provider, auth)
            if provider == META_PROVIDER and isinstance(auth, MetaAuth):
                return self._meta(provider, auth)
            if provider == ANTHROPIC_PROVIDER:
                return self._anthropic(provider, auth)
            endpoint = provider_config["endpoint"]
            hostname = urlsplit(endpoint).hostname
            if hostname == "api.z.ai":
                return self._zai(provider, auth)
            if hostname == "api.deepseek.com":
                return self._deepseek(provider, auth)
            return QuotaResult(
                provider,
                "unavailable",
                detail="quota reporting is not supported for this provider",
            )
        except HTTPError as error:
            return QuotaResult(provider, "failed", detail=f"HTTP {error.code}")
        except Exception as error:
            detail = str(error) or type(error).__name__
            return QuotaResult(provider, "failed", detail=detail)

    def _agy(self, provider):
        try:
            text = self._run_agy_command()
        except FileNotFoundError:
            return QuotaResult(
                provider, "unavailable", detail="agy is not installed"
            )
        stripped = text.lstrip()
        if self._agy_trigger is not None:
            selectors = _unstarted_agy_accounts(stripped)
            if selectors and self._try_trigger_agy(selectors):
                text = self._run_agy_command()
                stripped = text.lstrip()
        return QuotaResult(provider, "ok", windows=_agy_json_windows(stripped))

    def _run_agy_command(self):
        response = subprocess.run(
            self._agy_command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=self._timeout_seconds,
            check=True,
        )
        return response.stdout.decode("utf-8")

    def _try_trigger_agy(self, selectors):
        trigger = self._agy_trigger
        if trigger is None:
            return False
        try:
            return bool(trigger(selectors))
        except Exception as error:
            log.warning("agy quota trigger failed: %s", error)
            return False

    def _trigger_agy_windows(self, selectors):
        refresh_tokens = self._export_agy_refresh_tokens(selectors)
        if not refresh_tokens:
            return False
        client_id, client_secret = self._agy_oauth_client()
        project_id = _agy_default_project_id()
        triggered = False
        for refresh_token in refresh_tokens:
            try:
                if self._trigger_agy_account(
                    refresh_token, client_id, client_secret, project_id
                ):
                    triggered = True
            except Exception as error:
                log.warning("agy quota trigger failed for account: %s", error)
        return triggered

    def _agy_oauth_client(self):
        env_id = _optional_string(os.environ.get("AGY_AUTH_CLIENT_ID"))
        env_secret = _optional_string(os.environ.get("AGY_AUTH_CLIENT_SECRET"))
        if env_id is not None and env_secret is not None:
            return env_id, env_secret
        if self._agy_oauth_cache is not None:
            return self._agy_oauth_cache
        candidates = [Path.home() / ".local/bin/agy"]
        which_agy = shutil.which("agy")
        if which_agy:
            candidates.append(Path(which_agy))
        for path in candidates:
            if not path.is_file():
                continue
            with suppress(Exception):
                self._agy_oauth_cache = discover_agy_oauth_client(
                    path.read_bytes()
                )
                return self._agy_oauth_cache
        message = "could not discover Antigravity OAuth client"
        raise RuntimeError(message)

    def _export_agy_refresh_tokens(self, selectors):
        with tempfile.TemporaryDirectory() as tmpdir:
            response = subprocess.run(
                (*self._agy_export_command, "--dir", tmpdir, *selectors),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self._timeout_seconds,
                check=True,
            )
            payload = json.loads(response.stdout.decode("utf-8"))
            if not isinstance(payload, dict):
                return ()
            data = payload.get("data", payload)
            if not isinstance(data, dict):
                return ()
            exported = data.get("exported")
            if not isinstance(exported, list):
                return ()
            tokens = []
            for item in exported:
                if not isinstance(item, dict):
                    continue
                path = _optional_string(item.get("path"))
                if path is None:
                    continue
                token_file = json.loads(Path(path).read_text("utf-8"))
                if not isinstance(token_file, dict):
                    continue
                token = token_file.get("token")
                if not isinstance(token, dict):
                    continue
                refresh = _optional_string(token.get("refresh_token"))
                if refresh is not None:
                    tokens.append(refresh)
            return tuple(tokens)

    def _trigger_agy_account(
        self, refresh_token, client_id, client_secret, project_id
    ):
        token_payload = self._post_form_json(
            AGY_OAUTH_TOKEN_URL,
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        access_token = _optional_string(token_payload.get("access_token"))
        if access_token is None:
            return False
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": AGY_USER_AGENT,
        }
        assist = self._post_json(
            f"{self._agy_url}:loadCodeAssist",
            headers,
            {
                "cloudaicompanionProject": project_id,
                "metadata": {
                    "ideType": "IDE_UNSPECIFIED",
                    "platform": "PLATFORM_UNSPECIFIED",
                    "pluginType": "GEMINI",
                    "duetProject": project_id,
                },
            },
        )
        resolved_project = (
            _optional_string(assist.get("cloudaicompanionProject"))
            or project_id
        )
        for model in self._agy_trigger_models(headers, resolved_project):
            try:
                self._post_json(
                    f"{self._agy_url}:generateContent",
                    headers,
                    {
                        "project": resolved_project,
                        "model": model,
                        "request": {
                            "contents": [
                                {
                                    "role": "user",
                                    "parts": [{"text": "Reply with only: ok"}],
                                }
                            ]
                        },
                    },
                )
            except (
                HTTPException,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ) as error:
                log.warning(
                    "agy trigger request failed model=%s: %s", model, error
                )
                continue
            if self._agy_gemini_windows_started(headers, resolved_project):
                return True
            log.warning(
                "agy trigger model=%s did not start Gemini quota window", model
            )
        return False

    def _agy_trigger_models(self, headers, resolved_project):
        try:
            payload = self._post_json(
                f"{self._agy_url}:fetchAvailableModels",
                headers,
                {"project": resolved_project},
            )
        except (
            HTTPException,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as error:
            log.warning("agy available-models lookup failed: %s", error)
            return AGY_TRIGGER_MODELS
        return _agy_trigger_model_candidates(payload)

    def _agy_gemini_windows_started(self, headers, resolved_project):
        try:
            summary = self._post_json(
                f"{self._agy_url}:retrieveUserQuotaSummary",
                headers,
                {"project": resolved_project},
            )
        except (
            HTTPException,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as error:
            log.warning("agy quota-start verification failed: %s", error)
            return True
        return not _agy_groups_have_unstarted_gemini(summary.get("groups"))

    def _codex(self, provider, auth):
        credentials = auth.valid_credentials()
        headers = {
            "Authorization": f"Bearer {credentials.access_token}",
            "Accept": "application/json",
        }
        if credentials.account_id:
            headers["ChatGPT-Account-Id"] = credentials.account_id
        payload = self._get_json(CODEX_QUOTA_URL, headers)
        rate_limit = payload.get("rate_limit")
        if not isinstance(rate_limit, dict):
            message = "quota response has no rate_limit object"
            raise ValueError(message)
        keys = ("primary_window", "secondary_window")
        windows = _present(
            _codex_window(rate_limit.get(key), f"regular:{key}") for key in keys
        )
        for limit in payload.get("additional_rate_limits") or ():
            if not isinstance(limit, dict):
                continue
            if limit.get("limit_name") != CODEX_RESERVE_LIMIT_NAME:
                continue
            reserve = limit.get("rate_limit")
            if not isinstance(reserve, dict):
                continue
            windows.extend(
                _present(
                    _codex_window(
                        reserve.get(key),
                        f"reserve:{key}",
                        prefix="Luna Reserve ",
                    )
                    for key in keys
                )
            )
        summary = payload.get("rate_limit_reset_credits")
        resets = ResetCredits(summary if isinstance(summary, dict) else {})
        self._load_credits(
            resets, CODEX_RESET_CREDITS_URL, headers, resets.load
        )
        return QuotaResult(
            provider,
            "ok",
            plan=_optional_string(payload.get("plan_type")),
            windows=windows,
            reset_credits=resets,
        )

    def _anthropic(self, provider, auth):
        if auth.billing_mode != SUBSCRIPTION_BILLING:
            return QuotaResult(
                provider,
                "unavailable",
                detail="Anthropic API keys have no quota endpoint",
            )
        headers = {
            "Authorization": f"Bearer {auth.access_token()}",
            "Accept": "application/json",
            "anthropic-beta": self._oauth_beta,
        }
        payload = self._get_json(ANTHROPIC_QUOTA_URL, headers)
        windows = _present(map(_anthropic_window, payload.get("limits") or ()))
        if not windows:
            windows = _present(
                _anthropic_window(payload.get(key), kind=kind)
                for key, kind in (
                    ("five_hour", "session"),
                    ("seven_day", "weekly_all"),
                )
            )
        resets = ResetCredits({})
        self._load_credits(
            resets, ANTHROPIC_RESET_CREDITS_URL, headers, resets.load_claude
        )
        return QuotaResult(
            provider, "ok", windows=windows, reset_credits=resets
        )

    def _load_credits(self, resets, url, headers, load):
        # The usage snapshot remains useful if grant details fail.
        try:
            load(self._get_json(url, headers))
        except HTTPError as error:
            resets.detail = f"HTTP {error.code}"
        except Exception as error:
            resets.detail = str(error) or type(error).__name__

    def _xai(self, provider, auth):
        if auth.billing_mode != SUBSCRIPTION_BILLING:
            return QuotaResult(
                provider,
                "unavailable",
                detail="xAI API keys have no subscription quota endpoint",
            )
        payload = self._get_json(
            self._xai_url,
            {
                "Authorization": f"Bearer {auth.valid_api_key()}",
                "Accept": "application/json",
                XAI_QUOTA_AUTH_HEADER: XAI_QUOTA_AUTH_VALUE,
            },
        )
        config = payload.get("config")
        if not isinstance(config, dict):
            message = "xAI quota response has no config object"
            raise ValueError(message)
        percent = _number(config.get("creditUsagePercent"))
        if percent is None:
            message = "xAI quota response has no usage percentage"
            raise ValueError(message)
        period = config.get("currentPeriod")
        reset = None
        if isinstance(period, dict):
            reset = _reset_time(period.get("end"))
        windows = [
            QuotaObservation(
                "weekly",
                "weekly",
                7 * 86400,
                percent,
                reset,
                legacy_label="weekly",
            )
        ]
        for item in config.get("productUsage") or ():
            if not isinstance(item, dict):
                continue
            product_percent = _number(item.get("usagePercent"))
            product = _optional_string(item.get("product"))
            if product_percent is None or product is None:
                continue
            windows.append(
                QuotaObservation(
                    f"product:{product}",
                    product,
                    7 * 86400,
                    product_percent,
                    reset,
                    legacy_label=product,
                )
            )
        return QuotaResult(provider, "ok", windows=windows)

    def _meta(self, provider, auth):
        account = auth.account_snapshot()
        usage = account.get("subs_usage")
        if not isinstance(usage, dict):
            return QuotaResult(
                provider,
                "unavailable",
                detail="Meta account has no subscription usage window",
            )
        windows = _present((
            _meta_window(usage.get("window")),
            _meta_named_window("weekly", "7d", 7 * 86400, usage.get("weekly")),
        ))
        return QuotaResult(
            provider,
            "ok",
            plan=_optional_string(account.get("subs_tier_name")),
            windows=windows,
        )

    def _zai(self, provider, auth):
        payload = self._get_json(
            ZAI_QUOTA_URL,
            {**auth.request_headers(), "Accept": "application/json"},
        )
        if payload.get("success") is not True or payload.get("code") != 200:
            message = _optional_string(payload.get("msg")) or "API error"
            raise ValueError(message)
        data = payload.get("data")
        if not isinstance(data, dict):
            message = "quota response has no data object"
            raise ValueError(message)
        windows = _present(map(_zai_window, data.get("limits") or ()))
        plan = _optional_string(data.get("planName")) or _optional_string(
            data.get("plan")
        )
        return QuotaResult(provider, "ok", plan=plan, windows=windows)

    def _deepseek(self, provider, auth):
        payload = self._get_json(
            DEEPSEEK_QUOTA_URL,
            {**auth.request_headers(), "Accept": "application/json"},
        )
        balances = []
        for item in payload.get("balance_infos") or ():
            if not isinstance(item, dict):
                continue
            currency = _optional_string(item.get("currency"))
            total = _optional_string(item.get("total_balance"))
            if currency is not None and total is not None:
                balances.append((currency, total))
        status = "ok" if payload.get("is_available") is True else "exhausted"
        return QuotaResult(provider, status, balances=balances)

    def _get_json(self, url, headers):
        return self._read_json(Request(url, headers=headers, method="GET"))

    def _post_json(self, url, headers, body):
        request = Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        return self._read_json(request)

    def _post_form_json(self, url, form):
        request = Request(
            url,
            data=urlencode(form).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        return self._read_json(request)

    def _read_json(self, request):
        with external_http_response(
            request, timeout=self._timeout_seconds, opener=self._opener
        ) as response:
            payload = json.load(response)
        if not isinstance(payload, dict):
            message = "expected JSON object"
            raise TypeError(message)
        return payload


def format_quotas(results, *, color, now=None, projections, columns=None):
    if now is None:
        now = datetime.now(UTC)
    results = tuple(results)
    windows = []
    for result in results:
        windows.extend(result.windows)
    label_width = max([12, *(len(window.label) for window in windows)])
    bar_width = QUOTA_BAR_WIDTH
    if columns is not None and windows:
        reset_width = max(
            len(_quota_reset_suffix(window.reset_at, now)) for window in windows
        )
        # Indent, label separator, percentage separator and percentage field.
        fixed_width = 2 + label_width + 1 + 1 + 6 + reset_width
        bar_width = min(bar_width, max(1, columns - fixed_width))
    lines = [style("CLIVE QUOTAS", HEADING_STYLE, color), ""]
    for result in results:
        status_style = _status_style(result.status)
        provider = style(result.provider.upper(), HEADING_STYLE, color)
        status = style(result.status.upper(), status_style, color)
        heading = f"{provider}  {status}"
        if result.plan:
            plan = style(result.plan, LIGHT_GREY, color)
            heading += f"  {plan}"
        lines.append(heading)
        for window in _ordered_windows(result.windows):
            line = _quota_line(
                window,
                projections[result.provider, window],
                now,
                color,
                label_width,
                bar_width,
            )
            lines.append(line)
        for currency, total in result.balances:
            label = style(f"{'balance':<12}", LIGHT_GREY, color)
            value = style(f"{total} {currency}", GREEN, color)
            lines.append(f"  {label} {value}")
        lines.extend(
            style(line, SECONDARY_STYLE, color)
            for line in _reset_credit_lines(result.reset_credits, now)
        )
        if result.detail:
            lines.append(f"  {style(result.detail, SECONDARY_STYLE, color)}")
        lines.append("")
    return "\n".join(lines).rstrip()


def quota_status_lines(result, now=None):
    if now is None:
        now = datetime.now(UTC)
    if result.status != "ok":
        detail = f"; {result.detail}" if result.detail else ""
        return (f"  provider quota: {result.status}{detail}",)
    lines = []
    if result.plan:
        lines.append(f"  provider plan: {result.plan}")
    for window in _ordered_windows(result.windows):
        scale = window.capacity_points
        percent = window.used_points
        used = max(0.0, min(scale, percent))
        parts = [f"{scale - used:g}% remaining", f"{used:g}% used"]
        reset_text = _reset_interval(window.reset_at, now)
        if reset_text is not None:
            parts.append(f"resets in {reset_text}")
        lines.append(f"  {window.label} quota: {'; '.join(parts)}")
    for currency, total in result.balances:
        lines.append(f"  balance: {total} {currency}")
    lines.extend(_reset_credit_lines(result.reset_credits, now))
    return tuple(lines) or ("  provider quota: reported but unrecognized",)


def _reset_credit_lines(resets, now):
    if resets is None:
        return ()
    lines = []
    if resets.notice:
        lines.append(f"  extra resets: {resets.notice}")
    if resets.available is not None:
        summary = f"  extra resets: {resets.available:g} available"
        if resets.applicable is not None:
            summary += f"; {resets.applicable:g} applicable now"
        lines.append(summary)
    elif not resets.entries and resets.detail is None and not resets.notice:
        lines.append("  extra resets: none reported")
    for title, status, expiration, supported in resets.entries:
        line = f"    {title}: {status}"
        if supported is False:
            line += "; unsupported by current plan"
        lines.append(f"{line}; {_expiration_text(expiration, now)}")
    if resets.detail:
        lines.append(f"  extra reset details unavailable: {resets.detail}")
    return tuple(lines)


def _expiration_text(expiration, now):
    if expiration is None:
        return "expiration not reported"
    timestamp = utc_timestamp(expiration)
    if timestamp is None:
        return f"expiration unrecognized: {expiration}"
    date = timestamp.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    if timestamp <= now:
        return f"expired {date}"
    interval = _reset_interval(expiration, now)
    return f"expires {date} (in {interval})"


def _quota_line(window, projection, now, color, label_width, bar_width):
    used = projection["used"]
    usage_style = ERROR_STYLE if projection["at_risk"] else GREEN
    bar = _quota_bar(window, used, now, bar_width, usage_style, color)
    label = window.label
    display_label = style(f"{label:<{label_width}}", LIGHT_GREY, color)
    percentage = style(f"{used:>5g}%", usage_style, color)
    line = f"  {display_label} {bar} {percentage}"
    suffix = _quota_reset_suffix(window.reset_at, now)
    return line + style(suffix, SECONDARY_STYLE, color)


def _quota_reset_suffix(reset, now):
    reset_text = _reset_interval(reset, now)
    return f"  resets in {reset_text}" if reset_text is not None else ""


def _quota_bar(window, used, now, width, usage_style, color):
    filled = min(width, int(used * width / window.capacity_points + 0.5))
    if used > 0 and filled == 0:
        filled = 1
    markers = set()
    if (duration := window.duration_seconds) is not None:
        reset_items = window.reset_times or (window.reset_at,)
        for item in reset_items:
            reset_at = utc_timestamp(item) if item is not None else None
            if reset_at is not None:
                seconds = max(0, (reset_at - now).total_seconds())
                if seconds <= duration:
                    elapsed_fraction = (duration - seconds) / duration
                    markers.add(int(elapsed_fraction * (width - 1) + 0.5))
    cells = []
    for index in range(width):
        if index < filled:
            char = QUOTA_RESET_FILLED_MARKER if index in markers else "█"
            background = usage_style.replace("38;", "48;", 1)
            cell_style = (
                f"{CYAN};{background}" if index in markers else usage_style
            )
        else:
            background = QUOTA_EMPTY_BACKGROUND
            if index in markers:
                char = QUOTA_RESET_EMPTY_MARKER
                cell_style = f"{CYAN};{background}"
            elif color:
                char = " "
                cell_style = background
            else:
                char = "░"
                cell_style = SECONDARY_STYLE
        cells.append(style(char, cell_style, color))
    return "".join(cells)


def evaluate_quota_window(window, now, previous=None, lookback_seconds=()):
    scale = window.capacity_points
    used = max(0.0, min(scale, window.used_points))
    used_percent = round(used * 100.0 / scale, 6) if scale > 0 else float(used)
    remaining_percent = (
        round(max(0.0, scale - used) * 100.0 / scale, 6) if scale > 0 else 0.0
    )
    duration = window.duration_seconds
    reset = window.reset_at
    reset_at = utc_timestamp(reset) if reset is not None else None
    remaining = (
        (reset_at - now).total_seconds() if reset_at is not None else None
    )
    rate_remaining = remaining
    if window.reset_times:
        future_remaining = []
        for item in window.reset_times:
            if item is None:
                continue
            item_at = utc_timestamp(item)
            if item_at is not None and item_at > now:
                future_remaining.append((item_at - now).total_seconds())
        if future_remaining:
            remaining = sum(future_remaining) / len(future_remaining)
            rate_remaining = min(future_remaining)
    remaining_seconds = (
        round(max(0.0, remaining), 3) if remaining is not None else None
    )
    elapsed = None
    if duration is not None and remaining is not None:
        elapsed = duration - remaining
    rate_elapsed = None
    if duration is not None and rate_remaining is not None:
        rate_elapsed = duration - rate_remaining
    elapsed_fraction = None
    if (
        duration is not None
        and elapsed is not None
        and 0 <= elapsed <= duration
    ):
        elapsed_fraction = round(elapsed / duration, 6)
    window_rate_per_day = None
    lookback_rates_per_day = {}
    rate_per_day = None
    projected_used_percent = None
    exhaustion_seconds = None
    trend = None
    if reset_at is not None and remaining is not None and remaining > 0:
        if used >= scale:
            trend = ("out now", True)
            exhaustion_seconds = 0
        elif used > 0:
            samples = []
            for record in previous or ():
                at = utc_timestamp(record["at"])
                if (
                    at is not None
                    and same_quota_reset(record["reset"], reset_at)
                    and at < now
                    and (
                        duration is None
                        or (reset_at - at).total_seconds() <= duration
                    )
                ):
                    samples.append((at, record["used"]))
            samples.sort()
            jitter = scale * (QUOTA_USAGE_JITTER_PERCENT / 100.0)
            if not (samples and used < samples[-1][1] - jitter):
                rates = []
                long_rates = []
                if (
                    duration is not None
                    and rate_elapsed is not None
                    and 0 < rate_elapsed <= duration
                ):
                    window_rate = used / rate_elapsed
                    rates.append(window_rate)
                    window_rate_per_day = round(
                        window_rate * 100.0 / scale * 86400, 4
                    )
                    if rate_elapsed >= QUOTA_LONG_LOOKBACK_SECONDS:
                        long_rates.append(window_rate)
                baselines = set()
                for lookback in lookback_seconds:
                    index = None
                    for i in range(len(samples) - 1, -1, -1):
                        if (now - samples[i][0]).total_seconds() >= lookback:
                            index = i
                            break
                    if index is None:
                        continue
                    at, baseline_used = samples[index]
                    if baseline_used > used + jitter:
                        continue
                    if used > baseline_used:
                        while (
                            index > 0 and samples[index - 1][1] == baseline_used
                        ):
                            index -= 1
                        at, baseline_used = samples[index]
                    if at in baselines:
                        continue
                    baselines.add(at)
                    dt = (now - at).total_seconds()
                    sample_rate = max(0.0, used - baseline_used) / dt
                    rates.append(sample_rate)
                    key = _lookback_label(lookback)
                    lookback_rates_per_day[key] = round(
                        sample_rate * 100.0 / scale * 86400, 4
                    )
                    if dt >= QUOTA_LONG_LOOKBACK_SECONDS:
                        long_rates.append(sample_rate)
                if rates:
                    suffix = " (multi-window trend)" if baselines else ""
                    rate = median(rates)
                    if long_rates:
                        rate = max(min(long_rates), min(rate, max(long_rates)))
                    rate_per_day = round(rate * 100.0 / scale * 86400, 4)
                    projected_used_percent = round(
                        (used + rate * remaining) * 100.0 / scale, 2
                    )
                    if rate > 0:
                        exhaustion_seconds = int((scale - used) / rate)
                    if rate == 0 or (scale - used) / rate >= remaining:
                        trend = (f"on pace to last until reset{suffix}", False)
                    else:
                        text = _duration_text(int((scale - used) / rate))
                        trend = (f"est. runs out in {text}{suffix}", True)
    at_risk = used >= scale or (trend is not None and trend[1])
    return {
        "used": used,
        "scale": scale,
        "used_percent": used_percent,
        "remaining_percent": remaining_percent,
        "elapsed_fraction": elapsed_fraction,
        "remaining_seconds": remaining_seconds,
        "window_rate_per_day": window_rate_per_day,
        "lookback_rates_per_day": lookback_rates_per_day,
        "rate_per_day": rate_per_day,
        "projected_used_percent": projected_used_percent,
        "exhaustion_seconds": exhaustion_seconds,
        "at_risk": at_risk,
        "color": "red" if at_risk else "green",
        "trend": trend,
    }


def same_quota_reset(left, right):
    left_at = utc_timestamp(left) if isinstance(left, str) else left
    right_at = utc_timestamp(right) if isinstance(right, str) else right
    if left_at is None or right_at is None:
        return left == right
    return abs((left_at - right_at).total_seconds()) <= (
        QUOTA_RESET_JITTER_SECONDS
    )


def _ordered_windows(windows):
    return sorted(
        windows, key=lambda window: window.duration_seconds or float("inf")
    )


def project_quotas(results, now):
    return {
        (result.provider, window): evaluate_quota_window(window, now)
        for result in results
        for window in result.windows
    }


def _reset_interval(reset, now):
    if reset is None:
        return None
    reset_at = utc_timestamp(reset)
    if reset_at is None:
        return reset
    seconds = max(0, int((reset_at - now).total_seconds()))
    return _duration_text(seconds)


def utc_timestamp(text):
    """Parse ISO text, reading a zoneless time as UTC; None if invalid."""
    try:
        timestamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp


def _lookback_label(seconds):
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _duration_text(seconds):
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _status_style(status):
    if status == "ok":
        return GREEN
    if status in ("failed", "exhausted"):
        return ERROR_STYLE
    return SECONDARY_STYLE


def _combine_agy_windows(buckets_by_window):
    windows = []
    for window, buckets in buckets_by_window.items():
        count = len(buckets)
        total_remaining = sum(remaining for remaining, _ in buckets)
        total_used = round(count * 100 - total_remaining, 6)
        if total_used.is_integer():
            total_used = int(total_used)
        resets = tuple(reset for _, reset in buckets if reset is not None)
        earliest = min(resets, key=utc_timestamp) if resets else None
        label = f"Gemini {window}"
        duration = 7 * 86400 if window == "7d" else 5 * 3600
        windows.append(
            QuotaObservation(
                f"gemini:{window}",
                label,
                duration,
                total_used,
                earliest,
                capacity_points=count * 100,
                reset_times=resets if count > 1 else (),
                legacy_label=label,
            )
        )
    if not windows:
        message = "agy response has no recognized quota windows"
        raise ValueError(message)
    return windows


def _parse_agy_window(percent, reset):
    if percent is None or not math.isfinite(percent) or not 0 <= percent <= 100:
        message = "agy quota percentage is outside 0..100"
        raise ValueError(message)
    if not isinstance(reset, str) or not reset:
        message = "agy response has an invalid quota window"
        raise ValueError(message)
    reset_at = datetime.fromisoformat(reset)
    if reset_at.tzinfo is None:
        message = "agy quota reset has no UTC offset"
        raise ValueError(message)
    return percent, reset_at.astimezone(UTC).isoformat()


def _agy_accounts(text):
    payload = json.loads(text)
    if not isinstance(payload, dict):
        message = "agy response must be a JSON object"
        raise ValueError(message)
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        message = "agy response has no data object"
        raise ValueError(message)
    accounts = data.get("accounts")
    if accounts is None:
        accounts = [data] if isinstance(data.get("groups"), list) else []
    if not isinstance(accounts, list):
        message = "agy response has no accounts list"
        raise ValueError(message)
    return accounts


def _unstarted_agy_accounts(text):
    try:
        accounts = _agy_accounts(text)
    except Exception:
        return ()
    selectors = []
    for account in accounts:
        if not isinstance(account, dict):
            continue
        selector = (
            _optional_string(account.get("id"))
            or _optional_string(account.get("alias"))
            or _optional_string(account.get("email"))
        )
        if selector is None or selector in selectors:
            continue
        if _agy_groups_have_unstarted_gemini(account.get("groups")):
            selectors.append(selector)
    return tuple(selectors)


def _agy_groups_have_unstarted_gemini(groups):
    for group in groups or ():
        if not isinstance(group, dict):
            continue
        name = group.get("name") or group.get("displayName")
        if name != "Gemini Models":
            continue
        for bucket in group.get("buckets") or ():
            if not isinstance(bucket, dict):
                continue
            duration = (
                AGY_WINDOW_DURATIONS.get(bucket.get("window"))
                or AGY_WINDOW_DURATIONS.get(bucket.get("name"))
                or AGY_WINDOW_DURATIONS.get(bucket.get("displayName"))
            )
            if duration in ("7d", "5h") and _agy_bucket_unstarted(bucket):
                return True
    return False


def _agy_bucket_unstarted(bucket):
    description = _optional_string(bucket.get("description"))
    fraction = _number(bucket.get("remaining_fraction"))
    if fraction is None:
        fraction = _number(bucket.get("remainingFraction"))
    if fraction is not None:
        return fraction >= 1.0 and description is None
    remaining = _number(bucket.get("remaining_percent"))
    return remaining is not None and remaining >= 100.0 and description is None


def _agy_trigger_model_candidates(payload):
    if not isinstance(payload, dict):
        return AGY_TRIGGER_MODELS
    models = payload.get("models")
    models = models if isinstance(models, dict) else {}
    grouped = payload.get("groupedModels")
    grouped = grouped if isinstance(grouped, dict) else {}
    by_family = {}
    family_order = []
    for model_id in reversed(_agy_sorted_model_ids(payload)):
        if not _is_agy_gemini_model(model_id, models):
            continue
        family, rank = _agy_model_family_and_rank(model_id, grouped)
        if family not in by_family:
            family_order.append(family)
            by_family[family] = (rank, model_id)
        elif rank < by_family[family][0]:
            by_family[family] = (rank, model_id)
    for family, entry in grouped.items():
        if family in by_family or not isinstance(family, str):
            continue
        candidate = _agy_grouped_model_candidate(family, entry, models)
        if candidate is not None:
            family_order.append(family)
            by_family[family] = (0, candidate)
    candidates = [by_family[family][1] for family in family_order]
    for fallback in AGY_TRIGGER_MODELS:
        if fallback not in candidates:
            candidates.append(fallback)
    return tuple(candidates)


def _agy_sorted_model_ids(payload):
    sorts = payload.get("agentModelSorts")
    if not isinstance(sorts, list):
        return []
    result = []
    for sort in sorts:
        if not isinstance(sort, dict):
            continue
        groups = sort.get("groups")
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            model_ids = group.get("modelIds")
            if not isinstance(model_ids, list):
                continue
            for model_id in model_ids:
                if isinstance(model_id, str) and model_id:
                    result.append(model_id)
    return result


def _is_agy_gemini_model(model_id, models):
    if not isinstance(model_id, str) or not model_id:
        return False
    info = models.get(model_id)
    if isinstance(info, dict):
        provider = info.get("modelProvider")
        api = info.get("apiProvider")
        if provider is not None or api is not None:
            return (
                provider == "MODEL_PROVIDER_GOOGLE"
                or api == "API_PROVIDER_GOOGLE_GEMINI"
            )
    return model_id.startswith("gemini-")


def _agy_model_family_and_rank(model_id, grouped):
    for family in grouped:
        if isinstance(family, str) and model_id.startswith(f"{family}-"):
            suffix = model_id[len(family) + 1 :]
            return family, AGY_THINKING_SUFFIX_RANK.get(suffix, 99)
    for suffix, rank in AGY_THINKING_SUFFIX_RANK.items():
        token = f"-{suffix}"
        if model_id.endswith(token):
            return model_id[: -len(token)], rank
    return model_id, 50


def _agy_grouped_model_candidate(family, entry, models):
    if not isinstance(entry, dict):
        return None
    levels = entry.get("supportedThinkingLevels")
    suffixes = []
    if isinstance(levels, list):
        for level in levels:
            if not isinstance(level, dict):
                continue
            suffix = _optional_string(level.get("thinkingSuffix"))
            if suffix is not None:
                suffixes.append(suffix)
    suffixes.sort(key=lambda item: AGY_THINKING_SUFFIX_RANK.get(item, 99))
    candidates = [f"{family}-{suffix}" for suffix in suffixes] or [family]
    for candidate in candidates:
        if (not models or candidate in models) and _is_agy_gemini_model(
            candidate, models
        ):
            return candidate
    return None


def discover_agy_oauth_client(raw):
    client_id = None
    client_secret = None
    for match in re.finditer(
        rb"[a-z0-9-]{12,128}\.apps\.googleusercontent\.com", raw
    ):
        full = match.group(0).decode("ascii")
        for length in range(40, len(full) + 1):
            candidate = full[len(full) - length :]
            digest = hashlib.sha256(candidate.encode("ascii")).hexdigest()
            if digest == AGY_CLIENT_ID_HASH:
                client_id = candidate
                break
        if client_id is not None:
            break
    for match in re.finditer(rb"GOCSPX-[A-Za-z0-9_-]{12,120}", raw):
        full = match.group(0).decode("ascii")
        for length in range(20, len(full) + 1):
            candidate = full[:length]
            digest = hashlib.sha256(candidate.encode("ascii")).hexdigest()
            if digest == AGY_CLIENT_SECRET_HASH:
                client_secret = candidate
                break
        if client_secret is not None:
            break
    if client_id is None or client_secret is None:
        message = "could not discover Antigravity OAuth client"
        raise ValueError(message)
    return client_id, client_secret


def _agy_default_project_id():
    for key in (
        "AGY_AUTH_PROJECT_ID",
        "ANTIGRAVITY_PROJECT_ID",
        "GEMINI_DEFAULT_PROJECT",
    ):
        value = _optional_string(os.environ.get(key, "").strip())
        if value is not None:
            return value
    project_file = (
        Path.home() / ".gemini/antigravity-cli/cache/default_project_id.txt"
    )
    try:
        value = _optional_string(project_file.read_text("utf-8").strip())
    except OSError:
        value = None
    return value or AGY_DEFAULT_PROJECT_ID


def _agy_json_windows(text):
    accounts = _agy_accounts(text)
    buckets_by_window = {}
    for account in accounts:
        if not isinstance(account, dict):
            message = "agy response has an invalid account entry"
            raise ValueError(message)
        for group in account.get("groups") or ():
            if (
                not isinstance(group, dict)
                or group.get("name") != "Gemini Models"
            ):
                continue
            selected = {}
            for bucket in group.get("buckets") or ():
                if not isinstance(bucket, dict):
                    message = "agy response has an invalid quota window"
                    raise ValueError(message)
                duration = AGY_WINDOW_DURATIONS.get(
                    bucket.get("window")
                ) or AGY_WINDOW_DURATIONS.get(bucket.get("name"))
                if duration is None:
                    continue
                remaining = _number(bucket.get("remaining_percent"))
                if remaining is None:
                    fraction = _number(bucket.get("remaining_fraction"))
                    if fraction is not None:
                        remaining = fraction * 100
                percent, reset_iso = _parse_agy_window(
                    remaining, bucket.get("reset_time")
                )
                previous = selected.get(duration)
                if previous is None or percent < previous[0]:
                    selected[duration] = (percent, reset_iso)
            for window, item in selected.items():
                buckets_by_window.setdefault(window, []).append(item)
    return _combine_agy_windows(buckets_by_window)


def _codex_window(value, allowance_id, *, prefix=""):
    if not isinstance(value, dict):
        return None
    percent = _number(value.get("used_percent"))
    if percent is None:
        return None
    seconds = _number(value.get("limit_window_seconds")) or 0
    hours = round(seconds / 3600)
    if hours >= 144:
        label = "7d"
    elif hours >= 24:
        label = "1d"
    else:
        label = f"{hours}h"
    label = prefix + label
    return QuotaObservation(
        allowance_id,
        label,
        seconds if seconds > 0 else None,
        percent,
        _reset_time(value.get("reset_at")),
        legacy_label=label,
    )


def _anthropic_window(value, *, kind=None):
    if not isinstance(value, dict):
        return None
    if kind is None:
        kind = value.get("kind")
        percent = _number(value.get("percent"))
    else:
        percent = _number(value.get("utilization"))
    labels = {"session": "5h", "weekly_all": "7d"}
    label = labels.get(kind)
    allowance_id = kind
    if kind == "weekly_scoped":
        scope = value.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        if not isinstance(model, dict):
            return None
        model_id = _optional_string(model.get("id"))
        display = _optional_string(model.get("display_name")) or model_id
        if display is not None:
            label = f"{display} 7d"
        # Display-only scoped entries can still be reported, but cannot
        # identify a series safely across observations.
        allowance_id = None if model_id is None else f"model:{model_id}"
    if label is None or percent is None:
        return None
    return QuotaObservation(
        allowance_id,
        label,
        5 * 3600 if kind == "session" else 7 * 86400,
        percent,
        _reset_time(value.get("resets_at")),
        legacy_label=label,
    )


def _zai_window(value):
    if not isinstance(value, dict):
        return None
    percent = _number(value.get("percentage"))
    if percent is None:
        return None
    unit = value.get("unit")
    number = _number(value.get("number"))
    suffixes = {1: "d", 3: "h", 5: "m"}
    seconds_by_unit = {1: 86400, 3: 3600, 5: 60}
    window = "limit"
    duration = None
    if unit in suffixes and number is not None and number > 0:
        window = f"{number:g}{suffixes[unit]}"
        duration = number * seconds_by_unit[unit]
    kind = value.get("type")
    if kind == "TOKENS_LIMIT":
        label = f"tokens {window}"
        allowance_id = f"tokens:{duration}"
    else:
        label = "monthly"
        allowance_id = _optional_string(kind)
        duration = None
    return QuotaObservation(
        allowance_id,
        label,
        duration,
        percent,
        _reset_time(value.get("nextResetTime")),
        legacy_label=label,
    )


def _meta_window(value):
    if not isinstance(value, dict):
        return None
    minutes = _number(value.get("window_duration_mins"))
    if minutes is None or minutes <= 0:
        return None
    label = f"{minutes / 60:g}h" if minutes >= 60 else f"{minutes:g}m"
    return _meta_named_window("period", label, minutes * 60, value)


def _meta_named_window(allowance_id, label, duration, value):
    if not isinstance(value, dict):
        return None
    percent = _number(value.get("used_percent"))
    if percent is None:
        return None
    return QuotaObservation(
        allowance_id,
        label,
        duration,
        percent,
        _reset_time(value.get("resets_at")),
        legacy_label=label,
    )


def _reset_time(value):
    if isinstance(value, int | float):
        timestamp = value / 1000 if value > 1_000_000_000_000 else value
        return datetime.fromtimestamp(timestamp, UTC).isoformat()
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        return value


def _number(value):
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _present(values):
    return [value for value in values if value is not None]


def _optional_string(value):
    return value if isinstance(value, str) and value else None
