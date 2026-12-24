```python
import asyncio, os

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.types import Message, BusinessMessagesDeleted

bot = Bot(os.environ["BOT_TOKEN"])
dp = Dispatcher()

store = {}

@dp.business_message()
async def on_msg(m: Message):
    store[(m.chat.id, m.message_id)] = m


@dp.deleted_business_messages()
async def on_del(d: BusinessMessagesDeleted):
    conn = await bot.get_business_connection(d.business_connection_id)
    owner = conn.user_chat_id

    for mid in d.message_ids:
        m = store.pop((d.chat.id, mid), None)

        if not m:
            continue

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
```
