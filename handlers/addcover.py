"""
Обложка для EPUB: подбор вариантов (каталог, другие издания, интернет) или загрузка своей картинки,
затем вставка выбранной обложки в файл.
"""
import asyncio
import os
import re
import shutil
import tempfile
import time
from io import BytesIO
from typing import Dict, List, Optional, Tuple

import aiohttp
from aiogram import types
from aiogram.types import BufferedInputFile, FSInputFile, InlineKeyboardButton, InputMediaPhoto
from aiogram.utils.keyboard import InlineKeyboardBuilder
from PIL import Image, ImageOps

import config
from opds_client import FlibustaOPDS
from services.cache import CacheService
from services.cover import unwrap_epub, add_cover_to_epub
from services.cover_search import find_covers, clean_title, normalize_title, author_tokens
from utils.logger import logger

MAX_PENDING = 15
MAX_EDITIONS = 5                        # сколько других изданий проверять

UPLOAD_TTL = 600                        # сколько секунд бот ждёт загруженную картинку
MAX_UPLOAD_BYTES = 20 * 1024 * 1024     # Telegram не даёт боту скачивать файлы больше 20 МБ
UPLOAD_CROP_TO_3_4 = True               # True: обрезать загруженную картинку по центру до 3:4 (Kindle)
KINDLE_W = 1236
KINDLE_H = 1648
IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.tif', '.tiff')

RETRY_STATUSES = (429, 500, 502, 503, 504)  # временные ошибки сервера, при которых загрузка повторяется
DOWNLOAD_RETRIES = 3                        # сколько повторов (паузы 1, 2, 4 секунды)

# Варианты обложек в памяти: user_id -> {'book_id', 'covers', 'msg_ids', 'status_id', 'title', 'authors'}
pending_covers: Dict[int, Dict] = {}
# Ожидание загруженной картинки: user_id -> {'book_id', 'prompt_id', 'ts'}
pending_uploads: Dict[int, Dict] = {}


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


def _remember_upload(user_id: int, data: Dict):
    """
    Запоминает, что пользователь должен прислать картинку для обложки.
    Если записей слишком много, самые старые удаляются.
    
    Args:
        user_id: ID пользователя
        data: Данные ожидания (book_id, prompt_id, ts)
    """
    pending_uploads.pop(user_id, None)
    pending_uploads[user_id] = data
    while len(pending_uploads) > MAX_PENDING:
        pending_uploads.pop(next(iter(pending_uploads)))


def build_epub_keyboard(book_id: str):
    """
    Создает клавиатуру под загруженным EPUB: «Выбрать обложку» и «Загрузить обложку».
    
    Args:
        book_id: ID книги
        
    Returns:
        InlineKeyboardMarkup: Разметка с двумя кнопками
    """
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(text="🖼 Выбрать обложку", callback_data=f"pickcover_{book_id}"))
    keyboard.add(InlineKeyboardButton(text="📎 Загрузить обложку", callback_data=f"uploadcover_{book_id}"))
    keyboard.adjust(1)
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


def build_upload_cancel_keyboard():
    """
    Создает клавиатуру с кнопкой «Отмена» для режима ожидания загруженной картинки.
    
    Returns:
        InlineKeyboardMarkup: Разметка с одной кнопкой
    """
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(text="✖ Отмена", callback_data="cancelupload"))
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
        2. При временной ошибке сервера (429, 500, 502, 503, 504), сетевой ошибке или таймауте
           повторяет запрос до DOWNLOAD_RETRIES раз с паузами 1, 2, 4 секунды
        3. Пишет данные на диск частями
        4. Прерывает загрузку, если размер превышает MAX_FILE_SIZE
    
    Args:
        session: HTTP сессия
        url: Адрес файла
        path: Куда сохранить
        
    Returns:
        bool: True, если файл скачан
    """
    max_size = getattr(config, 'MAX_FILE_SIZE', 50 * 1024 * 1024)
    for attempt in range(DOWNLOAD_RETRIES + 1):
        last = attempt >= DOWNLOAD_RETRIES
        try:
            async with session.get(url, allow_redirects=True) as resp:
                if resp.status in RETRY_STATUSES and not last:
                    logger.warning(f"Скачивание {url}: статус {resp.status}, "
                                   f"повтор {attempt + 1}/{DOWNLOAD_RETRIES} через {2 ** attempt} с")
                elif resp.status != 200:
                    logger.warning(f"Скачивание {url}: статус {resp.status}")
                    return False
                else:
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
            if last:
                logger.error(f"Ошибка скачивания {url}: {e!r}")
                return False
            logger.warning(f"Ошибка скачивания {url}: {e!r}, повтор {attempt + 1}/{DOWNLOAD_RETRIES}")
        await asyncio.sleep(2 ** attempt)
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


async def build_and_send_epub(
        message: types.Message,
        status: types.Message,
        opds: FlibustaOPDS,
        book_id: str,
        title: str,
        authors: List[str],
        cover_data: bytes,
        cover_ext: str,
        note: str
) -> bool:
    """
    Скачивает EPUB, вставляет в него обложку и отправляет новый файл пользователю.
    
    Алгоритм:
        1. Скачивает EPUB во временную папку (с повторами при временных ошибках)
        2. Распаковывает обёртку ZIP, если она есть
        3. Создаёт новый EPUB с обложкой (прежняя обложка заменяется)
        4. Отправляет документ с подписью и удаляет статусное сообщение
        5. Удаляет временные файлы; при ошибке показывает её в статусном сообщении
    
    Args:
        message: Сообщение, в чат которого отправляется результат
        status: Статусное сообщение («Вставляю обложку…»), которое обновляется при ошибках
        opds: Клиент OPDS (его HTTP сессия используется для скачивания)
        book_id: ID книги
        title: Название книги
        authors: Список авторов
        cover_data: Байты картинки
        cover_ext: Расширение картинки (jpg, png, gif)
        note: Пометка в подписи (например, «обложка №2» или «своя обложка»)
        
    Returns:
        bool: True, если файл отправлен
    """
    workdir = tempfile.mkdtemp(prefix="cover_")
    try:
        session = await opds._get_session()

        raw_path = os.path.join(workdir, "download.bin")
        if not await download_to_file(session, f"{config.FLIBUSTA_BOOK_URL}/{book_id}/epub", raw_path):
            await status.edit_text("❌ Не удалось скачать EPUB. Попробуйте позже.")
            return False

        epub_path = unwrap_epub(raw_path, workdir)
        if not epub_path:
            await status.edit_text("❌ Скачанный файл не является EPUB.")
            return False

        out_path = os.path.join(workdir, f"{safe_filename(title)}.epub")
        ok = await asyncio.to_thread(add_cover_to_epub, epub_path, out_path, cover_data, cover_ext)
        if not ok:
            await status.edit_text("❌ Не удалось добавить обложку в этот EPUB.")
            return False

        caption = f"📖 {title}"
        if authors:
            caption += f"\n👤 {', '.join(authors)}"
        caption += f"\n🖼 {note}"
        await message.answer_document(
            FSInputFile(out_path, filename=os.path.basename(out_path)),
            caption=caption[:1024]
        )
        try:
            await status.delete()
        except Exception:
            pass
        return True

    except Exception as e:
        logger.error(f"Ошибка вставки обложки для книги {book_id}: {e}", exc_info=True)
        try:
            await status.edit_text(f"❌ Произошла ошибка: {str(e)}")
        except Exception:
            pass
        return False
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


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
                "❌ Не удалось найти подходящие обложки.\n\n"
                "💡 Можно прислать свою: нажмите «📎 Загрузить обложку» под EPUB-файлом."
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
        3. Создаёт новый EPUB с выбранной обложкой и отправляет его
        4. Варианты остаются доступными для другого выбора
    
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
    logger.info(f"Выбрана обложка {index + 1} ({cover.get('label')}) для книги {book_id}, пользователь={user_id}")

    status = await callback.message.answer("⏳ Вставляю обложку в EPUB...")
    await build_and_send_epub(
        callback.message, status, opds, book_id, data['title'], data['authors'] or [],
        cover['data'], cover['ext'], f"обложка №{index + 1}"
    )


async def process_cancelcover_callback(callback: types.CallbackQuery):
    """
    Обработчик кнопки «Отмена» при выборе обложки: удаляет варианты и сообщение с кнопками.
    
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


# ----------------------------------------------------------------------
# Загрузка своей обложки
# ----------------------------------------------------------------------

def _extract_image_file(message: types.Message) -> Optional[Tuple[str, Optional[int]]]:
    """
    Достаёт из сообщения картинку: фото (берётся самый большой размер) или документ-изображение.
    
    Args:
        message: Сообщение пользователя
        
    Returns:
        Optional[Tuple[str, Optional[int]]]: (file_id, размер в байтах) или None, если картинки нет
    """
    if message.photo:
        biggest = message.photo[-1]
        return biggest.file_id, biggest.file_size
    doc = message.document
    if doc:
        name = (doc.file_name or '').lower()
        mime = (doc.mime_type or '').lower()
        if mime.startswith('image/') or name.endswith(IMAGE_EXTS):
            return doc.file_id, doc.file_size
    return None


def prepare_uploaded_cover(data: bytes) -> Optional[Tuple[bytes, Tuple[int, int], Tuple[int, int]]]:
    """
    Готовит загруженную картинку как обложку для EPUB.
    
    Алгоритм:
        1. Открывает картинку и поворачивает её по EXIF
        2. Прозрачность (PNG, GIF) заменяет белым фоном и переводит в RGB
        3. Если включён UPLOAD_CROP_TO_3_4, обрезает по центру до пропорций 3:4
        4. Уменьшает, если картинка больше 1236x1648 (увеличивать не нужно: читалка масштабирует сама)
        5. Сохраняет как JPEG
    
    Args:
        data: Байты файла, присланного пользователем
        
    Returns:
        Optional[Tuple[bytes, Tuple[int, int], Tuple[int, int]]]:
            (JPEG-байты, исходный размер, итоговый размер) или None, если файл не открылся как картинка
    """
    try:
        img = ImageOps.exif_transpose(Image.open(BytesIO(data)))
        img.load()
    except Exception as e:
        logger.info(f"[COVER] загруженный файл не открылся как картинка: {e!r}")
        return None

    original = img.size
    try:
        if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
            rgba = img.convert('RGBA')
            background = Image.new('RGB', rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        else:
            img = img.convert('RGB')

        if UPLOAD_CROP_TO_3_4:
            ratio = KINDLE_W / KINDLE_H
            w, h = img.size
            if w / h > ratio:
                new_w = round(h * ratio)
                left = (w - new_w) // 2
                img = img.crop((left, 0, left + new_w, h))
            else:
                new_h = round(w / ratio)
                top = (h - new_h) // 2
                img = img.crop((0, top, w, top + new_h))

        scale = min(KINDLE_W / img.width, KINDLE_H / img.height, 1.0)
        if scale < 1.0:
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                             Image.Resampling.LANCZOS)

        out = BytesIO()
        img.save(out, format='JPEG', quality=92, optimize=True)
        return out.getvalue(), original, img.size
    except Exception as e:
        logger.warning(f"[COVER] не удалось обработать загруженную картинку: {e!r}")
        return None


async def has_pending_upload(message: types.Message) -> bool:
    """
    Фильтр для bot.py: True, если пользователь нажал «Загрузить обложку» и прислал фото или документ.
    Просроченные ожидания (старше UPLOAD_TTL) удаляются.
    
    Args:
        message: Сообщение пользователя
        
    Returns:
        bool: True, если сообщение нужно передать в process_upload_message
    """
    user = message.from_user
    if not user:
        return False
    entry = pending_uploads.get(user.id)
    if not entry:
        return False
    if time.time() - entry['ts'] > UPLOAD_TTL:
        pending_uploads.pop(user.id, None)
        return False
    return bool(message.photo or message.document)


async def process_uploadcover_callback(callback: types.CallbackQuery):
    """
    Обработчик кнопки «Загрузить обложку»: просит прислать картинку и запоминает, для какой она книги.
    
    Алгоритм:
        1. Отвечает на callback-запрос и извлекает ID книги (uploadcover_<id>)
        2. Если уже было ожидание, удаляет прежнее приглашение
        3. Отправляет приглашение с кнопкой «Отмена»
        4. Запоминает ожидание на UPLOAD_TTL секунд
    
    Args:
        callback: Объект callback-запроса от пользователя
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

    old = pending_uploads.pop(user_id, None)
    if old:
        try:
            await callback.bot.delete_message(chat_id=callback.message.chat.id, message_id=old['prompt_id'])
        except Exception as e:
            logger.debug(f"Не удалось удалить прежнее приглашение: {e}")

    crop_note = " Для Kindle она будет обрезана по центру до пропорций 3:4." if UPLOAD_CROP_TO_3_4 else ""
    prompt = await callback.message.answer(
        "📎 Пришлите картинку, которую нужно вставить как обложку.\n\n"
        "💡 Лучше отправить её как файл (без сжатия), тогда качество не пострадает." + crop_note +
        f"\n\nЖду {UPLOAD_TTL // 60} минут.",
        reply_markup=build_upload_cancel_keyboard()
    )
    _remember_upload(user_id, {'book_id': book_id, 'prompt_id': prompt.message_id, 'ts': time.time()})
    logger.info(f"Ожидание загруженной обложки: книга {book_id}, пользователь={user_id}")


async def process_upload_message(
        message: types.Message,
        opds: FlibustaOPDS,
        cache_service: CacheService
):
    """
    Обработчик присланной картинки: делает из неё обложку и отправляет новый EPUB.
    
    Алгоритм:
        1. Забирает ожидание пользователя (книга, приглашение)
        2. Проверяет, что прислана картинка не больше 20 МБ, и скачивает её
        3. Готовит обложку (обрезка до 3:4, JPEG)
        4. Определяет название книги, вставляет обложку в EPUB и отправляет файл
        5. При успехе удаляет приглашение; при ошибке оставляет ожидание, чтобы можно было
           прислать другую картинку
    
    Args:
        message: Сообщение пользователя с фото или файлом
        opds: Клиент OPDS
        cache_service: Сервис кэширования
    """
    user_id = message.from_user.id
    entry = pending_uploads.pop(user_id, None)
    if not entry:
        return

    book_id = entry['book_id']
    done = False
    status: Optional[types.Message] = None
    try:
        found = _extract_image_file(message)
        if not found:
            await message.answer(
                "❌ Это не картинка. Пришлите изображение (JPG, PNG, WebP) или нажмите «Отмена».",
                reply_markup=build_upload_cancel_keyboard()
            )
            return

        file_id, size = found
        if size and size > MAX_UPLOAD_BYTES:
            await message.answer(
                "❌ Файл больше 20 МБ: Telegram не позволяет боту его скачать. "
                "Пришлите картинку поменьше или нажмите «Отмена».",
                reply_markup=build_upload_cancel_keyboard()
            )
            return

        status = await message.answer("⏳ Обрабатываю картинку...")
        buffer = await message.bot.download(file_id, timeout=60)
        data = buffer.getvalue() if buffer else b''

        prepared = await asyncio.to_thread(prepare_uploaded_cover, data)
        if not prepared:
            await status.edit_text(
                "❌ Не удалось открыть файл как картинку. Пришлите JPG или PNG либо нажмите «Отмена».",
                reply_markup=build_upload_cancel_keyboard()
            )
            return
        jpeg, original, final = prepared
        logger.info(f"[COVER] загружена своя обложка для книги {book_id}: {original[0]}x{original[1]} "
                    f"-> {final[0]}x{final[1]}, {len(jpeg)} байт")

        meta = await get_book_meta(book_id, opds, cache_service)
        title = meta.get('title')
        if not title or title in ('None', 'Без названия'):
            title = f"Книга {book_id}"
        authors = meta.get('authors') or []

        await status.edit_text("⏳ Вставляю обложку в EPUB...")
        done = await build_and_send_epub(message, status, opds, book_id, title, authors, jpeg, 'jpg', "своя обложка")

        if done:
            try:
                await message.bot.delete_message(chat_id=message.chat.id, message_id=entry['prompt_id'])
            except Exception as e:
                logger.debug(f"Не удалось удалить приглашение: {e}")

    except Exception as e:
        logger.error(f"Ошибка обработки загруженной обложки для книги {book_id}: {e}", exc_info=True)
        try:
            await message.answer(
                f"❌ Произошла ошибка: {str(e)}\n\nПришлите картинку ещё раз или нажмите «Отмена».",
                reply_markup=build_upload_cancel_keyboard()
            )
        except Exception:
            pass
    finally:
        if not done:
            entry['ts'] = time.time()
            pending_uploads[user_id] = entry


async def process_cancelupload_callback(callback: types.CallbackQuery):
    """
    Обработчик кнопки «Отмена» в режиме загрузки обложки: снимает ожидание и удаляет сообщение с кнопкой.
    
    Args:
        callback: Объект callback-запроса от пользователя
    """
    try:
        await callback.answer()
    except Exception as e:
        logger.debug(f"Ошибка при ответе на callback: {e}")

    pending_uploads.pop(callback.from_user.id, None)
    try:
        await callback.message.delete()
    except Exception as e:
        logger.debug(f"Не удалось удалить сообщение с кнопкой отмены: {e}")
