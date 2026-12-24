import asyncio, os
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
        await bot.send_message(owner, "Удалено в чате с " + d.chat.full_name)
        if m.photo:
            await bot.send_photo(owner, m.photo[-1].file_id, caption=m.caption)
        elif m.text:
            await bot.send_message(owner, m.text)

async def main():
    await dp.start_polling(bot)

asyncio.run(main())
