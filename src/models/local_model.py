"""Ollama-based local model worker."""

from __future__ import annotations

import time
import os
import httpx
import asyncio
import ipaddress
from urllib.parse import urlsplit
from typing import Any

from .base import BaseModelWorker, ModelResponse


class OllamaWorker(BaseModelWorker):
    """Ollama HTTP client for local LLM inference."""

    def __init__(self, model: str, *, base_url: str = "http://localhost:11434", timeout: float = 120, **kwargs: Any):
        super().__init__(model, **kwargs)
        self._base_url = base_url
        self._api_key = kwargs.get("api_key")
        self.timeout = timeout
        host = urlsplit(base_url).hostname or ""
        try:
            self._loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            self._loopback = host.lower().rstrip(".") == "localhost"

    async def _request(self, method, path, **kwargs):
        key = self._api_key or os.environ.get("OLLAMA_API_KEY")
        async with httpx.AsyncClient(
            base_url=self._base_url, trust_env=not self._loopback,
            headers={"Authorization": f"Bearer {key}"} if key else {},
            follow_redirects=False, timeout=httpx.Timeout(self.timeout, connect=min(10, self.timeout)),
        ) as client:
            response = await client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        response_format=None,
    ) -> ModelResponse:
        t0 = time.perf_counter()
        resp_dict = await asyncio.wait_for(self._request("POST", "api/chat", json={
            "model": self.model, "messages": messages, "stream": False, "think": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
            **({"format": response_format} if response_format else {}),
        }), self.timeout)
        elapsed = time.perf_counter() - t0

        prompt_tokens = resp_dict.get("prompt_eval_count", 0) or 0
        completion_tokens = resp_dict.get("eval_count", 0) or 0
        message = resp_dict.get("message") or {}
        content = message.get("content", "")

        return ModelResponse(
            content=content,
            model=self.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            elapsed_s=round(elapsed, 2),
            raw={"_cost_usd": 0.0, **resp_dict},
        )

    async def chat_json(self, messages, *, schema=None, **kwargs):
        return await self.chat(messages, response_format=schema or "json", **kwargs)

    async def diagnose(self, *, infer=False, timeout=60):
        stage = "discovery"
        try:
            models = await asyncio.wait_for(self._request("GET", "api/tags"), timeout)
            names = {m.get("model") or m.get("name") for m in models.get("models", [])}
            name = self.model if ":" in self.model.rsplit("/",1)[-1] else self.model + ":latest"
            if not {name,self.model} & names:
                return "model_missing"
            if infer:
                stage = "inference"
                result = await asyncio.wait_for(self.chat(
                    [{"role":"user","content":"Reply with just PONG."}], temperature=0,max_tokens=256), timeout)
                if not result.content.strip():
                    return "empty_reply"
            return "ok"
        except (asyncio.TimeoutError,httpx.TimeoutException):
            return stage + "_timeout"
        except (httpx.ProxyError,ImportError) as exc:
            return "proxy_error" if isinstance(exc,httpx.ProxyError) or "socks" in str(exc).lower() else "sdk_missing"
        except httpx.HTTPStatusError as exc:
            return "proxy_error" if exc.response.status_code == 407 else f"{stage}_http_{exc.response.status_code}"
        except (httpx.ConnectError,ConnectionError):
            return "service_unreachable"
        except Exception as exc:
            return stage + "_error:" + type(exc).__name__

    async def ping(self) -> bool:
        return await self.diagnose() == "ok"

    async def list_models(self) -> list[str]:
        try:
            models_dict = await asyncio.wait_for(self._request("GET", "api/tags"), 15)
            return [m.get("name", m.get("model", "")) for m in models_dict.get("models", [])]
        except Exception:
            return []
