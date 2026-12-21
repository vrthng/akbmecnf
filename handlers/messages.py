"""
Обработчики текстовых сообщений.
"""
from aiogram import types
from aiogram.types import InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from handlers.search import remember_query
from utils.logger import logger


def build_mode_keyboard() -> InlineKeyboardBuilder:
    """
    Создает инлайн-клавиатуру выбора режима поиска.
    
    Returns:
        InlineKeyboardBuilder: Клавиатура с кнопками «Поиск по книге» и «Поиск по автору»
    """
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(text="📖 Поиск по книге", callback_data="mode_book"))
    keyboard.add(InlineKeyboardButton(text="👤 Поиск по автору", callback_data="mode_author"))
    keyboard.adjust(2)
    return keyboard


async def handle_text_message(message: types.Message, opds=None, cache_service=None):
    """
    Обработчик текстовых сообщений для поиска книг.
    
    Алгоритм:
        1. Извлекает текст сообщения и удаляет пробелы
        2. Проверяет длину запроса (минимум 2 символа)
        3. Если запрос слишком короткий, отправляет предупреждение
        4. Если запрос валиден, запоминает его и предлагает выбрать режим поиска
           (по книге или по автору). Сам поиск запускается в callback-обработчике
    
    Args:
        message: Объект сообщения от пользователя
        opds: Клиент OPDS (не используется здесь, оставлен для совместимости)
        cache_service: Сервис кэширования (не используется здесь, оставлен для совместимости)
    """
    query = ' '.join((message.text or '').split())

    if len(query) < 2:
        logger.debug(f"Текстовое сообщение слишком короткое от пользователя {message.from_user.id}: '{query}'")
        await message.answer(
            "❌ Запрос слишком короткий. Введите минимум 2 символа.\n\n"
            "💡 Используйте /help для получения справки."
        )
        return

    logger.info(f"Текстовый запрос от пользователя {message.from_user.id}: '{query}'")
    remember_query(message.from_user.id, query)

    await message.answer(
        f"🔎 Запрос: «{query}»\n\nЧто искать?",
        reply_markup=build_mode_keyboard().as_markup()
    )
