"""Restrict a single request without modifying the shared provider or replay pipeline."""

from contextlib import asynccontextmanager
from dataclasses import replace

from pydantic_ai.models.wrapper import WrapperModel


class StageModel(WrapperModel):
    def __init__(self, model, allowed):
        super().__init__(model)
        self.allowed = frozenset(allowed)

    def filter_tools(self, params):
        return replace(
            params, function_tools=[t for t in params.function_tools if t.name in self.allowed]
        )

    async def request(self, messages, model_settings, model_request_parameters):
        return await self.wrapped.request(
            messages, model_settings, self.filter_tools(model_request_parameters)
        )

    @asynccontextmanager
    async def request_stream(
        self, messages, model_settings, model_request_parameters, run_context=None
    ):
        async with self.wrapped.request_stream(
            messages, model_settings, self.filter_tools(model_request_parameters), run_context
        ) as response:
            yield response
