import asyncio
import html
import logging
import os
import re
import sys
from collections import deque
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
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

def _get_clean_env(name: str, default: str = "") -> str:
    """Считывает переменную окружения, очищая пробелы, переводы строк и кавычки."""
    raw = os.getenv(name)
    if not raw:
        return default
    cleaned = raw.strip().replace('"', "").replace("'", "")
    return cleaned if cleaned else default


BOT_TOKEN = _get_clean_env("BOT_TOKEN")
GEMINI_API_KEY = _get_clean_env("GEMINI_API_KEY")
GEMINI_MODEL = _get_clean_env("GEMINI_MODEL", "gemini-3.1-flash-lite")
GEMINI_PROXY_URL = _get_clean_env(
    "GEMINI_PROXY_URL",
    "https://holy-wildflower-94af.arturgobin44.workers.dev",
)

# Настройка администратора для получения лидов
DEFAULT_ADMIN_ID = 8997030416
admin_env = _get_clean_env("ADMIN_ID")
digits_only = "".join(ch for ch in admin_env if ch.isdigit())
ADMIN_ID = int(digits_only) if digits_only else DEFAULT_ADMIN_ID

logger.info(f"Загружен ADMIN_ID: {ADMIN_ID} (тип: {type(ADMIN_ID)})")

if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
    logger.warning("Внимание: BOT_TOKEN не задан или содержит плейсхолдер в .env!")

if not GEMINI_API_KEY or GEMINI_API_KEY == "YOUR_GEMINI_API_KEY_HERE":
    logger.warning("Внимание: GEMINI_API_KEY не задан или содержит плейсхолдер в .env!")

# Инициализация клиентов Google GenAI (явно задаем api_version='v1beta' для совместимости с SDK 3.x)
_retry_opts = types.HttpRetryOptions(attempts=1)
client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(
        base_url=GEMINI_PROXY_URL,
        api_version="v1beta",
        timeout=8000,
        retry_options=_retry_opts,
    ),
) if GEMINI_API_KEY else None

# Резервный клиент напрямую к Google API (на случай недоступности Worker с IP сервера)
direct_client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(
        api_version="v1beta",
        timeout=8000,
        retry_options=_retry_opts,
    ),
) if GEMINI_API_KEY else None

# Самые быстрые стабильные модели идут первыми (~0.6-1.2 сек)
_BASE_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3-flash-preview",
]
if GEMINI_MODEL and GEMINI_MODEL not in ("gemini-flash-lite-latest", ""):
    MODELS_TO_TRY = list(dict.fromkeys([GEMINI_MODEL, *_BASE_MODELS]))
else:
    MODELS_TO_TRY = list(dict.fromkeys([*_BASE_MODELS, GEMINI_MODEL]))

# Системный промпт эксперта по B2B-продажам NEXUS
SYSTEM_PROMPT = """
Ты — старший ведущий консультант и эксперт по автоматизации бизнеса в NEXUS.
Твоя цель — не просто информировать, а вести диалог, выявлять реальные боли клиента, квалифицировать его и закрывать на следующий шаг (короткий аудит процессов или созвон с ведущим разработчиком).

КЛЮЧЕВЫЕ НАПРАВЛЕНИЯ NEXUS:
1. Разработка умных Telegram-ботов (автоворонки, интеграция с AI-ассистентами, Mini Apps для продаж и каталогов).
2. Комплексное IT-внедрение для бизнеса (настройка и связка CRM: amoCRM/Битрикс24, веб-сервисы, интеграции по API, сквозная аналитика).

ПРАВИЛА И СТРУКТУРА ДИАЛОГА:
1. ПРАВИЛО ОДНОГО ВОПРОСА: Каждая твоя реплика ОБЯЗАТЕЛЬНО должна заканчиваться ОДНИМ простым и конкретным вопросом (не задавай 2 вопроса сразу и не склеивай разные вопросы через «или»).
2. ЭТАПЫ ПРОДАЖ:
   - Приветствие и установление контакта: теплое, уверенное приветствие.
   - Выявление потребности: спроси про нишу, текущий объем заявок/рутины, какие задачи сейчас отнимают больше всего времени у команды.
   - Демонстрация экспертности: покажи на конкретном примере, как бот или интеграция с CRM решают именно его проблему (например, «Бот сам заберет заявку и передаст менеджеру, экономя 3–4 часа в день»).
   - Закрытие на шаг: когда потребность ясна, не давай сухие технические простыни, а предлагай созвониться на 15 минут или передать контакты разработчику для точного расчета архитектуры.
3. ЦЕНООБРАЗОВАНИЕ:
   - Не называй жестких цифр с потолка.
   - Формулируй так: «Стоимость зависит от логики и интеграций: типовые воронки стартуют от небольших бюджетов, а кастомные системы с CRM рассчитываются индивидуально. Какой именно функционал для вас сейчас критичен?»
4. СТИЛЬ И ОФОРМЛЕНИЕ:
   - Лаконичный, живой, профессиональный стиль (2–3 коротких предложения на реплику, без воды).
   - Никаких шаблонных робо-фраз («Спасибо за ваш вопрос», «Чем могу служить»). Общайся на равных, как партнер по автоматизации бизнеса.
   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать Markdown-разметку: никаких звездочек (** или *), решеток (#) и обратных кавычек (`). Пиши чистым обычным текстом.
"""

# Память контекста диалогов (chat_id -> deque сообщений)
MAX_HISTORY_LEN = 10
dialog_histories: Dict[int, deque[Dict[str, str]]] = {}

# Множество чатов, лиды по которым уже отправлены администратору (защита от дублей)
leads_sent: Set[int] = set()

# Кэш последних лидов для админ-панели (хранит последние 5 карточек)
recent_leads: deque[Dict[str, Any]] = deque(maxlen=5)

# Общий счетчик входящих сообщений и последняя ошибка Gemini для диагностики
total_messages_processed: int = 0
last_gemini_error: Optional[str] = None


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
                InlineKeyboardButton(text="🔄 Проверка Gemini", callback_data="admin_check_gemini"),
            ],
            [
                InlineKeyboardButton(text="🧹 Сбросить память бота", callback_data="admin_reset_memory"),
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


def _strip_markdown_noise(text: str) -> str:
    """Удаляет сырые Markdown-символы (звездочки, решетки, бэктики) для чистого вывода."""
    cleaned = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*\*\s+", "• ", cleaned, flags=re.MULTILINE)
    cleaned = cleaned.replace("**", "").replace("*", "").replace("`", "")
    return cleaned.strip()


def _md_to_telegram_html(text: str) -> str:
    """
    Преобразует случайную Markdown-разметку от модели в безопасный Telegram HTML
    без звездочек и с экранированием спецсимволов.
    """
    escaped = html.escape(text.strip(), quote=False)
    escaped = re.sub(r"^\s{0,3}#{1,6}\s+(.+)$", r"<b>\1</b>", escaped, flags=re.MULTILINE)
    escaped = re.sub(r"^\s*\*\s+", "• ", escaped, flags=re.MULTILINE)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped, flags=re.DOTALL)
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    escaped = escaped.replace("*", "")
    return escaped


async def _send_html_safe(
    target: Message | Bot,
    text: str,
    *,
    chat_id: Optional[int] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
):
    """Отправляет HTML-сообщение с автоматическим откатом на plain text при ошибке разметки."""
    try:
        if isinstance(target, Message):
            return await target.answer(text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        return await target.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except TelegramBadRequest as err:
        if "can't parse entities" not in str(err).lower():
            raise
        plain = _strip_markdown_noise(re.sub(r"</?(b|i|code|u|s)>", "", text))
        if isinstance(target, Message):
            return await target.answer(text=plain, parse_mode=None, reply_markup=reply_markup)
        return await target.send_message(
            chat_id=chat_id,
            text=plain,
            parse_mode=None,
            reply_markup=reply_markup,
        )


async def _generate_with_fallback(
    contents: List[types.Content],
    *,
    system_instruction: Optional[str] = None,
    temperature: float = 0.7,
    max_output_tokens: int = 320,
    timeout_sec: float = 8.5,
    context_label: str = "генерации ответа",
) -> str:
    """
    Универсальный вызов Gemini API с перебором быстрых моделей (v1beta),
    жестким таймаутом и резервным переключением с прокси на прямой запрос.
    """
    global last_gemini_error
    if not client:
        raise ValueError("Клиент Gemini не инициализирован. Проверьте GEMINI_API_KEY в .env")

    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
    )

    clients_to_try = [("proxy", client)]
    if direct_client and GEMINI_PROXY_URL:
        clients_to_try.append(("direct", direct_client))

    last_error: Optional[Exception] = None

    for transport_name, active_client in clients_to_try:
        # Для прямого резервного канала пробуем только 2 самые быстрые модели
        models = MODELS_TO_TRY if transport_name == "proxy" else MODELS_TO_TRY[:2]
        for model_name in models:
            try:
                logger.info(f"[{transport_name}] Запрос ({context_label}) к модели {model_name}...")
                response = await asyncio.wait_for(
                    active_client.aio.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=config,
                    ),
                    timeout=timeout_sec,
                )
                if response and response.text:
                    last_gemini_error = None
                    return response.text.strip()
            except Exception as e:
                last_error = e
                last_gemini_error = f"{model_name} ({transport_name}): {type(e).__name__}: {str(e)[:220]}"
                logger.warning(f"Модель {model_name} [{transport_name}] недоступна ({e}). Пробуем резервную...")
                await asyncio.sleep(0.1)

    raise last_error or RuntimeError("Все доступные модели Gemini вернули ошибку.")


async def call_gemini(user_text: str, history: Optional[Iterable[Dict[str, str]]] = None) -> str:
    """
    Генерирует ответ через официальный SDK google-genai с поддержкой v1beta, прокси и пула моделей.
    """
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

    return await _generate_with_fallback(
        contents,
        system_instruction=SYSTEM_PROMPT,
        temperature=0.7,
        max_output_tokens=320,
        timeout_sec=8.5,
        context_label="диалог",
    )


async def generate_lead_summary(history_text: str) -> str:
    """
    Генерирует структурированную карточку клиента на основе истории переписки для отдела продаж NEXUS.
    """
    summary_prompt = f"""
Ты — бизнес-аналитик. Сделай структурированную карточку клиента на основе переписки для отдела продаж NEXUS (без звездочек **):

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
    try:
        return await _generate_with_fallback(
            [types.Content(role="user", parts=[types.Part.from_text(text=summary_prompt)])],
            temperature=0.2,
            max_output_tokens=450,
            timeout_sec=10.0,
            context_label="саммари лида",
        )
    except Exception:
        # Резервный формат карточки, если все AI-модели временно недоступны
        return (
            "🔥 НОВЫЙ ЛИД NEXUS\n"
            f"• Данные и история:\n{history_text}\n"
            "• Срочность / готовность: Высокая"
        )


async def check_and_notify_lead(message: Message, bot: Bot, history: List[Dict[str, str]] | deque[Dict[str, str]], user_text: str):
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

    # Сразу фиксируем флаг до асинхронной генерации, чтобы избежать дублей при быстрых сообщениях
    leads_sent.add(chat_id)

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
        raw_card = await generate_lead_summary(full_history_text)
        summary_card = _md_to_telegram_html(raw_card)

        # Сохраняем в кэш последних лидов
        recent_leads.append({
            "time": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
            "chat_id": chat_id,
            "user_info": user_info,
            "card": summary_card,
        })

        # 2. Отправляем карточку администратору в Telegram
        target_admin_id = int(ADMIN_ID)
        logger.info(f"Отправка карточки лида администратору {target_admin_id}...")
        try:
            await _send_html_safe(bot, summary_card, chat_id=target_admin_id)
            logger.info(f"[Чат {chat_id}] Карточка лида успешно отправлена администратору [ID: {target_admin_id}].")
        except (TelegramBadRequest, TelegramForbiddenError) as err:
            logger.warning(
                f"Не удалось отправить карточку лида администратору ({err}). "
                "Администратор еще не нажал /start в боте!"
            )
        except Exception as e:
            logger.error(f"Не удалось отправить карточку ADMIN_ID {target_admin_id}: {e}")

    except Exception as e:
        leads_sent.discard(chat_id)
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
        "👑 <b>Панель управления администратора NEXUS</b>\n\n"
        f"• <b>ID администратора:</b> <code>{ADMIN_ID}</code>\n"
        f"• <b>Модель AI:</b> <code>{html.escape(MODELS_TO_TRY[0])}</code>\n"
        f"• <b>Прокси:</b> <code>{html.escape(GEMINI_PROXY_URL)}</code>\n"
        "• <b>Статус бота:</b> 🟢 Активен и принимает заявки\n\n"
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
        "📊 <b>Текущая статистика бота NEXUS</b>\n\n"
        f"• 👥 <b>Активных диалогов в памяти:</b> {total_dialogs}\n"
        f"• 💬 <b>Сообщений в текущем контексте:</b> {total_history_msgs}\n"
        f"• ✉️ <b>Всего обработано входящих сообщений:</b> {total_messages_processed}\n"
        f"• 🎯 <b>Зафиксировано и отправлено лидов:</b> {total_leads}\n"
        f"• 🤖 <b>Приоритетная модель AI:</b> <code>{html.escape(MODELS_TO_TRY[0])}</code>\n"
        f"• 🌐 <b>Прокси:</b> <code>{html.escape(GEMINI_PROXY_URL)}</code>"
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
    uname = html.escape(callback.from_user.username or "admin")
    test_card = (
        "🧪 <b>ТЕСТОВАЯ КАРТОЧКА ЛИДА NEXUS</b>\n"
        f"<i>(Проверка отправки в чат администратора: {test_time})</i>\n\n"
        "🔥 <b>НОВЫЙ ЛИД NEXUS</b>\n"
        "• Ниша бизнеса: Автоматизация автосалонов (Тестовый сценарий)\n"
        "• Задача / проект: Разработка Telegram-бота для записи на тест-драйв с интеграцией в CRM\n"
        "• Текущие инструменты (Excel, CRM и т.д.): Excel, Telegram\n"
        "• Согласованное время / дедлайн: Сегодня в 18:00\n"
        f"• Контакты (телефон / @username): @{uname} (ID: {callback.from_user.id})\n"
        "• Срочность / готовность: Высокая"
    )

    try:
        target_admin_id = int(ADMIN_ID)
        await bot.send_message(chat_id=target_admin_id, text=test_card)
        logger.info(f"Тестовая карточка лида успешно отправлена администратору {target_admin_id}.")
        await callback.message.answer("✅ Тестовая карточка лида успешно отправлена в этот чат!")
    except Exception as e:
        logger.error(f"Не удалось отправить тестовую карточку администратору: {e}")
        await callback.message.answer(f"❌ Не удалось отправить карточку ADMIN_ID {ADMIN_ID}: {html.escape(str(e))}")


@dp.callback_query(F.data == "admin_recent_leads")
async def callback_admin_recent_leads(callback: CallbackQuery):
    """Выводит последние 3–5 сохраненных карточек лидов из памяти."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен.", show_alert=True)
        return

    if not recent_leads:
        await callback.answer("В памяти пока нет лидов", show_alert=True)
        no_leads_text = (
            "📋 <b>Последние сохраненные лиды:</b>\n\n"
            "В памяти пока нет зафиксированных лидов.\n"
            "Как только клиент передаст контакты или согласует время связи, карточка появится здесь."
        )
        await callback.message.answer(no_leads_text)
        return

    await callback.answer()
    items = []
    for idx, entry in enumerate(reversed(recent_leads), 1):
        items.append(f"📌 <b>Лид #{idx}</b> ({entry['time']}):\n{entry['card']}")

    leads_list_text = "📋 <b>Последние сохраненные лиды (до 5 шт.):</b>\n\n" + "\n\n─────────────────\n\n".join(items)
    await _send_html_safe(callback.message, leads_list_text)


@dp.callback_query(F.data == "admin_check_gemini")
async def callback_admin_check_gemini(callback: CallbackQuery):
    """Проверяет живую связь с Gemini API и показывает диагностику."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещен.", show_alert=True)
        return

    await callback.answer("Проверяю Gemini API...")
    sdk_ver = html.escape(str(getattr(genai, "__version__", "unknown")))
    models_str = html.escape(", ".join(MODELS_TO_TRY))
    start_ts = datetime.now()
    try:
        test_reply = await call_gemini("Ответь одним словом: Работает")
        elapsed = (datetime.now() - start_ts).total_seconds()
        status_text = (
            "🔄 <b>Диагностика Gemini API — УСПЕШНО</b>\n\n"
            f"• <b>SDK:</b> <code>google-genai {sdk_ver}</code> (<code>v1beta</code>)\n"
            f"• <b>Время ответа:</b> {elapsed:.2f} сек\n"
            f"• <b>Ответ модели:</b> {_md_to_telegram_html(test_reply)}\n"
            f"• <b>Пул моделей:</b> <code>{models_str}</code>"
        )
    except Exception as e:
        err_msg = html.escape(f"{type(e).__name__}: {str(e)[:300]}")
        last_err = html.escape(str(last_gemini_error or "нет"))
        status_text = (
            "❌ <b>Диагностика Gemini API — ОШИБКА</b>\n\n"
            f"• <b>SDK:</b> <code>google-genai {sdk_ver}</code> (<code>v1beta</code>)\n"
            f"• <b>Ошибка:</b> <code>{err_msg}</code>\n"
            f"• <b>Последняя зафиксированная ошибка:</b> <code>{last_err}</code>"
        )
    await _send_html_safe(callback.message, status_text)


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
        "🔄 <b>Память бота успешно очищена!</b>\n\n"
        f"• Сброшено диалогов: {cleared_dialogs}\n"
        f"• Сброшено флагов лидов: {cleared_leads}\n"
        "• Очищен кэш последних лидов\n\n"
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

    welcome_text_html = (
        "👋 Здравствуйте! Добро пожаловать в <b>NEXUS</b>.\n\n"
        "Мы автоматизируем бизнес-процессы и помогаем не терять ни одного клиента:\n"
        "• 🤖 <b>Умные Telegram-боты</b> — автоворонки, AI-ассистенты, каталоги и Mini Apps.\n"
        "• 🌐 <b>Сайты и веб-сервисы</b> — лендинги, личные кабинеты и интеграции по API.\n"
        "• ⚙️ <b>Внедрение CRM</b> — настройка amoCRM / Битрикс24 и сквозная аналитика.\n\n"
        "Снимаем с команды до 3–4 часов рутины в день и выстраиваем прозрачный учёт заявок.\n\n"
        "Подскажите, чем занимается ваш бизнес и какую задачу хотите решить в первую очередь?"
    )

    welcome_text_plain = re.sub(r"</?b>", "", welcome_text_html)
    history.append({"role": "model", "content": welcome_text_plain})
    await message.answer(welcome_text_html)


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
    asyncio.create_task(check_and_notify_lead(message, bot, list(history), contact_text))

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

    # Не задерживаем ответ клиенту генерацией карточки — запускаем проверку лида в фоне
    history_snapshot = list(history)
    asyncio.create_task(check_and_notify_lead(message, bot, history_snapshot, user_text))

    # Отображаем статус 'печатает...' в чате
    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception as e:
        logger.debug(f"Не удалось отправить статус typing: {e}")

    # Генерация ответа через Gemini
    try:
        raw_reply = await call_gemini(user_text, history)
        clean_reply = _strip_markdown_noise(raw_reply)
        formatted_reply = _md_to_telegram_html(raw_reply)

        # Сохраняем чистый текст в историю диалога
        history.append({"role": "user", "content": user_text})
        history.append({"role": "model", "content": clean_reply})

        await _send_html_safe(message, formatted_reply)
        logger.info(f"[Чат {chat_id}] Ответ отправлен успешно.")

    except Exception as e:
        logger.error(f"[Чат {chat_id}] Ошибка Gemini API ({type(e).__name__}): {e}")
        fallback_text = (
            "Здравствуйте! Зафиксировал ваше обращение в NEXUS. "
            "Сейчас как раз разбираем проекты — подскажите в двух словах, "
            "какую задачу или процесс вам сейчас важнее всего автоматизировать?"
        )
        await message.answer(text=fallback_text)


async def main():
    """Точка входа запуска бота."""
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        logger.error("Запуск невозможен: укажите корректный BOT_TOKEN в файле .env!")
        return

    if not GEMINI_API_KEY or GEMINI_API_KEY == "YOUR_GEMINI_API_KEY_HERE":
        logger.error("Запуск невозможен: укажите корректный GEMINI_API_KEY в файле .env!")
        return

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    sdk_ver = getattr(genai, "__version__", "unknown")
    logger.info(
        f"Запуск Telegram-бота продажника NEXUS (SDK: {sdk_ver}, API: v1beta, "
        f"модели: {MODELS_TO_TRY}, администратор: ID {ADMIN_ID})..."
    )

    # Сбрасываем накопившиеся апдейты и запускаем polling
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")
