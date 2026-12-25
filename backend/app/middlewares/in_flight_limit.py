import asyncio


class InFlightLimitMiddleware:
    """Run at most `limit` HTTP requests at once and let the rest wait their turn.

    Every request keeps one database connection while it waits for a worker thread.
    With more requests in flight than the connection pool holds, the threads all wait
    for a connection and the requests that own one never get a thread, so the API
    stops answering. Keep `limit` at or below pool size plus overflow (5 + 10).
    """

    def __init__(self, app, limit: int) -> None:
        self.app = app
        self._slots = asyncio.Semaphore(limit)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        async with self._slots:
            await self.app(scope, receive, send)
