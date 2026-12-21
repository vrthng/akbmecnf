"""
Логика поиска книг и авторов.
"""
import html
from typing import List, Dict
from aiogram import types
from aiogram.types import InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
import config
from keyboards.builders import build_results_keyboard
from opds_client import FlibustaOPDS
from services.cache import CacheService
from utils.logger import logger

# Префикс ключа кэша для результатов по автору (ключ попадает в callback_data кнопок пагинации,
# поэтому он короткий: "a:<id автора>")
AUTHOR_PREFIX = "a:"
AUTHORS_PER_PAGE = 8
MAX_PENDING = 1000

# Запросы, ожидающие выбора режима поиска: user_id -> текст запроса
pending_queries: Dict[int, str] = {}
# Списки найденных авторов для пользователя: user_id -> {'query': str, 'authors': [ {id, name, count} ]}
pending_authors: Dict[int, Dict] = {}
# Имена авторов для заголовков: id автора -> имя
author_names: Dict[str, str] = {}


def _trim(storage: dict):
    """
    Ограничивает размер словаря в памяти, удаляя самые старые записи.
    
    Args:
        storage: Словарь, который нужно ограничить
    """
    while len(storage) > MAX_PENDING:
        storage.pop(next(iter(storage)))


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
    _trim(pending_queries)


def header_for_key(cache_key: str) -> str:
    """
    Возвращает заголовок для результатов по ключу кэша: для книг автора — «👤 Автор: имя».
    
    Args:
        cache_key: Ключ кэша результатов (для автора начинается с AUTHOR_PREFIX)
        
    Returns:
        str: Заголовок или пустая строка
    """
    if cache_key.startswith(AUTHOR_PREFIX):
        name = author_names.get(cache_key[len(AUTHOR_PREFIX):])
        if name:
            return f"👤 Автор: {html.escape(name)}\n"
    return ""


def build_results_text(results: List[Dict], current_page: int, total_pages: int, start_idx: int, end_idx: int,
                       opds: FlibustaOPDS, header: str = "") -> str:
    """
    Формирует текстовое представление результатов поиска для отправки пользователю.
    
    Алгоритм:
        1. Добавляет заголовок (например, имя автора), если он есть
        2. Формирует строку с общим количеством найденных книг и номером страницы
        3. Итерируется по книгам в диапазоне текущей страницы
        4. Для каждой книги добавляет номер, название, авторов и доступные форматы
        5. Добавляет инструкцию для выбора книги
    
    Args:
        results: Полный список найденных книг
        current_page: Номер текущей страницы (начиная с 0)
        total_pages: Общее количество страниц
        start_idx: Индекс начала текущей страницы
        end_idx: Индекс конца текущей страницы
        opds: Клиент OPDS для получения доступных форматов
        header: Заголовок, который показывается над результатами
        
    Returns:
        str: Отформатированный текст с результатами поиска
    """
    text = header
    text += f"📚 Найдено книг: {len(results)}\n"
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
    Выполняет поиск книг ПО НАЗВАНИЮ через OPDS API и отображает результаты пользователю.
    Если mode="author", передаёт управление поиску авторов.
    
    Алгоритм:
        1. При mode="author" запускает search_authors_list
        2. Проверяет валидность запроса (минимум 2 символа)
        3. Инициализирует opds и cache_service, если не переданы
        4. Определяет user_id (если не передан, берёт из сообщения)
        5. Нормализует запрос (удаляет лишние пробелы)
        6. Отправляет сообщение о загрузке (только для первой страницы)
        7. Выполняет поиск по названию
        8. Если результаты не найдены, отправляет сообщение об ошибке
        9. Сохраняет результаты в кэш
        10. Вычисляет параметры пагинации, формирует текст и клавиатуру
        11. Обновляет или отправляет сообщение с результатами
    
    Args:
        message: Объект сообщения (из него отправляются ответы)
        query: Поисковый запрос
        page: Номер страницы результатов (по умолчанию 0)
        opds: Клиент OPDS для работы с Flibusta (опционально)
        cache_service: Сервис кэширования результатов (опционально)
        mode: "book" (по названию) или "author" (по автору)
        user_id: ID пользователя. Нужен, когда message отправлено ботом, иначе берётся из message
    """
    if opds is None:
        opds = FlibustaOPDS()
    if user_id is None:
        user_id = message.from_user.id

    if mode == "author":
        await search_authors_list(message, query, opds, user_id)
        return

    if not query or len(query) < 2:
        logger.debug(f"Запрос слишком короткий: '{query}'")
        await message.answer("❌ Запрос слишком короткий. Введите минимум 2 символа.")
        return

    if cache_service is None:
        cache_service = CacheService()

    query = ' '.join(query.split()).strip()

    logger.info(f"Начало поиска по названию: пользователь={user_id}, запрос='{query}', страница={page}")

    if page == 0:
        loading_msg = await message.answer("🔍 Ищу книги по названию...")
    else:
        loading_msg = None

    try:
        results = await opds.search_books(query, limit=config.MAX_SEARCH_RESULTS)

        if not results:
            logger.info(f"Книги не найдены для запроса '{query}' от пользователя {user_id}")
            if loading_msg:
                await loading_msg.edit_text(
                    f"❌ Книги по запросу \"{query}\" не найдены.\n\n"
                    "💡 Попробуйте:\n"
                    "• Использовать другое название\n"
                    "• Упростить запрос\n"
                    "• Проверить правописание\n"
                    "• Выбрать «Поиск по автору», если это имя автора"
                )
            return

        logger.info(f"Найдено {len(results)} книг по запросу '{query}' для пользователя {user_id}")

        cache_service.set_search_results(user_id, query, results)

        results_per_page = config.RESULTS_PER_PAGE
        total_pages = (len(results) + results_per_page - 1) // results_per_page
        current_page = min(page, total_pages - 1)
        start_idx = current_page * results_per_page
        end_idx = min(start_idx + results_per_page, len(results))

        text = build_results_text(results, current_page, total_pages, start_idx, end_idx, opds)
        keyboard = build_results_keyboard(
            results, current_page, total_pages, start_idx, end_idx,
            user_id, query, opds, cache_service.books_info_cache
        )

        if loading_msg:
            await loading_msg.edit_text(text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
        else:
            await message.edit_text(text, reply_markup=keyboard.as_markup(), parse_mode="HTML")

        logger.info(f"Результаты поиска успешно отправлены пользователю {user_id}")

    except Exception as e:
        logger.error(f"Ошибка при поиске книг для запроса '{query}': {e}", exc_info=True)
        if loading_msg:
            await loading_msg.edit_text(
                f"❌ Произошла ошибка при поиске: {str(e)}\n\n"
                "Попробуйте позже или измените запрос."
            )


# ----------------------------------------------------------------------
# Поиск по автору: список авторов -> выбор -> книги автора
# ----------------------------------------------------------------------

def build_authors_keyboard(authors: List[Dict], page: int, total_pages: int) -> InlineKeyboardBuilder:
    """
    Создает клавиатуру со списком найденных авторов (по одному в ряд) и кнопками навигации.
    
    Args:
        authors: Полный список авторов {'id', 'name', 'count'}
        page: Номер текущей страницы списка (с 0)
        total_pages: Общее число страниц списка
        
    Returns:
        InlineKeyboardBuilder: Клавиатура выбора автора
    """
    keyboard = InlineKeyboardBuilder()
    start = page * AUTHORS_PER_PAGE
    for author in authors[start:start + AUTHORS_PER_PAGE]:
        label = author['name'][:40]
        if author.get('count'):
            label += f" — {author['count']} кн."
        keyboard.add(InlineKeyboardButton(text=label, callback_data=f"author_{author['id']}"))
    keyboard.adjust(1)

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"authpage_{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"authpage_{page + 1}"))
    if nav_row:
        keyboard.row(*nav_row)
    return keyboard


async def search_authors_list(
        message: types.Message,
        query: str,
        opds: FlibustaOPDS = None,
        user_id: int = None
):
    """
    Ищет авторов по запросу и показывает их списком кнопок.
    
    Алгоритм:
        1. Проверяет длину запроса и инициализирует opds и user_id
        2. Отправляет сообщение «Ищу авторов...»
        3. Ищет авторов через opds.search_authors
        4. Если авторов нет, сообщает об этом
        5. Сохраняет список авторов для пользователя и показывает первую страницу списка
    
    Args:
        message: Сообщение, из которого отправляются ответы
        query: Запрос (имя и/или фамилия автора)
        opds: Клиент OPDS
        user_id: ID пользователя (по умолчанию из message)
    """
    if opds is None:
        opds = FlibustaOPDS()
    if user_id is None:
        user_id = message.from_user.id

    query = ' '.join((query or '').split())
    if len(query) < 2:
        await message.answer("❌ Запрос слишком короткий. Введите минимум 2 символа.")
        return

    logger.info(f"Поиск авторов: пользователь={user_id}, запрос='{query}'")
    loading_msg = await message.answer("🔍 Ищу авторов...")

    try:
        authors = await opds.search_authors(query)
    except Exception as e:
        logger.error(f"Ошибка поиска авторов для '{query}': {e}", exc_info=True)
        await loading_msg.edit_text(f"❌ Произошла ошибка при поиске: {str(e)}\n\nПопробуйте позже.")
        return

    if not authors:
        await loading_msg.edit_text(
            f"❌ Авторы по запросу \"{query}\" не найдены.\n\n"
            "💡 Попробуйте:\n"
            "• Ввести только фамилию\n"
            "• Проверить правописание\n"
            "• Выбрать «Поиск по книге», если это название"
        )
        return

    pending_authors.pop(user_id, None)
    pending_authors[user_id] = {'query': query, 'authors': authors}
    _trim(pending_authors)

    await show_authors_page(loading_msg, user_id, 0)


async def show_authors_page(target: types.Message, user_id: int, page: int) -> bool:
    """
    Показывает страницу списка найденных авторов, редактируя сообщение target.
    
    Алгоритм:
        1. Берёт сохранённый список авторов пользователя (если его нет — возвращает False)
        2. Считает страницы и ограничивает номер страницы
        3. Формирует текст и клавиатуру и редактирует сообщение
    
    Args:
        target: Сообщение, которое нужно отредактировать
        user_id: ID пользователя
        page: Номер страницы списка (с 0)
        
    Returns:
        bool: False, если список авторов в памяти не найден (например, бот перезапускался)
    """
    data = pending_authors.get(user_id)
    if not data:
        return False

    authors = data['authors']
    total_pages = max(1, (len(authors) + AUTHORS_PER_PAGE - 1) // AUTHORS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    text = (
        f"👤 Найдено авторов: {len(authors)}\n"
        f"🔎 Запрос: «{html.escape(data['query'])}»\n"
        f"📄 Страница {page + 1} из {total_pages}\n\n"
        "💡 Выберите автора, чтобы увидеть его книги:"
    )
    keyboard = build_authors_keyboard(authors, page, total_pages)

    try:
        await target.edit_text(text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    except Exception as e:
        logger.debug(f"Не удалось обновить список авторов: {e}")
    return True


async def show_author_books(
        target: types.Message,
        author_id: str,
        user_id: int,
        opds: FlibustaOPDS,
        cache_service: CacheService,
        page: int = 0
):
    """
    Загружает книги выбранного автора и показывает их с пагинацией (редактируя сообщение target).
    
    Алгоритм:
        1. Находит имя и число книг автора в списке, который видел пользователь
        2. Если книги автора уже в кэше, использует их
        3. Иначе показывает «Загружаю…» и грузит все книги автора через opds.get_author_books
        4. Сохраняет результаты в кэш под ключом «a:<id автора>»
        5. Формирует текст (с заголовком «Автор: …») и клавиатуру, редактирует сообщение
    
    Args:
        target: Сообщение, которое нужно отредактировать (обычно список авторов)
        author_id: ID автора на Flibusta
        user_id: ID пользователя
        opds: Клиент OPDS
        cache_service: Сервис кэширования
        page: Номер страницы результатов (по умолчанию 0)
    """
    cache_key = f"{AUTHOR_PREFIX}{author_id}"

    info = None
    data = pending_authors.get(user_id)
    if data:
        info = next((a for a in data['authors'] if a['id'] == author_id), None)
    if info:
        author_names[author_id] = info['name']
    name = author_names.get(author_id, f"ID {author_id}")
    count = info['count'] if info else 0

    try:
        results = cache_service.get_search_results(user_id, cache_key)

        if not results:
            try:
                await target.edit_text(
                    f"⏳ Загружаю книги автора «{html.escape(name)}»...", parse_mode="HTML"
                )
            except Exception as e:
                logger.debug(f"Не удалось показать сообщение о загрузке: {e}")

            results = await opds.get_author_books(
                author_id, total_hint=count,
                limit=getattr(config, 'MAX_AUTHOR_BOOKS', 400)
            )

            if not results:
                await target.edit_text(
                    f"❌ Не удалось получить книги автора «{html.escape(name)}».\n\n"
                    "Попробуйте позже или выберите другого автора.",
                    parse_mode="HTML"
                )
                return

            cache_service.set_search_results(user_id, cache_key, results)

        logger.info(f"Книги автора {author_id} ('{name}'): {len(results)}, пользователь {user_id}")

        results_per_page = config.RESULTS_PER_PAGE
        total_pages = (len(results) + results_per_page - 1) // results_per_page
        current_page = max(0, min(page, total_pages - 1))
        start_idx = current_page * results_per_page
        end_idx = min(start_idx + results_per_page, len(results))

        text = build_results_text(
            results, current_page, total_pages, start_idx, end_idx, opds,
            header=header_for_key(cache_key)
        )
        keyboard = build_results_keyboard(
            results, current_page, total_pages, start_idx, end_idx,
            user_id, cache_key, opds, cache_service.books_info_cache
        )
        await target.edit_text(text, reply_markup=keyboard.as_markup(), parse_mode="HTML")

    except Exception as e:
        logger.error(f"Ошибка при показе книг автора {author_id}: {e}", exc_info=True)
        try:
            await target.edit_text(f"❌ Произошла ошибка: {str(e)}\n\nПопробуйте позже.")
        except Exception:
            pass
