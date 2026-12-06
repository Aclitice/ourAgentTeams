"""Chat Completions transport for local servers and guarded remote APIs."""
import asyncio
import time

import httpx

from src.models.base import BaseModelWorker, ModelResponse


class ModelOutputError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(status + ": check reasoning_effort and output token limit; no complete answer received")


class OpenAICompatibleWorker(BaseModelWorker):
    def __init__(self, model, *, base_url, api_key=None, timeout=120, structured_output=True, reasoning_effort=None):
        super().__init__(model)
        self.base_url, self.api_key, self.timeout = base_url.rstrip("/") + "/", api_key, timeout
        self.structured_output = structured_output
        self.reasoning_effort = reasoning_effort

    async def _request(self, method, path, **kwargs):
        from src.models.registry import is_loopback
        async with httpx.AsyncClient(base_url=self.base_url, trust_env=not is_loopback(self.base_url),
                timeout=self.timeout, follow_redirects=False,
                headers={"Authorization": "Bearer " + self.api_key} if self.api_key else {}) as client:
            response = await client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()

    async def chat(self, messages, *, temperature=0.7, max_tokens=4096, response_format=None):
        started = time.perf_counter()
        payload = {"model": self.model, "messages": messages, "temperature": temperature,
                   "max_tokens": max_tokens, "stream": False}
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if response_format:
            payload["response_format"] = response_format
        result = await asyncio.wait_for(self._request("POST", "chat/completions", json=payload), self.timeout)
        if result["choices"][0].get("finish_reason") == "length":
            raise ModelOutputError("output_token_limit")
        usage = result.get("usage") or {}
        prompt, completion = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        return ModelResponse(content=result["choices"][0]["message"].get("content") or "",
            model=self.model, prompt_tokens=prompt, completion_tokens=completion,
            total_tokens=usage.get("total_tokens") or prompt + completion,
            elapsed_s=round(time.perf_counter()-started, 3), raw=result)

    async def chat_json(self, messages, *, schema=None, **kwargs):
        fmt = None
        if self.structured_output:
            fmt = {"type": "json_schema", "json_schema": {"name": "response", "schema": schema, "strict": True}} if schema else {"type": "json_object"}
        return await self.chat(messages, response_format=fmt, **kwargs)

    async def list_models(self):
        result = await self._request("GET", "models")
        return [m["id"] for m in result.get("data", [])]

    async def ping(self):
        return self.model in await self.list_models()
