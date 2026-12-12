import math
import os
import re
import tomllib
import urllib.parse
from importlib.resources import files
from pathlib import Path

from pygments.styles import get_style_by_name
from pygments.util import ClassNotFound

from clive.constants import ANTHROPIC_PROVIDER
from clive.constants import CALL_EFFORT_LEVELS
from clive.constants import GENERAL_PROVIDER_PROTOCOLS
from clive.constants import META_PROVIDER
from clive.constants import SUPPORTED_PROVIDERS
from clive.constants import XAI_PROVIDER
from clive.digests import content_digest
from clive.instructions import InstructionResolver
from clive.model_aliases import resolve_aliases
from clive.paths import managed_tools_root
from clive.startup_files import startup_file_paths
from clive.tokens import estimate_text_tokens

_AI_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")
_POSITIVE_SETTINGS = (
    ("clipboard", ("timeout_seconds",)),
    ("http", ("stream_socket_timeout_seconds",)),
    ("compaction", ("target_tokens", "trigger_tokens", "max_chunk_tokens")),
    ("doctor", ("timeout_seconds",)),
    ("quotas", ("timeout_seconds",)),
    ("tools", ("install_timeout_seconds",)),
    ("models", ("request_timeout_seconds",)),
)
_NON_NEGATIVE_INTEGER_SETTINGS = (
    ("compaction", ("output_reserve_tokens", "input_reserve_tokens")),
)


class Config:
    """Owns the current complete configuration dictionary."""

    def __init__(
        self, config_path, workspace, optional, *, include_instructions=True
    ):
        self._config_paths = startup_file_paths(config_path)
        self._config_path = Path(self._config_paths["path"])
        self._workspace = Path(workspace).resolve()
        self._project_config_path = self._workspace / ".clive" / ".clive.toml"
        self._optional = optional
        self._include_instructions = include_instructions
        self._settings = None
        self._signatures = None
        self._reload_if_modified()

    def __enter__(self):
        self._reload_if_modified()
        settings = self._settings
        assert settings is not None
        return settings

    def __exit__(self, error_type, error, traceback):
        return False

    def _reload_if_modified(self):
        signatures = _config_signatures(
            self._config_path, self._project_config_path
        )
        if self._settings is not None and signatures == self._signatures:
            return
        settings = _load_config_settings(
            self._config_path,
            self._project_config_path,
            self._workspace,
            self._optional,
            self._config_paths,
            include_instructions=self._include_instructions,
        )
        self._settings = ConfigView(settings)
        self._signatures = signatures


def _copy_config_tree(value):
    if isinstance(value, dict):
        return {key: _copy_config_tree(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_config_tree(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_copy_config_tree(item) for item in value)
    return value


class ConfigView:
    """A non-updating view of one complete configuration dictionary."""

    __slots__ = ("_settings",)

    def __init__(self, settings):
        self._settings = _copy_config_tree(settings)

    def __getitem__(self, name):
        if name.startswith("_"):
            raise KeyError(name)
        value = self._settings[name]
        if isinstance(value, dict):
            return ConfigView(value)
        return _copy_config_tree(value)

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(name) from error

    def __contains__(self, name):
        return not str(name).startswith("_") and name in self._settings

    def __iter__(self):
        for key in self._settings:
            if not str(key).startswith("_"):
                yield key

    def keys(self):
        return self._settings.keys()

    def items(self):
        return ((key, self[key]) for key in self)

    def get(self, name, default=None):
        try:
            return self[name]
        except KeyError:
            return default

    def as_dict(self):
        return _copy_config_tree(self._settings)


def load_config(config_path, *, workspace=None, include_instructions=True):
    optional = config_path is None
    if config_path is None:
        config_path = _default_config_path()
    config_path = config_path.expanduser().absolute()
    workspace = Path.cwd() if workspace is None else Path(workspace)
    return Config(
        config_path,
        workspace,
        optional,
        include_instructions=include_instructions,
    )


def _load_config_settings(
    config_path,
    project_config_path,
    workspace,
    optional,
    config_paths,
    *,
    include_instructions=True,
):
    package_files = files("clive")
    packaged_config_path = package_files.joinpath("default.toml")
    default_text = packaged_config_path.read_text(encoding="utf-8")
    startup_files = [
        _config_file_record(
            startup_file_paths(packaged_config_path), default_text, "default"
        )
    ]
    document = tomllib.loads(default_text)
    sources = {}
    layers = []
    if config_path.is_file():
        layers.append((config_path, config_paths, "user"))
    elif not optional:
        raise FileNotFoundError(config_path)
    # A missing user file cannot equal an existing project file, so comparing
    # the configured path is the same as comparing the loaded one.
    if project_config_path != config_path and project_config_path.is_file():
        project_paths = startup_file_paths(project_config_path)
        layers.append((project_config_path, project_paths, "project"))
    for path, paths, layer in layers:
        text = path.read_text(encoding="utf-8")
        startup_files.append(_config_file_record(paths, text, layer))
        overrides = tomllib.loads(text)
        document = _merge_config(document, overrides)
        _record_config_sources(sources, overrides, path)
    if include_instructions:
        system_prompt, instruction_files = _load_instruction_settings(
            document, sources, package_files, workspace
        )
        startup_files.extend(instruction_files)
    else:
        system_prompt = ""
    _validate_transport_config(document["transport"])
    _validate_general_providers(document)
    _validate_api_versions(document)
    _require_string_table(document["models"], "models", "provider_aliases")
    for alias, target in document["models"]["provider_aliases"].items():
        if not alias.strip() or not target.strip():
            message = "models.provider_aliases requires nonblank IDs"
            raise ValueError(message)
    _validate_model_context_windows(document)
    _validate_subscription_provider(document, ANTHROPIC_PROVIDER, ())
    _validate_subscription_provider(
        document, XAI_PROVIDER, ("endpoint", "model", "reasoning_effort")
    )
    _validate_subscription_provider(
        document, META_PROVIDER, ("endpoint", "model", "reasoning_effort")
    )
    document["model_aliases"] = resolve_aliases(
        document["model_aliases"], provider_names(document)
    )
    _resolve_provider_model_aliases(document)
    if document["call"]["reasoning_effort"] not in CALL_EFFORT_LEVELS:
        message = "call.reasoning_effort must be a supported call effort"
        raise ValueError(message)
    _require_finite_positive(
        "call.timeout_seconds", document["call"]["timeout_seconds"]
    )
    _require_finite_positive(
        "display.activity_frame_seconds",
        document["display"]["activity_frame_seconds"],
    )
    _require_finite_positive(
        "worktrees.timeout_seconds", document["worktrees"]["timeout_seconds"]
    )
    command = document["worktrees"]["command"]
    if not command or not all(
        isinstance(part, str) and part for part in command
    ):
        message = "worktrees.command must contain non-empty command arguments"
        raise ValueError(message)
    for level, budget in document["anthropic"]["thinking_budgets"].items():
        if type(budget) is not int or budget < 1024:
            message = (
                f"anthropic.thinking_budgets.{level} must be an integer "
                "of at least 1024"
            )
            raise ValueError(message)
    provider = document["provider"]
    if provider not in provider_names(document):
        message = f"unsupported provider {provider!r}"
        raise ValueError(message)
    _validate_ai_config(document)
    for name, value in document["airc"].items():
        if type(value) is not int or value <= 0:
            message = f"airc.{name} must be a positive integer"
            raise ValueError(message)
    _validate_mcp_config(document)
    lookbacks = document["quotas"]["lookback_seconds"]
    if not lookbacks or any(value <= 0 for value in lookbacks):
        message = "quotas.lookback_seconds must contain positive integers"
        raise ValueError(message)
    if document["quotas"]["history_max_samples"] < 2:
        message = "quotas.history_max_samples must be at least 2"
        raise ValueError(message)
    whole_sections = (
        (
            "subagents",
            document["subagents"].keys() - {"enabled", "max_tool_rounds"},
        ),
        ("paste", document["paste"]),
        ("timeouts", document["timeouts"]),
    )
    for section, names in (*whole_sections, *_POSITIVE_SETTINGS):
        for name in names:
            if document[section][name] <= 0:
                message = f"{section}.{name} must be positive"
                raise ValueError(message)
    for section, names in _NON_NEGATIVE_INTEGER_SETTINGS:
        for name in names:
            value = document[section][name]
            if type(value) is not int:
                message = f"{section}.{name} must be a non-negative int"
                raise TypeError(message)
            if value < 0:
                message = f"{section}.{name} must be non-negative"
                raise ValueError(message)
    if document["paste"]["inline_max_bytes"] > document["paste"]["max_bytes"]:
        message = "paste.inline_max_bytes must not exceed paste.max_bytes"
        raise ValueError(message)
    burst_bytes = document["paste"]["burst_min_bytes"]
    if not 2 <= burst_bytes <= document["paste"]["max_bytes"]:
        message = "paste.burst_min_bytes must be between 2 and paste.max_bytes"
        raise ValueError(message)
    try:
        get_style_by_name(document["display"]["pygments_style"])
    except ClassNotFound as error:
        name = document["display"]["pygments_style"]
        message = f"unknown Pygments style: {name}"
        raise ValueError(message) from error
    if document["tools"]["max_rounds"] < 0:
        message = "tools.max_rounds must be non-negative"
        raise ValueError(message)
    if document["subagents"]["max_tool_rounds"] < 0:
        message = "subagents.max_tool_rounds must be non-negative"
        raise ValueError(message)
    session_root = _configured_session_root(
        document["session_root"], sources.get(("session_root",))
    )
    document["session_root"] = session_root
    document["system_prompt"] = system_prompt
    document["startup_files"] = tuple(startup_files)
    document["user_config_path"] = config_paths.get("symlink_via", config_path)
    return document


def _load_instruction_settings(document, sources, package_files, workspace):
    prompt_file = document["system_prompt_file"]
    prompt_source = sources.get(("system_prompt_file",))
    if prompt_source is None:
        prompt_path = package_files.joinpath(prompt_file)
    else:
        prompt_path = Path(prompt_file).expanduser()
        if not prompt_path.is_absolute():
            prompt_path = prompt_source.parent / prompt_path
    system_prompt = prompt_path.read_text(encoding="utf-8")
    startup_files = [
        {
            **startup_file_paths(prompt_path),
            "instructions": True,
            "digest": content_digest(prompt_path.read_bytes()),
            "token_count": estimate_text_tokens(system_prompt),
        }
    ]
    resolver = _instruction_resolver(document["instruction_fallback_filenames"])
    document["instruction_resolver"] = resolver
    try:
        startup_files.extend(
            {**item, "instructions": False}
            for item in resolver.discover(workspace)
        )
    except (OSError, UnicodeError) as error:
        # Discovery is retried at the provider boundary. Keep the interactive
        # session usable so the user can repair the source and try again.
        startup_files.append({
            "path": str(workspace),
            "instructions": False,
            "instruction_error": str(error),
        })
    included_paths = {
        Path(str(item["path"])).resolve(): item
        for item in startup_files
        if "model_report_instructions" in item
    }
    instruction_source = sources.get(("instruction_files",))
    for index, value in enumerate(document["instruction_files"]):
        if not isinstance(value, str) or not value:
            message = f"instruction_files[{index}] must be a non-empty string"
            raise TypeError(message)
        configured_path = Path(value).expanduser()
        if not configured_path.is_absolute():
            if instruction_source is None:
                configured_path = Path(str(package_files.joinpath(value)))
            else:
                configured_path = instruction_source.parent / configured_path
        path_record = startup_file_paths(configured_path)
        configured_path = Path(path_record["path"])
        existing = included_paths.get(configured_path)
        if existing is not None:
            existing["explicit"] = True
            continue
        instruction_bytes = configured_path.read_bytes()
        instructions = instruction_bytes.decode("utf-8")
        record = {
            **path_record,
            "instructions": False,
            "digest": content_digest(instruction_bytes),
            "token_count": estimate_text_tokens(instructions),
            "model_report_instructions": instructions,
            "explicit": True,
        }
        startup_files.append(record)
        included_paths[configured_path] = record
    return system_prompt, startup_files


def _config_file_record(paths, text, layer):
    return {
        **paths,
        "instructions": False,
        "configuration_layer": layer,
        "token_count": estimate_text_tokens(text),
    }


def _validate_ai_config(document):
    ai = document["ai"]
    primary_name = ai["primary_name"]
    if (
        not isinstance(primary_name, str)
        or _AI_NAME.fullmatch(primary_name) is None
    ):
        message = "ai.primary_name must be a valid AI name"
        raise ValueError(message)
    secondary = ai["secondary"]
    if not isinstance(secondary, list):
        message = "ai.secondary must be an array"
        raise TypeError(message)
    names = {primary_name}
    for index, item in enumerate(secondary):
        required = {"name", "provider", "model"}
        if not isinstance(item, dict) or set(item) != required:
            message = f"ai.secondary[{index}] needs name, provider, and model"
            raise ValueError(message)
        name = item["name"]
        if not isinstance(name, str) or _AI_NAME.fullmatch(name) is None:
            message = f"ai.secondary[{index}].name must be a valid AI name"
            raise ValueError(message)
        if name in names:
            message = f"duplicate AI name: {name}"
            raise ValueError(message)
        names.add(name)
        if not isinstance(item["provider"], str) or item[
            "provider"
        ] not in provider_names(document):
            message = f"unsupported provider {item['provider']!r} for AI {name}"
            raise ValueError(message)
        if not isinstance(item["model"], str) or not item["model"]:
            message = f"ai.secondary[{index}].model must be non-empty"
            raise ValueError(message)


def _resolve_provider_model_aliases(document):
    aliases = document["model_aliases"]
    for provider in provider_names(document):
        settings = provider_config(document, provider)
        model = settings["model"]
        if model not in aliases:
            continue
        target_provider, _, target_model = aliases[model].partition("/")
        if target_provider != provider:
            message = (
                f"{provider}.model alias {model!r} targets "
                f"provider {target_provider!r}"
            )
            raise ValueError(message)
        settings["model"] = target_model


def provider_names(config):
    available = SUPPORTED_PROVIDERS | set(config["providers"])
    if not config["xai"]["enabled"]:
        available = available - {XAI_PROVIDER}
    return available


def provider_config(config, name):
    if is_builtin_provider(config, name):
        return config[name]
    return config["providers"][name]


def is_builtin_provider(config, name):
    # A custom [providers.xai] or [providers.meta] table overrides the
    # built-in provider with its own endpoint and credentials.
    return name in SUPPORTED_PROVIDERS and not (
        name in {META_PROVIDER, XAI_PROVIDER} and name in config["providers"]
    )


def _validate_api_versions(document):
    for key in ("agy_api_version", "xai_api_version"):
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]*", document["quotas"][key]
        ):
            message = f"quotas.{key} must be a single API version segment"
            raise ValueError(message)

    _require_string_list(document["anthropic"], "anthropic", "beta")
    for key, value in (
        ("anthropic.api_version", document["anthropic"]["api_version"]),
        ("anthropic.oauth_beta", document["anthropic"]["oauth_beta"]),
        ("codex.responses_beta", document["codex"]["responses_beta"]),
        ("mcp.protocol_version", document["mcp"]["protocol_version"]),
        (
            "mcp.openai.protocol_version",
            document["mcp"]["openai"]["protocol_version"],
        ),
        (
            "transport.websocket_responses_beta",
            document["transport"]["websocket_responses_beta"],
        ),
        *(("anthropic.beta", token) for token in document["anthropic"]["beta"]),
    ):
        if not re.fullmatch(r"[!-~]+", value):
            message = f"{key} requires non-empty printable ASCII without spaces"
            raise ValueError(message)


def _validate_model_context_windows(document):
    available = provider_names(document)
    for qualified_model, context_window in document["models"][
        "context_windows"
    ].items():
        provider, separator, model = qualified_model.partition("/")
        if not separator or not provider or not model.strip():
            message = (
                "models.context_windows keys must use PROVIDER/MODEL format"
            )
            raise ValueError(message)
        if provider not in available:
            message = (
                f"unsupported provider in models.context_windows: {provider}"
            )
            raise ValueError(message)
        if type(context_window) is not int:
            message = (
                f"models.context_windows.{qualified_model} "
                "must be a positive int"
            )
            raise TypeError(message)
        if context_window <= 0:
            message = (
                f"models.context_windows.{qualified_model} "
                "must be a positive int"
            )
            raise ValueError(message)


def _validate_subscription_provider(document, name, required_fields):
    settings = document[name]
    if settings["authentication"] not in {"subscription", "api_key"}:
        message = f"{name}.authentication must be 'subscription' or 'api_key'"
        raise ValueError(message)
    for field in required_fields:
        if not settings[field].strip():
            message = f"{name}.{field} must be non-empty"
            raise ValueError(message)
    for field, value in settings["oauth"].items():
        location = f"{name}.oauth.{field}"
        # The default layer fixes each field's type: a command list,
        # a duration, or a string.
        if isinstance(value, list):
            if not value or not all(
                isinstance(item, str) and item for item in value
            ):
                message = (
                    f"{location} must be a non-empty list of non-empty strings"
                )
                raise ValueError(message)
        elif field.endswith("_seconds"):
            _require_finite_positive(location, value)
        elif not value.strip():
            message = f"{location} must be non-empty"
            raise ValueError(message)


def _require_finite_positive(location, value):
    if not math.isfinite(value) or value <= 0:
        message = f"{location} must be finite and positive"
        raise ValueError(message)


def _validate_transport_config(settings):
    if settings["mode"] not in {"auto", "http", "websocket"}:
        message = "transport.mode must be 'auto', 'http', or 'websocket'"
        raise ValueError(message)
    for key in ("websocket_compression", "http_compression"):
        if type(settings[key]) is not bool:
            message = f"transport.{key} must be a boolean"
            raise TypeError(message)
    for key, minimum, maximum in (
        ("websocket_compression_level", 0, 9),
        ("http_compression_level", -131072, 22),
    ):
        value = settings[key]
        if type(value) is not int or not minimum <= value <= maximum:
            message = (
                f"transport.{key} must be an integer between "
                f"{minimum} and {maximum}"
            )
            raise ValueError(message)
    for key in (
        "websocket_connect_timeout_seconds",
        "websocket_close_timeout_seconds",
        "websocket_max_age_seconds",
    ):
        value = settings[key]
        if type(value) not in (int, float):
            message = f"transport.{key} must be a number"
            raise TypeError(message)
        _require_finite_positive(f"transport.{key}", value)
    size = settings["websocket_max_message_bytes"]
    if type(size) is not int or size <= 0:
        message = "transport.websocket_max_message_bytes must be a positive int"
        raise ValueError(message)


def _validate_general_providers(document):
    required = {"protocol", "endpoint", "model"}
    for name, provider in document["providers"].items():
        location = f"providers.{name}"
        defaults = {
            "catalog": "",
            "api_key": "",
            "api_key_env": [],
            "api_key_file": "",
            "api_key_json_path": [],
            "headers": {},
            "max_tokens": 64000,
            "reasoning_effort": "medium",
            "websocket": False,
        }
        _require_keys(provider, location, required, required | defaults.keys())
        protocol = provider["protocol"]
        if protocol not in GENERAL_PROVIDER_PROTOCOLS:
            message = f"{location}.protocol is not supported: {protocol!r}"
            raise ValueError(message)
        for key in ("endpoint", "model"):
            value = provider[key]
            if not isinstance(value, str) or not value:
                message = f"{location}.{key} must be a non-empty string"
                raise TypeError(message)
        for key, default in defaults.items():
            provider.setdefault(key, default)
        if type(provider["websocket"]) is not bool:
            message = f"{location}.websocket must be a boolean"
            raise TypeError(message)
        if provider["websocket"] and protocol != "openai-responses":
            message = f"{location}.websocket requires openai-responses"
            raise ValueError(message)
        for key in ("catalog", "api_key", "api_key_file", "reasoning_effort"):
            if not isinstance(provider[key], str):
                message = f"{location}.{key} must be a string"
                raise TypeError(message)
        for key in ("api_key_env", "api_key_json_path"):
            value = provider[key]
            if not isinstance(value, list) or not all(
                isinstance(item, str) and item for item in value
            ):
                message = f"{location}.{key} must be a string array"
                raise TypeError(message)
        if not (
            provider["api_key_env"]
            or provider["api_key"]
            or provider["api_key_file"]
        ):
            message = f"{location} needs api_key, api_key_env or api_key_file"
            raise ValueError(message)
        _require_string_table(provider, location, "headers")
        if (
            not isinstance(provider["max_tokens"], int)
            or provider["max_tokens"] <= 0
        ):
            message = f"{location}.max_tokens must be a positive int"
            raise TypeError(message)


def _config_signatures(config_path, project_config_path):
    packaged = Path(str(files("clive").joinpath("default.toml")))
    return (
        _file_signature(packaged),
        _file_signature(config_path),
        _file_signature(project_config_path),
    )


def _record_config_sources(sources, document, path, prefix=()):
    for key, value in document.items():
        location = (*prefix, key)
        sources[location] = path
        if isinstance(value, dict):
            _record_config_sources(sources, value, path, location)


def _file_signature(path):
    try:
        status = path.stat()
    except FileNotFoundError:
        return None
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def _configured_session_root(value, config_path):
    if not value:
        return managed_tools_root()
    session_root = Path(value).expanduser()
    if session_root.is_absolute():
        return session_root
    if config_path is None:
        message = "default session_root must be absolute"
        raise ValueError(message)
    return (config_path.parent / session_root).resolve()


def _instruction_resolver(fallback_filenames):
    home = Path.home()
    config_home = _default_config_path().parent.parent
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    return InstructionResolver(
        fallback_filenames,
        home=home,
        config_home=config_home,
        codex_home=codex_home,
    )


def _merge_config(defaults, overrides, path=()):
    merged = dict(defaults)
    for key, value in overrides.items():
        if key not in defaults:
            location = ".".join((*path, key))
            message = f"unknown configuration key: {location}"
            raise ValueError(message)
        default = defaults[key]
        if path == () and key == "model_aliases":
            _require_config_type(default, value, (key,))
            merged[key] = {**default, **value}
            continue
        if path == ("models",) and key in {
            "context_windows",
            "provider_aliases",
        }:
            _require_config_type(default, value, (*path, key))
            merged[key] = {**default, **value}
            continue
        if path == () and key in {"mcps", "providers"}:
            if not isinstance(value, dict):
                _require_config_type(default, value, (key,))
            merged[key] = _merge_dynamic_definitions(default, value, key)
            continue
        if isinstance(default, dict) and isinstance(value, dict):
            merged[key] = _merge_config(default, value, (*path, key))
        else:
            _require_config_type(default, value, (*path, key))
            merged[key] = value
    return merged


def _merge_dynamic_definitions(defaults, overrides, section):
    merged = {name: dict(value) for name, value in defaults.items()}
    for name, value in overrides.items():
        if not isinstance(value, dict):
            message = f"{section}.{name} must be a table"
            raise TypeError(message)
        existing = merged.get(name, {})
        merged[name] = _merge_dynamic_table(existing, value)
    return merged


def _merge_dynamic_table(defaults, overrides):
    merged = dict(defaults)
    for key, value in overrides.items():
        default = defaults.get(key)
        if isinstance(default, dict) and isinstance(value, dict):
            merged[key] = _merge_dynamic_table(default, value)
        else:
            merged[key] = value
    return merged


def _validate_mcp_config(document):
    _require_finite_positive(
        "mcp.openai.timeout_seconds",
        document["mcp"]["openai"]["timeout_seconds"],
    )
    apps_url = document["mcp"]["openai"]["apps_url"]
    if (
        not isinstance(apps_url, str)
        or urllib.parse.urlsplit(apps_url).scheme != "https"
        or not urllib.parse.urlsplit(apps_url).netloc
    ):
        message = "mcp.openai.apps_url must be an HTTPS URL"
        raise ValueError(message)
    for section, fields in (
        ("catalog", ("freshness_seconds", "timeout_seconds")),
        ("utility", ("timeout_seconds",)),
    ):
        for field in fields:
            _require_finite_positive(
                f"mcp.{section}.{field}", document["mcp"][section][field]
            )
    utility = document["mcp"]["utility"]
    for field in ("provider", "model", "reasoning_effort"):
        if not utility[field].strip():
            message = f"mcp.utility.{field} must be non-empty"
            raise ValueError(message)
    if utility["provider"] not in provider_names(document):
        message = f"unsupported mcp.utility.provider: {utility['provider']}"
        raise ValueError(message)
    for name, value in document["mcp"]["oauth"].items():
        _require_finite_positive(f"mcp.oauth.{name}", value)
    common = {"type", "enabled", "timeout_seconds"}
    fields = {
        "local": common | {"command", "environment", "cwd"},
        "remote": common
        | {
            "url",
            "headers",
            "user_agent",
            "bearer_token_file",
            "bearer_token_json_path",
        },
    }
    required = {"local": common | {"command"}, "remote": common | {"url"}}
    for name, server in document["mcps"].items():
        location = f"mcps.{name}"
        server_type = server.get("type")
        if server_type not in fields:
            message = f"{location}.type must be 'local' or 'remote'"
            raise ValueError(message)
        _require_keys(
            server, location, required[server_type], fields[server_type]
        )
        _require_mcp_type(server, location, "enabled", bool)
        _require_mcp_type(server, location, "timeout_seconds", int)
        if server["timeout_seconds"] <= 0:
            message = f"{location}.timeout_seconds must be positive"
            raise ValueError(message)
        if server_type == "local":
            _require_string_list(server, location, "command")
            if "cwd" in server:
                _require_mcp_type(server, location, "cwd", str)
            if "environment" in server:
                _require_string_table(server, location, "environment")
        else:
            _require_mcp_type(server, location, "url", str)
            if "headers" in server:
                _require_string_table(server, location, "headers")
            for key in ("bearer_token_file", "user_agent"):
                if key in server:
                    _require_mcp_type(server, location, key, str)
                    if not server[key]:
                        message = f"{location}.{key} must not be empty"
                        raise ValueError(message)
            if "bearer_token_json_path" in server:
                if "bearer_token_file" not in server:
                    message = (
                        f"{location}.bearer_token_json_path needs "
                        "bearer_token_file"
                    )
                    raise ValueError(message)
                _require_string_list(server, location, "bearer_token_json_path")


def _require_keys(table, location, required, allowed):
    missing = required - table.keys()
    if missing:
        names = ", ".join(sorted(missing))
        message = f"{location} is missing: {names}"
        raise ValueError(message)
    unknown = table.keys() - allowed
    if unknown:
        message = f"unknown configuration key: {location}.{min(unknown)}"
        raise ValueError(message)


def _require_mcp_type(server, location, key, expected):
    value = server[key]
    if type(value) is expected:
        return
    message = (
        f"{location}.{key} must be {expected.__name__}, "
        f"got {type(value).__name__}"
    )
    raise TypeError(message)


def _require_string_list(server, location, key):
    value = server[key]
    if (
        isinstance(value, list)
        and value
        and all(isinstance(item, str) for item in value)
    ):
        return
    message = f"{location}.{key} must be a non-empty string array"
    raise TypeError(message)


def _require_string_table(server, location, key):
    value = server[key]
    if isinstance(value, dict) and all(
        isinstance(name, str) and isinstance(item, str)
        for name, item in value.items()
    ):
        return
    message = f"{location}.{key} must be a string table"
    raise TypeError(message)


def _require_config_type(default, value, path):
    location = ".".join(path)
    if (
        path[0] == "transport"
        and path[-1].endswith("_seconds")
        and type(value) in (int, float)
    ):
        return
    if type(value) is not type(default):
        message = (
            f"{location} must be {type(default).__name__}, "
            f"got {type(value).__name__}"
        )
        raise TypeError(message)
    if not isinstance(default, list) or not default:
        return
    expected_types = {type(item) for item in default}
    for item in value:
        if type(item) in expected_types:
            continue
        expected = ", ".join(
            sorted(item_type.__name__ for item_type in expected_types)
        )
        message = (
            f"{location} elements must be {expected}, got {type(item).__name__}"
        )
        raise TypeError(message)


def _default_config_path():
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home and Path(config_home).is_absolute():
        return Path(config_home) / "clive" / "clive.toml"
    return Path.home() / ".config" / "clive" / "clive.toml"
