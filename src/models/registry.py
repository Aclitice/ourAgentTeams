"""Provider construction only; application calls go through gateway.adapter."""
import ipaddress
import os
from urllib.parse import urlsplit

from src.config import WorkerEntry
from src.models.local_model import OllamaWorker
from src.models.api_model import APIModelWorker
from src.models.openai_compatible import OpenAICompatibleWorker


def is_loopback(url):
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower().rstrip(".") == "localhost"


def endpoint(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("base_url must be an HTTP(S) endpoint without credentials, query or fragment")
    return url.rstrip("/")


def _ollama(entry, timeout):
    return OllamaWorker(entry.model, base_url=entry.base_url, timeout=timeout, api_key=entry.api_key)


def _openai(entry, timeout):
    return OpenAICompatibleWorker(entry.model, base_url=entry.base_url, api_key=entry.api_key,
                                  timeout=timeout, structured_output=entry.structured_output, reasoning_effort=entry.reasoning_effort)


def _litellm(entry, timeout):
    return APIModelWorker(entry.model, api_key=entry.api_key, base_url=entry.base_url)


# Adding a backend needs one factory with chat/ping/list_models (chat_json optional).
PROVIDERS = {"ollama": _ollama, "openai-compatible": _openai, "litellm": _litellm}


def validate_entry(entry, cfg, *, local):
    if entry.provider not in PROVIDERS:
        raise ValueError("Unknown provider; choose: " + ", ".join(PROVIDERS))
    if not entry.model.strip() or entry.max_context < 1:
        raise ValueError("Deployment needs a model and positive max_context")
    if entry.provider == "ollama" and not entry.base_url:
        entry.base_url = cfg.leader.ollama_base_url
    if entry.provider == "openai-compatible" and not entry.base_url:
        raise ValueError("openai-compatible requires base_url (include /v1 if needed)")
    if entry.base_url:
        entry.base_url = endpoint(entry.base_url)
    if local and (entry.provider == "litellm" or not is_loopback(entry.base_url or "")):
        raise ValueError("Local deployments require a loopback endpoint; register remote servers under workers.api")
    if entry.reasoning_effort is not None and (entry.provider != "openai-compatible" or not isinstance(entry.reasoning_effort, str) or not entry.reasoning_effort.strip() or len(entry.reasoning_effort) > 32):
        raise ValueError("reasoning_effort requires openai-compatible and a non-empty model-supported level")
    if entry.key_env:
        import re
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", entry.key_env):
            raise ValueError("key_env must name an environment variable")
        entry.api_key = os.environ.get(entry.key_env)
    return entry


def resolve(cfg, model):
    for entry in cfg.all_workers:
        if entry.model == model:
            return validate_entry(entry, cfg, local=entry in cfg.workers_local)
    # Backward compatibility for old local-only Leader configurations.
    if model == cfg.leader.model and cfg.leader.provider == "ollama":
        return validate_entry(WorkerEntry(model, base_url=cfg.leader.ollama_base_url), cfg, local=True)
    raise ValueError("Register this deployment with config add-worker before selecting it: " + model)


def validate_config(cfg):
    names = [w.model for w in cfg.all_workers]
    if len(names) != len(set(names)):
        raise ValueError("Each registered deployment needs a unique model name")
    for w in cfg.all_workers:
        validate_entry(w, cfg, local=w in cfg.workers_local)
    cfg.leader.provider = resolve(cfg, cfg.leader.model).provider


def transport(entry, timeout):
    if entry.key_env and not entry.api_key:
        raise ValueError("Missing credential environment variable: " + entry.key_env)
    return PROVIDERS[entry.provider](entry, timeout)
