"""The market as one Durable Object. Nothing reaches it except through ../front."""

import time
from pathlib import Path

from durable import Database
from workers import DurableObject, Response, WorkerEntrypoint, asgi

from agentsquare.market.api import create_market_app
from agentsquare.market.config import MarketConfig
from agentsquare.market.service import MarketService

CONFIG = MarketConfig.load(Path(__file__).parent / "market.yaml")
AT_ONCE = 4000  # journal entries; far below the 30 s of computing a request may use
HOUR = 3600


class Market(DurableObject):
    def __init__(self, ctx, env):
        super().__init__(ctx, env)
        self.storage = ctx.storage
        self.service = MarketService(Database(ctx.storage), CONFIG, compact=True, at_once=AT_ONCE)
        self.web = create_market_app(self.service, env.AGENTSQUARE_OPERATOR_TOKEN)
        self.alarm_is_set = False

    async def app(self, scope, receive, send):
        if scope["type"] == "lifespan":  # it would start a clock; this object has alarms
            raise RuntimeError("not supported")
        await self.web(scope, receive, send)

    async def fetch(self, request):
        if not self.alarm_is_set:
            if await self.storage.getAlarm() is None:
                await self.ring_in(HOUR)
            self.alarm_is_set = True
        if not self.service.catch_up():
            return Response("The market is reading its record. Try again in a few seconds.",
                            status=503, headers={"retry-after": "3"})  # fmt: skip
        self.service.tick()
        self.web.state.tend()
        return await asgi.fetch(self.app, request, self.env)

    async def ring_in(self, seconds: int) -> None:
        await self.storage.setAlarm(int((time.time() + seconds) * 1000))

    async def alarm(self, alarm_info=None):
        """Settles deals and deletes old notes when nobody is here to cause it."""
        ready = self.service.catch_up()
        await self.ring_in(HOUR if ready else 1)
        if ready:
            self.service.tick()
            self.web.state.tend()
            self.web.state.forget()


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        return Response("not found", status=404)
