import asyncio

from learning.ex04_healthcheck import probe


async def test_probe() -> None:
    async def ok() -> None:
        return None

    async def slow() -> None:
        await asyncio.sleep(1)

    async def boom() -> None:
        raise RuntimeError

    assert await probe(ok, 0.5)
    assert not await probe(slow, 0.05)
    assert not await probe(boom, 0.5)
