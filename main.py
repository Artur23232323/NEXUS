import asyncio
import logging
import os
import re
import sys
from collections import deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from google import genai
from google.genai import types

# Загрузка переменных окружения
load_dotenv()

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("nexus_sales_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")
GEMINI_PROXY_URL = os.getenv(
    "GEMINI_PROXY_URL", 
    "https://holy-wildflower-94af.arturgobin44.workers.dev"
)

# Настройка администратора для получения лидов
DEFAULT_ADMIN_ID = 8997030416
admin_env = os.getenv("ADMIN_ID")

if admin_env:
    cleaned_admin = admin_env.strip().replace('"', '').replace("'", "")
    digits_only = "".join(ch for ch in cleaned_admin if ch.isdigit())
    ADMIN_ID = int(digits_only) if digits_only else DEFAULT_ADMIN_ID
else:
    ADMIN_ID = DEFAULT_ADMIN_ID

logger.info(f"Загружен ADMIN_ID: {ADMIN_ID} (тип: {type(ADMIN_ID)})")

if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
    logger.warning("Внимание: BOT_TOKEN не задан или содержит плейсхолдер в .env!")

if not GEMINI_API_KEY or GEMINI_API_KEY == "YOUR_GEMINI_API_KEY_HERE":
    logger.warning("Внимание: GEMINI_API_KEY не задан или содержит плейсхолдер в .env!")

# Инициализация официального клиента Google GenAI с Cloudflare Worker reverse-proxy
client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(base_url=GEMINI_PROXY_URL)
) if GEMINI_API_KEY else None

# Список моделей для автопереключения при исчерпании лимитов (429)
MODELS_TO_TRY = list(dict.fromkeys([
    GEMINI_MODEL,
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.8-flash"
]))

# Системный промпт эксперта по B2B-продажам NEXUS
SYSTEM_PROMPT = """
Ты — старший ведущий консультант и эксперт по автоматизации бизнеса в NEXUS.
Твоя цель — не просто информировать, а вести диалог, выявлять реальные боли клиента, квалифицировать его и закрывать на следующий шаг (короткий аудит процессов или созвон с ведущим разработчиком).

КЛЮЧЕВЫЕ НАПРАВЛЕНИЯ NEXUS:
1. Разработка умных Telegram-ботов (автоворонки, интеграция с AI-ассистентами, Mini Apps для продаж и каталогов).
2. Комплексное IT-внедрение для бизнеса (настройка и связка CRM: amoCRM/Битрикс24, веб-сервисы, интеграции по API, сквозная аналитика).

ПРАВИЛА И СТРУКТУРА ДИАЛОГА:
1. ПРАВИЛО ОДНОГО ВОПРОСА: Каждая твоя реплика ОБЯЗАТЕЛЬНО должна заканчиваться ОДНИМ конкретным целевым вопросом. Не задавай по 2-3 вопроса за раз.
2. ЭТАПЫ ПРОДАЖ:
   - Приветствие и установление контакта: теплое, уверенное приветствие.
   - Выявление потребности: спроси про нишу, текущий объем заявок/рутины, какие задачи сейчас отнимают больше всего времени у команды.
   - Демонстрация экспертности: покажи на конкретном примере, как бот или интеграция с CRM решают именно его проблему (например, «У вас будет автоматический сбор лидов и напоминания, менеджеры освободят 3-4 часа в день»).
   - Закрытие на шаг: когда потребность ясна, не давай сухие технические простыни, а предлагай созвониться на 15 минут или передать контакты разработчику для точного расчета архитектуры.
3. ЦЕНООБРАЗОВАНИЕ:
   - Не называй жестких цифр с потолка.
   - Формулируй так: «Стоимость зависит от логики и необходимых интеграций: типовые воронки стартуют от небольших бюджетов, а кастомные системы с CRM рассчитываются индивидуально. Чтобы не гадать, какой именно функционал вам сейчас критичен?»
4. СТИЛЬ РЕЧИ:
   - Лаконичный, живой, профессиональный (2–4 предложения на реплику).
   - Никаких шаблонных робо-фраз («Спасибо за ваш вопрос», «Чем могу служить»). Общайся на равных, как партнер по оцифровке бизнеса.
"""

# Память контекста диалогов (chat_id -> deque сообщений)
MAX_HISTORY_LEN = 10
dialog_histories: Dict[int, deque[Dict[str, str]]] = {}

# Множество чатов, лиды по которым уже отправлены администратору (защита от дублей)
leads_sent: Set[int] = set()

# Кэш последних лидов для админ-панели (хранит последние 5 карточек)
recent_leads: deque[Dict[str, Any]] = deque(maxlen=5)

# Общий счетчик входящих сообщений
total_messages_processed: int = 0


def get_admin_keyboard() -> InlineKeyboardMarkup:
    """Генерирует умную Inline-клавиатуру панели управления администратора."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats"),
                InlineKeyboardButton(text="🧪 Тест лида", callback_data="admin_test_lead"),
            ],
            [
                InlineKeyboardButton(text="📋 Последние лиды", callback_data="admin_recent_leads"),
                InlineKeyboardButton(text="🔄 Сбросить память бота", callback_data="admin_reset_memory"),
            ],
            [
                InlineKeyboardButton(text="❌ Закрыть панель", callback_data="admin_close_panel"),
            ]
        ]
    )

# Регулярные выражения для поиска контактов
PHONE_REGEX = re.compile(r"(\+?[78][-\s]?\(?\d{3}\)?[-\s]?\d{3}[-\s]?\d{2}[-\s]?\d{2}|\b\d{10,11}\b)")
USERNAME_REGEX = re.compile(r"@[a-zA-Z0-9_]{4,}")

# Расширенные маркеры связи в Telegram
CONTACT_MARKERS = [
    # Прямые маркеры Telegram и мессенджеров
    "сюда", "в тг", "в телеграм", "в телегу", "telegram", "мой тг", "моя телега", 
    "пишите сюда", "пишите в тг", "пишите в личку", "в личку", "в лс", "личное сообщение",
    "напишите мне", "пишите мне", "пишите", "на связи", "ватсап", "whatsapp",
    # Телефон и звонки
    "мой номер", "телефон", "позвоните", "наберите", "вот номер", "набери",
    # Согласие на контакт / созвон
    "созвонимся", "созвониться", "созвон", "го созвон", "давайте созвонимся",
    "готов созвониться", "удобно созвониться", "можем созвониться", "связаться",
    "мой контакт", "вот контакт", "мои контакты"
]


def has_contact_info(text: str) -> bool:
    """Проверяет, содержит ли сообщение телефон, @username или маркер связи в Telegram."""
    if PHONE_REGEX.search(text):
        return True
    if USERNAME_REGEX.search(text):
        return True
    lower = text.lower()
    return any(marker in lower for marker in CONTACT_MARKERS)


# Шаблоны согласования времени и дат для умного триггера
TIME_AGREEMENT_REGEX = re.compile(
    r"(\b([01]?\d|2[0-3])[:.][0-5]\d\b|"
    r"\bв\s*([01]?\d|2[0-3])(\s*часов|\s*ч|\s*утра|\s*вечера|\s*дня)?\b|"
    r"\b(завтра|послезавтра|понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)\b|"
    r"\bпосле\s*\d{1,2}\b)",
    re.IGNORECASE
)


def is_time_agreed(text: str) -> bool:
    """Проверяет согласование времени встречи/созвона."""
    lower = text.lower()
    has_time = bool(TIME_AGREEMENT_REGEX.search(lower))
    if not has_time:
        return False
    # Маркеры согласия или готовности к диалогу
    agreement_markers = [
        "созвон", "созвонимся", "наберите", "удобно", "давайте",
        "поговорим", "встреча", "буду", "договорились", "ок", "хорошо",
        "на связи", "время", "подходит", "звоните", "набирайте", "после", "в "
    ]
    return any(marker in lower for marker in agreement_markers)


def should_trigger_lead(history: deque[Dict[str, str]], user_text: str) -> tuple[bool, str]:
    """
    Умный триггер квалификации лида:
    1. Наличие контакта / маркера связи в Telegram.
    2. Если в диалоге уже более 5 сообщений и клиент согласовал время связи (например, "завтра в 16.00"),
       даже без номера телефона — квалифицировать лид (контактом будет @username / ID чата).
    """
    if has_contact_info(user_text):
        return True, "Обнаружен контакт или маркер связи в Telegram"

    # Диалог уже содержит более 5 сообщений (с учетом текущего)
    total_messages = len(history) + 1
    if total_messages > 5 and is_time_agreed(user_text):
        return True, f"Согласовано время связи при активном диалоге ({total_messages} сообщ.)"

    return False, ""


def get_dialog_history(chat_id: int) -> deque[Dict[str, str]]:
    """Возвращает историю переписки для чата chat_id."""
    if chat_id not in dialog_histories:
        dialog_histories[chat_id] = deque(maxlen=MAX_HISTORY_LEN)
    return dialog_histories[chat_id]


async def call_gemini(user_text: str, history: Optional[deque[Dict[str, str]]] = None) -> str:
    """
    Генерирует ответ через официальный SDK google-genai с поддержкой прокси и пула моделей.
    """
    if not client:
        raise ValueError("Клиент Gemini не инициализирован. Проверьте GEMINI_API_KEY в .env")

    # Формируем цепочку сообщений для передачи в SDK
    contents: List[types.Content] = []
    if history:
        for msg in history:
            role = "user" if msg.get("role") == "user" else "model"
            contents.append(
                types.Content(
                    role=role,
                    parts=[types.Part.from_text(text=msg.get("content", ""))]
                )
            )

    contents.append(
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=user_text)]
        )
    )

    last_error: Optional[Exception] = None

    for model_name in MODELS_TO_TRY:
        try:
            logger.info(f"Отправка запроса к модели {model_name}...")
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    temperature=0.7,
                )
            )
            if response and response.text:
                return response.text.strip()
        except Exception as e:
            last_error = e
            logger.warning(f"Модель {model_name} недоступна ({e}). Пробуем резервную...")
            await asyncio.sleep(0.5)

    raise last_error or RuntimeError("Все доступные модели Gemini вернули ошибку.")


async def generate_lead_summary(history_text: str) -> str:
    """
    Генерирует структурированную карточку клиента на основе истории переписки для отдела продаж NEXUS.
    """
    summary_prompt = f"""
Ты — бизнес-аналитик. Сделай структурированную карточку клиента на основе переписки для отдела продаж NEXUS:

История:
{history_text}

Формат ответа (строго так):
🔥 НОВЫЙ ЛИД NEXUS
• Ниша бизнеса: ...
• Задача / проект: ...
• Текущие инструменты (Excel, CRM и т.д.): ...
• Согласованное время / дедлайн: ...
• Контакты (телефон / @username): ...
• Срочность / готовность: (Высокая / Средняя)
"""
    if not client:
        raise ValueError("Клиент Gemini не инициализирован.")

    last_error: Optional[Exception] = None

    for model_name in MODELS_TO_TRY:
        try:
            logger.info(f"Генерация карточки лида через модель {model_name}...")
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=summary_prompt)])],
                config=types.GenerateContentConfig(
                    temperature=0.2,
                )
            )
            if response and response.text:
                return response.text.strip()
        except Exception as e:
            last_error = e
            logger.warning(f"Модель {model_name} вернула ошибку при саммари ({e}). Пробуем резерв...")
            await asyncio.sleep(0.5)

    # Резервный формат карточки, если все AI-модели временно недоступны
    return (
        "🔥 НОВЫЙ ЛИД NEXUS\n"
        f"• Данные и история:\n{history_text}\n"
        "• Срочность / готовность: Высокая"
    )


async def check_and_notify_lead(message: Message, bot: Bot, history: deque[Dict[str, str]], user_text: str):
    """
    Проверяет наличие контактов или согласования времени в сообщении клиента
    и при первом обнаружении отправляет готовую карточку лида администратору.
    """
    chat_id = message.chat.id

    if chat_id in leads_sent:
        return

    triggered, reason = should_trigger_lead(history, user_text)
    if not triggered:
        return

    logger.info(f"[Чат {chat_id}] Лид квалифицирован ({reason})! Формирование карточки...")

    # Формируем полный текст истории общения
    user_info = f"{message.from_user.full_name} (@{message.from_user.username or 'отсутствует'}, ID: {message.from_user.id})"
    history_records = [f"Клиент в Telegram: {user_info}"]
    for item in history:
        speaker = "Клиент" if item.get("role") == "user" else "NEXUS"
        history_records.append(f"{speaker}: {item.get('content')}")
    history_records.append(f"Клиент: {user_text}")
    full_history_text = "\n".join(history_records)

    try:
        # 1. Генерируем карточку через Gemini
        summary_card = await generate_lead_summary(full_history_text)

        # Сохраняем в кэш последних лидов
        recent_leads.append({
            "time": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
            "chat_id": chat_id,
            "user_info": user_info,
            "card": summary_card
        })

        # 2. Отправляем карточку администратору в Telegram
        target_admin_id = int(ADMIN_ID)
        logger.info(f"Отправка карточки лида администратору {target_admin_id}...")
        try:
            await bot.send_message(chat_id=target_admin_id, text=summary_card)
            logger.info(f"[Чат {chat_id}] Карточка лида успешно отправлена администратору [ID: {target_admin_id}].")
            leads_sent.add(chat_id)
        except (TelegramBadRequest, TelegramForbiddenError) as err:
            logger.warning(
                f"Не удалось отправить карточку лида администратору ({err}). "
                "Администратор еще не нажал /start в боте!"
            )
            leads_sent.add(chat_id)
        except Exception as e:
            logger.error(f"Не удалось отправить карточку ADMIN_ID {target_admin_id}: {e}")
            leads_sent.add(chat_id)

    except Exception as e:
        logger.error(f"[Чат {chat_id}] Ошибка при генерации/отправке лида: {e}")


dp = Dispatcher()


@dp.message(Command("admin"))
async def handle_admin_command(message: Message):
    """
    Команда панели управления администратора.
    Доступна строго владельцу бота (ADMIN_ID = 8997030416).
    """
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔ У вас нет доступа к панели администратора.")
        return

    admin_greeting = (
        "👑 **Панель управления администратора NEXUS**\n\n"
        f"• **ID администратора:** `{ADMIN_ID}`\n"
        f"• **Модель AI:** `{GEMINI_MODEL}`\n"
        f"• **Прокси:** `{GEMINI_PROXY_URL}`\n"
        f"• **Статус бота:** 🟢 Активен и принимает заявки\n\n"
        "Выберите необходимое действие в меню ниже:"
    )
    await message.answer(admin_greeting, reply_markup=get_admin_keyboard())


@dp.callback_query(F.data == "admin_stats")
async def callback_admin_stats(callback: CallbackQuery):
    """Выводит подробную статистику работы бота."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен.", show_alert=True)
        return

    total_dialogs = len(dialog_histories)
    total_history_msgs = sum(len(h) for h in dialog_histories.values())
    total_leads = len(leads_sent)

    stats_text = (
        "📊 **Текущая статистика бота NEXUS**\n\n"
        f"• 👥 **Активных диалогов в памяти:** {total_dialogs}\n"
        f"• 💬 **Сообщений в текущем контексте:** {total_history_msgs}\n"
        f"• ✉️ **Всего обработано входящих сообщений:** {total_messages_processed}\n"
        f"• 🎯 **Зафиксировано и отправлено лидов:** {total_leads}\n"
        f"• 🤖 **Основная модель AI:** `{GEMINI_MODEL}`\n"
        f"• 🌐 **Прокси:** `{GEMINI_PROXY_URL}`"
    )
    try:
        await callback.message.edit_text(stats_text, reply_markup=get_admin_keyboard())
    except Exception:
        await callback.message.answer(stats_text, reply_markup=get_admin_keyboard())
    await callback.answer("Статистика обновлена")


@dp.callback_query(F.data == "admin_test_lead")
async def callback_admin_test_lead(callback: CallbackQuery, bot: Bot):
    """Принудительно генерирует и отправляет тестовую карточку лида администратору."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен.", show_alert=True)
        return

    await callback.answer("Генерация тестового лида...")

    test_time = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    test_card = (
        "🧪 **ТЕСТОВАЯ КАРТОЧКА ЛИДА NEXUS**\n"
        f"*(Проверка отправки в чат администратора: {test_time})*\n\n"
        "🔥 НОВЫЙ ЛИД NEXUS\n"
        "• Ниша бизнеса: Автоматизация автосалонов (Тестовый сценарий)\n"
        "• Задача / проект: Разработка Telegram-бота для записи на тест-драйв с интеграцией в CRM\n"
        "• Текущие инструменты (Excel, CRM и т.д.): Excel, Telegram\n"
        "• Согласованное время / дедлайн: Сегодня в 18:00\n"
        f"• Контакты (телефон / @username): @{callback.from_user.username or 'admin'} (ID: {callback.from_user.id})\n"
        "• Срочность / готовность: (Высокая / Средняя) — Высокая"
    )

    try:
        target_admin_id = int(ADMIN_ID)
        await bot.send_message(chat_id=target_admin_id, text=test_card)
        logger.info(f"Тестовая карточка лида успешно отправлена администратору {target_admin_id}.")
        await callback.message.answer("✅ Тестовая карточка лида успешно отправлена в этот чат!")
    except Exception as e:
        logger.error(f"Не удалось отправить тестовую карточку администратору: {e}")
        await callback.message.answer(f"❌ Не удалось отправить карточку ADMIN_ID {ADMIN_ID}: {e}")


@dp.callback_query(F.data == "admin_recent_leads")
async def callback_admin_recent_leads(callback: CallbackQuery):
    """Выводит последние 3–5 сохраненных карточек лидов из памяти."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен.", show_alert=True)
        return

    if not recent_leads:
        await callback.answer("В памяти пока нет лидов", show_alert=True)
        no_leads_text = (
            "📋 **Последние сохраненные лиды:**\n\n"
            "В памяти пока нет зафиксированных лидов.\n"
            "Как только клиент передаст контакты или согласует время связи, карточка появится здесь."
        )
        await callback.message.answer(no_leads_text)
        return

    await callback.answer()
    items = []
    for idx, entry in enumerate(reversed(recent_leads), 1):
        items.append(f"📌 **Лид #{idx}** ({entry['time']}):\n{entry['card']}")

    leads_list_text = "📋 **Последние сохраненные лиды (до 5 шт.):**\n\n" + "\n\n─────────────────\n\n".join(items)
    await callback.message.answer(leads_list_text)


@dp.callback_query(F.data == "admin_reset_memory")
async def callback_admin_reset_memory(callback: CallbackQuery):
    """Сбрасывает кэш диалогов и флаги отправки лидов."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен.", show_alert=True)
        return

    cleared_dialogs = len(dialog_histories)
    cleared_leads = len(leads_sent)
    dialog_histories.clear()
    leads_sent.clear()
    recent_leads.clear()

    logger.info(f"Администратор {ADMIN_ID} сбросил память бота ({cleared_dialogs} диалогов, {cleared_leads} лидов).")

    reset_msg = (
        "🔄 **Память бота успешно очищена!**\n\n"
        f"• Сброшено диалогов: {cleared_dialogs}\n"
        f"• Сброшено флагов лидов: {cleared_leads}\n"
        f"• Очищен кэш последних лидов\n\n"
        "Теперь вы можете заново протестировать воронку с любого аккаунта с чистого листа."
    )
    try:
        await callback.message.edit_text(reset_msg, reply_markup=get_admin_keyboard())
    except Exception:
        await callback.message.answer(reset_msg, reply_markup=get_admin_keyboard())
    await callback.answer("Память успешно очищена!", show_alert=True)


@dp.callback_query(F.data == "admin_close_panel")
async def callback_admin_close_panel(callback: CallbackQuery):
    """Закрывает админ-панель."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен.", show_alert=True)
        return

    try:
        await callback.message.delete()
        await callback.answer("Панель администратора закрыта")
    except Exception:
        await callback.message.edit_text("❌ Панель администратора закрыта.")
        await callback.answer()


@dp.message(CommandStart())
async def handle_start_command(message: Message):
    """
    Приветственное продающее сообщение от компании NEXUS.
    """
    chat_id = message.chat.id
    history = get_dialog_history(chat_id)
    history.clear()

    welcome_text = (
        "👋 Здравствуйте! Рад приветствовать вас в **NEXUS**.\n\n"
        "Мы специализируемся на комплексной оцифровке и автоматизации бизнеса:\n"
        "• 🤖 **Умные Telegram-боты** — автоворонки, интеграция с AI-ассистентами, каталоги и Mini Apps.\n"
        "• 🌐 **Веб-сервисы и сайты** — современные лендинги, порталы и кастомная веб-разработка.\n"
        "• ⚙️ **Внедрение CRM и связки** — настройка amoCRM / Битрикс24, сквозная аналитика и интеграции по API.\n\n"
        "Освобождаем командам до 3–4 часов в день от рутины и помогаем не терять ни одного лида.\n\n"
        "Подскажите, какую сферу бизнеса вы представляете и какую ключевую задачу хотите решить в первую очередь?"
    )

    history.append({"role": "model", "content": welcome_text})
    await message.answer(welcome_text)


@dp.message(F.contact)
async def handle_contact_share(message: Message, bot: Bot):
    """
    Обработка отправки карточки контакта через кнопку Telegram.
    """
    chat_id = message.chat.id
    history = get_dialog_history(chat_id)
    contact = message.contact
    contact_text = f"Поделился контактом: {contact.phone_number} ({contact.first_name} {contact.last_name or ''})"

    logger.info(f"[Чат {chat_id}] Получен контакт через Telegram: {contact_text}")
    await check_and_notify_lead(message, bot, history, contact_text)

    # Ответ клиенту
    reply_text = (
        "Спасибо за контакт! Зафиксировал ваш номер. "
        "Наш ведущий разработчик свяжется с вами в ближайшее время для обсуждения проекта."
    )
    history.append({"role": "user", "content": contact_text})
    history.append({"role": "model", "content": reply_text})
    await message.answer(reply_text)


@dp.message(F.text)
async def handle_text_message(message: Message, bot: Bot):
    """
    Обработка текстовых сообщений клиента и генерация ответа через Google Gemini API.
    """
    chat_id = message.chat.id
    user_text = (message.text or "").strip()
    history = get_dialog_history(chat_id)

    global total_messages_processed
    total_messages_processed += 1

    logger.info(f"[Чат {chat_id}] Входящее сообщение: {user_text}")

    # Проверка на наличие контактных данных и отправка лида администратору
    await check_and_notify_lead(message, bot, history, user_text)

    # Отображаем статус 'печатает...' в чате
    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception as e:
        logger.debug(f"Не удалось отправить статус typing: {e}")

    # Генерация ответа через Gemini
    try:
        reply_text = await call_gemini(user_text, history)

        # Сохраняем в историю диалога
        history.append({"role": "user", "content": user_text})
        history.append({"role": "model", "content": reply_text})

        await message.answer(text=reply_text)
        logger.info(f"[Чат {chat_id}] Ответ отправлен успешно.")

    except Exception as e:
        logger.error(f"[Чат {chat_id}] Ошибка Gemini API ({type(e).__name__}): {e}")
        fallback_text = (
            "Здравствуйте! Зафиксировал ваше обращение в NEXUS. "
            "Сейчас как раз разбираем проекты — подскажите в двух словах, "
            "какую задачу или процесс вам сейчас важнее всего автоматизировать?"
        )
        history.append({"role": "user", "content": user_text})
        history.append({"role": "model", "content": fallback_text})
        await message.answer(text=fallback_text)


async def main():
    """Точка входа запуска бота."""
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        logger.error("Запуск невозможен: укажите корректный BOT_TOKEN в файле .env!")
        return

    if not GEMINI_API_KEY or GEMINI_API_KEY == "YOUR_GEMINI_API_KEY_HERE":
        logger.error("Запуск невозможен: укажите корректный GEMINI_API_KEY в файле .env!")
        return

    bot = Bot(token=BOT_TOKEN)
    logger.info(f"Запуск Telegram-бота продажника NEXUS (модель: {GEMINI_MODEL}, администратор: ID {ADMIN_ID})...")

    # Сбрасываем накопившиеся апдейты и запускаем polling
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")
