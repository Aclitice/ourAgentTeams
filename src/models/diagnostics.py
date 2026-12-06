"""Probe without generating tokens unless the user explicitly requests inference."""
import asyncio
import importlib.util
import json

import httpx

from src.models.gateway import adapter, only_local, pricing
from src.models.registry import resolve, transport
from src.models.bounded import json_chat
from src.models.openai_compatible import ModelOutputError
from src.memory.evidence import DispatchBlocked

HINTS = {
    "ok": "Requested checks passed; task quality not measured", "configured": "Not measured: use doctor --infer to test generation",
    "service_unreachable": "Start the model server and check base_url; Ollama: ollama serve",
    "model_missing": "Install the model or select an ID returned by the server; Ollama: ollama pull MODEL",
    "discovery_timeout": "Check endpoint/proxy or increase --timeout",
    "inference_timeout": "Use a smaller model or increase --timeout and monitor.timeout_threshold_s",
    "output_token_limit": "Output exhausted its token allowance; configure a supported reasoning_effort (Ollama Qwen: none) or use another model",
    "empty_reply": "Increase the token limit or choose a model that returns message content",
    "structured_output_invalid": "Server did not honor JSON output; try another model or configure structured_output: false",
    "sdk_missing": "Install ouragentteams[cloud] for LiteLLM providers",
    "credential_missing": "Export the configured key_env variable in this terminal",
    "policy_blocked": "Check LOCAL_ONLY, privacy mode, token context, pricing and budget configuration",
    "configuration_error": "Check provider, base_url and deployment registration in config.yaml",
    "discovery_http_401": "Check the credential environment variable",
    "discovery_http_404": "Check base_url (OpenAI-compatible servers commonly need /v1)",
    "inference_http_400": "Check model parameters and structured_output support",
}


async def probe(cfg, name, *, infer=False, timeout=60):
    stage, status = "discovery", "ok"
    try:
        entry = resolve(cfg, name)
        remote = entry in cfg.workers_api
        if entry.key_env and not entry.api_key:
            status = "credential_missing"
        elif remote and only_local(cfg):
            status = "policy_blocked"
        elif entry.provider == "litellm" and importlib.util.find_spec("litellm") is None:
            status = "sdk_missing"
        else:
            if remote:
                pricing(entry)
            client = transport(entry, timeout)
            # Native Ollama retains detailed discovery/inference diagnostics.
            if entry.provider == "ollama":
                status = await client.diagnose(infer=infer and not remote, timeout=timeout)
            elif entry.provider != "litellm":
                models = await asyncio.wait_for(client.list_models(), timeout)
                if entry.model not in models:
                    status = "model_missing"
            elif not infer:
                status = "configured"
            if infer and status == "ok":
                stage = "inference"
                schema = {"type": "object", "properties": {"ready": {"type": "boolean"}}, "required": ["ready"], "additionalProperties": False}
                # Inference always uses the same privacy/budget boundary as task execution.
                result = await asyncio.wait_for(json_chat(adapter(cfg, name, "doctor"),
                    [{"role": "user", "content": 'Return JSON only: {"ready": true}'}],
                    schema=schema, temperature=0, max_tokens=256), timeout)
                try:
                    data = json.loads(result.content)
                    if data != {"ready": True}:
                        status = "structured_output_invalid"
                except (ValueError, TypeError):
                    status = "structured_output_invalid" if result.content.strip() else "empty_reply"
    except (asyncio.TimeoutError, httpx.TimeoutException):
        status = stage + "_timeout"
    except (httpx.ConnectError, ConnectionError):
        status = "service_unreachable"
    except httpx.HTTPStatusError as exc:
        status = stage + "_http_" + str(exc.response.status_code)
    except ModelOutputError as exc:
        status = exc.status
    except DispatchBlocked:
        status = "policy_blocked"
    except ImportError:
        status = "sdk_missing"
    except ValueError:
        status = "configuration_error"
    except Exception as exc:
        status = stage + "_error:" + type(exc).__name__
    return {"model": name, "status": status, "inference_measured": infer and status == "ok",
            "hint": HINTS.get(status, "Check endpoint, credentials and server logs; no task prompt was sent")}
