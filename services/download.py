"""
Сервис загрузки книг.
"""
import asyncio
import os
from typing import Optional, Tuple

import aiohttp

import config
from opds_client import FlibustaOPDS
from utils.file_utils import process_zip_file
from utils.logger import logger
from utils.text_utils import transliterate

RETRY_STATUSES = (429, 500, 502, 503, 504)  # временные ошибки сервера, при которых загрузка повторяется
DOWNLOAD_RETRIES = 3                        # сколько повторов делать (паузы 1, 2, 4 секунды)


class DownloadService:
    """Сервис для загрузки книг с Flibusta."""

    def __init__(self, opds_client: FlibustaOPDS):
        """
        Инициализация сервиса загрузки книг.
        
        Алгоритм:
            1. Сохраняет ссылку на клиент OPDS для получения URL загрузки
        
        Args:
            opds_client: Клиент OPDS для работы с Flibusta
        """
        self.opds = opds_client

    async def send_error_message(self, progress_msg, callback, error_text):
        """
        Отправляет сообщение об ошибке пользователю.
        
        Алгоритм:
            1. Пытается отредактировать сообщение о прогрессе с текстом ошибки
            2. Если не удалось, отправляет новое сообщение с ошибкой
        
        Args:
            progress_msg: Сообщение о прогрессе загрузки
            callback: Объект callback-запроса
            error_text: Текст сообщения об ошибке
        """
        try:
            await progress_msg.edit_text(error_text)
        except Exception:
            await callback.message.answer(error_text)

    @staticmethod
    def _remove(path: str):
        """
        Удаляет временный файл, если он есть. Ошибки удаления игнорируются.
        
        Args:
            path: Путь к файлу
        """
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except Exception as e:
            logger.warning(f"Ошибка при удалении временного файла {path}: {e}")

    async def _save_response(self, response, path: str, book_id: str) -> str:
        """
        Записывает тело ответа в файл по частям.
        
        Алгоритм:
            1. Проверяет первый чанк: если это HTML-страница, а не книга, останавливается
            2. Записывает данные, контролируя общий размер
            3. Если размер превышает MAX_FILE_SIZE, останавливается
            4. При неудаче удаляет недописанный файл
        
        Args:
            response: HTTP ответ
            path: Куда сохранить
            book_id: ID книги (для логов)
            
        Returns:
            str: 'ok', 'html' (вместо книги пришла HTML-страница) или 'too_big' (файл слишком большой)
        """
        outcome = 'ok'
        total_size = 0
        is_first = True

        with open(path, 'wb') as f:
            async for chunk in response.content.iter_chunked(8192):
                if is_first:
                    is_first = False
                    head = chunk[:1024].lstrip().lower()
                    if head.startswith((b'<!doctype', b'<html')):
                        outcome = 'html'
                        break
                total_size += len(chunk)
                if total_size > config.MAX_FILE_SIZE:
                    logger.warning(
                        f"Файл превышает максимальный размер ({total_size} > {config.MAX_FILE_SIZE}) "
                        f"для книги {book_id}")
                    outcome = 'too_big'
                    break
                f.write(chunk)

        if outcome != 'ok':
            self._remove(path)
        else:
            logger.debug(f"Файл загружен, размер: {total_size} байт")
        return outcome

    async def download_book(
            self,
            book_id: str,
            file_type: str,
            book_info_for_filename: Optional[dict],
            callback,
            progress_msg
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Загружает книгу с Flibusta в указанном формате.
        
        Алгоритм:
            1. Получает URL для скачивания книги
            2. Определяет безопасное имя файла из названия книги или использует 'book'
            3. Создает HTTP сессию с увеличенным таймаутом
            4. Выполняет GET запрос; при временной ошибке сервера (429, 500, 502, 503, 504),
               сетевой ошибке или таймауте повторяет его до DOWNLOAD_RETRIES раз
               с паузами 1, 2, 4 секунды
            5. Проверяет, что пришла книга, а не HTML-страница, и записывает файл по частям,
               контролируя размер
            6. Если файл является ZIP архивом, обрабатывает его
            7. Возвращает путь к файлу или сообщение об ошибке
        
        Args:
            book_id: ID книги в системе Flibusta
            file_type: Формат файла (fb2, epub, mobi, pdf, txt, rtf, html)
            book_info_for_filename: Словарь с информацией о книге для имени файла (опционально)
            callback: Объект callback-запроса
            progress_msg: Сообщение о прогрессе загрузки
            
        Returns:
            Tuple[Optional[str], Optional[str]]: Кортеж (путь к файлу, сообщение об ошибке)
        """
        download_url = self.opds.get_book_download_url(book_id, file_type)
        logger.info(f"Начало загрузки книги {book_id} в формате {file_type}, URL: {download_url}")

        # Определяем имя файла
        book_title = None
        if book_info_for_filename:
            book_title = book_info_for_filename.get('title')
            if not book_title or book_title == 'Новинки' or book_title.startswith('tag:'):
                book_title = None

        if book_title:
            safe_filename = transliterate(book_title)
            if not safe_filename or safe_filename == 'book':
                safe_filename = 'book'
        else:
            safe_filename = 'book'

        file_name = f"{safe_filename}.{file_type}"
        temp_file_path = file_name
        logger.debug(f"Имя файла для загрузки: {file_name}")

        try:
            downloaded = False
            content_type = ''

            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
                for attempt in range(DOWNLOAD_RETRIES + 1):
                    last_attempt = attempt >= DOWNLOAD_RETRIES
                    try:
                        async with session.get(download_url, allow_redirects=True) as response:
                            status = response.status
                            logger.debug(
                                f"HTTP ответ получен: статус {status}, "
                                f"Content-Type: {response.headers.get('Content-Type', 'неизвестно')}")

                            if status == 200:
                                content_type = response.headers.get('Content-Type', '').lower()
                                outcome = await self._save_response(response, temp_file_path, book_id)

                                if outcome == 'html':
                                    logger.warning(f"Для книги {book_id} вместо файла пришла HTML-страница")
                                    error_msg = (
                                        f"❌ Файл недоступен для скачивания.\n\n"
                                        f"💡 Используйте кнопку \"Открыть на Flibusta\" для проверки."
                                    )
                                    await self.send_error_message(progress_msg, callback, error_msg)
                                    return None, error_msg

                                if outcome == 'too_big':
                                    error_msg = (
                                        f"❌ Файл слишком большой для загрузки.\n\n"
                                        f"💡 Используйте кнопку \"Открыть на Flibusta\" для загрузки."
                                    )
                                    await self.send_error_message(progress_msg, callback, error_msg)
                                    return None, error_msg

                                downloaded = True

                            elif status == 404:
                                logger.warning(f"Книга {book_id} не найдена на сервере (404)")
                                error_msg = (
                                    f"❌ Книга не найдена на сервере.\n\n"
                                    f"💡 Возможно, файл был удален или недоступен."
                                )
                                await self.send_error_message(progress_msg, callback, error_msg)
                                return None, error_msg

                            elif status in RETRY_STATUSES and not last_attempt:
                                logger.warning(
                                    f"Временная ошибка {status} при загрузке книги {book_id}, "
                                    f"повтор {attempt + 1}/{DOWNLOAD_RETRIES} через {2 ** attempt} с")

                            else:
                                logger.warning(f"Ошибка загрузки книги {book_id}: HTTP статус {status}")
                                if status in RETRY_STATUSES:
                                    error_msg = (
                                        f"❌ Сервер временно недоступен (статус {status}).\n\n"
                                        f"💡 Нажмите на формат ещё раз через минуту "
                                        f"или используйте кнопку \"Открыть на Flibusta\"."
                                    )
                                else:
                                    error_msg = (
                                        f"❌ Не удалось загрузить книгу. Статус: {status}\n\n"
                                        f"💡 Попробуйте использовать кнопку \"Открыть на Flibusta\"."
                                    )
                                await self.send_error_message(progress_msg, callback, error_msg)
                                return None, error_msg

                    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                        if last_attempt:
                            raise
                        logger.warning(
                            f"Ошибка соединения при загрузке книги {book_id}: {e!r}, "
                            f"повтор {attempt + 1}/{DOWNLOAD_RETRIES} через {2 ** attempt} с")

                    if downloaded:
                        break
                    await asyncio.sleep(2 ** attempt)

            if not downloaded:
                error_msg = (
                    f"❌ Не удалось загрузить книгу.\n\n"
                    f"💡 Попробуйте использовать кнопку \"Открыть на Flibusta\"."
                )
                await self.send_error_message(progress_msg, callback, error_msg)
                return None, error_msg

            is_zip = 'zip' in content_type or file_type in ['html', 'txt', 'rtf']
            logger.debug(f"Тип контента: {content_type}, является ZIP: {is_zip}")

            final_file_name = file_name
            if is_zip:
                logger.debug(f"Обработка ZIP архива для книги {book_id}")
                final_file_name, _ = await process_zip_file(temp_file_path, file_name, file_type)

            logger.info(
                f"Книга {book_id} успешно загружена в файл {final_file_name}, размер: "
                f"{os.path.getsize(final_file_name) if os.path.exists(final_file_name) else 'неизвестно'} байт")
            return final_file_name, None

        except asyncio.TimeoutError:
            logger.error(f"Таймаут при загрузке книги {book_id} в формате {file_type}")
            self._remove(file_name)
            error_msg = (
                f"❌ Превышено время ожидания при загрузке.\n\n"
                f"💡 Попробуйте позже или используйте кнопку \"Открыть на Flibusta\"."
            )
            await self.send_error_message(progress_msg, callback, error_msg)
            return None, error_msg
        except Exception as e:
            logger.error(f"Ошибка при загрузке книги {book_id} в формате {file_type}: {e}", exc_info=True)
            error_msg = (
                f"❌ Произошла ошибка при загрузке: {str(e)}\n\n"
                f"💡 Попробуйте использовать кнопку \"Открыть на Flibusta\"."
            )
            await self.send_error_message(progress_msg, callback, error_msg)
            self._remove(file_name)
            return None, error_msg

    def get_caption_for_book(self, book_info: Optional[dict], file_type: str) -> str:
        """
        Формирует подпись (caption) для отправляемого файла книги.
        
        Алгоритм:
            1. Проверяет наличие информации о книге
            2. Если информация есть и валидна, формирует подпись с названием и авторами
            3. Добавляет информацию о формате файла
            4. Если информации нет, формирует только информацию о формате
        
        Args:
            book_info: Словарь с информацией о книге (title, authors) (опционально)
            file_type: Формат файла (fb2, epub, mobi, pdf, txt, rtf, html)
            
        Returns:
            str: Текст подписи для файла
        """
        if book_info:
            title = book_info.get('title')
            authors = book_info.get('authors', [])
            if title and title != 'Новинки' and not title.startswith('tag:') and title.strip():
                authors_str = ', '.join(authors) if authors else ''
                caption = f"📖 {title}\n"
                if authors_str:
                    caption += f"👤 {authors_str}\n"
                caption += f"📄 Формат: {file_type.upper()}"
            else:
                caption = f"📄 Формат: {file_type.upper()}"
        else:
            caption = f"📄 Формат: {file_type.upper()}"
        return caption
