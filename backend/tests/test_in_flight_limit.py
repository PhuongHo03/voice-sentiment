import asyncio

import pytest

from app.middlewares.in_flight_limit import InFlightLimitMiddleware


class SlowApp:
    def __init__(self):
        self.running = self.most = self.done = 0

    async def __call__(self, scope, receive, send):
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0.01)
        self.running -= 1
        self.done += 1


def test_extra_requests_wait_and_all_finish():
    app = SlowApp()

    async def run():
        limited = InFlightLimitMiddleware(app, limit=3)
        await asyncio.wait_for(asyncio.gather(*(limited({"type": "http"}, None, None) for _ in range(20))), 5)

    asyncio.run(run())
    assert (app.most, app.done) == (3, 20)


def test_failed_request_gives_its_place_back():
    async def broken(scope, receive, send):
        raise RuntimeError("boom")

    async def run():
        limited = InFlightLimitMiddleware(broken, limit=1)
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await asyncio.wait_for(limited({"type": "http"}, None, None), 1)

    asyncio.run(run())


def test_the_app_never_lets_in_more_requests_than_the_pool_has_connections():
    from app.configs.config import settings
    from app.configs.session import engine
    from app.main import app

    assert app.user_middleware[0].cls is InFlightLimitMiddleware
    assert settings.max_in_flight_requests <= engine.pool.size() + engine.pool._max_overflow
