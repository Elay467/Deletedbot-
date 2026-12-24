import asyncio
import os
import json

import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.types import Message, BusinessMessagesDeleted

bot = Bot(os.environ["BOT_TOKEN"])
dp = Dispatcher()

pool = None


async def init_db():
    global pool

    pool = await asyncpg.create_pool(
        dsn=os.environ["DATABASE_URL"],
        ssl="require"
    )

    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                message_data JSONB NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
        """)


@dp.business_message()
async def on_msg(m: Message):
    data = m.model_dump_json()

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO messages (chat_id, message_id, message_data)
            VALUES ($1, $2, $3::jsonb)
            ON CONFLICT (chat_id, message_id)
            DO UPDATE SET message_data = EXCLUDED.message_data
        """, m.chat.id, m.message_id, data)


@dp.deleted_business_messages()
async def on_del(d: BusinessMessagesDeleted):
    conn_info = await bot.get_business_connection(
        d.business_connection_id
    )
    owner = conn_info.user_chat_id

    async with pool.acquire() as conn:
        for mid in d.message_ids:
            row = await conn.fetchrow("""
                DELETE FROM messages
                WHERE chat_id = $1 AND message_id = $2
                RETURNING message_data
            """, d.chat.id, mid)

            if not row:
                continue

            m = Message.model_validate_json(
                json.dumps(row["message_data"])
            )

            username = (
                f"@{d.chat.username}"
                if d.chat.username
                else str(d.chat.id)
            )

            content = m.text or m.caption or "[Медиафайл]"

            await bot.send_message(
                owner,
                f"🗑 Удалено сообщение\n"
                f"Чат: {d.chat.full_name}\n"
                f"Username/ID: {username}\n\n"
                f"Сообщение:\n{content}"
            )

            if m.photo:
                await bot.send_photo(
                    owner,
                    m.photo[-1].file_id,
                    caption=m.caption
                )


async def health(request):
    return web.Response(text="ok")


async def main():
    await init_db()

    app = web.Application()
    app.router.add_get("/", health)

    runner = web.AppRunner(app)
    await runner.setup()

    await web.TCPSite(
        runner,
        "0.0.0.0",
        int(os.environ.get("PORT", 10000))
    ).start()

    await dp.start_polling(bot)


asyncio.run(main())
