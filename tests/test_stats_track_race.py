"""track_command no debe fallar si otro request inserta al mismo usuario a la vez."""

from sqlalchemy import select

from src.models.bot_stats import BotCommandStat, BotUser
from src.services import stats_service


async def test_concurrent_insert_of_same_user(db_session, monkeypatch):
    await stats_service.mark_user_seen(db_session, 777)
    db_session.expunge_all()
    real_get = db_session.get
    calls = []

    async def stale_get(*args, **kwargs):
        calls.append(1)
        # La primera lectura no ve la fila que "otro request" acaba de insertar
        return None if len(calls) == 1 else await real_get(*args, **kwargs)

    monkeypatch.setattr(db_session, "get", stale_get)

    await stats_service.track_command(db_session, "/ta", 777)

    assert (await real_get(BotUser, 777)).total_commands == 1
    stats = (await db_session.execute(select(BotCommandStat.user_id))).scalars().all()
    assert stats == [777]
