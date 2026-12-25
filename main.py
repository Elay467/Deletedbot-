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
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.exceptions import TelegramAPIError


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=os.environ["BOT_TOKEN"])
dp = Dispatcher()

pool = None

# Telegram ID владельца — у него всегда бесплатный безлимитный доступ,
# он же видит список переписок и может выдавать/отзывать доступ
OWNER_ID = int(os.environ["OWNER_ID"])

# Дополнительные ("левые") аккаунты, которые вы сами подключаете к боту —
# их переписки (обе стороны) будут показываться именно OWNER_ID,
# а не владельцу самого левого аккаунта.
# Пример значения в Render: WATCHED_ACCOUNT_IDS=987654321,111222333
WATCHED_ACCOUNT_IDS = {
    int(x) for x in os.environ.get("WATCHED_ACCOUNT_IDS", "").split(",") if x.strip()
}

# Планы подписки (цены в Stars)
MONTH_STARS = 50
THREE_MONTH_STARS = 100
THREE_MONTH_DAYS = 90
# Telegram разрешает автопродление только с периодом ровно 30 дней
SUBSCRIPTION_PERIOD_SECONDS = 2592000

# Чтобы не спамить напоминаниями об оплате при каждом сообщении
_notified_no_access: set[str] = set()

# Ожидание ввода после нажатия кнопки «Выдать доступ» / «Отозвать доступ»:
# user_id владельца -> "grant" или "revoke"
_pending_action: dict[int, str] = {}

BTN_STATUS = "📊 Статус"
BTN_MYID = "🆔 Мой ID"
BTN_SUBSCRIBE = "💳 Подписка"
BTN_GRANT = "✅ Выдать доступ"
BTN_REVOKE = "🚫 Отозвать доступ"
BTN_CHATS = "📂 Переписки"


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
                business_connection_id TEXT,
                owner_chat_id BIGINT,
                PRIMARY KEY (chat_id, message_id)
            )
        """)

        await conn.execute("""
            ALTER TABLE messages ADD COLUMN IF NOT EXISTS business_connection_id TEXT
        """)
        await conn.execute("""
            ALTER TABLE messages ADD COLUMN IF NOT EXISTS owner_chat_id BIGINT
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_owner_chat
            ON messages (owner_chat_id, chat_id, message_id)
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
    if user_chat_id == OWNER_ID or user_chat_id in WATCHED_ACCOUNT_IDS:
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

def main_keyboard(is_owner: bool) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_MYID)]]
    rows.append([KeyboardButton(text=BTN_CHATS)])

    if is_owner:
        rows.append([KeyboardButton(text=BTN_GRANT), KeyboardButton(text=BTN_REVOKE)])
    else:
        rows.append([KeyboardButton(text=BTN_SUBSCRIBE)])

    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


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
    is_owner = m.from_user.id == OWNER_ID

    if is_owner:
        await m.answer(
            "Вы владелец бота — доступ бесплатный и бессрочный.\n\n"
            "Можно пользоваться кнопками снизу или теми же командами:\n"
            "/grant <chat_id> <дней> — выдать бесплатный доступ\n"
            "/revoke <chat_id> — отозвать доступ\n"
            "/status — проверить статус своей подписки\n"
            "/myid — узнать свой chat_id",
            reply_markup=main_keyboard(is_owner),
        )
        return

    await m.answer(
        "Чтобы бот сохранял сообщения и пересылал удалённые в вашем "
        "бизнес-чате, нужна подписка. Пользуйтесь кнопками снизу или командами "
        "/status, /myid, /subscribe.",
        reply_markup=main_keyboard(is_owner),
    )
    await m.answer("Выберите план:", reply_markup=subscribe_keyboard())


async def send_subscribe(m: Message):
    await m.answer("Выберите план:", reply_markup=subscribe_keyboard())


@dp.message(Command("subscribe"), F.chat.type == "private")
async def cmd_subscribe(m: Message):
    await send_subscribe(m)


@dp.message(F.text == BTN_SUBSCRIBE, F.chat.type == "private")
async def btn_subscribe(m: Message):
    await send_subscribe(m)


async def send_myid(m: Message):
    await m.answer(f"Ваш chat_id: `{m.from_user.id}`", parse_mode="Markdown")


@dp.message(Command("myid"), F.chat.type == "private")
async def cmd_myid(m: Message):
    await send_myid(m)


@dp.message(F.text == BTN_MYID, F.chat.type == "private")
async def btn_myid(m: Message):
    await send_myid(m)


def _chat_label(chat_json: dict) -> str:
    name = chat_json.get("full_name") or chat_json.get("first_name") or ""
    username = chat_json.get("username")
    if username:
        return f"{name} (@{username})" if name else f"@{username}"
    return name or str(chat_json.get("id"))


def _allowed_owner_ids(viewer_id: int) -> list[int]:
    allowed = {viewer_id}
    if viewer_id == OWNER_ID:
        allowed |= WATCHED_ACCOUNT_IDS
    return list(allowed)


async def send_chats_list(m: Message):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT DISTINCT ON (chat_id) chat_id, message_data
            FROM messages
            WHERE owner_chat_id = ANY($1::bigint[])
            ORDER BY chat_id, message_id DESC
        """, _allowed_owner_ids(m.from_user.id))

    if not rows:
        await m.answer("Пока нет сохранённых переписок.")
        return

    buttons = []
    for row in rows:
        chat_json = row["message_data"]
        if isinstance(chat_json, str):
            import json
            chat_json = json.loads(chat_json)
        label = _chat_label(chat_json.get("chat", {}))
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"chat:{row['chat_id']}")])

    await m.answer(
        "Ваши переписки:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.message(Command("chats"), F.chat.type == "private")
async def cmd_chats(m: Message):
    await send_chats_list(m)


@dp.message(F.text == BTN_CHATS, F.chat.type == "private")
async def btn_chats(m: Message):
    await send_chats_list(m)


@dp.callback_query(F.data.startswith("chat:"))
async def on_open_chat(c: CallbackQuery):
    chat_id = int(c.data.split(":", 1)[1])

    allowed_ids = _allowed_owner_ids(c.from_user.id)

    async with pool.acquire() as conn:
        # Проверяем, что эта переписка действительно принадлежит тому, кто нажал кнопку
        # (или одному из отслеживаемых аккаунтов, если это OWNER_ID)
        owner_row = await conn.fetchrow(
            "SELECT 1 FROM messages WHERE chat_id = $1 AND owner_chat_id = ANY($2::bigint[]) LIMIT 1",
            chat_id, allowed_ids,
        )

        if not owner_row:
            await c.answer("Нет доступа к этой переписке.", show_alert=True)
            return

        msg_rows = await conn.fetch("""
            SELECT message_data
            FROM messages
            WHERE chat_id = $1 AND owner_chat_id = ANY($2::bigint[])
            ORDER BY message_id DESC
            LIMIT 30
        """, chat_id, allowed_ids)

    import json
    import html as html_lib

    lines = []
    for row in reversed(msg_rows):
        raw = row["message_data"]
        data = json.loads(raw) if isinstance(raw, str) else raw

        from_user = data.get("from") or {}
        sender = html_lib.escape(from_user.get("first_name") or from_user.get("username") or "?")
        content = html_lib.escape(data.get("text") or data.get("caption") or "[медиа]")

        if data.get("is_deleted"):
            lines.append(f"<s>{sender}: {content}</s> ❌ <i>(удалено)</i>")
        else:
            lines.append(f"{sender}: {content}")

    text = "\n".join(lines) or "Сообщений нет."

    # Telegram ограничивает сообщение 4096 символами
    if len(text) > 3900:
        text = text[-3900:]

    await c.message.answer(text, parse_mode="HTML")
    await c.answer()


async def send_status(m: Message):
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


@dp.message(Command("status"), F.chat.type == "private")
async def cmd_status(m: Message):
    await send_status(m)


@dp.message(F.text == BTN_STATUS, F.chat.type == "private")
async def btn_status(m: Message):
    await send_status(m)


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


@dp.message(F.text == BTN_GRANT, F.chat.type == "private")
async def btn_grant(m: Message):
    if m.from_user.id != OWNER_ID:
        return

    _pending_action[m.from_user.id] = "grant"
    await m.answer("Отправьте chat_id и количество дней через пробел, например: 123456789 30")


@dp.message(F.text == BTN_REVOKE, F.chat.type == "private")
async def btn_revoke(m: Message):
    if m.from_user.id != OWNER_ID:
        return

    _pending_action[m.from_user.id] = "revoke"
    await m.answer("Отправьте chat_id, которому нужно отозвать доступ, например: 123456789")


@dp.message(F.chat.type == "private", F.text)
async def on_pending_input(m: Message):
    action = _pending_action.get(m.from_user.id)

    if not action or m.from_user.id != OWNER_ID:
        return

    parts = m.text.split()

    if action == "grant":
        if len(parts) != 2:
            await m.answer("Нужно два числа через пробел: chat_id и количество дней.")
            return

        try:
            target_id = int(parts[0])
            days = int(parts[1])
        except ValueError:
            await m.answer("chat_id и дни должны быть числами.")
            return

        del _pending_action[m.from_user.id]
        expiry = await extend_subscription(target_id, days, plan="granted", granted_by_owner=True)
        await m.answer(f"Доступ выдан до {expiry.strftime('%d.%m.%Y %H:%M UTC')}.")

        try:
            await bot.send_message(target_id, f"Вам выдан бесплатный доступ до {expiry.strftime('%d.%m.%Y')}.")
        except TelegramAPIError:
            pass

    elif action == "revoke":
        if len(parts) != 1:
            await m.answer("Нужен один chat_id.")
            return

        try:
            target_id = int(parts[0])
        except ValueError:
            await m.answer("chat_id должен быть числом.")
            return

        del _pending_action[m.from_user.id]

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
    # Каждый аккаунт (включая левые) остаётся "владельцем" своего подключения —
    # уведомления и команды работают у него как у обычного пользователя.
    # WATCHED_ACCOUNT_IDS только даёт OWNER_ID доступ на просмотр этих переписок
    # через свою кнопку «Переписки» (см. send_chats_list / on_open_chat).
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

    # Для чужих подключений не сохраняем сообщения, которые написал сам
    # владелец бизнес-аккаунта — интересуют только сообщения собеседника.
    # Для своего аккаунта (OWNER_ID) и для "левых" отслеживаемых аккаунтов
    # сохраняем обе стороны.
    is_own_account = owner_chat_id == OWNER_ID or owner_chat_id in WATCHED_ACCOUNT_IDS
    if not is_own_account and conn_row["connection_user_id"] and m.from_user \
            and m.from_user.id == conn_row["connection_user_id"]:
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
                (chat_id, message_id, message_data, business_connection_id, owner_chat_id)
            VALUES ($1, $2, $3::jsonb, $4, $5)
            ON CONFLICT (chat_id, message_id)
            DO UPDATE SET
                message_data = EXCLUDED.message_data,
                business_connection_id = EXCLUDED.business_connection_id,
                owner_chat_id = EXCLUDED.owner_chat_id
        """, m.chat.id, m.message_id, data, m.business_connection_id, owner_chat_id)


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

    # Кому слать уведомление об удалении: самому владельцу подключения,
    # и дополнительно OWNER_ID, если это один из отслеживаемых ("левых") аккаунтов
    recipients = {owner_chat_id}
    if owner_chat_id in WATCHED_ACCOUNT_IDS:
        recipients.add(OWNER_ID)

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

            # Помечаем сообщение как удалённое в истории (для кнопки «Переписки»)
            await conn.execute("""
                UPDATE messages
                SET message_data = jsonb_set(message_data, '{is_deleted}', 'true'::jsonb, true)
                WHERE chat_id = $1 AND message_id = $2
            """, d.chat.id, mid)

            for recipient_id in recipients:
                try:
                    await _forward_saved_message(recipient_id, d.chat, m)
                except TelegramAPIError as e:
                    logger.warning("Не удалось отправить уведомление об удалении %s: %s", recipient_id, e)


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
