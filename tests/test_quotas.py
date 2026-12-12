import io
import json
import re
import sys
from datetime import datetime
from datetime import timedelta
from datetime import UTC
from email.message import Message
from urllib.error import HTTPError

import pyte
import pytest

from clive.constants import CYAN
from clive.constants import ERROR_STYLE
from clive.constants import GREEN
from clive.constants import QUOTA_BAR_WIDTH
from clive.constants import SUBSCRIPTION_BILLING
from clive.providers.meta_auth import MetaAuth
from clive.quota_snapshots import QuotaSnapshots
from clive.quotas import evaluate_quota_window
from clive.quotas import format_quotas
from clive.quotas import project_quotas
from clive.quotas import quota_status_lines
from clive.quotas import QuotaChecker
from clive.quotas import QuotaObservation
from clive.quotas import QuotaResult


def _quota_trend(label, percent, reset, now, previous, lookback_seconds):
    return evaluate_quota_window(
        _window(label, percent, reset), now, previous, lookback_seconds
    )["trend"]


def _window(label, used, reset, capacity=100, resets=()):
    durations = {
        "5h": 18000,
        "Gemini 5h": 18000,
        "Meta 5h": 18000,
        "tokens 5h": 18000,
        "Claude and GPT 5h": 18000,
        "1d": 86400,
        "30m": 1800,
        "7d": 604800,
        "Gemini 7d": 604800,
        "Luna Reserve 7d": 604800,
        "weekly": 604800,
        "Anthropic 7d": 604800,
        "Codex 7d": 604800,
        "Claude and GPT 7d": 604800,
    }
    ids = {
        "5h": "regular:primary_window",
        "7d": "regular:secondary_window",
        "Gemini 7d": "gemini:7d",
        "Gemini 5h": "gemini:5h",
    }
    return QuotaObservation(
        ids.get(label, label),
        label,
        durations.get(label),
        used,
        reset,
        capacity,
        resets,
        label,
    )


def _render(results, *, color, now=None, columns=None, projections=None):
    if now is None:
        now = datetime.now(UTC)
    if projections is None:
        projections = project_quotas(results, now)
    return format_quotas(
        results, color=color, now=now, columns=columns, projections=projections
    )


def _bar_for(output, label):
    row = next(
        line for line in output.splitlines() if line.startswith(f"  {label} ")
    )
    match = re.search(r"[█░◆◇]+", row)
    assert match is not None
    return match[0]


@pytest.mark.parametrize(
    ("label", "remaining", "expected_position"),
    [
        ("Gemini 5h", timedelta(hours=2, minutes=21), 25),
        ("Gemini 5h", timedelta(hours=2, minutes=30), 24),
        ("tokens 5h", timedelta(hours=5), 0),
        ("1d", timedelta(hours=12), 24),
        ("30m", timedelta(minutes=15), 24),
        ("Gemini 7d", timedelta(days=2, hours=3), 33),
        ("Luna Reserve 7d", timedelta(days=3, hours=12), 24),
        ("weekly", timedelta(days=7), 0),
        ("Gemini 5h", timedelta(hours=5, minutes=1), None),
        ("monthly", timedelta(hours=2), None),
    ],
)
def test_quota_reset_marker_uses_elapsed_fraction_of_own_window(
    label, remaining, expected_position
):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    reset = (now + remaining).isoformat()
    result = QuotaResult("provider", "ok", windows=(_window(label, 6, reset),))

    output = _render((result,), color=False, now=now)
    bar = _bar_for(output, label)

    if expected_position is None:
        assert "◆" not in bar and "◇" not in bar
    else:
        assert bar[expected_position] == ("◆" if expected_position < 3 else "◇")
    assert bar.count("█") + bar.count("◆") == 3


@pytest.mark.parametrize(
    ("days", "expected_position"),
    [(-1, 47), (0, 47), (0.5, 44), (3.5, 24), (7, 0)],
)
def test_quota_reset_marker_moves_right_as_reset_approaches(
    days, expected_position
):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    reset = (now + timedelta(days=days)).isoformat()
    result = QuotaResult("codex", "ok", windows=(_window("7d", 50, reset),))

    output = _render((result,), color=False, now=now)
    bar = _bar_for(output, "7d")

    assert len(bar) == 48
    marker = "◆" if expected_position < 24 else "◇"
    assert bar[expected_position] == marker
    assert bar.count("█") + bar.count("◆") == 24
    assert bar.count("░") + bar.count("◇") == 24
    assert "\x1b" not in output


@pytest.mark.parametrize(
    ("label", "used", "remaining", "position", "below_average"),
    [
        ("Gemini 5h", 6, timedelta(hours=2, minutes=17), 26, True),
        ("Gemini 7d", 58, timedelta(days=2, hours=3), 33, True),
        ("Meta 5h", 73, timedelta(hours=3, minutes=41), 12, False),
        ("Anthropic 7d", 29, timedelta(days=1, hours=14), 36, True),
        ("Codex 7d", 26, timedelta(days=5, hours=11), 10, False),
    ],
)
def test_quota_marker_compares_usage_with_elapsed_window(
    label, used, remaining, position, below_average
):
    now = datetime(2026, 10, 21, tzinfo=UTC)
    result = QuotaResult(
        "provider",
        "ok",
        windows=(_window(label, used, (now + remaining).isoformat()),),
    )
    output = _render((result,), color=False, now=now)
    bar = _bar_for(output, label)

    assert bar[position] == ("◇" if below_average else "◆")
    filled = bar.count("█") + bar.count("◆")
    assert (position >= filled) is below_average


@pytest.mark.parametrize("reset", [None, "invalid", "2026-01-09T00:00:00Z"])
def test_quota_reset_marker_omits_unknown_or_beyond_seven_days(reset):
    result = QuotaResult("codex", "ok", windows=(_window("7d", 50, reset),))
    output = _render(
        (result,), color=False, now=datetime(2026, 1, 1, tzinfo=UTC)
    )
    bar = _bar_for(output, "7d")

    assert bar == "█" * (QUOTA_BAR_WIDTH // 2) + "░" * (QUOTA_BAR_WIDTH // 2)
    if reset is not None:
        assert "resets in" in output


@pytest.mark.parametrize(
    ("percent", "marker", "fill"),
    [(-5, "◇", 0), (0, "◇", 0), (100, "◆", 48), (110, "◆", 48)],
)
def test_quota_reset_marker_preserves_empty_and_full_usage(
    percent, marker, fill
):
    result = QuotaResult(
        "codex", "ok", windows=(_window("7d", percent, "2026-01-04T12:00:00Z"),)
    )
    output = _render(
        (result,), color=False, now=datetime(2026, 1, 1, tzinfo=UTC)
    )
    bar = _bar_for(output, "7d")

    assert bar[24] == marker
    assert bar.count("█") + bar.count("◆") == fill
    assert f"{max(0, min(100, percent))}%" in output


@pytest.mark.parametrize(
    ("used", "previous", "marker", "background"),
    [
        (75, None, "◆", "48;2;224;108;117"),
        (10, None, "◇", "48;2;30;30;30"),
        (75, [75, 75], "◆", "48;2;120;200;140"),
    ],
)
def test_quota_reset_marker_background_matches_underlying_segment(
    used, previous, marker, background
):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    reset = "2026-01-04T12:00:00Z"
    window = _window("7d", used, reset)
    result = QuotaResult("codex", "ok", windows=(window,))
    history = [
        {
            "at": (now - timedelta(hours=hours)).isoformat(),
            "used": value,
            "reset": reset,
        }
        for hours, value in zip((6, 1), previous or (), strict=False)
    ]
    projection = evaluate_quota_window(window, now, history, (3600, 21600))
    output = _render(
        (result,),
        color=True,
        now=now,
        projections={("codex", window): projection},
    )
    assert f"\x1b[{CYAN};{background}m{marker}\x1b[0m" in output
    screen = pyte.Screen(160, 24)
    pyte.Stream(screen).feed(output.replace("\n", "\r\n"))
    row = next(
        index for index, text in enumerate(screen.display) if marker in text
    )
    column = screen.display[row].index(marker)
    cell = screen.buffer[row][column]
    neighbor = screen.buffer[row][column - 1]
    if marker == "◇":
        assert neighbor.data == " "
        assert cell.bg == neighbor.bg == "1e1e1e"
    else:
        assert cell.bg == neighbor.fg
    if previous:
        assert f"\x1b[{GREEN}m█" in output


@pytest.mark.parametrize("columns", [80, 60, 1])
def test_quota_bars_share_width_and_alignment_with_column_limit(columns):
    results = (
        QuotaResult("codex", "ok", windows=(_window("5h", 20, None),)),
        QuotaResult(
            "google",
            "ok",
            windows=(_window("Gemini 7d", 75, "2026-01-04T12:00:00Z"),),
        ),
    )
    output = _render(
        results,
        color=False,
        columns=columns,
        now=datetime(2026, 1, 1, tzinfo=UTC),
    )
    bars = [_bar_for(output, label) for label in ("5h", "Gemini 7d")]
    rows = [
        line
        for line in output.splitlines()
        if line.startswith(("  5h ", "  Gemini 7d "))
    ]

    assert len(bars[0]) == len(bars[1])
    assert 1 <= len(bars[0]) <= QUOTA_BAR_WIDTH
    assert rows[0].index(bars[0]) == rows[1].index(bars[1])
    if columns == 1:
        assert len(bars[0]) == 1
    else:
        assert len(bars[0]) < QUOTA_BAR_WIDTH
        assert all(len(row) <= columns for row in rows)


def agy_bucket(window, remaining_percent, reset_time, **fields):
    return dict(
        window=window,
        remaining_percent=remaining_percent,
        reset_time=reset_time,
        **fields,
    )


def agy_group(name, *buckets):
    return {"name": name, "buckets": list(buckets)}


def agy_account(*groups, **fields):
    return {**fields, "groups": list(groups)}


def agy_usage(*accounts, **metadata):
    return {**metadata, "data": {"accounts": list(accounts)}}


def check_agy_usage(payload):
    checker = QuotaChecker(
        timeout_seconds=3,
        agy_command=(sys.executable, "-c", f"print({json.dumps(payload)!r})"),
    )
    return checker.check((("google", None, {}),))[0]


def test_google_quota_uses_agy_windows_in_report_and_snapshots(tmp_path):
    account = agy_account(
        agy_group(
            "Gemini Models",
            agy_bucket("weekly", 42, "2026-10-23T22:31:00Z"),
            agy_bucket("5h", 96, "2026-10-21T21:25:00Z"),
        ),
        agy_group(
            "Claude and GPT models",
            agy_bucket("weekly", 100, "2026-10-28T18:01:00Z"),
            agy_bucket("5h", 100, "2026-10-21T23:01:00Z"),
        ),
    )
    payload = agy_usage(account)
    result = check_agy_usage(payload)
    assert result.status == "ok"
    assert result.windows == (
        _window("Gemini 7d", 58, "2026-10-23T22:31:00+00:00"),
        _window("Gemini 5h", 4, "2026-10-21T21:25:00+00:00"),
    )
    now = datetime(2026, 10, 21, 20, tzinfo=UTC)
    output = _render((result,), color=False, now=now)
    assert "GOOGLE  OK" in output
    assert "resets in 1h 25m" in output
    store = QuotaSnapshots(tmp_path / "quotas.json", max_samples=10)
    store.capture((result,), now)
    store.capture((result,), now + timedelta(minutes=1))
    saved = json.loads((tmp_path / "quotas.json").read_text())
    assert saved["series"]["google"]["gemini:7d"][0]["used"] == 58


def test_google_quota_combines_agy_auth_accounts_and_marks_both_resets(
    tmp_path,
):
    payload = agy_usage(
        {
            "alias": "alt",
            "groups": [
                agy_group(
                    "Gemini Models",
                    agy_bucket("weekly", 100, "2026-10-28T20:00:00Z"),
                    agy_bucket("5h", 90, "2026-10-21T23:45:00Z"),
                ),
                agy_group(
                    "Claude and GPT models",
                    agy_bucket("5h", 100, "2026-10-21T23:00:00Z"),
                ),
            ],
        },
        {
            "alias": "jv-1",
            "groups": [
                agy_group(
                    "Gemini Models",
                    agy_bucket("weekly", 20, "2026-10-25T08:00:00Z"),
                    agy_bucket("5h", 50, "2026-10-21T21:15:00Z"),
                )
            ],
        },
        schema_version=1,
        command="usage",
    )
    result = check_agy_usage(payload)
    assert result.status == "ok"
    assert result.as_dict()["windows"] == [
        {
            "label": "Gemini 7d",
            "used_percent": 80,
            "reset_at": "2026-10-25T08:00:00+00:00",
            "remaining_percent": 120,
            "reset_times": [
                "2026-10-28T20:00:00+00:00",
                "2026-10-25T08:00:00+00:00",
            ],
        },
        {
            "label": "Gemini 5h",
            "used_percent": 60,
            "reset_at": "2026-10-21T21:15:00+00:00",
            "remaining_percent": 140,
            "reset_times": [
                "2026-10-21T23:45:00+00:00",
                "2026-10-21T21:15:00+00:00",
            ],
        },
    ]
    now = datetime(2026, 10, 21, 20, tzinfo=UTC)
    output = _render((result,), color=False, now=now)
    bar_5h = _bar_for(output, "Gemini 5h")
    bar_7d = _bar_for(output, "Gemini 7d")
    assert len(bar_5h) == QUOTA_BAR_WIDTH
    assert len(bar_7d) == QUOTA_BAR_WIDTH
    assert bar_5h.count("◆") + bar_5h.count("◇") == 2
    assert bar_7d.count("◆") + bar_7d.count("◇") == 2
    assert bar_5h.count("█") + bar_5h.count("◆") == int(
        60 * QUOTA_BAR_WIDTH / 200 + 0.5
    )
    assert bar_7d.count("█") + bar_7d.count("◆") == int(
        80 * QUOTA_BAR_WIDTH / 200 + 0.5
    )
    assert quota_status_lines(result, now) == (
        "  Gemini 5h quota: 140% remaining; 60% used; resets in 1h 15m",
        "  Gemini 7d quota: 120% remaining; 80% used; resets in 3d 12h",
    )
    store = QuotaSnapshots(tmp_path / "quotas.json", max_samples=10)
    store.capture((result,), now)
    over_hundred = QuotaResult(
        "google",
        "ok",
        windows=(
            _window(
                "Gemini 7d",
                130,
                "2026-10-25T08:00:00+00:00",
                200,
                ("2026-10-28T20:00:00+00:00", "2026-10-25T08:00:00+00:00"),
            ),
        ),
    )
    store.capture((over_hundred,), now + timedelta(minutes=1))
    saved = json.loads((tmp_path / "quotas.json").read_text())
    assert saved["series"]["google"]["gemini:7d"][0]["used"] == 80


def test_google_quota_triggers_unstarted_gemini_windows_and_refreshes(
    tmp_path, monkeypatch
):
    state_file = tmp_path / "triggered.json"
    active_weekly = agy_bucket(
        "weekly",
        58,
        "2026-11-06T00:17:06Z",
        remaining_fraction=0.58,
        description="started",
    )
    idle_short = agy_bucket(
        "5h",
        100,
        "2026-11-02T04:00:00Z",
        remaining_fraction=0.9999,
        description="started",
    )

    def usage(active_short, idle_weekly):
        return agy_usage(
            agy_account(
                agy_group("Gemini Models", active_weekly, active_short),
                id="acct_active",
                alias="alt",
            ),
            agy_account(
                agy_group("Gemini Models", idle_weekly, idle_short),
                id="acct_idle",
                alias="jv-1",
            ),
        )

    before = usage(
        agy_bucket("5h", 100, "2026-11-02T05:00:00Z", remaining_fraction=1),
        agy_bucket("weekly", 100, "2026-11-09T00:00:00Z", remaining_fraction=1),
    )
    after = usage(
        agy_bucket(
            "5h",
            100,
            "2026-11-02T05:01:00Z",
            remaining_fraction=0.9997,
            description="started",
        ),
        agy_bucket(
            "weekly",
            100,
            "2026-11-09T00:01:00Z",
            remaining_fraction=0.9999,
            description="started",
        ),
    )
    usage_script = (
        "import json, pathlib; "
        f"p = pathlib.Path({str(state_file)!r}); "
        f"print(json.dumps({after!r} if p.exists() else {before!r}))"
    )
    export_script = (
        "import json, pathlib, sys; "
        "args = sys.argv[1:]; "
        "d = pathlib.Path(args[args.index('--dir') + 1]); "
        "sels = [a for i, a in enumerate(args) "
        "if a != '--dir' and (i == 0 or args[i - 1] != '--dir')]; "
        f"pathlib.Path({str(state_file)!r}).write_text(json.dumps(sels)); "
        "exported = []; "
        "[((p := d / f'{s}.json').write_text("
        "json.dumps({'token': {'refresh_token': f'rt-{s}'}})), "
        "exported.append({'path': str(p)})) for s in sels]; "
        "print(json.dumps({'data': {'exported': exported}}))"
    )
    monkeypatch.setenv("AGY_AUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("AGY_AUTH_CLIENT_SECRET", "test-client-secret")
    requests_seen = []

    def open_request(request, timeout):
        assert timeout == 3
        requests_seen.append((request.full_url, request.data.decode("utf-8")))
        if request.full_url.endswith("/token"):
            payload = {"access_token": "tok-123"}
        elif request.full_url.endswith(":loadCodeAssist"):
            payload = {"cloudaicompanionProject": "aicode-consumers"}
        elif request.full_url.endswith(":fetchAvailableModels"):
            payload = {
                "agentModelSorts": [
                    {
                        "groups": [
                            {
                                "modelIds": [
                                    "gemini-4-neon-high",
                                    "gemini-4-neon-low",
                                    "gemini-4-carbon-high",
                                    "gemini-4-carbon-low",
                                    "gemini-4-hydrogen-high",
                                    "gemini-4-hydrogen-low",
                                    "claude-sonnet-5-5-low",
                                ]
                            }
                        ]
                    }
                ],
                "models": {
                    "gemini-2.5-flash-lite": {
                        "modelProvider": "MODEL_PROVIDER_GOOGLE"
                    },
                    "gemini-4-hydrogen-low": {
                        "modelProvider": "MODEL_PROVIDER_GOOGLE"
                    },
                    "claude-sonnet-5-5-low": {
                        "modelProvider": "MODEL_PROVIDER_ANTHROPIC"
                    },
                },
            }
        elif request.full_url.endswith(":retrieveUserQuotaSummary"):
            payload = {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "window": "weekly",
                                "remainingFraction": 0.9999,
                                "description": "started",
                            },
                            {
                                "window": "5h",
                                "remainingFraction": 0.9997,
                                "description": "started",
                            },
                        ],
                    }
                ]
            }
        else:
            payload = {"response": {"candidates": [{"content": {}}]}}
        return FakeResponse(json.dumps(payload).encode("utf-8"))

    checker = QuotaChecker(
        timeout_seconds=3,
        opener=open_request,
        agy_command=(sys.executable, "-c", usage_script),
        agy_export_command=(sys.executable, "-c", export_script),
    )
    checker._agy_trigger = checker._trigger_agy_windows
    result = checker.check((("google", None, {}),))[0]
    assert json.loads(state_file.read_text("utf-8")) == [
        "acct_active",
        "acct_idle",
    ]
    generated_models = [
        json.loads(body)["model"]
        for url, body in requests_seen
        if url.endswith(":generateContent")
    ]
    assert generated_models == [
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-low",
    ]
    assert len(requests_seen) == 10
    assert result.as_dict()["windows"] == [
        {
            "label": "Gemini 7d",
            "used_percent": 42,
            "reset_at": "2026-11-06T00:17:06+00:00",
            "remaining_percent": 158.0,
            "reset_times": [
                "2026-11-06T00:17:06+00:00",
                "2026-11-09T00:01:00+00:00",
            ],
        },
        {
            "label": "Gemini 5h",
            "used_percent": 0,
            "reset_at": "2026-11-02T04:00:00+00:00",
            "remaining_percent": 200.0,
            "reset_times": [
                "2026-11-02T05:01:00+00:00",
                "2026-11-02T04:00:00+00:00",
            ],
        },
    ]


def test_google_quota_trigger_retries_next_model_when_window_stays_unstarted(
    monkeypatch,
):
    monkeypatch.setenv("AGY_AUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("AGY_AUTH_CLIENT_SECRET", "test-client-secret")
    models_tried = []

    def open_request(request, timeout):
        assert timeout == 3
        url = request.full_url
        if url.endswith("/token"):
            payload = {"access_token": "tok-123"}
        elif url.endswith(":loadCodeAssist"):
            payload = {"cloudaicompanionProject": "aicode-consumers"}
        elif url.endswith(":fetchAvailableModels"):
            payload = {
                "agentModelSorts": [
                    {
                        "groups": [
                            {
                                "modelIds": [
                                    "gemini-5-pro-low",
                                    "gemini-5-free-low",
                                ]
                            }
                        ]
                    }
                ]
            }
        elif url.endswith(":generateContent"):
            body = json.loads(request.data.decode("utf-8"))
            models_tried.append(body["model"])
            payload = {"response": {"candidates": [{"content": {}}]}}
        elif url.endswith(":retrieveUserQuotaSummary"):
            started = len(models_tried) >= 2
            bucket = (
                {
                    "window": "5h",
                    "remainingFraction": 0.9999,
                    "description": "started",
                }
                if started
                else {"window": "5h", "remainingFraction": 1}
            )
            payload = {
                "groups": [
                    {"displayName": "Gemini Models", "buckets": [bucket]}
                ]
            }
        else:
            pytest.fail(f"unexpected URL {url}")
        return FakeResponse(json.dumps(payload).encode("utf-8"))

    checker = QuotaChecker(timeout_seconds=3, opener=open_request)
    assert checker._trigger_agy_account(
        "rt-1", "test-client-id", "test-client-secret", "default-cli-project"
    )
    assert models_tried == ["gemini-5-free-low", "gemini-5-pro-low"]


def test_google_quota_trigger_falls_back_when_model_discovery_fails(
    monkeypatch,
):
    monkeypatch.setenv("AGY_AUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("AGY_AUTH_CLIENT_SECRET", "test-client-secret")
    models_tried = []

    def open_request(request, timeout):
        assert timeout == 3
        url = request.full_url
        if url.endswith("/token"):
            payload = {"access_token": "tok-123"}
        elif url.endswith(":loadCodeAssist"):
            payload = {"cloudaicompanionProject": "aicode-consumers"}
        elif url.endswith(":fetchAvailableModels"):
            raise HTTPError(url, 503, "unavailable", hdrs=Message(), fp=None)
        elif url.endswith(":generateContent"):
            body = json.loads(request.data.decode("utf-8"))
            models_tried.append(body["model"])
            payload = {"response": {"candidates": [{"content": {}}]}}
        elif url.endswith(":retrieveUserQuotaSummary"):
            payload = {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "window": "5h",
                                "remainingFraction": 0.9999,
                                "description": "started",
                            }
                        ],
                    }
                ]
            }
        else:
            pytest.fail(f"unexpected URL {url}")
        return FakeResponse(json.dumps(payload).encode("utf-8"))

    checker = QuotaChecker(timeout_seconds=3, opener=open_request)
    assert checker._trigger_agy_account(
        "rt-1", "test-client-id", "test-client-secret", "default-cli-project"
    )
    assert models_tried == ["gemini-4-hydrogen-low"]


def test_google_quota_trigger_uses_grouped_models_without_sorts(monkeypatch):
    monkeypatch.setenv("AGY_AUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("AGY_AUTH_CLIENT_SECRET", "test-client-secret")
    models_tried = []

    def open_request(request, timeout):
        assert timeout == 3
        url = request.full_url
        if url.endswith("/token"):
            payload = {"access_token": "tok-123"}
        elif url.endswith(":loadCodeAssist"):
            payload = {"cloudaicompanionProject": "aicode-consumers"}
        elif url.endswith(":fetchAvailableModels"):
            payload = {
                "groupedModels": {
                    "claude-opus-5-5": {
                        "supportedThinkingLevels": [{"thinkingSuffix": "low"}]
                    },
                    "gemini-5-mini": {
                        "supportedThinkingLevels": [
                            {"thinkingSuffix": "high"},
                            {"thinkingSuffix": "low"},
                        ]
                    },
                },
                "models": {
                    "claude-opus-5-5-low": {
                        "modelProvider": "MODEL_PROVIDER_ANTHROPIC"
                    },
                    "gemini-5-mini-high": {
                        "modelProvider": "MODEL_PROVIDER_GOOGLE"
                    },
                    "gemini-5-mini-low": {
                        "modelProvider": "MODEL_PROVIDER_GOOGLE"
                    },
                },
            }
        elif url.endswith(":generateContent"):
            body = json.loads(request.data.decode("utf-8"))
            models_tried.append(body["model"])
            payload = {"response": {"candidates": [{"content": {}}]}}
        elif url.endswith(":retrieveUserQuotaSummary"):
            payload = {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "window": "5h",
                                "remainingFraction": 0.9999,
                                "description": "started",
                            }
                        ],
                    }
                ]
            }
        else:
            pytest.fail(f"unexpected URL {url}")
        return FakeResponse(json.dumps(payload).encode("utf-8"))

    checker = QuotaChecker(timeout_seconds=3, opener=open_request)
    assert checker._trigger_agy_account(
        "rt-1", "test-client-id", "test-client-secret", "default-cli-project"
    )
    assert models_tried == ["gemini-5-mini-low"]


@pytest.mark.parametrize(
    ("script", "timeout", "expected"),
    [
        ("raise SystemExit(7)", 3, "status 7"),
        ("import time; time.sleep(60)", 0.1, "timed out"),
        ('print(\'{"data": {"accounts": []}}\')', 3, "no recognized quota"),
    ],
)
def test_google_quota_failure_preserves_later_results(
    script, timeout, expected
):
    checker = QuotaChecker(
        timeout_seconds=timeout, agy_command=(sys.executable, "-c", script)
    )
    results = checker.check((
        ("google", None, {}),
        ("other", None, {"endpoint": "https://example.com"}),
    ))
    assert results[0].status == "failed"
    assert expected in results[0].detail
    assert results[1].status == "unavailable"


def test_google_quota_reports_missing_executable(tmp_path):
    checker = QuotaChecker(
        timeout_seconds=3, agy_command=(str(tmp_path / "missing"),)
    )
    result = checker.check((("google", None, {}),))[0]
    assert result.status == "unavailable"
    assert result.detail == "agy is not installed"


@pytest.mark.parametrize(
    ("remaining", "reset", "expected"),
    [
        (0, "2026-11-01T01:30:00-05:00", 100),
        (100, "2026-11-01T06:30:00Z", 0),
        (12.5, "2026-11-01T01:30:00-05:00", 87.5),
    ],
)
def test_google_quota_preserves_reset_instant_and_percentage(
    remaining, reset, expected
):
    group = agy_group("Gemini Models", agy_bucket("weekly", remaining, reset))
    result = check_agy_usage(agy_usage(agy_account(group)))
    assert result.windows == (
        _window("Gemini 7d", expected, "2026-11-01T06:30:00+00:00"),
    )


@pytest.mark.parametrize(
    ("remaining", "reset", "expected_detail"),
    [
        (101, "2026-10-23T22:31:00Z", "percentage"),
        (float("nan"), "2026-10-23T22:31:00Z", "percentage"),
        ("42", "2026-10-23T22:31:00Z", "percentage"),
        (42, "2026-10-23T22:31:00", "UTC offset"),
        (42, "invalid", "isoformat"),
    ],
)
def test_google_quota_rejects_invalid_usage_or_reset(
    remaining, reset, expected_detail
):
    group = agy_group("Gemini Models", agy_bucket("weekly", remaining, reset))
    result = check_agy_usage(agy_usage(agy_account(group)))
    assert result.status == "failed"
    assert expected_detail in result.detail


class FakeResponse(io.BytesIO):
    status = 200


class FakeAuth:
    billing_mode = "metered"

    def __init__(self, headers=None):
        self._headers = headers or {"Authorization": "Bearer test"}

    def request_headers(self):
        return self._headers


class FakeCredentials:
    def __init__(self, access_token="token", account_id="account"):
        self.access_token = access_token
        self.account_id = account_id


class CodexAuth:
    def valid_credentials(self):
        return FakeCredentials()


class SubscriptionAuth:
    billing_mode = SUBSCRIPTION_BILLING

    def valid_api_key(self):
        return "xai-token"


class ClaudeAuth:
    billing_mode = SUBSCRIPTION_BILLING

    def access_token(self):
        return "oauth-token"


def _opener(payloads):
    remaining = list(payloads)

    def open_request(_request, timeout):
        assert timeout == 3
        return FakeResponse(json.dumps(remaining.pop(0)).encode())

    return open_request


def test_checks_codex_zai_deepseek_and_unsupported_provider():
    checker = QuotaChecker(
        timeout_seconds=3,
        opener=_opener([
            {
                "plan_type": "plus",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 20,
                        "limit_window_seconds": 18000,
                        "reset_at": 0,
                    }
                },
            },
            {"credits": [], "available_count": 0},
            {
                "success": True,
                "code": 200,
                "data": {
                    "planName": "Coding Plan",
                    "limits": [
                        {
                            "type": "TOKENS_LIMIT",
                            "percentage": 25,
                            "unit": 3,
                            "number": 5,
                            "nextResetTime": 1_788_000_000_000,
                        }
                    ],
                },
            },
            {
                "is_available": True,
                "balance_infos": [
                    {"currency": "USD", "total_balance": "12.50"}
                ],
            },
        ]),
    )
    targets = (
        ("codex", CodexAuth(), {}),
        ("zai", FakeAuth(), {"endpoint": "https://api.z.ai/api/x"}),
        (
            "deepseek",
            FakeAuth(),
            {"endpoint": "https://api.deepseek.com/chat/completions"},
        ),
        ("mistral", FakeAuth(), {"endpoint": "https://api.mistral.ai/v1"}),
    )

    results = checker.check(targets)
    output = _render(
        results, color=False, now=datetime(2026, 8, 29, 0, 0, tzinfo=UTC)
    )

    assert output.startswith("CLIVE QUOTAS")
    assert "CODEX  OK  plus" in output
    assert "20%" in output
    codex_bar = _bar_for(output, "5h")
    assert codex_bar.count("█") + codex_bar.count("◆") == int(
        20 * QUOTA_BAR_WIDTH / 100 + 0.5
    )
    assert "ZAI  OK  Coding Plan" in output
    assert "25%" in output
    tokens_bar = _bar_for(output, "tokens 5h")
    assert tokens_bar.count("█") + tokens_bar.count("◆") == int(
        25 * QUOTA_BAR_WIDTH / 100 + 0.5
    )
    assert "resets in 10h 40m" in output
    assert "balance      12.50 USD" in output
    assert "MISTRAL  UNAVAILABLE" in output
    assert "quota reporting is not supported for this provider" in output


@pytest.mark.parametrize("provider", ["anthropic", "xai"])
def test_api_key_quota_is_unavailable_without_request(provider):
    def fail_request(_request, _timeout):
        message = "unexpected request"
        raise AssertionError(message)

    checker = QuotaChecker(timeout_seconds=3, opener=fail_request)

    result = checker.check(((provider, FakeAuth(), {}),))[0]

    assert result.status == "unavailable"
    assert "API keys" in result.detail


def test_nonzero_usage_always_has_a_visible_bar_segment():
    output = _render(
        (QuotaResult("provider", "ok", windows=(_window("5h", 1, None),)),),
        color=False,
    )

    assert _bar_for(output, "5h") == "█" + "░" * (QUOTA_BAR_WIDTH - 1)
    assert "1%" in output


@pytest.mark.parametrize(
    ("percent", "reset", "expected"),
    [
        (75, "2026-01-01T14:00:00Z", "est. runs out in 1h 0m"),
        (10, "2026-01-01T14:00:00Z", "on pace to last until reset"),
        (20, "2026-01-01T15:00:00Z", "on pace to last until reset"),
        (40, "2026-01-01T15:00:00Z", "on pace to last until reset"),
        (100, "2026-01-01T14:00:00Z", "out now"),
    ],
)
def test_quota_trend_estimates_exhaustion_from_elapsed_window(
    percent, reset, expected
):
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    trend = _quota_trend("5h", percent, reset, now, None, ())

    assert trend is not None
    assert trend[0] == expected


@pytest.mark.parametrize(
    ("label", "percent", "reset"),
    [
        ("5h", 50, None),
        ("5h", 50, "invalid"),
        ("monthly", 50, "2026-01-01T14:00:00Z"),
        ("5h", 0, "2026-01-01T14:00:00Z"),
        ("5h", 50, "2026-01-01T12:00:00Z"),
        ("5h", 50, "2026-01-01T17:00:00Z"),
    ],
)
def test_quota_trend_omits_estimate_without_elapsed_usage_and_reset(
    label, percent, reset
):
    trend = _quota_trend(
        label, percent, reset, datetime(2026, 1, 1, 12, tzinfo=UTC), None, ()
    )

    assert trend is None


def test_quota_trend_colors_early_exhaustion():
    result = QuotaResult(
        "codex", "ok", windows=(_window("5h", 75, "2026-01-01T14:00:00Z"),)
    )

    output = _render(
        (result,), color=True, now=datetime(2026, 1, 1, 12, tzinfo=UTC)
    )

    assert f"\x1b[{ERROR_STYLE}m" in output
    assert f"\x1b[{ERROR_STYLE}m   75%" in output


@pytest.mark.parametrize(
    "label", ["7d", "Luna Reserve 7d", "tokens 5h", "weekly"]
)
def test_quota_trend_handles_named_window_durations(label):
    reset = (
        "2026-01-01T14:00:00Z"
        if label == "tokens 5h"
        else "2026-01-02T12:00:00Z"
    )
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    trend = _quota_trend(label, 90, reset, now, None, ())

    assert trend is not None
    assert "est. runs out in" in trend[0]


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ([60, 65, 66, 66, 66, 70], "on pace to last until reset"),
        ([70, 85, 90, 90, 90, 90], "est. runs out in"),
        ([40, 60, 70, 78, 79, 80], "est. runs out in 6h 0m"),
    ],
)
def test_quota_trend_balances_burst_or_pause_with_longer_history(
    tmp_path, usage, expected
):
    store = QuotaSnapshots(tmp_path / "quota-snapshots.json", max_samples=2048)
    now = datetime(2026, 1, 7, 12, tzinfo=UTC)
    reset = "2026-01-08T12:00:00Z"
    for minutes, used in zip([1440, 360, 60, 15, 1, 0], usage, strict=True):
        window = _window("7d", used, reset)
        result = QuotaResult("codex", "ok", windows=(window,))
        projections = store.capture(
            (result,),
            now - timedelta(minutes=minutes),
            lookback_seconds=(900, 3600, 21600, 86400),
        )
    trend = projections["codex", window]["trend"]
    assert trend is not None
    assert expected in trend[0]


def test_quota_snapshots_blend_usage_after_second_check(tmp_path):
    store = QuotaSnapshots(
        tmp_path / "clive" / "quota-snapshots.json", max_samples=2048
    )
    reset = "2026-01-01T14:00:00Z"
    first = QuotaResult("codex", "ok", windows=(_window("5h", 10, reset),))
    second = QuotaResult("codex", "ok", windows=(_window("5h", 35, reset),))
    first_at = datetime(2026, 1, 1, 12, tzinfo=UTC)
    second_at = datetime(2026, 1, 1, 12, 30, tzinfo=UTC)

    initial = store.capture((first,), first_at)
    assert initial["codex", first.windows[0]]["lookback_rates_per_day"] == {}
    projections = store.capture(
        (second,), second_at, lookback_seconds=(900, 3600, 21600, 86400)
    )
    trend = projections["codex", second.windows[0]]["trend"]

    assert trend == ("on pace to last until reset (multi-window trend)", False)
    assert (tmp_path / "clive" / "quota-snapshots.json").exists()


@pytest.mark.parametrize(
    ("label", "age", "lookbacks", "expected"),
    [
        ("7d", 60, [900, 3600], "on pace to last until reset"),
        ("monthly", 60, [900, 3600], None),
        ("7d", 86400, [900, 3600, 21600, 86400], "est. runs out in 13h 42m"),
        ("7d", 86400, [86400, 86400], "est. runs out in 13h 42m"),
        ("7d", -60, [900], "on pace to last until reset"),
    ],
)
def test_quota_trend_uses_distinct_old_enough_baselines(
    label, age, lookbacks, expected
):
    now = datetime(2026, 1, 7, 12, tzinfo=UTC)
    reset = "2026-01-08T12:00:00Z"
    used = 90 if age == 86400 else 60
    previous = {
        ("codex", label): [
            {
                "used": 70 if age == 86400 else 59,
                "at": (now - timedelta(seconds=age)).isoformat(),
                "reset": reset,
            }
        ]
    }
    trend = _quota_trend(
        label, used, reset, now, previous.get(("codex", label)), lookbacks
    )
    if expected is None:
        assert trend is None
    else:
        assert trend is not None
        assert expected in trend[0]


def test_quota_snapshots_do_not_compare_different_resets_or_decreasing_usage(
    tmp_path,
):
    store = QuotaSnapshots(
        tmp_path / "clive" / "quota-snapshots.json", max_samples=2048
    )
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    old = QuotaResult(
        "codex", "ok", windows=(_window("5h", 70, "2026-01-01T14:00:00Z"),)
    )
    changed = QuotaResult(
        "codex", "ok", windows=(_window("5h", 10, "2026-01-01T15:00:00Z"),)
    )
    lower = QuotaResult(
        "codex", "ok", windows=(_window("5h", 5, "2026-01-01T15:00:00Z"),)
    )

    store.capture((old,), now)
    later = datetime(2026, 1, 1, 12, 30, tzinfo=UTC)
    projections = store.capture((changed,), later)
    reset_trend = projections["codex", changed.windows[0]]["trend"]
    assert reset_trend == ("on pace to last until reset", False)
    later = datetime(2026, 1, 1, 13, tzinfo=UTC)
    projections = store.capture((lower,), later)
    decreased_trend = projections["codex", lower.windows[0]]["trend"]
    assert decreased_trend is None


def test_quota_snapshots_estimate_window_without_known_duration(tmp_path):
    store = QuotaSnapshots(tmp_path / "quota-snapshots.json", max_samples=2048)
    reset = "2026-02-01T00:00:00Z"
    earlier = QuotaResult("zai", "ok", windows=(_window("monthly", 10, reset),))
    current = QuotaResult("zai", "ok", windows=(_window("monthly", 35, reset),))
    first_at = datetime(2026, 1, 31, 20, tzinfo=UTC)
    second_at = datetime(2026, 1, 31, 20, 30, tzinfo=UTC)

    store.capture((earlier,), first_at)
    projections = store.capture(
        (current,), second_at, lookback_seconds=(900, 3600, 21600, 86400)
    )
    trend = projections["zai", current.windows[0]]["trend"]

    assert trend == ("est. runs out in 1h 18m (multi-window trend)", True)


def test_quota_trend_keeps_below_pace_weekly_window_green_across_integer_ticks(
    tmp_path,
):
    store = QuotaSnapshots(tmp_path / "quota-snapshots.json", max_samples=2048)
    reset = "2026-11-04T07:55:04+00:00"
    start = datetime(2026, 11, 1, 18, 40, 4, tzinfo=UTC)
    lookbacks = [900, 3600, 21600, 86400]
    for step in range(44):
        at = start + timedelta(minutes=5 * step)
        used = 42.0 if step < 29 else 43.0 if step < 37 else 44.0
        window = _window("7d", used, reset)
        result = QuotaResult("codex", "ok", windows=(window,))
        projections = store.capture((result,), at, lookback_seconds=lookbacks)
        trend = projections["codex", window]["trend"]
        assert trend is not None
        assert trend[1] is False
    document = json.loads((tmp_path / "quota-snapshots.json").read_text())
    saved = document["series"]["codex"]["regular:secondary_window"]
    assert len(saved) == 44
    assert all(record["color"] == "green" for record in saved)
    assert all(record["at_risk"] is False for record in saved)
    assert 0.64 < saved[-1]["elapsed_fraction"] < 0.67
    assert saved[-1]["projected_used_percent"] < 100.0

    google_resets = ("2026-11-06T00:17:06+00:00", "2026-11-09T00:05:27+00:00")
    google_start = datetime(2026, 11, 1, 23, 12, 27, tzinfo=UTC)
    google_series = [
        (0, 41.0),
        (53, 42.0),
        (68, 42.0),
        (78, 43.0),
        (88, 43.0),
        (98, 43.0),
        (108, 43.0),
        (113, 45.0),
        (118, 45.0),
        (123, 44.0),
    ]
    for minutes, used in google_series:
        at = google_start + timedelta(minutes=minutes)
        google_result = QuotaResult(
            "google",
            "ok",
            windows=(
                _window(
                    "Gemini 7d", used, google_resets[0], 200, google_resets
                ),
            ),
        )
        store.capture((google_result,), at, lookback_seconds=lookbacks)
    google_records = json.loads(
        (tmp_path / "quota-snapshots.json").read_text()
    )["series"]["google"]["gemini:7d"]
    assert all(record["color"] == "green" for record in google_records)
    assert all(record["at_risk"] is False for record in google_records)
    spike_record = google_records[-3]
    assert 0.21 < spike_record["elapsed_fraction"] < 0.23
    assert 7.0 < spike_record["window_rate_per_day"] < 7.6
    assert spike_record["lookback_rates_per_day"]["15m"] > 35.0
    assert spike_record["lookback_rates_per_day"]["1h"] > 18.0
    assert spike_record["rate_per_day"] < 8.0
    assert spike_record["projected_used_percent"] < 70.0
    jitter_record = google_records[-1]
    assert jitter_record["rate_per_day"] is not None
    assert "1h" in jitter_record["lookback_rates_per_day"]
    assert jitter_record["projected_used_percent"] < 70.0


def test_one_provider_failure_does_not_hide_later_results():
    class BrokenCodexAuth:
        def valid_credentials(self):
            message = "not signed in"
            raise RuntimeError(message)

    checker = QuotaChecker(timeout_seconds=3)
    results = checker.check((
        ("codex", BrokenCodexAuth(), {}),
        ("other", FakeAuth(), {"endpoint": "https://example.com/v1"}),
    ))

    assert [result.status for result in results] == ["failed", "unavailable"]
    assert results[0].detail == "not signed in"


def test_subscription_anthropic_uses_clive_oauth_token():
    auth = ClaudeAuth()
    checker = QuotaChecker(
        timeout_seconds=3,
        opener=_opener([
            {
                "limits": [
                    {
                        "kind": "session",
                        "percent": 40,
                        "resets_at": "2026-09-01T18:00:00Z",
                    }
                ]
            }
        ]),
    )

    result = checker.check((("anthropic", auth, {}),))[0]

    assert result.status == "ok"
    assert result.windows == (
        QuotaObservation(
            "session",
            "5h",
            18000,
            40,
            "2026-09-01T18:00:00+00:00",
            legacy_label="5h",
        ),
    )


def test_subscription_anthropic_accepts_named_usage_windows():
    auth = ClaudeAuth()
    checker = QuotaChecker(
        timeout_seconds=3,
        opener=_opener([
            {
                "five_hour": {"utilization": 12.5, "resets_at": 0},
                "seven_day": {"utilization": 30, "resets_at": 1},
            }
        ]),
    )

    result = checker.check((("anthropic", auth, {}),))[0]

    assert [(w.label, w.used_points) for w in result.windows] == [
        ("5h", 12.5),
        ("7d", 30.0),
    ]


def test_xai_subscription_reports_weekly_and_product_usage():
    requests = []

    def open_request(request, timeout):
        assert timeout == 3
        requests.append(request)
        return FakeResponse(
            json.dumps({
                "config": {
                    "creditUsagePercent": 1,
                    "currentPeriod": {
                        "type": "USAGE_PERIOD_TYPE_WEEKLY",
                        "end": "2026-09-29T00:54:31.812841+00:00",
                    },
                    "productUsage": [
                        {"product": "GrokImagine", "usagePercent": 1},
                        {"product": "GrokBuild"},
                    ],
                }
            }).encode()
        )

    auth = SubscriptionAuth()
    result = QuotaChecker(timeout_seconds=3, opener=open_request).check((
        ("xai", auth, {}),
    ))[0]

    assert requests[0].get_header("X-xai-token-auth") == "xai-grok-cli"
    assert requests[0].get_header("Authorization") == "Bearer xai-token"
    assert result.status == "ok"
    assert [w.as_dict() for w in result.windows] == [
        {
            "label": label,
            "used_percent": 1.0,
            "reset_at": "2026-09-29T00:54:31.812841+00:00",
        }
        for label in ("weekly", "GrokImagine")
    ]


class MintedMetaAuth(MetaAuth):
    def __init__(self):
        pass

    def account_snapshot(self):
        return {
            "subs_tier_name": "Test Tier",
            "subs_usage": {
                "window": {
                    "used_percent": 6,
                    "window_duration_mins": 300,
                    "resets_at": 1791864241,
                },
                "weekly": {"used_percent": 2, "resets_at": 1792368000},
            },
        }


def test_meta_subscription_reports_minted_windows():
    def fail_request(_request, _timeout):
        message = "unexpected request"
        raise AssertionError(message)

    result = QuotaChecker(timeout_seconds=3, opener=fail_request).check((
        ("meta", MintedMetaAuth(), {}),
    ))[0]

    assert result.status == "ok"
    assert result.plan == "Test Tier"
    assert [(w.label, w.used_points) for w in result.windows] == [
        ("5h", 6.0),
        ("7d", 2.0),
    ]


def test_quota_report_aligns_providers_and_orders_short_windows_first():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    results = (
        QuotaResult(
            "anthropic",
            "ok",
            windows=(
                _window("7d", 29, None),
                _window("5h", 3, now.isoformat()),
            ),
        ),
        QuotaResult(
            "google",
            "ok",
            windows=(
                _window("Gemini 7d", 58, None),
                _window("Gemini 5h", 5, now.isoformat()),
                _window("Claude and GPT 7d", 0, None),
                _window("Claude and GPT 5h", 0, None),
                _window("unknown", 10, None),
            ),
        ),
    )
    output = _render(results, color=False, now=now)
    rows = [line for line in output.splitlines() if "░" in line]
    assert [re.split(r"[█░◆◇]", line)[0].strip() for line in rows] == [
        "5h",
        "7d",
        "Gemini 5h",
        "Claude and GPT 5h",
        "Gemini 7d",
        "Claude and GPT 7d",
        "unknown",
    ]
    assert (
        len({min(line.find(c) for c in "█░◆◇" if c in line) for line in rows})
        == 1
    )
    status = quota_status_lines(results[1])
    assert [line.split(" quota:")[0].strip() for line in status] == [
        "Gemini 5h",
        "Claude and GPT 5h",
        "Gemini 7d",
        "Claude and GPT 7d",
        "unknown",
    ]


def test_quota_status_lines_formats_success_unavailable_and_failure():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    success = QuotaResult(
        "codex",
        "ok",
        plan="pro",
        windows=(_window("7d", 8, "2026-01-03T10:00:00+00:00"),),
    )

    assert quota_status_lines(success, now) == (
        "  provider plan: pro",
        "  7d quota: 92% remaining; 8% used; resets in 2d 10h",
    )
    assert quota_status_lines(QuotaResult("meta", "unavailable"), now) == (
        "  provider quota: unavailable",
    )
    assert quota_status_lines(
        QuotaResult("codex", "failed", detail="HTTP 503"), now
    ) == ("  provider quota: failed; HTTP 503",)


def test_codex_reset_grants_show_every_status_and_expiration():
    payloads = [
        {
            "rate_limit": {},
            "rate_limit_reset_credits": {
                "available_count": 1,
                "applicable_available_count": 0,
            },
        },
        {
            "available_count": 1,
            "credits": [
                {
                    "title": "Full reset",
                    "status": status,
                    "is_supported_by_plan": status != "expired",
                    "expires_at": expiration,
                }
                for status, expiration in (
                    ("available", "2026-09-21T00:00:00Z"),
                    ("redeemed", "2026-09-19T00:00:00Z"),
                    ("expired", None),
                )
            ],
        },
    ]

    def open_request(request, timeout):
        assert request.method == "GET"
        assert request.get_header("Authorization") == "Bearer token"
        assert request.get_header("Chatgpt-account-id") == "account"
        assert timeout == 3
        if len(payloads) == 1:
            assert request.full_url.endswith("/rate-limit-reset-credits")
        return FakeResponse(json.dumps(payloads.pop(0)).encode())

    result = QuotaChecker(timeout_seconds=3, opener=open_request).check((
        ("codex", CodexAuth(), {}),
    ))[0]
    now = datetime(2026, 9, 20, tzinfo=UTC)
    for output in (
        _render((result,), color=False, now=now),
        "\n".join(quota_status_lines(result, now)),
    ):
        assert "extra resets: 1 available; 0 applicable now" in output
        assert "Full reset: available" in output
        assert "expires 2026-09-21 00:00:00 UTC (in 1d 0h)" in output
        assert "Full reset: redeemed" in output
        assert "expired 2026-09-19 00:00:00 UTC" in output
        assert "Full reset: expired; unsupported by current plan" in output
        assert "expiration not reported" in output


def test_claude_reset_grants_preserve_counts_usability_pause_and_expiry():
    payloads = [
        {"five_hour": {"utilization": 12, "resets_at": None}},
        {
            "cedar_ember": {
                "eligible": True,
                "grants": [
                    {
                        "id": "active",
                        "label": "Session reset",
                        "resets_total": 3,
                        "resets_left": 2,
                        "usable_now": True,
                        "paused": False,
                        "ends_at": "2026-10-23T00:00:00Z",
                    },
                    {
                        "id": "paused",
                        "label": "Weekly reset",
                        "resets_total": 1,
                        "resets_left": 1,
                        "usable_now": False,
                        "paused": True,
                        "ends_at": None,
                    },
                ],
            }
        },
    ]

    def open_request(request, timeout):
        assert request.method == "GET"
        assert request.get_header("Authorization") == "Bearer oauth-token"
        assert timeout == 3
        if len(payloads) == 1:
            assert request.full_url.endswith(
                "/api/oauth/usage?cedar_ember=1&skip_spend=1"
            )
        return FakeResponse(json.dumps(payloads.pop(0)).encode())

    result = QuotaChecker(timeout_seconds=3, opener=open_request).check((
        ("anthropic", ClaudeAuth(), {}),
    ))[0]
    now = datetime(2026, 10, 22, tzinfo=UTC)
    assert result.status == "ok"
    assert result.windows == (
        QuotaObservation("session", "5h", 18000, 12, None, legacy_label="5h"),
    )
    for output in (
        _render((result,), color=False, now=now),
        "\n".join(quota_status_lines(result, now)),
    ):
        assert "extra resets: 3 available; 2 applicable now" in output
        assert "Session reset: 2 of 3 remaining; usable now" in output
        assert "expires 2026-10-23 00:00:00 UTC (in 1d 0h)" in output
        assert "Weekly reset: 1 of 1 remaining; paused" in output
        assert "expiration not reported" in output


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({}, "extra resets: not reported"),
        ({"cedar_ember": None}, "extra resets: not reported"),
        (
            {
                "cedar_ember": {
                    "eligible": False,
                    "ineligible_reason": "surface",
                    "grants": [],
                }
            },
            "extra resets: ineligible (surface)",
        ),
        (
            {"cedar_ember": {"eligible": True, "grants": []}},
            "extra resets: 0 available; 0 applicable now",
        ),
        (
            {"cedar_ember": {"eligible": True, "grants": [42]}},
            "extra reset details unavailable:",
        ),
    ],
)
def test_claude_reset_absence_ineligibility_and_invalid_data_are_explicit(
    details, expected
):
    result = QuotaChecker(
        timeout_seconds=3,
        opener=_opener([
            {"five_hour": {"utilization": 12, "resets_at": None}},
            details,
        ]),
    ).check((("anthropic", ClaudeAuth(), {}),))[0]
    assert result.status == "ok"
    assert expected in _render((result,), color=False)


def test_claude_reset_lookup_failure_preserves_usage():
    def open_request(request, timeout):
        assert timeout == 3
        if "cedar_ember=" in request.full_url:
            message = "grant service offline"
            raise OSError(message)
        return FakeResponse(
            json.dumps({
                "five_hour": {"utilization": 12, "resets_at": None}
            }).encode()
        )

    result = QuotaChecker(timeout_seconds=3, opener=open_request).check((
        ("anthropic", ClaudeAuth(), {}),
    ))[0]
    output = _render((result,), color=False)
    assert result.status == "ok"
    assert "12%" in output
    assert "extra reset details unavailable: grant service offline" in output


@pytest.mark.parametrize("details", [{"credits": []}, {}, {"credits": [42]}])
def test_codex_reset_details_empty_or_invalid_are_explicit(details):
    checker = QuotaChecker(
        timeout_seconds=3, opener=_opener([{"rate_limit": {}}, details])
    )
    result = checker.check((("codex", CodexAuth(), {}),))[0]
    output = _render((result,), color=False)
    assert result.status == "ok"
    if details == {"credits": []}:
        assert "extra resets: none reported" in output
    else:
        assert "extra reset details unavailable:" in output


def test_codex_reset_detail_failure_preserves_usage_and_reset_count():
    def open_request(request, timeout):
        assert timeout == 3
        if request.full_url.endswith("/rate-limit-reset-credits"):
            message = "details offline"
            raise OSError(message)
        return FakeResponse(
            json.dumps({
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 11,
                        "limit_window_seconds": 604800,
                    }
                },
                "rate_limit_reset_credits": {"available_count": 3},
            }).encode()
        )

    result = QuotaChecker(timeout_seconds=3, opener=open_request).check((
        ("codex", CodexAuth(), {}),
    ))[0]
    output = _render((result,), color=False)
    assert result.status == "ok"
    assert "11%" in output
    assert "extra resets: 3 available" in output
    assert "extra reset details unavailable: details offline" in output


@pytest.mark.parametrize("used_percent", [0, 37, 100])
@pytest.mark.parametrize("window_key", ["primary_window", "secondary_window"])
def test_codex_luna_reserve_has_separate_usage_and_reset(
    used_percent, window_key
):
    payload = {
        "rate_limit": {
            "primary_window": {
                "used_percent": 8,
                "limit_window_seconds": 604800,
                "reset_at": "2026-09-27T19:00:00+00:00",
            }
        },
        "additional_rate_limits": [
            {
                "limit_name": "gpt-reserve",
                "normal_model_slug": "gpt-5.6-luna",
                "rate_limit": {
                    window_key: {
                        "used_percent": used_percent,
                        "limit_window_seconds": 604800,
                        "reset_at": "2026-09-28T14:00:00+00:00",
                    }
                },
            }
        ],
    }
    result = QuotaChecker(
        timeout_seconds=3, opener=_opener([payload, {"credits": []}])
    ).check((("codex", CodexAuth(), {}),))[0]
    assert result.status == "ok"
    assert [w.as_dict() for w in result.windows] == [
        {
            "label": "7d",
            "used_percent": 8,
            "reset_at": "2026-09-27T19:00:00+00:00",
        },
        {
            "label": "Luna Reserve 7d",
            "used_percent": used_percent,
            "reset_at": "2026-09-28T14:00:00+00:00",
        },
    ]
    now = datetime(2026, 9, 21, 14, tzinfo=UTC)
    output = _render((result,), color=False, now=now)
    regular = next(
        line for line in output.splitlines() if line.startswith("  7d ")
    )
    reserve = next(
        line for line in output.splitlines() if "Luna Reserve" in line
    )
    assert f"{used_percent}%" in reserve
    assert "resets in 7d 0h" in reserve
    assert "resets in 6d 5h" in regular
    regular_bar = _bar_for(output, "7d")
    reserve_bar = _bar_for(output, "Luna Reserve 7d")
    assert regular.index(regular_bar) == reserve.index(reserve_bar)
    assert (
        f"  Luna Reserve 7d quota: {100 - used_percent}% remaining; "
        f"{used_percent}% used; resets in 7d 0h"
    ) in quota_status_lines(result, now)


@pytest.mark.parametrize(
    "additional",
    [None, [], [None, {}, {"limit_name": "gpt-reserve", "rate_limit": None}]],
)
def test_codex_absent_reserve_preserves_regular_usage(additional):
    result = QuotaChecker(
        timeout_seconds=3,
        opener=_opener([
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 8,
                        "limit_window_seconds": 604800,
                    }
                },
                "additional_rate_limits": additional,
            },
            {"credits": []},
        ]),
    ).check((("codex", CodexAuth(), {}),))[0]
    assert result.status == "ok"
    assert result.windows == (
        QuotaObservation(
            "regular:primary_window", "7d", 604800, 8, None, legacy_label="7d"
        ),
    )


def test_codex_marker_uses_exact_duration_not_rounded_label():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    result = QuotaChecker(
        timeout_seconds=3,
        opener=_opener([
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 8,
                        "limit_window_seconds": 6 * 86400,
                        "reset_at": (now + timedelta(days=6)).timestamp(),
                    }
                }
            },
            {"credits": []},
        ]),
    ).check((("codex", CodexAuth(), {}),))[0]
    assert result.windows[0].label == "7d"
    output = _render((result,), color=False, now=now)
    assert _bar_for(output, "7d")[0] == "◆"
