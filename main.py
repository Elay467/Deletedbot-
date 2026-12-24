import asyncio
import os
import logging

import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.types import Message, BusinessMessagesDeleted
from aiogram.exceptions import TelegramAPIError


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=os.environ["BOT_TOKEN"])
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

    if m.reply_to_message:
        r = m.reply_to_message

        logger.info("===== PHOTO DEBUG =====")
        logger.info("Reply ID: %s", r.message_id)
        logger.info(
            "Protected content: %s",
            r.has_protected_content
        )

        if r.photo:
            photo = r.photo[-1]

            logger.info(
                "Photo: width=%s height=%s size=%s",
                photo.width,
                photo.height,
                photo.file_size
            )

            # Проверяем доступность файла через Telegram API
            try:
                file_info = await bot.get_file(photo.file_id)

                logger.info(
                    "GET FILE SUCCESS: file_size=%s",
                    file_info.file_size
                )

                logger.info(
                    "File path available: %s",
                    bool(file_info.file_path)
                )

            except TelegramAPIError as e:
                logger.warning(
                    "GET FILE FAILED: %s",
                    str(e)
                )

        else:
            logger.info("Reply has no photo")

        logger.info("=======================")

    else:
        logger.info("NEW MESSAGE WITHOUT REPLY")

    # Сохраняем обычные сообщения
    data = m.model_dump_json()

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO messages
                (chat_id, message_id, message_data)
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
                SELECT message_data
                FROM messages
                WHERE chat_id = $1 AND message_id = $2
            """, d.chat.id, mid)

            if not row:
                continue

            raw = row["message_data"]

            if isinstance(raw, str):
                m = Message.model_validate_json(raw)
            else:
                m = Message.model_validate(raw)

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

            if m.photo and not m.has_protected_content:
                await bot.send_photo(
                    owner,
                    m.photo[-1].file_id,
                    caption=m.caption
                )

            await conn.execute("""
                DELETE FROM messages
                WHERE chat_id = $1 AND message_id = $2
            """, d.chat.id, mid)


async def health(request):
    return web.Response(text="Bot is running")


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

    try:
        await dp.start_polling(bot)
    finally:
        if pool:
            await pool.close()

        await bot.session.close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
