"""
Сервис для присвоения жанра всем FB2 файлам в папке.

Изменяет значение тега <genre> в FB2 файлах:
- Удаляет все существующие теги <genre>
- Добавляет один новый тег <genre> с выбранным жанром
- Сохраняет изменения в файл
"""

import ctypes
import html
import os
import re
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .fb2_utils import (
    MAX_FB2_UNCOMPRESSED_SIZE,
    decode_mislabeled_utf8,
    fb2_rglob,
    long_path,
    norm_encoding,
    set_xml_encoding,
)
from .logger import Logger

# UTF-8-файл с единичными битыми байтами (обрывок символа посреди текста,
# 2026-12-04: «Книжная полка Дозора» — по 2 байта на 1 и 10 МБ) читается как
# UTF-8, битые байты сохраняются как есть (surrogateescape) и пишутся обратно
# без изменений. Раньше строгий UTF-8 падал, перебор доходил до latin-1
# (читает любые байты), и кириллический жанр нельзя было записать — книга
# навсегда оставалась в папке наблюдения. Больше битых байтов — файл, скорее
# всего, не в UTF-8: решает обычный перебор кодировок.
MAX_BROKEN_UTF8_BYTES = 64


def _utf8_with_few_broken_bytes(raw: bytes, declared: Optional[str]) -> Optional[str]:
    """Текст UTF-8-файла с битыми байтами как суррогатами — или None."""
    if declared and norm_encoding(declared) not in ('utf8', 'utf8sig'):
        return None
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return None
    text = raw.decode('utf-8', errors='surrogateescape')
    broken = sum(1 for ch in text if '\udc80' <= ch <= '\udcff')
    if not broken or broken > MAX_BROKEN_UTF8_BYTES:
        return None
    return text


def _is_strict_utf8(raw: bytes) -> bool:
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError:
        return False
    return True


def _detect_optimal_workers(path: Path) -> int:
    """Определить оптимальное число потоков по типу диска."""
    try:
        anchor = str(path.resolve())
        # UNC-путь \\server\share — точно сеть
        if anchor.startswith('\\\\'):
            return 12
        drive = path.resolve().anchor  # например "C:\\" или "Z:\\"
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive)
        # 4 = DRIVE_REMOTE (mapped network drive)
        if drive_type == 4:
            return 12
        # 3 = DRIVE_FIXED (SSD/HDD), 2 = DRIVE_REMOVABLE
        # Для HDD конкурентный доступ вреден — используем 1.
        # Отличить SSD от HDD без WMI сложно, поэтому консервативно: 4.
        # На SSD это нейтрально, на HDD — приемлемо.
        return 4
    except Exception:
        return 4



class GenreAssignmentService:
    """Сервис для присвоения жанра FB2 файлам."""
    
    # Namespaces для FB2
    FB2_NAMESPACE = 'http://www.gribuser.ru/xml/fictionbook/2.0'
    
    def __init__(self, logger=None, codes_recorder=None):
        """Инициализация сервиса.

        codes_recorder(fb2_path, content, batch) — вызывается с исходным
        текстом файла ПЕРЕД переписыванием <genre>: память автосинхронизации
        (library_memory) запоминает исходные коды, которые после этого
        в файле уже не восстановить. batch — папка, которой назначают жанр
        (None при назначении отдельным файлам).
        """
        self.logger = logger if logger is not None else Logger()
        self.codes_recorder = codes_recorder
        self.processed_count = 0
    
    def assign_genre_to_folder(
        self,
        folder_path: str,
        genre_name: str,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
        completion_callback: Optional[Callable[[int], None]] = None
    ) -> int:
        """
        Присвоить жанр всем FB2 файлам в папке (рекурсивно).
        
        Args:
            folder_path: Путь к папке с FB2 файлами
            genre_name: Название жанра для присвоения
            progress_callback: Функция для обновления прогресса
                Вызывается как: progress_callback(current, total, filename)
            completion_callback: Функция для завершения
                Вызывается как: completion_callback(count)
        
        Returns:
            Количество обработанных файлов
        """
        # Validate input
        if not folder_path or not str(folder_path).strip():
            self.logger.log("ОШИБКА: folder_path не задан или пуст!")
            return 0
        
        if not genre_name or not str(genre_name).strip():
            self.logger.log("ОШИБКА: genre_name не задан или пуст!")
            return 0
        
        # pathlib.Path already handles '/' on both Windows and POSIX; forcing
        # backslashes here broke every lookup on Linux deployments (folder.exists()
        # always False, since '\' is just a regular filename character on POSIX).
        folder_path_normalized = str(folder_path).strip()

        folder = Path(folder_path_normalized)
        
        if not folder.exists():
            self.logger.log(f"Папка не найдена: {folder_path_normalized}")
            return 0
        
        self.logger.log(f"Папка сканирования: {folder_path_normalized}")
        self.logger.log("Поиск файлов (рекурсивно)...")
        
        # Найти все FB2 файлы (*.fb2 покрывает оба случая на Windows)
        fb2_files = list(dict.fromkeys(fb2_rglob(folder) + list(folder.rglob('*.FBZ'))))
        
        self.logger.log(f"Найдено файлов: {len(fb2_files)}")
        
        if fb2_files:
            for fb2_file in fb2_files[:5]:  # Показать первые 5
                self.logger.log(f"  - {fb2_file.relative_to(folder)}")
            if len(fb2_files) > 5:
                self.logger.log(f"  ... и ещё {len(fb2_files) - 5} файлов")
        
        if not fb2_files:
            self.logger.log(f"FB2 файлы не найдены в {folder_path}")
            return 0
        
        max_workers = _detect_optimal_workers(folder)
        self.logger.log(
            f"Начато присвоение жанра '{genre_name}' для {len(fb2_files)} файлов "
            f"(потоков: {max_workers})"
        )

        self.processed_count = 0
        total = len(fb2_files)
        completed = [0]  # изменяемый счётчик для замыкания
        lock = threading.Lock()

        def _process(fb2_path: Path):
            ok = self._assign_genre_to_file(fb2_path, genre_name, batch=folder_path_normalized)
            with lock:
                completed[0] += 1
                idx = completed[0]
                if progress_callback:
                    progress_callback(idx, total, fb2_path.name)
                if ok:
                    self.processed_count += 1
                    self.logger.log(f"  [{idx}/{total}] Жанр присвоен: {fb2_path.name}")
                else:
                    self.logger.log(f"  [{idx}/{total}] ОШИБКА: {fb2_path.name}")
            return ok

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_process, p) for p in fb2_files]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as e:
                    self.logger.log(f"  ОШИБКА потока: {e}")

        self.logger.log(f"Завершено! Жанр изменен у {self.processed_count} файлов")
        
        if completion_callback:
            completion_callback(self.processed_count)

        return self.processed_count

    def assign_genre_to_files(
        self,
        file_paths: List[str],
        genre_name: str,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
    ) -> Dict[str, bool]:
        """Присвоить жанр явному списку файлов (не рекурсивный обход папки).

        В отличие от ``assign_genre_to_folder`` — для точечного присвоения
        разным файлам ОДНОЙ папки (напр. разножанрового сборника) разных
        целевых жанров: каждый вызов затрагивает только переданные файлы.

        Args:
            file_paths: Абсолютные пути к FB2/FBZ файлам.
            genre_name: Название жанра для присвоения.
            progress_callback: Вызывается как progress_callback(current, total, filename).

        Returns:
            {абсолютный_путь: успех} — по одной записи на каждый переданный файл.
        """
        if not genre_name or not str(genre_name).strip():
            self.logger.log("ОШИБКА: genre_name не задан или пуст!")
            return {str(p): False for p in file_paths}

        paths = [Path(p) for p in file_paths]
        total = len(paths)
        results: Dict[str, bool] = {}
        completed = [0]
        lock = threading.Lock()

        def _process(fb2_path: Path):
            ok = self._assign_genre_to_file(fb2_path, genre_name)
            with lock:
                completed[0] += 1
                idx = completed[0]
                if progress_callback:
                    progress_callback(idx, total, fb2_path.name)
            return ok

        max_workers = min(8, max(1, total))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_to_path = {pool.submit(_process, p): p for p in paths}
            for fut in as_completed(future_to_path):
                p = future_to_path[fut]
                try:
                    results[str(p)] = fut.result()
                except Exception as e:
                    self.logger.log(f"  ОШИБКА потока: {e}")
                    results[str(p)] = False

        return results

    def _assign_genre_to_file(self, fb2_path: Path, genre_name: str, batch: Optional[str] = None) -> bool:
        """
        Присвоить жанр одному FB2 файлу.
        
        Логика:
        1. Прочитать XML
        2. Найти все теги <genre> в разделе <description>/<title-info>
        3. Удалить все найденные теги <genre>
        4. Добавить один новый тег <genre> с выбранным жанром
        5. Сохранить файл
        
        Args:
            fb2_path: Путь к FB2 файлу
            genre_name: Название жанра
        
        Returns:
            True если успешно, False при ошибке
        """
        try:
            # ZIP (FBZ или .fb2.zip) — работаем с XML внутри архива и пишем
            # его обратно в тот же архив; иначе — с самим файлом.
            content = None
            content_encoding = 'utf-8'  # default; overridden below
            write_errors = 'replace'    # 'surrogateescape' — битые байты UTF-8 как есть
            zip_inner = None
            io_path = long_path(fb2_path)
            if zipfile.is_zipfile(io_path):
                with zipfile.ZipFile(io_path, 'r') as zf:
                    xml_files = [f for f in zf.namelist() if f.lower().endswith(('.xml', '.fb2'))]
                    if not xml_files:
                        self.logger.log(f"ОШИБКА: {fb2_path} - в архиве не найдены XML файлы")
                        return False

                    # Баг №97: без проверки размера крошечный по
                    # размеру .fb2.zip с огромным заявленным
                    # распакованным размером (zip-bomb) полностью
                    # разворачивался бы в память.
                    info = zf.getinfo(xml_files[0])
                    if info.file_size > MAX_FB2_UNCOMPRESSED_SIZE:
                        self.logger.log(
                            f"ОШИБКА: {fb2_path} - '{xml_files[0]}' в архиве "
                            f"объявляет {info.file_size} байт распакованным "
                            f"(> {MAX_FB2_UNCOMPRESSED_SIZE}) - похоже на zip-bomb, отказ"
                        )
                        return False
                    zip_inner = xml_files[0]
                    raw_bytes = zf.read(zip_inner)
            else:
                raw_bytes = io_path.read_bytes()

            # Декодирование (одинаково для файла и XML из архива)
            if content is None:

                # Определение кодировки из XML declaration, если указана
                declared_encoding = None
                decl_match = re.search(br'<\?xml[^>]*encoding\s*=\s*["\']([^"\']+)["\']', raw_bytes, re.IGNORECASE)
                if decl_match:
                    try:
                        declared_encoding = decl_match.group(1).decode('ascii', errors='ignore')
                    except Exception:
                        declared_encoding = None

                # Список испытания кодировок (первой ставим объявленную, если есть)
                enc_candidates = []
                # UTF-16 с BOM: декларация в байтах не находится (байты через ноль).
                if raw_bytes[:2] in (b'\xff\xfe', b'\xfe\xff'):
                    enc_candidates.append('utf-16')
                if declared_encoding:
                    enc_candidates.append(declared_encoding)

                enc_candidates.extend(['utf-8-sig', 'utf-8', 'cp1251', 'latin-1'])

                seen_encodings = set()
                # Декларация врёт (encoding="latin-1" при тексте в UTF-8) — UTF-8 сразу.
                good_content = decode_mislabeled_utf8(raw_bytes, declared_encoding)
                if good_content is not None:
                    content_encoding = 'utf-8'
                elif not _is_strict_utf8(raw_bytes):
                    good_content = _utf8_with_few_broken_bytes(raw_bytes, declared_encoding)
                    if good_content is not None:
                        content_encoding = 'utf-8'
                        write_errors = 'surrogateescape'

                # Первая попытка - строгий декод, не потеряв символы
                for encoding in enc_candidates if good_content is None else ():
                    if not encoding or encoding.lower() in seen_encodings:
                        continue
                    seen_encodings.add(encoding.lower())
                    try:
                        candidate = raw_bytes.decode(encoding, errors='strict')
                    except (LookupError, UnicodeDecodeError):
                        continue
                    if candidate.strip().startswith('<?xml') or candidate.strip().startswith('<'):
                        good_content = candidate
                        content_encoding = encoding
                        break

                # Вторая попытка - более мягкая, если строгая не сработала
                if good_content is None:
                    for encoding in enc_candidates:
                        if not encoding or encoding.lower() in seen_encodings:
                            continue
                        seen_encodings.add(encoding.lower())
                        try:
                            candidate = raw_bytes.decode(encoding, errors='replace')
                        except (LookupError, UnicodeDecodeError):
                            continue
                        if candidate.strip().startswith('<?xml') or candidate.strip().startswith('<'):
                            good_content = candidate
                            content_encoding = encoding
                            break

                content = good_content

                if content is None:
                    self.logger.log(f"ОШИБКА: {fb2_path} - не удалось прочитать с известными кодировками")
                    return False

                # Если мы прочитали с заменой символов, попробуем не терять данные: дать предпочтение cp1251 для файла с явно cp1251 xml
                if declared_encoding and declared_encoding.lower() in ['cp1251', 'windows-1251'] and content_encoding not in ['cp1251', 'windows-1251']:
                    try:
                        content_cp = raw_bytes.decode('cp1251', errors='strict')
                        if content_cp.strip().startswith('<?xml') or content_cp.strip().startswith('<'):
                            content = content_cp
                            content_encoding = 'cp1251'
                        
                    except UnicodeDecodeError:
                        pass
            
            # Проверить, что это валидный XML
            content_stripped = content.strip()
            if not content_stripped.startswith('<?xml') and not content_stripped.startswith('<'):
                self.logger.log(f"ОШИБКА: {fb2_path} - не валидный XML файл")
                return False
            
            if self.codes_recorder is not None:
                try:
                    self.codes_recorder(fb2_path, content, batch)
                except Exception as e:  # память — не повод срывать назначение жанра
                    self.logger.log(f"Не записаны исходные коды {fb2_path.name}: {e}")

            # Используем чистый regex подход вместо ElementTree, чтобы избежать проблем
            # с undefined namespace prefixes - это более надежно для malformed FB2 файлов
            has_bom = content.startswith('\ufeff')
            
            # Жанры меняются ТОЛЬКО внутри <title-info>: раньше regex вырезал
            # <genre> по всему документу, включая <src-title-info> (жанры
            # оригинала у переводной книги). Новый тег встаёт на место первого
            # старого (по схеме FB2 жанры идут в начале title-info) и с тем же
            # префиксом пространства имён, что и сам <title-info>.
            title_info = re.search(
                r'(<(?:([\w.-]+):)?title-info\b[^>]*>)(.*?)(</(?:[\w.-]+:)?title-info\s*>)',
                content, re.DOTALL,
            )
            if not title_info:
                self.logger.log(f"ОШИБКА: {fb2_path} - не найден раздел <title-info>")
                return False

            prefix = f"{title_info.group(2)}:" if title_info.group(2) else ""
            body = title_info.group(3)
            genre_re = re.compile(r'[ \t]*<(?:[\w.-]+:)?genre\b[^>]*>.*?</(?:[\w.-]+:)?genre\s*>[ \t]*\r?\n?', re.DOTALL)
            first = genre_re.search(body)
            insert_at = first.start() if first else 0
            body = genre_re.sub('', body[:insert_at]) + genre_re.sub('', body[insert_at:])
            new_genre_tag = f'<{prefix}genre>{html.escape(genre_name)}</{prefix}genre>'
            if first:
                indent = re.match(r'[ \t]*', first.group(0)).group(0)
                new_genre_tag = f'{indent}{new_genre_tag}\n'
            body = body[:insert_at] + new_genre_tag + body[insert_at:]
            result_text = (
                content[:title_info.start(3)] + body + content[title_info.end(3):]
            )
            
            # Сохранить файл с ОРИГИНАЛЬНОЙ кодировкой (не меняем ео на UTF-8)
            # Обновляем XML-декларацию если кодировка изменилась
            if content_encoding.lower().replace('-', '').replace('_', '') in ('utf8', 'utf8sig'):
                # Уже UTF-8: просто записываем с BOM если был. Декларация
                # могла объявлять другое (encoding="latin-1" при тексте в
                # UTF-8) — исправляется на записанное.
                encoding_to_write: str = 'utf-8-sig' if has_bom else 'utf-8'
                if declared_encoding and norm_encoding(declared_encoding) not in ('utf8', 'utf8sig'):
                    result_text = set_xml_encoding(result_text, 'utf-8')
            else:
                # Не-UTF-8 (например cp1251): обновить XML-декларацию и записать обратно
                result_text = re.sub(
                    r'(<\?xml[^>]*encoding\s*=\s*["\'])[^"\']+(["\'])',
                    lambda m: m.group(1) + content_encoding + m.group(2),
                    result_text, count=1
                )
                encoding_to_write = content_encoding

            # Пишем во временный файл рядом и атомарно подменяем оригинал —
            # если процесс прервётся посреди записи (например, ассайн жанра
            # на большой папке не уложился в таймаут воркера gunicorn),
            # оригинальный файл останется целым вместо усечённого/битого.
            #
            # Пишем байты, а не текст: текстовый режим на Windows превращал
            # каждый "\r\n" исходника в "\r\r\n".
            # \u0411\u0430\u0433 \u2116139: \u00ab\u041a\u0443\u0432\u0430\u0439\u043a\u043e\u0432\u0430 \u0410\u043d\u043d\u0430 - \u0425\u0435\u043b\u043b\u0438\u0430\u043d\u0430 \u0412\u0430\u043b\u0430\u043d\u0434\u0438 1\u2026\u00bb \u2014 \u043f\u043e\u0432\u0440\u0435\u0436\u0434\u0451\u043d\u043d\u044b\u0439
            # \u0444\u0430\u0439\u043b \u0438\u0437 \u043e\u0431\u0440\u044b\u0432\u043a\u043e\u0432 \u0442\u0440\u0451\u0445 FB2 \u0441 \u0440\u0430\u0437\u043d\u044b\u043c\u0438 \u043a\u043e\u0434\u0438\u0440\u043e\u0432\u043a\u0430\u043c\u0438, \u043f\u0435\u0440\u0432\u044b\u0439 \u043e\u0431\u044a\u044f\u0432\u043b\u0435\u043d
            # encoding="latin-1". \u0412 latin-1 \u043a\u0438\u0440\u0438\u043b\u043b\u0438\u0446\u044b \u043d\u0435\u0442, \u0438 errors='replace'
            # \u043d\u0438\u0436\u0435 \u043c\u043e\u043b\u0447\u0430 \u0437\u0430\u043f\u0438\u0441\u044b\u0432\u0430\u043b \u0436\u0430\u043d\u0440 \u043a\u0430\u043a \u00ab??????????\u00bb. \u0416\u0430\u043d\u0440, \u043a\u043e\u0442\u043e\u0440\u044b\u0439 \u043d\u0435
            # \u043a\u043e\u0434\u0438\u0440\u0443\u0435\u0442\u0441\u044f \u0432 \u043a\u043e\u0434\u0438\u0440\u043e\u0432\u043a\u0435 \u0444\u0430\u0439\u043b\u0430, \u2014 \u043e\u0448\u0438\u0431\u043a\u0430, \u0444\u0430\u0439\u043b \u043d\u0435 \u0442\u0440\u043e\u0433\u0430\u0435\u043c.
            try:
                genre_name.encode(encoding_to_write)
            except (UnicodeEncodeError, LookupError):
                self.logger.log(
                    f"\u041e\u0428\u0418\u0411\u041a\u0410: {fb2_path} - \u0436\u0430\u043d\u0440 \u00ab{genre_name}\u00bb \u043d\u0435\u043b\u044c\u0437\u044f \u0437\u0430\u043f\u0438\u0441\u0430\u0442\u044c \u0432 \u043a\u043e\u0434\u0438\u0440\u043e\u0432\u043a\u0435 "
                    f"\u0444\u0430\u0439\u043b\u0430 ({encoding_to_write}); \u0444\u0430\u0439\u043b, \u0432\u0435\u0440\u043e\u044f\u0442\u043d\u043e, \u043f\u043e\u0432\u0440\u0435\u0436\u0434\u0451\u043d \u2014 \u043d\u0435 \u0438\u0437\u043c\u0435\u043d\u0451\u043d"
                )
                return False
            if has_bom:
                result_text = result_text.lstrip('\ufeff')
            data = result_text.encode(encoding_to_write, errors=write_errors)
            tmp_path = io_path.with_name(io_path.name + '.tmp')
            try:
                with open(tmp_path, 'wb') as out:
                    if zip_inner is not None:
                        with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                            zf.writestr(zip_inner, data)
                    else:
                        out.write(data)
                os.replace(tmp_path, io_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            return True
        
        except Exception as e:
            self.logger.log(f"Ошибка при обработке {fb2_path}: {str(e)}")
            return False


if __name__ == '__main__':
    service = GenreAssignmentService()
    print("GenreAssignmentService инициализирован")
