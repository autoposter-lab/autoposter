from src.main import health


async def test_health(db):
    assert await health() == {"ok": True}
