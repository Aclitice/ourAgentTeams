"""Single boundary for cloud dispatch, including eval authors and judges."""
import math
import json
import os

from src.cost.calculator import MODEL_PRICING
from src.memory.evidence import Evidence, DispatchBlocked
from src.models.api_model import APIModelWorker
from src.models.local_model import OllamaWorker
from src.models.bounded import BoundedWorker, json_chat
from src.models.registry import resolve, transport
from src.privacy.guard import PrivacyGuard


def project_scope():
    from pathlib import Path

    return os.environ.get("OURAGENTTEAMS_PROJECT") or str(Path(os.environ.get("OURAGENTTEAMS_WORKSPACE") or ".").resolve())


def only_local(cfg):
    return (
        cfg.privacy.mode == "strict"
        or os.environ.get("OURAGENTTEAMS_LOCAL_ONLY") == "1"
    )


def pricing(entry):
    pair = (entry.price_input, entry.price_output)
    if pair == (None, None):
        pair = MODEL_PRICING.get(entry.model)
    if not pair or not all(type(p) in (int, float) and math.isfinite(p) and p >= 0 for p in pair):
        raise DispatchBlocked(
            f"Configure price_input and price_output (USD/million tokens) for {entry.model}"
        )
    return pair


class CloudGateway:
    def __init__(self, entry, cfg, trace, pool, run_cap=None):
        self.entry, self.model, self.cfg = entry, entry.model, cfg
        self.trace, self.pool, self.run_cap = trace, pool, run_cap
        self.adapter = transport(entry, cfg.monitor.timeout_threshold_s)

    async def chat_json(self, messages, *, schema=None, **kwargs):
        return await self.chat(messages, _schema=schema, _structured=True, **kwargs)

    async def chat(self, messages, *, temperature=0.7, max_tokens=4096, _schema=None, _structured=False):
        if only_local(self.cfg):
            raise DispatchBlocked("Project requires local processing")
        ip, op = pricing(self.entry)
        restoration = {}
        if self.cfg.privacy.enabled:
            guard = PrivacyGuard(entities=self.cfg.privacy.entities)
            cleaned = []
            for message in messages:
                masked = guard.sanitize(message["content"])
                restoration.update(masked.placeholder_map)
                cleaned.append({**message, "content": masked.sanitized})
            messages = cleaned
        # Conservative byte-bound for common text tokenizers, plus message framing.
        upper_input = sum(len(m["content"].encode()) + 32 for m in messages) + 64
        if _structured and _schema:
            upper_input += len(json.dumps(_schema).encode()) + 64
        if upper_input + max_tokens > self.entry.max_context:
            raise DispatchBlocked("Request exceeds configured deployment context limit")
        cap = (
            self.cfg.cost.monthly_budget_usd
            if self.pool == "runtime"
            else self.cfg.cost.eval_budget_usd
        )
        db = Evidence()
        reserve = db.reserve(
            self.pool,
            self.trace,
            (ip * upper_input + op * max_tokens) / 1e6,
            cap,
            self.run_cap,
        ) if ip or op else None  # Explicit 0/0 declares a self-hosted, unbilled service.
        # A transport error may still be billed. Retain the reservation for reconciliation.
        if _structured:
            result = await json_chat(self.adapter, messages, schema=_schema, temperature=temperature, max_tokens=max_tokens)
        else:
            result = await self.adapter.chat(messages, temperature=temperature, max_tokens=max_tokens)
        cost = (
            result.cost_usd
            or (result.prompt_tokens * ip + result.completion_tokens * op) / 1e6
        )
        if reserve is not None and (result.total_tokens or result.cost_usd):
            db.settle(reserve, cost)
        result.raw["_cost_usd"] = cost
        if restoration:
            result.content = guard.restore(result.content, restoration)
        return result

    async def ping(self):
        if only_local(self.cfg):
            raise DispatchBlocked("Project requires local processing")
        pricing(self.entry)
        if self.entry.provider == "litellm":
            from src.models.api_model import _get_litellm
            _get_litellm()
            return True  # Configuration only; readiness requires explicit doctor --infer.
        return await self.adapter.ping()


def adapter(cfg, model, trace, pool="runtime", run_cap=None):
    entry = resolve(cfg, model)
    if entry in cfg.workers_api:
        return BoundedWorker(CloudGateway(entry, cfg, trace, pool, run_cap), cfg.monitor.timeout_threshold_s)
    return transport(entry, cfg.monitor.timeout_threshold_s)


def bind_run(worker, trace, run_cap):
    """Rebind restored/switchable Leader clients to the same monetary ledger as workers."""
    while isinstance(worker, BoundedWorker):
        worker = worker.worker
    if isinstance(worker, CloudGateway):
        worker.trace, worker.run_cap = trace, run_cap
