import asyncio
import os
import logging
from datetime import datetime, timedelta, timezone

import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    BusinessMessagesDeleted,
    BusinessConnection,
    PreCheckoutQuery,
    LabeledPrice,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.exceptions import TelegramAPIError


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=os.environ["BOT_TOKEN"])
dp = Dispatcher()

pool = None

# Telegram ID владельца — у него всегда бесплатный безлимитный доступ
OWNER_ID = int(os.environ["OWNER_ID"])

# Планы подписки (цены в Stars)
MONTH_STARS = 50
THREE_MONTH_STARS = 100
THREE_MONTH_DAYS = 90
# Telegram разрешает автопродление только с периодом ровно 30 дней
SUBSCRIPTION_PERIOD_SECONDS = 2592000

# Чтобы не спамить напоминаниями об оплате при каждом сообщении
_notified_no_access: set[str] = set()


# ---------------------------------------------------------------------------
# База данных
# ---------------------------------------------------------------------------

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

        # Связь business_connection_id -> владелец бизнес-аккаунта (его личный чат с ботом)
        # connection_user_id — telegram id самого подключённого бизнес-аккаунта,
        # нужен, чтобы отличать его собственные сообщения от сообщений собеседника
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS business_connections (
                connection_id TEXT PRIMARY KEY,
                user_chat_id BIGINT NOT NULL,
                connection_user_id BIGINT,
                is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)

        await conn.execute("""
            ALTER TABLE business_connections
            ADD COLUMN IF NOT EXISTS connection_user_id BIGINT
        """)

        # Подписки: ключ — user_chat_id того, кто подключил бизнес-бота
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_chat_id BIGINT PRIMARY KEY,
                expires_at TIMESTAMPTZ NOT NULL,
                plan TEXT NOT NULL,
                is_recurring BOOLEAN NOT NULL DEFAULT FALSE,
                granted_by_owner BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)


async def has_access(user_chat_id: int) -> bool:
    if user_chat_id == OWNER_ID:
        return True

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT expires_at FROM subscriptions WHERE user_chat_id = $1",
            user_chat_id,
        )

    return bool(row and row["expires_at"] > datetime.now(timezone.utc))


async def get_connection_owner(connection_id: str):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT user_chat_id, connection_user_id, is_enabled "
            "FROM business_connections WHERE connection_id = $1",
            connection_id,
        )


async def extend_subscription(user_chat_id: int, days: int, plan: str,
                               is_recurring: bool = False,
                               granted_by_owner: bool = False):
    now = datetime.now(timezone.utc)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT expires_at FROM subscriptions WHERE user_chat_id = $1",
            user_chat_id,
        )

        base = row["expires_at"] if row and row["expires_at"] > now else now
        new_expiry = base + timedelta(days=days)

        await conn.execute("""
            INSERT INTO subscriptions
                (user_chat_id, expires_at, plan, is_recurring, granted_by_owner, updated_at)
            VALUES ($1, $2, $3, $4, $5, now())
            ON CONFLICT (user_chat_id) DO UPDATE SET
                expires_at = EXCLUDED.expires_at,
                plan = EXCLUDED.plan,
                is_recurring = EXCLUDED.is_recurring,
                granted_by_owner = EXCLUDED.granted_by_owner,
                updated_at = now()
        """, user_chat_id, new_expiry, plan, is_recurring, granted_by_owner)

    return new_expiry


# ---------------------------------------------------------------------------
# Оплата (Telegram Stars)
# ---------------------------------------------------------------------------

def subscribe_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"1 месяц — {MONTH_STARS} ⭐ (автопродление)",
            callback_data="buy_month",
        )],
        [InlineKeyboardButton(
            text=f"3 месяца — {THREE_MONTH_STARS} ⭐ (разово)",
            callback_data="buy_3months",
        )],
    ])


@dp.message(CommandStart(), F.chat.type == "private")
async def cmd_start(m: Message):
    if m.from_user.id == OWNER_ID:
        await m.answer(
            "Вы владелец бота — доступ бесплатный и бессрочный.\n\n"
            "Команды:\n"
            "/grant <chat_id> <дней> — выдать бесплатный доступ\n"
            "/revoke <chat_id> — отозвать доступ\n"
            "/status — проверить статус своей подписки\n"
            "/myid — узнать свой chat_id"
        )
        return

    await m.answer(
        "Чтобы бот сохранял сообщения и пересылал удалённые в вашем "
        "бизнес-чате, нужна подписка:",
        reply_markup=subscribe_keyboard(),
    )


@dp.message(Command("subscribe"), F.chat.type == "private")
async def cmd_subscribe(m: Message):
    await m.answer("Выберите план:", reply_markup=subscribe_keyboard())


@dp.message(Command("myid"), F.chat.type == "private")
async def cmd_myid(m: Message):
    await m.answer(f"Ваш chat_id: `{m.from_user.id}`", parse_mode="Markdown")


@dp.message(Command("status"), F.chat.type == "private")
async def cmd_status(m: Message):
    if m.from_user.id == OWNER_ID:
        await m.answer("Вы владелец — доступ бессрочный.")
        return

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT expires_at, plan, is_recurring FROM subscriptions WHERE user_chat_id = $1",
            m.from_user.id,
        )

    if not row or row["expires_at"] <= datetime.now(timezone.utc):
        await m.answer("Подписка неактивна.", reply_markup=subscribe_keyboard())
        return

    autorenew = " (автопродление включено)" if row["is_recurring"] else ""
    await m.answer(
        f"Подписка активна до {row['expires_at'].strftime('%d.%m.%Y %H:%M UTC')}{autorenew}."
    )


@dp.message(Command("grant"), F.chat.type == "private")
async def cmd_grant(m: Message):
    if m.from_user.id != OWNER_ID:
        return

    parts = m.text.split()
    if len(parts) != 3:
        await m.answer("Использование: /grant <chat_id> <дней>")
        return

    try:
        target_id = int(parts[1])
        days = int(parts[2])
    except ValueError:
        await m.answer("chat_id и дни должны быть числами.")
        return

    expiry = await extend_subscription(target_id, days, plan="granted", granted_by_owner=True)
    await m.answer(f"Доступ выдан до {expiry.strftime('%d.%m.%Y %H:%M UTC')}.")

    try:
        await bot.send_message(target_id, f"Вам выдан бесплатный доступ до {expiry.strftime('%d.%m.%Y')}.")
    except TelegramAPIError:
        pass


@dp.message(Command("revoke"), F.chat.type == "private")
async def cmd_revoke(m: Message):
    if m.from_user.id != OWNER_ID:
        return

    parts = m.text.split()
    if len(parts) != 2:
        await m.answer("Использование: /revoke <chat_id>")
        return

    try:
        target_id = int(parts[1])
    except ValueError:
        await m.answer("chat_id должен быть числом.")
        return

    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM subscriptions WHERE user_chat_id = $1", target_id)

    await m.answer("Доступ отозван.")


@dp.callback_query(F.data.in_(["buy_month", "buy_3months"]))
async def on_buy(c: CallbackQuery):
    if c.data == "buy_month":
        await bot.send_invoice(
            chat_id=c.message.chat.id,
            title="Подписка на 1 месяц",
            description="Сохранение сообщений и пересылка удалённых — 1 месяц с автопродлением",
            payload="sub_month",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="1 месяц", amount=MONTH_STARS)],
            subscription_period=SUBSCRIPTION_PERIOD_SECONDS,
        )
    else:
        await bot.send_invoice(
            chat_id=c.message.chat.id,
            title="Подписка на 3 месяца",
            description="Сохранение сообщений и пересылка удалённых — разовая оплата на 90 дней",
            payload="sub_3months",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="3 месяца", amount=THREE_MONTH_STARS)],
        )

    await c.answer()


@dp.pre_checkout_query()
async def on_pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)


@dp.message(F.successful_payment)
async def on_successful_payment(m: Message):
    payload = m.successful_payment.invoice_payload

    if payload == "sub_month":
        expiry = await extend_subscription(
            m.from_user.id, 30, plan="month", is_recurring=True
        )
    elif payload == "sub_3months":
        expiry = await extend_subscription(
            m.from_user.id, THREE_MONTH_DAYS, plan="3months", is_recurring=False
        )
    else:
        return

    await m.answer(f"Оплата получена. Доступ активен до {expiry.strftime('%d.%m.%Y %H:%M UTC')}.")


# ---------------------------------------------------------------------------
# Бизнес-подключение
# ---------------------------------------------------------------------------

@dp.business_connection()
async def on_business_connection(bc: BusinessConnection):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO business_connections
                (connection_id, user_chat_id, connection_user_id, is_enabled, updated_at)
            VALUES ($1, $2, $3, $4, now())
            ON CONFLICT (connection_id) DO UPDATE SET
                user_chat_id = EXCLUDED.user_chat_id,
                connection_user_id = EXCLUDED.connection_user_id,
                is_enabled = EXCLUDED.is_enabled,
                updated_at = now()
        """, bc.id, bc.user_chat_id, bc.user.id, bc.is_enabled)

    if bc.is_enabled and bc.user_chat_id != OWNER_ID:
        if not await has_access(bc.user_chat_id):
            try:
                await bot.send_message(
                    bc.user_chat_id,
                    "Бизнес-аккаунт подключён. Чтобы бот начал сохранять сообщения "
                    "и пересылать удалённые, оформите подписку:",
                    reply_markup=subscribe_keyboard(),
                )
            except TelegramAPIError:
                pass


# ---------------------------------------------------------------------------
# Сохранение сообщений
# ---------------------------------------------------------------------------

@dp.business_message()
async def on_msg(m: Message):
    conn_row = await get_connection_owner(m.business_connection_id)

    if not conn_row or not conn_row["is_enabled"]:
        return

    owner_chat_id = conn_row["user_chat_id"]

    # Не сохраняем сообщения, которые владелец бизнес-аккаунта написал сам —
    # интересуют только сообщения собеседника
    if conn_row["connection_user_id"] and m.from_user and m.from_user.id == conn_row["connection_user_id"]:
        return

    if not await has_access(owner_chat_id):
        if m.business_connection_id not in _notified_no_access:
            _notified_no_access.add(m.business_connection_id)
            try:
                await bot.send_message(
                    owner_chat_id,
                    "Подписка не активна — сообщения не сохраняются.",
                    reply_markup=subscribe_keyboard(),
                )
            except TelegramAPIError:
                pass
        return

    # Текст, фото, видео, голосовые, кружочки, документы, аудио, подписи —
    # всё это уже есть в полях самого Message, поэтому сохраняем целиком
    data = m.model_dump_json()

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO messages
                (chat_id, message_id, message_data)
            VALUES ($1, $2, $3::jsonb)
            ON CONFLICT (chat_id, message_id)
            DO UPDATE SET message_data = EXCLUDED.message_data
        """, m.chat.id, m.message_id, data)


# ---------------------------------------------------------------------------
# Удалённые сообщения
# ---------------------------------------------------------------------------

async def _forward_saved_message(owner_chat_id: int, chat, m: Message):
    username = f"@{chat.username}" if chat.username else str(chat.id)
    sender = m.from_user.full_name if m.from_user else "неизвестно"
    sent_at = m.date.strftime("%d.%m.%Y %H:%M UTC") if m.date else "неизвестно"

    content = m.text or m.caption or "[без текста]"

    await bot.send_message(
        owner_chat_id,
        f"🗑 Удалённое сообщение\n"
        f"Чат: {chat.full_name}\n"
        f"Username/ID: {username}\n"
        f"Отправитель: {sender}\n"
        f"Дата: {sent_at}\n\n"
        f"{content}"
    )

    if m.has_protected_content:
        return

    try:
        if m.photo:
            await bot.send_photo(owner_chat_id, m.photo[-1].file_id, caption=m.caption)
        elif m.video:
            await bot.send_video(owner_chat_id, m.video.file_id, caption=m.caption)
        elif m.voice:
            await bot.send_voice(owner_chat_id, m.voice.file_id, caption=m.caption)
        elif m.video_note:
            await bot.send_video_note(owner_chat_id, m.video_note.file_id)
        elif m.document:
            await bot.send_document(owner_chat_id, m.document.file_id, caption=m.caption)
        elif m.audio:
            await bot.send_audio(owner_chat_id, m.audio.file_id, caption=m.caption)
    except TelegramAPIError as e:
        logger.warning("Не удалось переслать медиа: %s", e)


@dp.deleted_business_messages()
async def on_del(d: BusinessMessagesDeleted):
    conn_row = await get_connection_owner(d.business_connection_id)

    if not conn_row or not conn_row["is_enabled"]:
        return

    owner_chat_id = conn_row["user_chat_id"]

    if not await has_access(owner_chat_id):
        return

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
            m = Message.model_validate_json(raw) if isinstance(raw, str) else Message.model_validate(raw)

            await _forward_saved_message(owner_chat_id, d.chat, m)

            await conn.execute("""
                DELETE FROM messages
                WHERE chat_id = $1 AND message_id = $2
            """, d.chat.id, mid)


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------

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
