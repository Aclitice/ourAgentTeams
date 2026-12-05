"""Single boundary for cloud dispatch, including eval authors and judges."""
import math
import os

from src.cost.calculator import MODEL_PRICING
from src.memory.evidence import Evidence, DispatchBlocked
from src.models.api_model import APIModelWorker
from src.models.local_model import OllamaWorker
from src.models.bounded import BoundedWorker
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
    if None in pair:
        pair = MODEL_PRICING.get(entry.model)
    if not pair or not all(math.isfinite(p) and p >= 0 for p in pair) or not any(pair):
        raise DispatchBlocked(
            f"Configure price_input and price_output (USD/million tokens) for {entry.model}"
        )
    return pair


class CloudGateway:
    def __init__(self, entry, cfg, trace, pool, run_cap=None):
        self.entry, self.model, self.cfg = entry, entry.model, cfg
        self.trace, self.pool, self.run_cap = trace, pool, run_cap
        self.adapter = APIModelWorker(model=self.model, api_key=entry.api_key)

    async def chat(self, messages, *, temperature=0.7, max_tokens=4096):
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
        )
        # A transport error may still be billed. Retain the reservation for reconciliation.
        result = await self.adapter.chat(
            messages, temperature=temperature, max_tokens=max_tokens
        )
        cost = (
            result.cost_usd
            or (result.prompt_tokens * ip + result.completion_tokens * op) / 1e6
        )
        if result.total_tokens or result.cost_usd:
            db.settle(reserve, cost)
        result.raw["_cost_usd"] = cost
        if restoration:
            result.content = guard.restore(result.content, restoration)
        return result

    async def ping(self):
        return bool(
            (
                await self.chat([{"role": "user", "content": "ping"}], max_tokens=2)
            ).content
        )


def adapter(cfg, model, trace, pool="runtime", run_cap=None):
    for entry in cfg.all_workers:
        if entry.model == model:
            if entry in cfg.workers_api:
                return BoundedWorker(CloudGateway(entry, cfg, trace, pool, run_cap), cfg.monitor.timeout_threshold_s)
            return OllamaWorker(model=model, base_url=cfg.leader.ollama_base_url, timeout=cfg.monitor.timeout_threshold_s)
    if model == cfg.leader.model:
        return OllamaWorker(model=model, base_url=cfg.leader.ollama_base_url, timeout=cfg.monitor.timeout_threshold_s)
    raise ValueError(f"Unknown deployment: {model}")
