"""
Добавление обложки в EPUB по кнопке «Добавить обложку».
"""
import asyncio
import os
import re
import shutil
import tempfile
from typing import Optional, Tuple
from urllib.parse import urljoin

import aiohttp
from aiogram import types
from aiogram.types import FSInputFile

import config
from opds_client import FlibustaOPDS
from services.cache import CacheService
from services.cover import fetch_cover, unwrap_epub, epub_has_cover, add_cover_to_epub
from utils.logger import logger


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


async def _cover_from_book_page(session: aiohttp.ClientSession, book_id: str) -> Optional[str]:
    """
    Берёт URL обложки со страницы книги на Flibusta (мета-тег og:image или картинка из /i/).
    
    Алгоритм:
        1. Загружает страницу /b/<id>
        2. Ищет мета-тег og:image и берёт его content
        3. Если его нет, ищет первую картинку с путём /i/
        4. Возвращает абсолютный URL или None
    
    Args:
        session: HTTP сессия
        book_id: ID книги
        
    Returns:
        Optional[str]: URL обложки или None
    """
    url = f"{config.FLIBUSTA_BASE_URL}/b/{book_id}"
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                logger.warning(f"Страница книги {book_id}: статус {resp.status}")
                return None
            page = await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.warning(f"Ошибка загрузки страницы книги {book_id}: {e!r}")
        return None

    og = re.search(r'<meta[^>]*og:image[^>]*>', page, re.IGNORECASE)
    if og:
        content = re.search(r'content="([^"]+)"', og.group(0), re.IGNORECASE)
        if content:
            return urljoin(config.FLIBUSTA_BASE_URL, content.group(1))

    img = re.search(r'<img[^>]+src="([^"]*/i/[^"]+)"', page, re.IGNORECASE)
    if img:
        return urljoin(config.FLIBUSTA_BASE_URL, img.group(1))

    return None


async def resolve_cover_url(
        book_id: str,
        opds: FlibustaOPDS,
        cache_service: CacheService,
        session: aiohttp.ClientSession
) -> Tuple[Optional[str], str, dict]:
    """
    Находит обложку книги, проверяя источники по очереди.
    
    Алгоритм:
        1. Смотрит в кэш результатов поиска (там же берётся обложка для сообщения с форматами)
        2. Если там нет, запрашивает книгу через OPDS
        3. Если и там нет, берёт обложку со страницы книги
        4. Возвращает URL, название источника и данные книги для заголовка
    
    Args:
        book_id: ID книги
        opds: Клиент OPDS
        cache_service: Сервис кэширования
        session: HTTP сессия
        
    Returns:
        Tuple[Optional[str], str, dict]: (URL обложки или None, источник, данные книги)
    """
    try:
        cached = cache_service.find_book_in_cache(book_id, opds)
    except Exception as e:
        logger.debug(f"Ошибка поиска книги {book_id} в кэше: {e}")
        cached = None
    if cached and cached.get('cover_url'):
        return cached['cover_url'], "кэш поиска", cached

    info = await opds.get_book_info(book_id) or {}
    if info.get('cover_url'):
        return info['cover_url'], "OPDS", info

    page_cover = await _cover_from_book_page(session, book_id)
    if page_cover:
        return page_cover, "страница книги", info or (cached or {})

    return None, "", info or (cached or {})


async def process_addcover_callback(
        callback: types.CallbackQuery,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик кнопки «Добавить обложку»: создаёт EPUB с обложкой и отправляет его.
    
    Алгоритм:
        1. Отвечает на callback-запрос и извлекает ID книги (addcover_<id>)
        2. Находит обложку в кэше, через OPDS или на странице книги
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
        session = await opds._get_session()

        cover_url, source, info = await resolve_cover_url(book_id, opds, cache_service, session)
        if not cover_url:
            logger.warning(f"Обложка книги {book_id} не найдена ни в одном источнике")
            await status.edit_text("❌ Не удалось найти обложку этой книги на Flibusta.")
            return
        logger.info(f"Обложка книги {book_id} взята из: {source}: {cover_url}")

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

        title = info.get('title') or f"Книга {book_id}"
        authors = ', '.join(info.get('authors', []) or [])

        out_path = os.path.join(workdir, f"{safe_filename(title)}.epub")
        ok = await asyncio.to_thread(add_cover_to_epub, epub_path, out_path, cover_bytes, ext)
        if not ok:
            await status.edit_text("❌ Не удалось добавить обложку в этот EPUB.")
            return

        caption = f"📖 {title}"
        if authors:
            caption += f"\n👤 {authors}"
        caption += "\n🖼 с обложкой"
        await callback.message.answer_document(
            FSInputFile(out_path, filename=os.path.basename(out_path)),
            caption=caption[:1024]
        )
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