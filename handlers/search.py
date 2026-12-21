"""
Логика поиска книг.
"""
from typing import List, Dict
from aiogram import types
import config
from keyboards.builders import build_results_keyboard
from opds_client import FlibustaOPDS
from services.cache import CacheService
from utils.logger import logger

# Префикс ключа кэша для результатов поиска по автору.
# Ключ попадает в callback_data кнопок пагинации, поэтому он короткий.
AUTHOR_PREFIX = "a:"

# Запросы, ожидающие выбора режима поиска: user_id -> текст запроса
pending_queries: Dict[int, str] = {}
MAX_PENDING_QUERIES = 1000


def remember_query(user_id: int, query: str):
    """
    Запоминает запрос пользователя до выбора режима поиска (книга / автор).
    
    Алгоритм:
        1. Удаляет прежний запрос пользователя, если он был
        2. Сохраняет новый запрос
        3. Если запросов в памяти слишком много, удаляет самые старые
    
    Args:
        user_id: ID пользователя
        query: Текст запроса
    """
    pending_queries.pop(user_id, None)
    pending_queries[user_id] = query
    while len(pending_queries) > MAX_PENDING_QUERIES:
        pending_queries.pop(next(iter(pending_queries)))


def build_results_text(results: List[Dict], current_page: int, total_pages: int, start_idx: int, end_idx: int,
                       opds: FlibustaOPDS) -> str:
    """
    Формирует текстовое представление результатов поиска для отправки пользователю.
    
    Алгоритм:
        1. Формирует заголовок с общим количеством найденных книг и номером страницы
        2. Итерируется по книгам в диапазоне текущей страницы
        3. Для каждой книги добавляет номер, название, авторов и доступные форматы
        4. Добавляет инструкцию для выбора книги
    
    Args:
        results: Полный список найденных книг
        current_page: Номер текущей страницы (начиная с 0)
        total_pages: Общее количество страниц
        start_idx: Индекс начала текущей страницы
        end_idx: Индекс конца текущей страницы
        opds: Клиент OPDS для получения доступных форматов
        
    Returns:
        str: Отформатированный текст с результатами поиска
    """
    text = f"📚 Найдено книг: {len(results)}\n"
    text += f"📄 Страница {current_page + 1} из {total_pages}\n\n"

    for i, book in enumerate(results[start_idx:end_idx], start_idx + 1):
        authors = ', '.join(book.get('authors', [])) or 'Неизвестный автор'
        title = book.get('title', 'Без названия')

        text += f"{i}. **{title}**\n"
        if authors:
            text += f"   👤 {authors}\n"

        formats = opds.get_available_formats(book)
        if formats:
            text += f"   📄 {', '.join([f.upper() for f in formats])}\n"

        text += "\n"

    text += "\n💡 Выберите книгу из списка для загрузки:"
    return text


async def search_books(
        message: types.Message,
        query: str,
        page: int = 0,
        opds: FlibustaOPDS = None,
        cache_service: CacheService = None,
        mode: str = "book",
        user_id: int = None
):
    """
    Выполняет поиск книг через OPDS API и отображает результаты пользователю.
    
    Алгоритм:
        1. Проверяет валидность запроса (минимум 2 символа)
        2. Инициализирует opds и cache_service, если не переданы
        3. Определяет user_id (если не передан, берёт из сообщения)
        4. Нормализует запрос (удаляет лишние пробелы)
        5. Отправляет сообщение о загрузке (только для первой страницы)
        6. Выполняет поиск: по названию (mode="book") или по автору (mode="author")
        7. Если результаты не найдены, отправляет сообщение об ошибке
        8. Сохраняет результаты в кэш (для автора ключ с префиксом AUTHOR_PREFIX)
        9. Вычисляет параметры пагинации
        10. Формирует текст и клавиатуру с результатами
        11. Обновляет или отправляет сообщение с результатами
    
    Args:
        message: Объект сообщения (из него отправляются ответы)
        query: Поисковый запрос
        page: Номер страницы результатов (по умолчанию 0)
        opds: Клиент OPDS для работы с Flibusta (опционально)
        cache_service: Сервис кэширования результатов (опционально)
        mode: Режим поиска: "book" (по названию) или "author" (по автору)
        user_id: ID пользователя. Нужен, когда message отправлено ботом
                 (например, при вызове из callback), иначе берётся из message
    """
    if not query or len(query) < 2:
        logger.debug(f"Запрос слишком короткий: '{query}'")
        await message.answer("❌ Запрос слишком короткий. Введите минимум 2 символа.")
        return

    if opds is None:
        opds = FlibustaOPDS()
    if cache_service is None:
        cache_service = CacheService()

    if user_id is None:
        user_id = message.from_user.id

    is_author = (mode == "author")
    query = ' '.join(query.split()).strip()
    cache_key = f"{AUTHOR_PREFIX}{query}" if is_author else query

    logger.info(f"Начало поиска: пользователь={user_id}, режим={mode}, запрос='{query}', страница={page}")

    if page == 0:
        loading_text = "🔍 Ищу автора и его книги..." if is_author else "🔍 Ищу книги по названию..."
        loading_msg = await message.answer(loading_text)
    else:
        loading_msg = None

    try:
        if is_author:
            results = await opds.search_authors_books(query, limit=config.MAX_SEARCH_RESULTS)
        else:
            results = await opds.search_books(query, limit=config.MAX_SEARCH_RESULTS)

        if not results:
            logger.info(f"Книги не найдены для запроса '{query}' (режим {mode}) от пользователя {user_id}")
            if loading_msg:
                if is_author:
                    await loading_msg.edit_text(
                        f"❌ Автор по запросу \"{query}\" не найден или у него нет книг.\n\n"
                        "💡 Попробуйте:\n"
                        "• Ввести только фамилию\n"
                        "• Проверить правописание\n"
                        "• Выбрать «Поиск по книге», если это название"
                    )
                else:
                    await loading_msg.edit_text(
                        f"❌ Книги по запросу \"{query}\" не найдены.\n\n"
                        "💡 Попробуйте:\n"
                        "• Использовать другое название\n"
                        "• Упростить запрос\n"
                        "• Проверить правописание\n"
                        "• Выбрать «Поиск по автору», если это имя автора"
                    )
            return

        logger.info(f"Найдено {len(results)} книг по запросу '{query}' (режим {mode}) для пользователя {user_id}")

        cache_service.set_search_results(user_id, cache_key, results)

        results_per_page = config.RESULTS_PER_PAGE
        total_pages = (len(results) + results_per_page - 1) // results_per_page
        current_page = min(page, total_pages - 1)
        start_idx = current_page * results_per_page
        end_idx = min(start_idx + results_per_page, len(results))

        logger.debug(f"Пагинация: страница {current_page + 1}/{total_pages}, результаты {start_idx}-{end_idx}")

        text = build_results_text(results, current_page, total_pages, start_idx, end_idx, opds)
        keyboard = build_results_keyboard(
            results, current_page, total_pages, start_idx, end_idx,
            user_id, cache_key, opds, cache_service.books_info_cache
        )

        if loading_msg:
            await loading_msg.edit_text(
                text,
                reply_markup=keyboard.as_markup(),
                parse_mode="HTML"
            )
        else:
            await message.edit_text(
                text,
                reply_markup=keyboard.as_markup(),
                parse_mode="HTML"
            )

        logger.info(f"Результаты поиска успешно отправлены пользователю {user_id}")

    except Exception as e:
        logger.error(f"Ошибка при поиске книг для запроса '{query}': {e}", exc_info=True)
        if loading_msg:
            await loading_msg.edit_text(
                f"❌ Произошла ошибка при поиске: {str(e)}\n\n"
                "Попробуйте позже или измените запрос."
            )
