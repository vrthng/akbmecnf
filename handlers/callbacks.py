"""
Обработчики callback-запросов.
"""
import asyncio
import base64
import json
import os
import re
import shutil
import tempfile

import aiohttp
from aiogram import types
from aiogram.types import FSInputFile, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
from handlers.search import (
    search_books, search_authors_list, show_authors_page, show_author_books,
    build_results_text, header_for_key, pending_queries, AUTHOR_PREFIX
)
from keyboards.builders import build_book_formats_keyboard, build_results_keyboard
from opds_client import FlibustaOPDS
from services.cache import CacheService
from services.cover import fetch_cover, unwrap_epub, epub_has_cover, add_cover_to_epub
from services.download import DownloadService
from utils.logger import logger


def extract_book_id_from_callback(callback_data: str) -> str:
    """
    Извлекает ID книги из данных callback-запроса.
    
    Алгоритм:
        1. Разбивает строку callback_data по символу "_"
        2. Пытается декодировать base64 и распарсить JSON
        3. Если успешно, извлекает ID из JSON
        4. Если не удалось, возвращает вторую часть разбитой строки
    
    Args:
        callback_data: Строка данных из callback-запроса
        
    Returns:
        str: ID книги или None, если не удалось извлечь
    """
    parts = callback_data.split("_", 2)
    if len(parts) < 2:
        return None

    book_id_or_data = parts[1]

    try:
        book_data_json = base64.b64decode(book_id_or_data.encode('ascii')).decode('utf-8')
        book_data = json.loads(book_data_json)
        return book_data.get('id')
    except:
        return book_id_or_data


def build_epub_keyboard(book_id: str):
    """
    Создает клавиатуру с кнопкой «Добавить обложку» под загруженным EPUB.
    
    Алгоритм:
        1. Создает кнопку с callback_data addcover_<book_id>
        2. Возвращает готовую разметку для сообщения
    
    Args:
        book_id: ID книги на Flibusta
        
    Returns:
        InlineKeyboardMarkup: Разметка с одной кнопкой
    """
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(text="🖼 Добавить обложку", callback_data=f"addcover_{book_id}"))
    return keyboard.as_markup()


def safe_filename(title: str) -> str:
    """
    Делает безопасное имя файла из названия книги.
    
    Args:
        title: Название книги
        
    Returns:
        str: Имя файла без запрещённых символов
    """
    name = re.sub(r'[\\/:*?"<>|\r\n]+', '_', title or '').strip()[:80]
    return name or "book"


async def download_to_file(session: aiohttp.ClientSession, url: str, path: str) -> bool:
    """
    Скачивает файл по URL на диск с ограничением размера.
    
    Алгоритм:
        1. Выполняет GET запрос
        2. Пишет данные на диск частями
        3. Прерывает загрузку, если размер превышает MAX_FILE_SIZE
    
    Args:
        session: HTTP сессия
        url: Адрес файла
        path: Куда сохранить
        
    Returns:
        bool: True, если файл скачан
    """
    max_size = getattr(config, 'MAX_FILE_SIZE', 50 * 1024 * 1024)
    try:
        async with session.get(url, allow_redirects=True) as resp:
            if resp.status != 200:
                logger.warning(f"Скачивание {url}: статус {resp.status}")
                return False
            size = 0
            with open(path, "wb") as f:
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > max_size:
                        logger.warning(f"Файл {url} больше лимита {max_size} байт")
                        return False
                    f.write(chunk)
        return True
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.error(f"Ошибка скачивания {url}: {e!r}")
        return False


async def process_mode_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик выбора режима поиска («Поиск по книге» / «Поиск по автору»).
    
    Алгоритм:
        1. Отвечает на callback-запрос
        2. Определяет режим по данным callback (mode_book / mode_author)
        3. Достаёт запомненный запрос пользователя
        4. Если запрос не найден (например, бот перезапускался), просит отправить его заново
        5. Удаляет сообщение с кнопками выбора
        6. Запускает поиск книг по названию или поиск авторов (список для выбора)
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS для работы с Flibusta
        cache_service: Сервис кэширования результатов
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    user_id = callback.from_user.id
    mode = "author" if callback.data == "mode_author" else "book"
    query = pending_queries.get(user_id)

    logger.info(f"Выбран режим поиска '{mode}' пользователем {user_id}, запрос='{query}'")

    if not query:
        try:
            await callback.message.edit_text(
                "⚠️ Запрос устарел. Отправьте название книги или имя автора заново."
            )
        except Exception as e:
            logger.debug(f"Ошибка при обновлении сообщения: {e}")
        return

    try:
        await callback.message.delete()
    except Exception as e:
        logger.debug(f"Не удалось удалить сообщение выбора режима: {e}")

    if mode == "author":
        await search_authors_list(callback.message, query, opds, user_id)
    else:
        await search_books(
            callback.message, query,
            opds=opds, cache_service=cache_service,
            mode="book", user_id=user_id
        )


async def process_authpage_callback(callback: types.CallbackQuery):
    """
    Обработчик навигации по списку найденных авторов (кнопки ◀️ / ▶️).
    
    Алгоритм:
        1. Отвечает на callback-запрос
        2. Извлекает номер страницы из данных (authpage_<n>)
        3. Показывает эту страницу списка авторов
        4. Если список в памяти не найден, просит повторить поиск
    
    Args:
        callback: Объект callback-запроса от пользователя
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    try:
        page = int(callback.data.split("_", 1)[1])
    except (IndexError, ValueError):
        logger.warning(f"Неверный формат callback данных: {callback.data}")
        return

    ok = await show_authors_page(callback.message, callback.from_user.id, page)
    if not ok:
        try:
            await callback.message.edit_text(
                "⚠️ Список авторов устарел. Отправьте имя автора заново."
            )
        except Exception as e:
            logger.debug(f"Ошибка при обновлении сообщения: {e}")


async def process_author_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик выбора автора из списка: загружает и показывает книги автора.
    
    Алгоритм:
        1. Отвечает на callback-запрос
        2. Извлекает ID автора из данных (author_<id>)
        3. Загружает все книги автора и показывает их с пагинацией
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS для работы с Flibusta
        cache_service: Сервис кэширования результатов
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    parts = callback.data.split("_", 1)
    if len(parts) < 2 or not parts[1].isdigit():
        logger.warning(f"Неверный формат callback данных: {callback.data}")
        return

    author_id = parts[1]
    logger.info(f"Выбран автор {author_id} пользователем {callback.from_user.id}")
    await show_author_books(callback.message, author_id, callback.from_user.id, opds, cache_service)


async def process_page_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик callback-запроса для пагинации результатов поиска.
    
    Алгоритм:
        1. Отвечает на callback-запрос
        2. Извлекает user_id, ключ запроса и номер страницы из данных
           (ключ с префиксом AUTHOR_PREFIX означает книги автора)
        3. Получает закэшированные результаты поиска
        4. Если результаты есть, формирует текст (с заголовком автора) и клавиатуру нужной страницы
        5. Обновляет сообщение с новыми результатами
        6. Если результатов нет, выполняет новый поиск (для автора — повторно загружает его книги)
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS для работы с Flibusta
        cache_service: Сервис кэширования результатов
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    parts = callback.data.split("_", 2)
    if len(parts) >= 3:
        user_id = int(parts[1])
        query_page = parts[2]
        last_underscore = query_page.rfind("_")
        if last_underscore > 0:
            query = query_page[:last_underscore]  # ключ кэша (для автора с префиксом)
            page = int(query_page[last_underscore + 1:])

            logger.debug(f"Обработка пагинации: пользователь {user_id}, ключ '{query}', страница {page}")

            results = cache_service.get_search_results(user_id, query)
            if results:
                results_per_page = config.RESULTS_PER_PAGE
                total_pages = (len(results) + results_per_page - 1) // results_per_page
                current_page = min(page, total_pages - 1)
                start_idx = current_page * results_per_page
                end_idx = min(start_idx + results_per_page, len(results))

                text = build_results_text(
                    results, current_page, total_pages, start_idx, end_idx, opds,
                    header=header_for_key(query)
                )
                keyboard = build_results_keyboard(
                    results, current_page, total_pages, start_idx, end_idx,
                    user_id, query, opds, cache_service.books_info_cache
                )

                await callback.message.edit_text(
                    text,
                    reply_markup=keyboard.as_markup(),
                    parse_mode="HTML"
                )
            else:
                logger.info(f"Кэш пуст для пользователя {user_id}, ключ '{query}', выполняется новый поиск")

                if query.startswith(AUTHOR_PREFIX):
                    author_id = query[len(AUTHOR_PREFIX):]
                    await show_author_books(
                        callback.message, author_id, user_id, opds, cache_service, page=0
                    )
                else:
                    await callback.message.edit_text("⏳ Обновляю результаты поиска...")
                    await search_books(
                        callback.message, query, page=0,
                        opds=opds, cache_service=cache_service,
                        mode="book", user_id=user_id
                    )


async def process_book_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик callback-запроса для выбора книги из результатов поиска.
    
    Алгоритм:
        1. Отвечает на callback-запрос с уведомлением о загрузке
        2. Извлекает ID книги из данных callback
        3. Ищет информацию о книге в кэше
        4. Если не найдено, запрашивает через OPDS API
        5. Сохраняет информацию о книге в кэш
        6. Получает доступные форматы для скачивания
        7. Формирует текст с информацией о книге
        8. Создает клавиатуру с форматами и ссылками
        9. Отправляет сообщение с обложкой (если есть) или без неё
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS для работы с Flibusta
        cache_service: Сервис кэширования результатов
    """
    try:
        await callback.answer("Загрузка информации о книге...")
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    try:
        callback_data_parts = callback.data.split("_", 1)
        if len(callback_data_parts) < 2:
            logger.warning(f"Неверный формат callback данных: {callback.data}")
            await callback.message.answer("❌ Неверный формат запроса.")
            return

        book_id = callback_data_parts[1]
        logger.info(f"Обработка запроса информации о книге: ID={book_id}, пользователь={callback.from_user.id}")

        # Ищем книгу в кэше
        book_info = cache_service.find_book_in_cache(book_id, opds)
        if not book_info:
            logger.debug(f"Книга {book_id} не найдена в кэше, запрос через OPDS API")
            book_info = await opds.get_book_info(book_id)
        else:
            logger.debug(f"Книга {book_id} найдена в кэше")

        if not book_info:
            logger.warning(f"Книга {book_id} не найдена для пользователя {callback.from_user.id}")
            await callback.message.answer("❌ Книга не найдена.")
            return

        if not book_info.get('book_id'):
            book_info['book_id'] = book_id

        title = book_info.get('title')
        if title and title not in ['Новинки', 'По авторам', 'По сериям', 'По жанрам', 'Моя полка', 'None', None]:
            cache_service.set_book_info(book_id, title, book_info.get('authors', []))
            logger.debug(f"Информация о книге {book_id} ('{title}') сохранена в кэш")

        available_formats = opds.get_available_formats(book_info)
        logger.debug(f"Доступные форматы для книги {book_id}: {available_formats}")

        title = book_info.get('title')
        if not title or title == 'None' or title == 'Без названия':
            title = f'Книга ID: {book_id}'

        authors = ', '.join(book_info.get('authors', []))
        if not authors:
            authors = 'Неизвестный автор'

        text = f"📖 **{title}**\n\n"
        if authors and authors != 'Неизвестный автор':
            text += f"👤 **Автор:** {authors}\n\n"

        text += f"📄 **Доступные форматы:**\n"
        if not available_formats:
            text += "\n\n⚠️ Информация о доступных форматах не найдена. Используйте кнопку \"Открыть на Flibusta\" для проверки."

        view_url = book_info.get('book_url') or opds.get_book_download_url(book_id)
        keyboard = build_book_formats_keyboard(
            book_id, available_formats, view_url,
            cache_service.books_info_cache, book_info
        )

        cover_url = book_info.get('cover_url')
        if cover_url:
            try:
                await callback.message.answer_photo(
                    photo=cover_url,
                    caption=text,
                    reply_markup=keyboard.as_markup(),
                    parse_mode="HTML"
                )
                logger.debug(f"Обложка книги {book_id} успешно отправлена пользователю {callback.from_user.id}")
            except Exception as e:
                logger.warning(f"Ошибка отправки обложки для книги {book_id}: {e}")
                await callback.message.answer(
                    text,
                    reply_markup=keyboard.as_markup(),
                    parse_mode="HTML"
                )
        else:
            await callback.message.answer(
                text,
                reply_markup=keyboard.as_markup(),
                parse_mode="HTML"
            )

        logger.info(f"Информация о книге {book_id} успешно отправлена пользователю {callback.from_user.id}")
    except Exception as e:
        logger.error(f"Ошибка при обработке callback для книги: {e}", exc_info=True)
        await callback.message.answer(
            f"❌ Произошла ошибка: {str(e)}"
        )


async def process_download_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService,
        download_service: DownloadService
):
    """
    Обработчик callback-запроса для загрузки книги в выбранном формате.
    
    Алгоритм:
        1. Отвечает на callback-запрос с уведомлением о начале загрузки
        2. Извлекает ID книги и формат файла из данных callback
        3. Получает информацию о книге из кэша или через API
        4. Сохраняет информацию в кэш для будущего использования
        5. Отправляет сообщение о прогрессе загрузки
        6. Выполняет загрузку файла через download_service
        7. Формирует подпись для файла
        8. Отправляет файл пользователю; для EPUB добавляет кнопку «Добавить обложку»
        9. Удаляет временный файл и сообщение о прогрессе
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS для работы с Flibusta
        cache_service: Сервис кэширования результатов
        download_service: Сервис загрузки книг
    """
    try:
        await callback.answer("Начинаю загрузку...")
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    try:
        parts = callback.data.split("_", 2)
        if len(parts) < 2:
            logger.warning(f"Неверный формат callback данных для загрузки: {callback.data}")
            await callback.message.answer("❌ Неверный формат запроса.")
            return

        book_id = extract_book_id_from_callback(callback.data)
        file_type = parts[2] if len(parts) > 2 else 'fb2'

        logger.info(f"Начало загрузки книги: ID={book_id}, формат={file_type}, пользователь={callback.from_user.id}")

        if not book_id:
            logger.warning(f"Не удалось извлечь ID книги из callback данных: {callback.data}")
            await callback.message.answer("❌ Не удалось определить ID книги.")
            return

        book_info_for_filename = cache_service.get_book_info_for_download(book_id)
        if not book_info_for_filename:
            book_info_for_filename = await opds.get_book_info(book_id)
            if book_info_for_filename:
                if not book_info_for_filename.get('book_id'):
                    book_info_for_filename['book_id'] = book_id
                if book_info_for_filename.get('title'):
                    cache_service.set_book_info(
                        book_id,
                        book_info_for_filename.get('title', ''),
                        book_info_for_filename.get('authors', [])
                    )

        progress_msg = await callback.message.answer(f"⏳ Загружаю книгу в формате {file_type.upper()}...")

        file_path, error_msg = await download_service.download_book(
            book_id, file_type, book_info_for_filename, callback, progress_msg
        )

        if file_path and not error_msg:
            logger.info(
                f"Книга {book_id} успешно загружена в формате {file_type}, размер файла: {os.path.getsize(file_path) if os.path.exists(file_path) else 'неизвестно'} байт")
            file_to_send = FSInputFile(file_path)

            book_info_for_caption = book_info_for_filename
            if not book_info_for_caption:
                book_info_for_caption = await opds.get_book_info(book_id)

            caption = download_service.get_caption_for_book(book_info_for_caption, file_type)

            markup = build_epub_keyboard(book_id) if file_type.lower() == 'epub' else None
            await callback.message.answer_document(
                file_to_send,
                caption=caption,
                reply_markup=markup
            )

            # Очистка временных файлов
            try:
                if os.path.exists(file_path):
                    os.remove(file_path)
            except:
                pass

            try:
                await progress_msg.delete()
            except:
                pass

            try:
                await callback.answer("✅ Книга успешно загружена!")
            except Exception as e:
                logger.debug(f"Ошибка при ответе на callback: {e}")
        else:
            logger.warning(f"Ошибка загрузки книги {book_id} в формате {file_type}: {error_msg}")
    except Exception as e:
        logger.error(f"Критическая ошибка при загрузке книги: {e}", exc_info=True)
        await callback.message.answer(
            f"❌ Произошла ошибка: {str(e)}"
        )


async def process_addcover_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик кнопки «Добавить обложку»: создаёт EPUB с обложкой и отправляет его.
    
    Алгоритм:
        1. Отвечает на callback-запрос и извлекает ID книги (addcover_<id>)
        2. Получает обложку книги (cover_url) через OPDS
        3. Заново скачивает EPUB с Flibusta во временную папку
        4. Если в EPUB уже есть обложка, сообщает об этом и выходит
        5. Скачивает изображение обложки
        6. Создаёт новый EPUB с обложкой и отправляет его пользователю
        7. Удаляет временные файлы
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS для работы с Flibusta
        cache_service: Сервис кэширования результатов
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    parts = callback.data.split("_", 1)
    if len(parts) < 2 or not parts[1].isdigit():
        logger.warning(f"Неверный формат callback данных: {callback.data}")
        return

    book_id = parts[1]
    logger.info(f"Запрос обложки для книги {book_id}, пользователь={callback.from_user.id}")

    status = await callback.message.answer("⏳ Добавляю обложку... это может занять до минуты.")
    workdir = tempfile.mkdtemp(prefix="cover_")

    try:
        book_info = await opds.get_book_info(book_id) or {}
        title = book_info.get('title') or f"Книга {book_id}"
        authors = ', '.join(book_info.get('authors', []))
        cover_url = book_info.get('cover_url')

        if not cover_url:
            await status.edit_text("❌ У этой книги нет обложки на Flibusta, добавлять нечего.")
            return

        session = await opds._get_session()

        raw_path = os.path.join(workdir, "download.bin")
        if not await download_to_file(session, f"{config.FLIBUSTA_BOOK_URL}/{book_id}/epub", raw_path):
            await status.edit_text("❌ Не удалось скачать EPUB с Flibusta. Попробуйте позже.")
            return

        epub_path = unwrap_epub(raw_path, workdir)
        if not epub_path:
            await status.edit_text("❌ Flibusta вернула файл, который не является EPUB.")
            return

        if epub_has_cover(epub_path):
            await status.edit_text("ℹ️ В этом EPUB обложка уже есть, добавлять не нужно.")
            return

        cover = await fetch_cover(session, cover_url)
        if not cover:
            await status.edit_text("❌ Не удалось загрузить изображение обложки.")
            return
        cover_bytes, ext = cover

        out_path = os.path.join(workdir, f"{safe_filename(title)}.epub")
        ok = await asyncio.to_thread(add_cover_to_epub, epub_path, out_path, cover_bytes, ext)
        if not ok:
            await status.edit_text("❌ Не удалось добавить обложку в этот EPUB.")
            return

        caption = f"📖 {title}"
        if authors:
            caption += f"\n👤 {authors}"
        caption += "\n🖼 с обложкой"
        await callback.message.answer_document(FSInputFile(out_path, filename=os.path.basename(out_path)),
                                               caption=caption[:1024])
        try:
            await status.delete()
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Ошибка добавления обложки для книги {book_id}: {e}", exc_info=True)
        try:
            await status.edit_text(f"❌ Произошла ошибка: {str(e)}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def process_back_callback(callback: types.CallbackQuery):
    """
    Обработчик callback-запроса для возврата к поиску книг.
    
    Алгоритм:
        1. Отвечает на callback-запрос
        2. Отправляет сообщение с инструкцией для нового поиска
    
    Args:
        callback: Объект callback-запроса от пользователя
    """
    logger.debug(f"Обработка callback back_to_search от пользователя {callback.from_user.id}")
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    await callback.message.answer(
        "🔍 Введите название книги или имя автора для поиска."
    )
