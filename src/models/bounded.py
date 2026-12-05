"""One cancellable deadline for every provider call, including Leader stages."""
import asyncio


class BoundedWorker:
    def __init__(self, worker, timeout=120):
        if timeout <= 0:
            raise ValueError("Model timeout must be positive")
        self.worker, self.timeout = worker, timeout
        self.model = worker.model

    async def chat(self, messages, **kwargs):
        return await asyncio.wait_for(self.worker.chat(messages, **kwargs), self.timeout)

    async def ping(self):
        return await asyncio.wait_for(self.worker.ping(), self.timeout)


    async def chat_json(self, messages, *, schema=None, **kwargs):
        return await asyncio.wait_for(json_chat(self.worker, messages, schema=schema, **kwargs), self.timeout)


async def json_chat(worker, messages, *, schema=None, **kwargs):
    if getattr(type(worker), "chat_json", None):
        return await worker.chat_json(messages, schema=schema, **kwargs)
    return await worker.chat(messages, **kwargs)
