"""
Выбор и добавление обложки в EPUB: поиск вариантов обложек (каталог, другие издания, интернет),
выбор пользователем и вставка выбранной обложки в файл.
"""
import asyncio
import os
import re
import shutil
import tempfile
from typing import Dict, List, Tuple

import aiohttp
from aiogram import types
from aiogram.types import BufferedInputFile, FSInputFile, InlineKeyboardButton, InputMediaPhoto
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
from opds_client import FlibustaOPDS
from services.cache import CacheService
from services.cover import unwrap_epub, add_cover_to_epub
from services.cover_search import find_covers, clean_title, normalize_title, author_tokens
from utils.logger import logger

MAX_PENDING = 15
MAX_EDITIONS = 5   # сколько других изданий проверять

# Найденные варианты обложек в памяти: user_id -> {'book_id', 'covers', 'msg_ids', 'status_id', 'title', 'authors'}
pending_covers: Dict[int, Dict] = {}


def _remember(user_id: int, data: Dict):
    """
    Запоминает найденные обложки пользователя (прежние варианты этого пользователя удаляются).
    Если записей слишком много, самые старые удаляются.
    
    Args:
        user_id: ID пользователя
        data: Данные о найденных обложках
    """
    pending_covers.pop(user_id, None)
    pending_covers[user_id] = data
    while len(pending_covers) > MAX_PENDING:
        pending_covers.pop(next(iter(pending_covers)))


def build_epub_keyboard(book_id: str):
    """
    Создает клавиатуру с кнопкой «Выбрать обложку» под загруженным EPUB.
    
    Args:
        book_id: ID книги
        
    Returns:
        InlineKeyboardMarkup: Разметка с одной кнопкой
    """
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(text="🖼 Выбрать обложку", callback_data=f"pickcover_{book_id}"))
    return keyboard.as_markup()


def build_choice_keyboard(book_id: str, count: int):
    """
    Создает клавиатуру выбора обложки: кнопки с номерами вариантов и кнопка «Отмена».
    
    Args:
        book_id: ID книги
        count: Сколько вариантов показано
        
    Returns:
        InlineKeyboardMarkup: Разметка клавиатуры
    """
    keyboard = InlineKeyboardBuilder()
    for i in range(count):
        keyboard.add(InlineKeyboardButton(text=str(i + 1), callback_data=f"setcover_{i}_{book_id}"))
    keyboard.adjust(count)
    keyboard.row(InlineKeyboardButton(text="✖ Отмена", callback_data="cancelcover"))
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


async def get_book_meta(book_id: str, opds: FlibustaOPDS, cache_service: CacheService) -> Dict:
    """
    Получает данные книги (название, авторы, обложка): сначала из кэша, затем через OPDS.
    
    Args:
        book_id: ID книги
        opds: Клиент OPDS
        cache_service: Сервис кэширования
        
    Returns:
        Dict: Данные книги (может быть пустым словарём)
    """
    try:
        cached = cache_service.find_book_in_cache(book_id, opds)
    except Exception as e:
        logger.debug(f"Ошибка поиска книги {book_id} в кэше: {e}")
        cached = None
    if cached and cached.get('title'):
        return cached
    info = await opds.get_book_info(book_id)
    return info or cached or {}


async def collect_catalog_sources(book_id: str, meta: Dict, title: str, authors: List[str],
                                  opds: FlibustaOPDS) -> List[Dict]:
    """
    Собирает ссылки на обложки из каталога: обложку этой книги и обложки других изданий.
    
    Алгоритм:
        1. Берёт обложку самой книги (та, что показана в сообщении с форматами)
        2. Ищет в каталоге это же название и берёт обложки записей, у которых совпадает
           название (без пометок в скобках) и пересекается фамилия автора
        3. Убирает повторяющиеся ссылки; других изданий не больше MAX_EDITIONS
    
    Args:
        book_id: ID книги
        meta: Данные книги (из кэша или OPDS)
        title: Название книги
        authors: Список авторов
        opds: Клиент OPDS
        
    Returns:
        List[Dict]: Источники [{'url', 'label'}] по порядку
    """
    sources: List[Dict] = []
    seen = set()

    def add(url, label: str):
        if url and url not in seen:
            seen.add(url)
            sources.append({'url': url, 'label': label})

    add(meta.get('cover_url'), "каталог, эта книга")

    try:
        found = await opds.search_books(clean_title(title), limit=30)
    except Exception as e:
        logger.warning(f"[COVER] не удалось найти другие издания: {e!r}")
        found = []

    target_title = normalize_title(title)
    target_authors = set(author_tokens(authors))
    editions = 0
    for book in found:
        if str(book.get('book_id')) == str(book_id) or not book.get('cover_url'):
            continue
        if normalize_title(book.get('title') or '') != target_title:
            continue
        candidate_authors = set(author_tokens(book.get('authors') or []))
        if target_authors and candidate_authors and not (target_authors & candidate_authors):
            continue
        add(book['cover_url'], "каталог, другое издание")
        editions += 1
        if editions >= MAX_EDITIONS:
            break

    logger.info(f"[COVER] книга {book_id}: найдено в каталоге {len(found)}, других изданий с обложкой {editions}, "
                f"всего источников {len(sources)}")
    return sources


def _caption(number: int, cover: Dict) -> str:
    """
    Формирует подпись к варианту обложки: номер и источник.
    
    Args:
        number: Номер варианта (с 1)
        cover: Обложка (поле 'label' — источник)
        
    Returns:
        str: Текст подписи
    """
    label = cover.get('label')
    return f"Вариант {number} — {label}" if label else f"Вариант {number}"


async def send_covers(message: types.Message, covers: List[Dict]) -> Tuple[List[Dict], List[int]]:
    """
    Отправляет найденные обложки пользователю альбомом с подписями «Вариант N — источник».
    
    Алгоритм:
        1. Пытается отправить все варианты одним альбомом
        2. Если не получилось, отправляет по одной, пропуская те, что Telegram не принял
    
    Args:
        message: Сообщение, в чат которого отправляются картинки
        covers: Найденные обложки
        
    Returns:
        Tuple[List[Dict], List[int]]: (отправленные обложки, ID отправленных сообщений)
    """
    media = [
        InputMediaPhoto(media=BufferedInputFile(c['data'], filename=f"cover{i}.{c['ext']}"),
                        caption=_caption(i, c))
        for i, c in enumerate(covers, 1)
    ]
    if len(media) >= 2:
        try:
            sent_messages = await message.answer_media_group(media)
            return covers, [m.message_id for m in sent_messages]
        except Exception as e:
            logger.warning(f"Не удалось отправить альбом, отправляю по одной: {e}")

    sent, ids = [], []
    for cover in covers:
        try:
            msg = await message.answer_photo(
                BufferedInputFile(cover['data'], filename=f"cover.{cover['ext']}"),
                caption=_caption(len(sent) + 1, cover)
            )
        except Exception as e:
            logger.warning(f"Telegram не принял картинку: {e}")
            continue
        sent.append(cover)
        ids.append(msg.message_id)
    return sent, ids


async def process_pickcover_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик кнопки «Выбрать обложку»: ищет варианты обложек и показывает их.
    
    Алгоритм:
        1. Отвечает на callback-запрос и извлекает ID книги
        2. Определяет название и автора книги
        3. Собирает обложки из каталога: этой книги и других изданий
        4. Ищет обложки (сначала каталог, затем Open Library, Google Books и интернет), всего до 3
        5. Отправляет их альбомом и показывает кнопки выбора
        6. Запоминает варианты в памяти до выбора пользователя
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS
        cache_service: Сервис кэширования
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    parts = callback.data.split("_", 1)
    if len(parts) < 2 or not parts[1]:
        logger.warning(f"Неверный формат callback данных: {callback.data}")
        return

    book_id = parts[1]
    user_id = callback.from_user.id
    logger.info(f"Поиск обложек для книги {book_id}, пользователь={user_id}")

    status = await callback.message.answer("🔍 Ищу обложки...")
    try:
        meta = await get_book_meta(book_id, opds, cache_service)
        title = meta.get('title')
        authors = meta.get('authors') or []
        if not title or title in ('None', 'Без названия'):
            await status.edit_text("❌ Не удалось определить название книги для поиска обложки.")
            return

        sources = await collect_catalog_sources(book_id, meta, title, authors, opds)
        covers = await find_covers(title, authors, local_sources=sources)
        if not covers:
            await status.edit_text(
                "❌ Не удалось найти подходящие обложки. Попробуйте позже."
            )
            return

        sent, msg_ids = await send_covers(callback.message, covers)
        if not sent:
            await status.edit_text("❌ Не удалось отправить варианты обложек.")
            return

        _remember(user_id, {
            'book_id': book_id,
            'covers': sent,
            'msg_ids': msg_ids,
            'status_id': status.message_id,
            'title': title,
            'authors': authors,
        })
        await status.edit_text(
            f"🖼 Выберите номер обложки для «{title}»:",
            reply_markup=build_choice_keyboard(book_id, len(sent))
        )

    except Exception as e:
        logger.error(f"Ошибка поиска обложек для книги {book_id}: {e}", exc_info=True)
        try:
            await status.edit_text(f"❌ Произошла ошибка: {str(e)}")
        except Exception:
            pass


async def process_setcover_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик выбора номера обложки: вставляет её в EPUB и отправляет новый файл.
    
    Алгоритм:
        1. Извлекает номер варианта и ID книги (setcover_<номер>_<id>)
        2. Достаёт запомненные варианты пользователя; если их нет, просит повторить поиск
        3. Заново скачивает EPUB во временную папку
        4. Создаёт новый EPUB с выбранной обложкой и отправляет его
        5. Удаляет временные файлы. Варианты остаются доступными для другого выбора
    
    Args:
        callback: Объект callback-запроса от пользователя
        opds: Клиент OPDS
        cache_service: Сервис кэширования
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    parts = callback.data.split("_", 2)
    if len(parts) < 3 or not parts[1].isdigit():
        logger.warning(f"Неверный формат callback данных: {callback.data}")
        return

    index = int(parts[1])
    book_id = parts[2]
    user_id = callback.from_user.id

    data = pending_covers.get(user_id)
    if not data or data['book_id'] != book_id or index >= len(data['covers']):
        try:
            await callback.message.edit_text(
                "⚠️ Список обложек устарел. Нажмите «Выбрать обложку» под файлом ещё раз."
            )
        except Exception as e:
            logger.debug(f"Ошибка при обновлении сообщения: {e}")
        return

    cover = data['covers'][index]
    title = data['title']
    authors = ', '.join(data['authors'] or [])
    logger.info(f"Выбрана обложка {index + 1} ({cover.get('label')}) для книги {book_id}, пользователь={user_id}")

    status = await callback.message.answer("⏳ Вставляю обложку в EPUB...")
    workdir = tempfile.mkdtemp(prefix="cover_")

    try:
        session = await opds._get_session()

        raw_path = os.path.join(workdir, "download.bin")
        if not await download_to_file(session, f"{config.FLIBUSTA_BOOK_URL}/{book_id}/epub", raw_path):
            await status.edit_text("❌ Не удалось скачать EPUB. Попробуйте позже.")
            return

        epub_path = unwrap_epub(raw_path, workdir)
        if not epub_path:
            await status.edit_text("❌ Скачанный файл не является EPUB.")
            return

        out_path = os.path.join(workdir, f"{safe_filename(title)}.epub")
        ok = await asyncio.to_thread(add_cover_to_epub, epub_path, out_path, cover['data'], cover['ext'])
        if not ok:
            await status.edit_text("❌ Не удалось добавить обложку в этот EPUB.")
            return

        caption = f"📖 {title}"
        if authors:
            caption += f"\n👤 {authors}"
        caption += f"\n🖼 обложка №{index + 1}"
        await callback.message.answer_document(
            FSInputFile(out_path, filename=os.path.basename(out_path)),
            caption=caption[:1024]
        )
        try:
            await status.delete()
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Ошибка вставки обложки для книги {book_id}: {e}", exc_info=True)
        try:
            await status.edit_text(f"❌ Произошла ошибка: {str(e)}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def process_cancelcover_callback(callback: types.CallbackQuery):
    """
    Обработчик кнопки «Отмена»: удаляет варианты обложек и сообщение с кнопками.
    
    Алгоритм:
        1. Достаёт и удаляет из памяти варианты пользователя
        2. Удаляет сообщения с картинками
        3. Удаляет сообщение с кнопками выбора
    
    Args:
        callback: Объект callback-запроса от пользователя
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    data = pending_covers.pop(callback.from_user.id, None)
    chat_id = callback.message.chat.id
    if data:
        for message_id in data['msg_ids']:
            try:
                await callback.bot.delete_message(chat_id=chat_id, message_id=message_id)
            except Exception as e:
                logger.debug(f"Не удалось удалить сообщение {message_id}: {e}")
    try:
        await callback.message.delete()
    except Exception as e:
        logger.debug(f"Не удалось удалить сообщение с кнопками: {e}")
