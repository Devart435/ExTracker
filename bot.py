import asyncio
import os
import logging
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo

BOT_TOKEN = os.getenv("BOT_TOKEN")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/").replace("/rest/v1", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
CHANNEL_ID = "@extracker_ru"
SUPPORT_LINK = "https://t.me/ExTrackerSupport"
PHOTO_URL = "https://wqktvtlmimvfdcogkzlf.supabase.co/storage/v1/object/public/banners/Picsart_26-11-29_18-54-27-062.png"

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

async def db_request(method, endpoint, json_data=None, params=None):
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession() as session:
        async with session.request(method, f"{SUPABASE_URL}/rest/v1/{endpoint}", headers=headers, json=json_data, params=params) as resp:
            return await resp.json() if resp.status != 204 else None

async def save_user(chat_id, username):
    await db_request("POST", "users", json_data={"chat_id": chat_id, "username": username, "plan": "free", "is_active": True}, params={"on_conflict": "chat_id"})

async def check_subscription(user_id):
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in ["member", "administrator", "creator"]
    except Exception: return False

# --- ТЕКСТ И КНОПКИ ГЛАВНОГО МЕНЮ ---
def get_main_menu():
    text = (
        "💙🐋 <b>Добро пожаловать в ExTracker!</b>\n\n"
        "Онлайн-радар крупных сделок в сетях TON и Solana. Следи за движением капитала в реальном времени.\n\n"
        "В приложении ExTracker, кнопками ниже."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🐋 Открыть ExTracker", web_app=WebAppInfo(url="https://extracker-eight.vercel.app"), style="primary")],
        [
            InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
            InlineKeyboardButton(text="💎 Тарифы", callback_data="plans")
        ],
        [
            InlineKeyboardButton(text="🆘 Поддержка", callback_data="support"),
            InlineKeyboardButton(text="📄 Документы", callback_data="documents")
        ]
    ])
    return text, kb

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await save_user(message.from_user.id, message.from_user.username)
    
    is_subscribed = await check_subscription(message.from_user.id)
    if not is_subscribed:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Подписаться на канал 📢", url=f"https://t.me/{CHANNEL_ID.replace('@', '')}")],
            [InlineKeyboardButton(text="Я подписался ✅", callback_data="check_sub")]
        ])
        await message.answer("Для использования бота подпишитесь на наш канал:", reply_markup=kb)
        return

    text, kb = get_main_menu()
    
    await message.answer_photo(
        photo=PHOTO_URL,
        caption=text,
        reply_markup=kb, parse_mode="HTML"
    )

@dp.callback_query(F.data == "check_sub")
async def check_sub_callback(callback: types.CallbackQuery):
    if await check_subscription(callback.from_user.id):
        await callback.message.delete()
        await cmd_start(callback.message)
    else:
        await callback.answer("Вы еще не подписались!", show_alert=True)

# --- ОБРАБОТЧИКИ КНОПОК (Редактирование сообщений) ---
@dp.callback_query(F.data == "documents")
async def show_documents(callback: types.CallbackQuery):
    text = "<b>📄 Документы ExTracker</b>\n\nВыберите нужный раздел:"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пользовательское соглашение (оферта)", url="https://extracker-policy.vercel.app/terms.html")],
        [InlineKeyboardButton(text="Политика конфиденциальности", url="https://extracker-policy.vercel.app/privacy.html")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="main_menu")]
    ])
    await callback.message.edit_text(text=text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data == "support")
async def show_support(callback: types.CallbackQuery):
    text = (
        "<b>💬 Поддержка ExTracker</b>\n\n"
        "Выберите тему, затем опишите проблему одним сообщением — можно со скриншотом. Ответ придёт сюда, в этот чат.\n\n"
        "Быстрые ответы на частые вопросы — /help."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔌 Подключение", callback_data="sup_connect"), 
         InlineKeyboardButton(text="💳 Оплата", callback_data="sup_pay")],
        [InlineKeyboardButton(text="💬 Другой вопрос", callback_data="sup_other"), 
         InlineKeyboardButton(text="🤝 Сотрудничество", callback_data="sup_partner")],
        [InlineKeyboardButton(text="⬅️ Меню", callback_data="main_menu")]
    ])
    await callback.message.edit_text(text=text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data == "main_menu")
async def back_to_main(callback: types.CallbackQuery):
    text, kb = get_main_menu()
    await callback.message.edit_text(text=text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data.in_({"sup_connect", "sup_pay", "sup_other", "sup_partner", "profile", "plans"}))
async def placeholder_callback(callback: types.CallbackQuery):
    await callback.answer("Этот раздел в разработке или доступен в приложении.", show_alert=True)

# --- ФЕЙКОВЫЙ ВЕБ-СЕРВЕР ДЛЯ RENDER ---
async def handle_ping(request):
    return web.Response(text="Bot is alive!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8080)))
    await site.start()
    logging.info("✅ Веб-сервер запущен для Render")

async def main():
    asyncio.create_task(start_web_server())
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
