"""Файловые операции и анализ диска."""
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import time

from _actions import register
from _config import PUBLIC_TOOLS_DIR, MY_DIR, PROFILES_DIR, AGENT_NAME
from _utils import log
from _ps import run_with_wait

# ============================================================
#  запрет на запись в системные папки
# ============================================================

_FORBIDDEN_WRITE_PREFIXES = [
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
]


def _check_write_path(path_str):
    """True/'' если писать можно, иначе False/сообщение."""
    if not path_str:
        return False, "пустой путь"
    try:
        p = str(Path(path_str).resolve()).lower().replace("/", "\\")
    except Exception as e:
        return False, f"неверный путь: {e}"
    for prefix in _FORBIDDEN_WRITE_PREFIXES:
        if p.startswith(prefix.lower()):
            return False, prefix
    return True, ""


_CYR_RE = re.compile(r'[а-яА-ЯёЁ]')


_LAT_RE = re.compile(r'[a-zA-Z]')


_HINT_EN = "\n\n⚠️ ЗАДАЧА: ПЕРЕВЕСТИ НА РУССКИЙ И ЗАМЕНИТЬ ФАЙЛ"


_HINT_EXTS = {".txt", ".md"}



def _is_foreign_profile(path_str):
    """True, если путь ведёт в чужой профиль (не текущего агента)."""
    try:
        from _config import PROFILES_DIR, AGENT_NAME
        p = str(Path(path_str).resolve()).lower().replace("/", "\\")
        pd = str(PROFILES_DIR.resolve()).lower().replace("/", "\\")
        if not p.startswith(pd + "\\"):
            return False
        rel = p[len(pd) + 1:]
        agent = rel.split("\\", 1)[0]
        return bool(agent) and agent != str(AGENT_NAME).lower()
    except Exception:
        return False


def _should_hint_english(path):
    """True, если для этого файла имеет смысл подсказка о переводе."""
    ext = os.path.splitext(str(path))[1].lower()
    return ext in _HINT_EXTS


def _is_secret_file(path):
    """True, если файл — приватный ключ или хранилище API-ключей."""
    name = os.path.basename(str(path)).lower()
    if name == "api_keys.example.json":
        return False
    return (
        name.endswith("private_key.pem")
        or name in {"api_keys.json", ".env", "secrets.json", "credentials.json"}
        or (name.startswith("api_keys") and name.endswith(".json"))
    )


def _is_mostly_english(text: str) -> bool:
    """True, если файл реально английский (кириллицы почти нет).

    Смешанные файлы (русские комменты + английские термины/код)
    НЕ считаются английскими, hint не показываем.
    """
    if not text:
        return False
    cyr = len(_CYR_RE.findall(text))
    lat = len(_LAT_RE.findall(text))
    total = cyr + lat
    if total < 50:          # слишком короткий, не гадаем
        return False
    if cyr >= 5:            # есть заметная кириллица — это не английский
        return False
    return (lat / total) > 0.98


# ------------------------------------------------------------
#  бинарные расширения: содержимое не читается как текст
# ------------------------------------------------------------
_BINARY_EXT = {
    # документы (не plain text)
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".odt", ".ods", ".odp", ".rtf", ".epub",
    # изображения (svg — текстовый XML, поэтому его тут нет)
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tiff",
    ".tif", ".ico", ".heic", ".heif", ".raw",
    # архивы
    ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz",
    ".tgz", ".tbz2",
    # исполняемые / скомпилированные
    ".exe", ".dll", ".so", ".dylib", ".bin", ".pyc", ".pyo",
    ".o", ".a", ".class", ".jar", ".msi", ".com",
    # медиа
    ".mp3", ".mp4", ".avi", ".mov", ".mkv", ".wav", ".flac",
    ".ogg", ".webm", ".m4a", ".wma", ".wmv", ".flv",
    # базы данных
    ".db", ".sqlite", ".sqlite3", ".mdb", ".accdb",
    # образы дисков, пакеты
    ".iso", ".img", ".dmg", ".apk", ".deb", ".rpm",
}


def _looks_binary(path, sample_size=8192):
    """Эвристика: похож ли файл на бинарный. Возвращает (is_binary, reason)."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext in _BINARY_EXT:
        return True, "расширение " + ext
    try:
        with open(path, "rb") as f:
            head = f.read(sample_size)
    except Exception:
        return False, ""
    if not head:
        return False, ""
    if chr(0).encode("latin-1") in head:
        return True, "нулевые байты в начале"
    printable = 0
    for b in head:
        if b in (0x09, 0x0A, 0x0D) or 0x20 <= b <= 0x7E or b >= 0x80:
            printable += 1
    if printable / len(head) < 0.85:
        return True, "много непечатных символов"
    return False, ""


def _binary_redirect_msg(path, size=None):
    """Сообщение-редирект для бинарного файла."""
    _win = str(path).replace("/", chr(92))
    head = "📦 " + str(path)
    if size is not None:
        if size > 1024 * 1024:
            head += " — " + format(size / (1024 * 1024), ".2f") + " МБ (" + str(size) + " байт)"
        elif size > 1024:
            head += " — " + format(size / 1024, ".2f") + " КБ (" + str(size) + " байт)"
        else:
            head += " — " + str(size) + " байт"
    ext = os.path.splitext(str(path))[1].lower()
    ext_label = ext if ext else "без расширения"
    j1 = '{"прочитать_полностью": {"путь": "' + _win + '"}}'
    lines = [
        head,
        "   Это бинарный файл (" + ext_label + ") — как текст не читается.",
        "",
        "Открыть в контекст целиком:",
        "```text",
        j1,
        "```",
    ]
    _img_ext = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
                ".tiff", ".tif", ".ico", ".heic", ".heif"}
    if ext in _img_ext:
        j2 = '{"анализ_изображения": {"путь": "' + _win + '"}}'
        lines += [
            "",
            "Метаданные изображения (размер, разрешение, EXIF):",
            "```text",
            j2,
            "```",
        ]
    return chr(10).join(lines)


@register(["читать", "прочитать", "прочитай", "прочитать_файл", "читать_файл", "читать_строки", "прочитать_строки", "строки"])
def read_(args):
    """Прочитать файл или показать содержимое папки.

    Поведение:
      • файл < 1 КБ — вернёт текст целиком;
      • файл ≥ 1 КБ — вернёт размер и подсказку использовать
        "прочитать_полностью" или "читать_по_кб";
      • папка — вернёт листинг (как "список_файлов");
      • если указаны начало / конец / строк — вернёт только эти строки.

    Параметры:
      путь      — путь к файлу или папке (обязательный)
      кодировка — принудительная (по умолчанию utf-8, с fallback)
      скрытые   — если true, показывать скрытые файлы (для папок)
      начало    — с какой строки читать; отрицательное — с конца файла (алиас: с_строки)
      конец     — по какую строку читать включительно; отрицательное — с конца (алиас: по_строку)
      строк     — сколько строк прочитать от начала (алиасы: количество_строк, число_строк, лимит)
      скролл    — номер блока по КБ (делегирует в читать_по_кб), алиас: страница
      поиск     — строка поиска по содержимому (делегирует в осмотреть)

    Примеры:
      {"читать": {"путь": "C:/log.txt"}}
      {"читать": {"путь": "E:/Jericho", "скрытые": true}}
      {"читать": {"путь": "E:/data.csv", "кодировка": "cp1251"}}
      {"читать": {"путь": "E:/Readme.txt", "начало": 135, "конец": 150}}
      {"читать": {"путь": "E:/Readme.txt", "начало": 135, "строк": 20}}
    """
    from _actions.tools_files import read_file
    path = args.get("путь") or args.get("файл") or ""
    if not path:
        return "Укажите 'путь'."

    if _is_secret_file(path):
        return ("⛔ Чтение файла секретов заблокировано. "
                "Для проверки и управления API-ключами используйте команду {\"настроить\": {}}.")

    _search = args.get("поиск") if "поиск" in args else args.get("ключевые_слова")
    if _search is not None:
        from _actions.files_extra import inspect
        _inspect_args = dict(args)
        _inspect_args["путь"] = path
        _inspect_args["ключевые_слова"] = _search
        return inspect(_inspect_args)

    if os.path.isdir(path):
        return list_files({"путь": path, "скрытые": args.get("скрытые", False)})

    if not os.path.exists(path):
        _name = os.path.basename(path)
        _parent = os.path.dirname(os.path.dirname(path)) or os.path.dirname(path) or "."
        _drive = "E:/"
        if len(path) > 3 and path[1:3] in (":/", ":\\"):
            _drive = path[:3]
        return (
            f"❌ Файл не найден: {path}\n"
            f"\n💡 Поискать этот файл в других папках:\n"
            f'  {{"найти_файл": {{"корень": "{_parent}", "имя": "{_name}"}}}}\n'
            f'  {{"найти_файл": {{"корень": "{_drive}", "имя": "{_name}"}}}}'
        )

    # Делегирование в читать_по_кб при передаче скролл / страница
    if args.get("скролл") is not None or args.get("страница") is not None:
        return read_kb(args)

    # --- НОВОЕ: чтение по строкам ---
    start_line = args.get("начало") if args.get("начало") is not None else args.get("с_строки")
    end_line = args.get("конец") if args.get("конец") is not None else args.get("по_строку")
    lines_count = args.get("строк")
    if lines_count is None:
        lines_count = args.get("количество_строк")
    if lines_count is None:
        lines_count = args.get("число_строк")
    if lines_count is None:
        lines_count = args.get("лимит")

    if start_line is not None or end_line is not None or lines_count is not None:
        try:
            raw_start = int(start_line) if start_line is not None else 1
            raw_end = int(end_line) if end_line is not None else None
            raw_count = int(lines_count) if lines_count is not None else None
            if raw_count is not None and raw_count <= 0:
                return "❌ Параметр 'строк' должен быть больше 0."

            from collections import deque
            encoding = args.get("кодировка") or "utf-8"

            if (raw_start is not None and raw_start < 0) or (raw_end is not None and raw_end < 0):
                with open(path, "r", encoding=encoding, errors="replace") as f:
                    all_lines = f.readlines()
                total_lines = len(all_lines)
                if total_lines == 0:
                    return f"⚠️ Файл {path} пуст."
                start = max(1, total_lines + raw_start + 1) if raw_start < 0 else max(1, raw_start)
                if raw_end is not None:
                    end = (total_lines + raw_end + 1) if raw_end < 0 else raw_end
                elif raw_count is not None:
                    end = start + raw_count - 1
                else:
                    end = total_lines
                if end < start:
                    return "❌ Параметр 'конец' не может быть меньше 'начало'."
                lines_out = all_lines[start - 1:end]
                tail_buf = deque([(i, all_lines[i - 1]) for i in range(max(1, total_lines - 49), total_lines + 1)], maxlen=50)
            else:
                start = max(1, raw_start)
                if raw_end is not None:
                    end = raw_end
                elif raw_count is not None:
                    end = start + raw_count - 1
                else:
                    end = None
                if end is not None and end < start:
                    return "❌ Параметр 'конец' не может быть меньше 'начало'."
                want = (end - start + 1) if (end is not None and end >= start) else 50
                tail_buf = deque(maxlen=want)
                lines_out = []
                total_lines = 0
                with open(path, "r", encoding=encoding, errors="replace") as f:
                    for i, line in enumerate(f, 1):
                        total_lines = i
                        tail_buf.append((i, line))
                        if i >= start:
                            if end is None or i <= end:
                                lines_out.append(line)

            _pad = len(str(total_lines))
            if not lines_out:
                if total_lines == 0:
                    return f"⚠️ Файл {path} пуст."
                t_start = tail_buf[0][0]
                t_end = tail_buf[-1][0]
                tail_text = "".join(f"{idx:>{_pad}} | {ln}" for idx, ln in tail_buf)
                return (
                    f"⚠️ Диапазон [{start}-{end if end else 'до конца'}] вне границ (всего {total_lines} строк). "
                    f"Показаны последние строки [{t_start}-{t_end}]:\n" + tail_text
                )
            
            _actual_end = min(end, total_lines) if end else total_lines
            _numbered = "".join(
                f"{idx:>{_pad}} | {ln}" for idx, ln in enumerate(lines_out, start)
            )
            _win_p = str(path).replace("/", "\\")
            if start > 1 or _actual_end < total_lines:
                try:
                    _kb_sz = max(1, round(os.path.getsize(path) / 1024))
                except Exception:
                    _kb_sz = 1
                _full_hint = f'💡 Весь файл ({total_lines} строк, {_kb_sz} КБ): {{"прочитать_полностью": {{"путь": "{_win_p}"}}}}'
                return f"📄 {path} | {_full_hint}\n" + _numbered
            return f"📄 {path} ({total_lines} строк):\n" + _numbered
        except ValueError:
            return "❌ Параметры 'начало' и 'конец' должны быть целыми числами."
    # --- КОНЕЦ НОВОГО ---

    size = os.path.getsize(path)
    KB = 1024

    _is_bin, _ = _looks_binary(path)
    if _is_bin:
        return _binary_redirect_msg(path, size)

    if size <= KB:
        try:
            with open(path, "r",
                      encoding=args.get("кодировка") or "utf-8",
                      errors="replace") as f:
                text = f.read()
        except Exception as e:
            return f"❌ Ошибка чтения: {e}"
        if not text:
            return f"📄 Файл пустой: {path} (0 байт)"
        if _should_hint_english(path) and _is_mostly_english(text):
            text += _HINT_EN
        return text

    # файл больше 1 КБ: показываем первые 1 КБ + подсказки
    try:
        with open(path, "rb") as f:
            head = f.read(KB)
        text = head.decode(args.get("кодировка") or "utf-8", errors="replace")
    except Exception as e:
        return f"❌ Ошибка чтения: {e}"

    size_kb = size / KB
    header = (f"📦 {path} — {size_kb:.2f} КБ ({size} байт), "
              f"показаны первые 1 КБ:\n" + "-" * 50 + "\n")
    _win = str(path).replace("/", "\\")
    _has_ext = bool(os.path.splitext(str(path))[1])
    _footer_parts = [
        "\n\n▶ Дальше: ```text",
        f'{{"читать_по_кб": {{"путь": "{_win}", "кб": 1, "скролл": 1}}}}',
        "```",
    ]
    if _has_ext:
        _footer_parts += [
            "   Полностью: ```text",
            f'{{"прочитать_полностью": {{"путь": "{_win}"}}}}',
            "```",
        ]
    footer = "\n".join(_footer_parts)
    if _should_hint_english(path) and _is_mostly_english(text):
        text += _HINT_EN
    return header + text + footer


_SUPPORTED_CATEGORIES = [
    ("📄 Документы", ["PDF", "DOC", "DOCX", "XLS", "XLSX", "PPT", "PPTX",
                      "ODT", "ODS", "ODP", "RTF", "TXT", "MD", "CSV",
                      "JSON", "XML", "YAML", "YML", "TEX", "LOG", "INI",
                      "CFG", "CONF"]),
    ("🖼️ Изображения", ["PNG", "GIF", "JPG", "JPEG", "SVG", "BMP", "WEBP",
                        "TIFF", "TIF", "ICO", "HEIC"]),
    ("💻 Код", ["PY", "JS", "TS", "JSX", "TSX", "CSS", "SCSS", "SASS",
                "LESS", "HTML", "HTM", "C", "CPP", "CC", "H", "HPP",
                "CS", "JAVA", "GO", "RS", "RB", "PHP", "SWIFT", "KT",
                "SH", "BASH", "PS1", "BAT", "CMD", "SQL", "R", "LUA",
                "PL", "VUE", "SVELTE"]),
    ("Проекты и конфиги", ["CSPROJ", "SLN", "XML", "CONFIG", "PROPS", "TARGETS", "NUSPEC"]),
]


_SUPPORTED_EXT = set()
for _cat, _exts in _SUPPORTED_CATEGORIES:
    for _e in _exts:
        _SUPPORTED_EXT.add("." + _e.lower())

_IMAGE_EXT_SET = {
    ".png", ".gif", ".jpg", ".jpeg", ".svg", ".bmp",
    ".webp", ".tiff", ".tif", ".ico", ".heic",
}
_READ_FULL_TEXT_LIMIT = 110 * 1024  # 110 КБ суммарно на не-графические файлы


def _filter_read_full_by_limit(paths):
    """Отбирает файлы под лимит 110 КБ на сумму не-графических файлов.
    Картинки (_IMAGE_EXT_SET) не учитываются и проходят всегда.
    При превышении 110 КБ отбрасывает начиная с самых больших, пока сумма <= 110 КБ.
    Возвращает (kept_paths, dropped_list_of_tuples(path, size_bytes))."""
    items = []
    text_items = []
    for idx, p in enumerate(paths):
        clean = re.sub(r"\.bak(?:[._][^/\\]*)?$", "", str(p), flags=re.IGNORECASE)
        ext = os.path.splitext(clean)[1].lower()
        is_img = ext in _IMAGE_EXT_SET
        try:
            sz = 0 if is_img else os.path.getsize(p)
        except Exception:
            sz = 0
        items.append((idx, p, is_img, sz))
        if not is_img:
            text_items.append((idx, p, sz))

    total_text = sum(sz for _, _, sz in text_items)
    if total_text <= _READ_FULL_TEXT_LIMIT:
        return list(paths), []

    dropped_idx = set()
    dropped = []
    # Убираем начиная с самых больших, пока сумма не станет <= 110 КБ
    for idx, p, sz in sorted(text_items, key=lambda x: x[2], reverse=True):
        if total_text <= _READ_FULL_TEXT_LIMIT:
            break
        total_text -= sz
        dropped_idx.add(idx)
        dropped.append((p, sz))

    kept = [p for idx, p, _, _ in items if idx not in dropped_idx]
    return kept, dropped


def _copy_file_to_clipboard(paths):
    """Кладёт в буфер ссылку на файл(ы) через CF_HDROP — как Ctrl+C в проводнике.
    Принимает строку или список. Возвращает True/False."""
    if isinstance(paths, str):
        paths = [paths]
    paths = [os.path.abspath(str(p).strip()) for p in (paths or []) if str(p).strip()]
    if not paths:
        return False
    if os.name == "nt":
        try:
            import ctypes as _ct
            from ctypes import wintypes as _wt
            CF_HDROP = 15
            GMEM_MOVEABLE = 0x0002
            GMEM_ZEROINIT = 0x0040
            # DROPFILES (20 байт): pFiles=20, pt=(0,0), fNC=0, fWide=1 (UTF-16LE)
            header = (20).to_bytes(4, "little") + b"\x00" * 12 + (1).to_bytes(4, "little")
            body = ("\x00".join(paths) + "\x00\x00").encode("utf-16le")
            payload = header + body

            user32 = _ct.windll.user32
            kernel32 = _ct.windll.kernel32
            kernel32.GlobalAlloc.argtypes = [_wt.UINT, _ct.c_size_t]
            kernel32.GlobalAlloc.restype = _wt.HGLOBAL
            kernel32.GlobalLock.argtypes = [_wt.HGLOBAL]
            kernel32.GlobalLock.restype = _wt.LPVOID
            kernel32.GlobalUnlock.argtypes = [_wt.HGLOBAL]
            kernel32.GlobalFree.argtypes = [_wt.HGLOBAL]
            user32.OpenClipboard.argtypes = [_wt.HWND]
            user32.SetClipboardData.argtypes = [_wt.UINT, _wt.HANDLE]
            user32.SetClipboardData.restype = _wt.HANDLE

            hglob = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(payload))
            if hglob:
                ptr = kernel32.GlobalLock(hglob)
                if ptr:
                    _ct.memmove(ptr, payload, len(payload))
                    kernel32.GlobalUnlock(hglob)
                    opened = False
                    for _ in range(10):
                        if user32.OpenClipboard(None):
                            opened = True
                            break
                        time.sleep(0.01)
                    if opened:
                        try:
                            user32.EmptyClipboard()
                            if user32.SetClipboardData(CF_HDROP, hglob):
                                return True
                        finally:
                            user32.CloseClipboard()
                kernel32.GlobalFree(hglob)
        except Exception:
            pass
    try:
        win_paths = [p.replace("/", "\\") for p in paths]
        if len(win_paths) == 1:
            ps_arg = "'" + win_paths[0].replace("'", "''") + "'"
        else:
            ps_arg = "@(" + ",".join("'" + p.replace("'", "''") + "'" for p in win_paths) + ")"
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             f"Set-Clipboard -Path {ps_arg}"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _read_full_many(paths):
    """Несколько файлов — один Set-Clipboard -Path @(...).
    Все файлы кладутся в буфер одним Ctrl+C (как в проводнике)."""
    import os as _os
    ok, bad = [], []
    for p in paths:
        if not _os.path.exists(p):
            bad.append((p, "не найден"))
            continue
        if not _os.path.isfile(p):
            bad.append((p, "не файл"))
            continue
        _clean = re.sub(r"\.bak(?:[._][^/\\]*)?$", "", str(p), flags=re.IGNORECASE)
        ext = _os.path.splitext(_clean)[1].lower()
        if not ext:
            bad.append((p, "без расширения"))
            continue
        if ext not in _SUPPORTED_EXT:
            bad.append((p, "формат " + ext + " не поддерживается"))
            continue
        ok.append(p)

    if not ok:
        lines = ["❌ Не удалось прочитать ни один файл:"]
        # Группируем по причине, чтобы заголовок не врал.
        _by_reason = {}
        for p, why in bad:
            _by_reason.setdefault(why, []).append(p)
        for why, paths in _by_reason.items():
            lines.append("  " + why + ":")
            for p in paths:
                lines.append("    • " + p)
        if "не найден" in _by_reason:
            try:
                _cwd = os.getcwd()
            except Exception:
                _cwd = "?"
            lines.append("")
            lines.append("💡 Относительные пути резолвятся от: " + _cwd)
            lines.append('   Найти по имени: {"найти_файл": {"имя": "<имя_файла>"}}')
        return chr(10).join(lines)

    ok, dropped = _filter_read_full_by_limit(ok)
    if not ok:
        lines = ["❌ Слишком большие файлы (лимит 110 КБ на текстовые):"]
        for p, sz in dropped:
            lines.append(f"  • {p} ({sz / 1024:.1f} КБ)")
        lines.append("💡 Читай частями через «читать_по_кб» или «читать_функцию».")
        return chr(10).join(lines)

    copied = _copy_file_to_clipboard(ok)
    if not copied:
        return "❌ Не удалось положить в буфер (" + str(len(ok)) + " файлов)."

    msg = "[BUF] 📋 " + str(len(ok)) + " файлов в буфере обмена"
    if dropped:
        _dr_str = ", ".join(f"{_os.path.basename(p)} ({sz / 1024:.1f} КБ)" for p, sz in dropped)
        msg += chr(10) + "   ⚠️ отброшены из-за лимита 110 КБ: " + _dr_str
    if bad:
        _tail = ", ".join(f"{p} ({why})" for p, why in bad[:5])
        if len(bad) > 5:
            _tail += " ... и ещё " + str(len(bad) - 5)
        msg += chr(10) + "   ⚠️ пропущено " + str(len(bad)) + ": " + _tail
    return msg

@register(["прочитать_полностью", "читать_полностью", "открыть", "показать_картинку", "показать_файл"])
def read_full(args):
    """Прочитать файл целиком.

    Параметры:
      путь — путь к файлу (обязательный)

    Примеры:
      {"прочитать_полностью": {"путь": "E:/docs/report.txt"}}
      {"читать_полностью": {"путь": "D:/image.png"}}
    """
    raw = args.get("путь") or args.get("файл") or ""

    # Веб-режим: адаптивное поведение вместо буфера обмена
    if args.get("веб") or os.environ.get("ANYJSON_WEB") == "1":
        path_str = str(raw) if raw else ""
        if not path_str or not os.path.exists(path_str):
            return f"❌ Файл не найден: {path_str}"
        if not os.path.isfile(path_str):
            from _utils import not_a_file_msg
            return not_a_file_msg(path_str)
        
        full_path = os.path.abspath(path_str)
        ext = os.path.splitext(full_path)[1].lower()
        size = os.path.getsize(full_path)
        
        # Текстовые форматы
        _TEXT_EXTS = {".txt", ".md", ".py", ".js", ".ts", ".json", ".xml", ".html", ".css", ".csv", ".log", ".ini", ".cfg", ".conf", ".yaml", ".yml", ".sh", ".bat", ".ps1", ".c", ".cpp", ".h", ".java", ".go", ".rs", ".rb", ".php", ".sql", ".r", ".lua", ".tex", ".rst"}
        # Графические форматы
        _IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".tiff", ".tif", ".ico", ".heic"}
        
        if ext in _TEXT_EXTS:
            if size < 8 * 1024:  # < 8КБ — читаем целиком с заголовком # <полный путь>
                try:
                    with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                        return f"# {full_path}\n{f.read()}"
                except Exception as e:
                    return f"❌ Ошибка чтения: {e}"
            else:  # >= 8КБ — делегируем в читать_по_кб с 4КБ
                return read_kb({"путь": full_path, "кб": 4, "скролл": 0})
        elif ext in _IMAGE_EXTS:
            # Возвращаем спец. маркер, чтобы _server.py сделал base64 + даунскейл
            _win = path_str.replace("/", "\\")
            import json
            return json.dumps({"_server_image_process": _win}, ensure_ascii=False)
        else:
            # Делегируем в сенсор
            try:
                from _actions.tools_files import run_sensor
                return run_sensor(path_str, config=None)
            except Exception as e:
                return f"❌ Ошибка вызова сенсора: {e}"

    if isinstance(raw, list):
        paths = [str(p).strip() for p in raw if str(p).strip()]
        if not paths:
            return "Укажите 'путь'."
        if len(paths) > 1:
            return _read_full_many(paths)
        raw = paths[0]

    path = raw
    if not path:
        return "Укажите 'путь'."
    import os as _os
    if not _os.path.exists(path):
        _fname = _os.path.basename(str(path).rstrip("/\\"))
        _parent = _os.path.dirname(str(path).rstrip("/\\")).replace("\\", "/") or "."
        _hints = []
        if _fname:
            _hints.append(f'{{"найти_файл": {{"имя": "{_fname}"}}}}')
        if _os.path.isdir(_parent):
            _hints.append(f'{{"список_файлов": {{"путь": "{_parent}"}}}}')
        _hint_block = ("\n💡 Как найти:\n```text\n" + "\n".join(_hints) + "\n```") if _hints else ""
        return f"❌ Файл не найден: {path}{_hint_block}"
    if not _os.path.isfile(path):
        from _utils import not_a_file_msg
        return not_a_file_msg(path)
    win_path = str(path).replace("/", "\\")

    _clean_name = re.sub(r"\.bak(?:[._][^/\\]*)?$", "", str(path), flags=re.IGNORECASE)
    ext = os.path.splitext(_clean_name)[1].lower()
    if not ext:
        status = "⚠️ Файл без расширения — формат определить невозможно."
        supported = False
    elif ext in _SUPPORTED_EXT:
        status = f"✅ Расширение {ext} поддерживается."
        supported = True
    else:
        status = f"❌ Расширение {ext} не поддерживается."
        supported = False

    if supported:
        kept, dropped = _filter_read_full_by_limit([path])
        if not kept:
            sz = dropped[0][1] if dropped else 0
            _win = str(path).replace("/", "\\")
            return (
                f"❌ Слишком большие файлы (лимит 110 КБ на текстовые): {path} ({sz / 1024:.1f} КБ)\n"
                f'💡 Читай частями: {{"читать_по_кб": {{"путь": "{_win}", "кб": 30, "скролл": 0}}}}'
            )
        # файл кладём в буфер (как Ctrl+C в проводнике)
        copied_as_file = _copy_file_to_clipboard(path)
        if not copied_as_file:
            try:
                import pyperclip as _pc
                _pc.copy(win_path)
            except Exception:
                pass
        return "[BUF] 📋 Файл в буфере обмена"

    # не поддерживается: показываем форматы и подсказки
    lines = [status, "", "Поддерживаемые форматы:"]
    for cat, exts in _SUPPORTED_CATEGORIES:
        lines.append(f"  {cat}: {', '.join(exts)}")
    lines.append("")
    lines.append("💡 Другие команды для чтения:")
    lines.append("")
    _win = str(path).replace("/", "\\")
    _win_dir = os.path.dirname(str(path)).replace("/", "\\")
    lines.append("```text")
    lines.append(f'{{"читать_по_кб": {{"путь": "{_win}", "кб": 1, "скролл": 0}}}}  — постранично')
    lines.append(f'{{"читать": {{"путь": "{_win}"}}}}  — начало файла (<1 КБ — целиком)')
    lines.append(f'{{"осмотреть": {{"путь": "{_win}", "ключевые_слова": "..."}}}}  — поиск по содержимому')
    lines.append(f'{{"список_файлов": {{"путь": "{_win_dir}"}}}}  — листинг папки')
    lines.append("```")
    return chr(10).join(lines)


def _read_kb_lines(path, start, end, encoding):
    """Строчный режим читать_по_кб: с / по (1-based номера строк)."""
    try:
        with open(path, encoding=encoding, errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        return f"❌ Ошибка чтения: {e}"
    total = len(lines)
    try:
        s = int(start) if start is not None else 1
    except (TypeError, ValueError):
        s = 1
    try:
        e = int(end) if end is not None else total
    except (TypeError, ValueError):
        e = total
    if s < 1:
        s = 1
    if e > total:
        e = total
    if s > e or s > total:
        return (f"❌ Диапазон строк пуст: с={s}, по={e} "
                f"(всего строк: {total})")
    block = lines[s - 1:e]
    width = max(3, len(str(e)))
    numbered = "".join(
        f"{str(s + i).rjust(width)}| {ln}"
        for i, ln in enumerate(block))
    header = (f"📄 {path} — строки {s}..{e} "
              f"(всего {total}, показано {len(block)})")
    _win = str(path).replace("/", "\\")
    footer = ""
    step = e - s + 1
    if e < total:
        ns, ne = e + 1, min(total, e + step)
        footer += (f'\n\n▶ Дальше: ```text\n'
                   f'{{"читать_по_кб": {{"путь": "{_win}", '
                   f'"с": {ns}, "по": {ne}}}}}\n```')
    if s > 1:
        ps, pe = max(1, s - step), s - 1
        footer += (f'\n\n◀ Назад: ```text\n'
                   f'{{"читать_по_кб": {{"путь": "{_win}", '
                   f'"с": {ps}, "по": {pe}}}}}\n```')
    return f"{header}\n{'-' * 50}\n{numbered}{footer}"


@register(["читать_по_кб", "прочитать_по_кб"])
def read_kb(args):
    """Постраничное чтение файла блоками по КБ (или по строкам).

    Параметры:
      путь      — путь к файлу (обязательный)
      кб        — размер блока в КБ (по умолчанию 1)
      скролл    — номер блока (0 = начало), алиас: страница
      смещение  — абсолютное смещение в байтах (переопределяет скролл),
                  алиас: от
      до        — конечный байт, полуинтервал [от, до). При заданном
                  «до» читается ровно этот диапазон; «кб» и «скролл»
                  игнорируются. «до» без «от» — от начала файла.
      с         — первая строка (1-based). Включает строчный режим;
                  приоритет над кб/скролл/от/до
      по        — последняя строка (включительно). Без «по» — до конца
      кодировка — принудительная (по умолчанию utf-8 с fallback)

    Возвращает заголовок, блок текста и подсказки навигации
    (▶ Дальше / ◀ Назад).

    Примеры:
      {"читать_по_кб": {"путь": "C:/log.txt"}}
      {"читать_по_кб": {"путь": "C:/big.txt", "кб": 5, "скролл": 2}}
      {"читать_по_кб": {"путь": "C:/big.txt", "кб": 1, "смещение": 40000}}
      {"читать_по_кб": {"путь": "C:/big.txt", "от": 0, "до": 4000}}  # байты 0..3999
    """
    path = args.get("путь") or args.get("файл") or ""
    if not path:
        return "Укажите 'путь' (можно и 'файл')."
    if not os.path.isfile(path):
        return f"❌ Файл не найден: {path}"

    if _is_secret_file(path):
        return ("⛔ Чтение файла секретов заблокировано. "
                "Для проверки и управления API-ключами используйте команду {\"настроить\": {}}.")

    _is_bin, _ = _looks_binary(path)
    if _is_bin:
        try:
            _sz = os.path.getsize(path)
        except OSError:
            _sz = None
        return _binary_redirect_msg(path, _sz)

    # Строчный режим: с / по (1-based). Приоритет над байтовыми от/до.
    if args.get("с") is not None or args.get("по") is not None:
        return _read_kb_lines(path, args.get("с"), args.get("по"),
                              args.get("кодировка") or "utf-8")

    try:
        kb = int(args.get("кб", 1) or 1)
    except (TypeError, ValueError):
        kb = 1
    # скролл / страница — синонимы
    scroll_raw = args.get("скролл", args.get("страница", 0))
    try:
        scroll = int(scroll_raw or 0)
    except (TypeError, ValueError):
        scroll = 0
    if kb <= 0:
        kb = 1
    if scroll < 0:
        scroll = 0

    # Смещение — абсолютная байтовая позиция, если задано.
    # «от» — алиас «смещение».
    _off_raw = args.get("смещение")
    if _off_raw is None:
        _off_raw = args.get("от")
    use_offset = _off_raw is not None
    offset = None
    if use_offset:
        try:
            offset = int(_off_raw or 0)
        except (TypeError, ValueError):
            use_offset = False
            offset = None
        if use_offset and offset < 0:
            offset = 0

    # «до» — конечный байт [от, до). Включает range-режим.
    _to_raw = args.get("до")
    use_to = _to_raw is not None
    to_pos = None
    if use_to:
        try:
            to_pos = int(_to_raw or 0)
        except (TypeError, ValueError):
            use_to = False
            to_pos = None
        if use_to and to_pos < 0:
            to_pos = 0
    # «до» без «от» — от начала файла.
    if use_to and not use_offset:
        use_offset = True
        offset = 0
    if use_to and to_pos is not None and offset is not None and to_pos <= offset:
        return (f"❌ Диапазон пуст: «до» ({to_pos}) должно быть больше "
                f"«от» ({offset})")

    _orig_chunk = kb * 1024
    chunk = _orig_chunk
    size = os.path.getsize(path)
    total_pages = max(1, (size + _orig_chunk - 1) // _orig_chunk)

    # Range-режим: длина ровно до-от (переопределяет кб).
    if use_to:
        chunk = to_pos - offset

    if use_offset:
        start = offset
        # Для отображения номера страницы
        scroll_display = start // chunk
    else:
        start = scroll * chunk
        scroll_display = scroll

    _clamped = False
    if start >= size:
        # Запрошено дальше конца — показываем последний блок.
        start = max(0, size - chunk)
        scroll_display = start // chunk
        _clamped = True

    try:
        with open(path, "rb") as f:
            f.seek(start)
            data = f.read(chunk)
    except Exception as e:
        return f"❌ Ошибка чтения: {e}"

    text = data.decode(args.get("кодировка") or "utf-8", errors="replace")

    if not text.strip():
        return (f"📄 {path} — позиция {start}/{size}: "
                f"пусто (0 байт на этой позиции)")

    # Нумерация страниц — 0-based, как и параметр «скролл»:
    # скролл 0 → страница 0, скролл 10 → страница 10.
    _last_page = max(0, total_pages - 1)
    if use_to:
        header = f"📄 {path} — байты {start}..{start + len(data) - 1} ({len(data)} Б, всего {size} Б)"
    elif use_offset:
        header = f"📄 {path} — смещение {start} Б (стр. ~{scroll_display}/{_last_page}, {kb} КБ, всего {size} Б)"
    else:
        header = f"📄 {path} — страница {scroll_display}/{_last_page} ({kb} КБ/стр, всего {size} Б)"
        if _clamped:
            header += f"  ← запрошена {scroll}, показана последняя"

    _win = str(path).replace("/", "\\")
    footer = ""

    if use_offset:
        next_pos = start + chunk
        prev_pos = start - chunk
        if next_pos < size:
            footer += (f'\n\n▶ Дальше: ```text\n'
                       f'{{"читать_по_кб": {{"путь": "{_win}", '
                       f'"кб": {kb}, "смещение": {next_pos}}}}}\n```')
        if prev_pos >= 0:
            if prev_pos < 0:
                prev_pos = 0
            footer += (f'\n\n◀ Назад: ```text\n'
                       f'{{"читать_по_кб": {{"путь": "{_win}", '
                       f'"кб": {kb}, "смещение": {prev_pos}}}}}\n```')
    else:
        if scroll + 1 < total_pages:
            footer += (f'\n\n▶ Дальше: ```text\n'
                       f'{{"читать_по_кб": {{"путь": "{_win}", '
                       f'"кб": {kb}, "скролл": {scroll + 1}}}}}\n```')
        if scroll > 0:
            footer += (f'\n\n◀ Назад: ```text\n'
                       f'{{"читать_по_кб": {{"путь": "{_win}", '
                       f'"кб": {kb}, "скролл": {scroll - 1}}}}}\n```')

    footer += (f'\n\n📄 Весь файл целиком: ```text\n'
               f'{{"прочитать_полностью": {{"путь": "{_win}"}}}}\n```')

    if _should_hint_english(path) and _is_mostly_english(text):
        text += _HINT_EN
    return f"{header}\n{'-' * 50}\n{text}{footer}"


@register(["список_файлов", "список_папки", "показать_папку", "показать_файлы", "содержимое_папки", "файлы", "каталог", "показать_каталог", "список"])
def list_files(args):
    """Листинг папки: имена, размеры, даты изменения.

    Параметры:
      путь     — папка или файл (по умолчанию текущая)
      скрытые  — если true, показывать файлы, начинающиеся с "."
      бэкапы   — если true, показать ТОЛЬКО файлы *.bak_* (по умолчанию false — бэкапы скрыты). Алиасы: только_бэкапы, bak
      страница — номер страницы, 1-based (по умолчанию 1)
      размер   — элементов на странице (число, по умолчанию 100, макс. 500; алиас: на_странице) ИЛИ строковый фильтр размера файла (">100КБ", "<=5MB", "100КБ..10МБ")
      маска    — glob-фильтр по имени файла/папки (*.py, checkpoint-*, *log*)
      рекурсивно — true: обходить подпапки. Показывает только файлы
                   с путями относительно «путь». Маска применяется
                   к имени и к относительному пути. По умолчанию false.
      мин_размер — минимальный размер файла (число в байтах или строка: "100КБ", "5MB", "1.5ГБ"). Алиасы: от_размера, больше
      макс_размер — максимальный размер файла (число в байтах или строка: "10МБ", "500KB"). Алиасы: до_размера, меньше
      фильтр_размера — строковое условие размера: ">100КБ", "<=5MB", "100КБ..10МБ". При любом фильтре размера папки скрываются.
      таймаут    — лимит времени сканирования в секундах (по умолчанию 30).
                   Если папка огромная и время вышло, вернёт уже собранную часть.

    Постраничный вывод: если элементов больше «размер», показываются
    только текущая страница и навигация ▶/◀. На огромных папках
    метаданные (размер, mtime) собираются только для видимой страницы.

    Примеры:
      {"список_файлов": {"путь": "E:/Jericho"}}
      {"файлы": {"путь": "E:/Jericho", "скрытые": true, "страница": 2}}
      {"список_файлов": {"путь": "E:/big", "размер": 300, "таймаут": 30}}
      {"список_файлов": {"путь": "E:/docs", "маска": "*.txt", "рекурсивно": true, "мин_размер": "100КБ"}}
    """
    path = args.get("путь", "") or "."
    if not os.path.exists(path):
        return f"❌ Путь не найден: {path}"
    if not os.path.isdir(path):
        try:
            size = os.path.getsize(path)
            mtime = time.strftime("%Y-%m-%d %H:%M",
                                  time.localtime(os.path.getmtime(path)))
        except OSError:
            size, mtime = "?", "?"
        return (f"📄 {path}\n"
                f"Это файл, не папка.\n"
                f"Размер: {size} Б\n"
                f"Изменён: {mtime}")

    def _parse_size_bytes(val):
        if val is None or val == "":
            return None
        if isinstance(val, (int, float)):
            return int(val)
        s = str(val).strip().lower().replace(",", ".")
        m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(б|b|кб|киб|kb|kib|k|мб|миб|mb|mib|m|гб|гиб|gb|gib|g|тб|тиб|tb|tib|t)?$", s)
        if not m:
            raise ValueError(f"Некорректный размер: {val!r}")
        num = float(m.group(1))
        unit = m.group(2) or "b"
        mult = {
            "б": 1, "b": 1,
            "кб": 1024, "киб": 1024, "kb": 1024, "kib": 1024, "k": 1024,
            "мб": 1024 ** 2, "миб": 1024 ** 2, "mb": 1024 ** 2, "mib": 1024 ** 2, "m": 1024 ** 2,
            "гб": 1024 ** 3, "гиб": 1024 ** 3, "gb": 1024 ** 3, "gib": 1024 ** 3, "g": 1024 ** 3,
            "тб": 1024 ** 4, "тиб": 1024 ** 4, "tb": 1024 ** 4, "tib": 1024 ** 4, "t": 1024 ** 4,
        }[unit]
        return int(num * mult)

    min_size = None
    max_size = None
    min_strict = False
    max_strict = False
    try:
        raw_min = args.get("мин_размер")
        if raw_min is None:
            raw_min = args.get("от_размера") if args.get("от_размера") is not None else args.get("больше")
        if raw_min is not None and raw_min != "":
            min_size = _parse_size_bytes(raw_min)
            if args.get("больше") is not None and args.get("мин_размер") is None and args.get("от_размера") is None:
                min_strict = True

        raw_max = args.get("макс_размер")
        if raw_max is None:
            raw_max = args.get("до_размера") if args.get("до_размера") is not None else args.get("меньше")
        if raw_max is not None and raw_max != "":
            max_size = _parse_size_bytes(raw_max)
            if args.get("меньше") is not None and args.get("макс_размер") is None and args.get("до_размера") is None:
                max_strict = True

        raw_size_arg = args.get("размер")
        size_as_filter = ""
        if isinstance(raw_size_arg, str) and raw_size_arg.strip() and not raw_size_arg.strip().isdigit():
            size_as_filter = raw_size_arg.strip()

        raw_expr = (args.get("фильтр_размера") or args.get("размер_фильтр") or args.get("условие_размера") or size_as_filter or "").strip()
        if raw_expr:
            if ".." in raw_expr:
                left_s, right_s = raw_expr.split("..", 1)
                if left_s.strip():
                    min_size = _parse_size_bytes(left_s.strip())
                    min_strict = False
                if right_s.strip():
                    max_size = _parse_size_bytes(right_s.strip())
                    max_strict = False
            else:
                m_op = re.match(r"^(>=|<=|>|<|=|==)?\s*(.+)$", raw_expr)
                if not m_op:
                    raise ValueError(f"Некорректное условие размера: {raw_expr!r}")
                op, num_s = m_op.group(1) or ">=", m_op.group(2).strip()
                bound = _parse_size_bytes(num_s)
                if op == ">":
                    min_size, min_strict = bound, True
                elif op == ">=":
                    min_size, min_strict = bound, False
                elif op == "<":
                    max_size, max_strict = bound, True
                elif op == "<=":
                    max_size, max_strict = bound, False
                else:
                    min_size = max_size = bound
                    min_strict = max_strict = False
    except ValueError as _sz_err:
        return f"❌ {_sz_err} (пример: \"100КБ\", \"5MB\", \">100КБ\", \"10КБ..1МБ\")"

    has_size_filter = (min_size is not None) or (max_size is not None)

    show_hidden = args.get("скрытые", False)
    only_backups = bool(args.get("бэкапы") or args.get("только_бэкапы") or args.get("bak"))
    mask = (args.get("маска", "") or "").strip()
    recursive = bool(args.get("рекурсивно", False))
    try:
        scan_timeout = float(args.get("таймаут", 30) or 30)
    except (TypeError, ValueError):
        scan_timeout = 30.0
    if scan_timeout <= 0:
        scan_timeout = 30.0

    # --- параметры пагинации ---
    try:
        page = int(args.get("страница", 1) or 1)
    except (TypeError, ValueError):
        page = 1
    try:
        _raw_ps = args.get("на_странице") if args.get("на_странице") is not None else (None if size_as_filter else args.get("размер"))
        page_size = int(_raw_ps or 100)
    except (TypeError, ValueError):
        page_size = 100
    if page < 1:
        page = 1
    if page_size < 1:
        page_size = 100
    if page_size > 500:
        page_size = 500

    # --- быстрый первый проход: только имена и типы (с кешем TTL 300с и лимитом scan_timeout) ---
    global _LIST_FILES_CACHE
    try:
        _LIST_FILES_CACHE
    except NameError:
        _LIST_FILES_CACHE = {}

    _mask_has_bak = "bak" in mask.lower()
    _cache_key = (
        os.path.normcase(os.path.abspath(path)),
        bool(show_hidden),
        only_backups,
        _mask_has_bak,
        mask,
        recursive,
        min_size,
        max_size,
        min_strict,
        max_strict,
    )
    _now_mono = time.monotonic()
    _cached = _LIST_FILES_CACHE.get(_cache_key)
    from_cache = False

    if _cached is not None and (_now_mono - _cached[0]) < 300.0:
        dirs_all, files_all, timed_out, hidden_bak_count = _cached[1], _cached[2], _cached[3], _cached[4]
        from_cache = True
    else:
        dirs_all = []
        files_all = []
        timed_out = False
        hidden_bak_count = 0
        t_scan_start = time.monotonic()
        scanned_count = 0

        def _is_bak_name(fn: str) -> bool:
            return ".bak_" in fn.lower()

        if recursive:
            try:
                for root, dirs, files in os.walk(path):
                    if not show_hidden:
                        dirs[:] = [d for d in dirs if not d.startswith(".")]
                    if not only_backups:
                        rel_root = os.path.relpath(root, path)
                        if rel_root != ".":
                            dirs_all.append(rel_root)
                    for fn in files:
                        if not show_hidden and fn.startswith("."):
                            continue
                        is_bak = _is_bak_name(fn)
                        if only_backups:
                            if not is_bak:
                                continue
                        elif is_bak and not _mask_has_bak:
                            hidden_bak_count += 1
                            continue
                        full = os.path.join(root, fn)
                        files_all.append(os.path.relpath(full, path))
                        scanned_count += 1
                        if scanned_count % 200 == 0 and (time.monotonic() - t_scan_start) >= scan_timeout:
                            timed_out = True
                            break
                    if timed_out or (time.monotonic() - t_scan_start) >= scan_timeout:
                        timed_out = True
                        break
            except PermissionError:
                return f"❌ Нет доступа: {path}"
        else:
            try:
                with os.scandir(path) as it:
                    for entry in it:
                        if not show_hidden and entry.name.startswith("."):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if not only_backups:
                                    dirs_all.append(entry.name)
                            else:
                                is_bak = _is_bak_name(entry.name)
                                if only_backups:
                                    if not is_bak:
                                        continue
                                elif is_bak and not _mask_has_bak:
                                    hidden_bak_count += 1
                                    continue
                                files_all.append(entry.name)
                        except OSError:
                            continue
                        scanned_count += 1
                        if scanned_count % 200 == 0 and (time.monotonic() - t_scan_start) >= scan_timeout:
                            timed_out = True
                            break
            except PermissionError:
                return f"❌ Нет доступа: {path}"

        if mask:
            import fnmatch
            if recursive:
                files_all = [n for n in files_all
                             if fnmatch.fnmatch(n, mask)
                             or fnmatch.fnmatch(os.path.basename(n), mask)]
            else:
                dirs_all = [n for n in dirs_all if fnmatch.fnmatch(n, mask)]
                files_all = [n for n in files_all if fnmatch.fnmatch(n, mask)]

        if has_size_filter:
            dirs_all = []
            _filtered_files = []
            for n in files_all:
                try:
                    sz_b = os.path.getsize(os.path.join(path, n))
                except OSError:
                    continue
                if min_size is not None:
                    if (sz_b <= min_size) if min_strict else (sz_b < min_size):
                        continue
                if max_size is not None:
                    if (sz_b >= max_size) if max_strict else (sz_b > max_size):
                        continue
                _filtered_files.append(n)
            files_all = _filtered_files

        dirs_all.sort(key=lambda n: n.lower())
        files_all.sort(key=lambda n: n.lower())
        if len(_LIST_FILES_CACHE) > 64:
            _LIST_FILES_CACHE.clear()
        _LIST_FILES_CACHE[_cache_key] = (time.monotonic(), dirs_all, files_all, timed_out, hidden_bak_count)

    total = len(dirs_all) + len(files_all)
    total_pages = max(1, (total + page_size - 1) // page_size)
    if page > total_pages:
        page = total_pages
    start_idx = (page - 1) * page_size
    end_idx = start_idx + page_size

    # --- второй проход: метаданные только для видимой страницы ---
    selected = [("dir", n) for n in dirs_all] + [("file", n) for n in files_all]
    page_items = selected[start_idx:end_idx]

    show_progress = len(page_items) > 30
    items_meta = []
    total_items = len(page_items)
    for i, (kind, name) in enumerate(page_items, 1):
        full = os.path.join(path, name)
        try:
            st = os.stat(full)
            mtime = time.strftime("%Y-%m-%d %H:%M",
                                  time.localtime(st.st_mtime))
        except OSError:
            st = None
            mtime = "?"
        if kind == "dir":
            items_meta.append(("dir", name, None, mtime))
        else:
            size = st.st_size if st is not None else None
            items_meta.append(("file", name, size, mtime))
        if show_progress and (i % 25 == 0 or i == total_items):
            sys.stdout.write(f"\r\u23f3 Метаданные {i}/{total_items}...")
            sys.stdout.flush()
    if show_progress:
        sys.stdout.write("\r" + " " * 60 + "\r")
        sys.stdout.flush()

    def _fmt_human_sz(b):
        if b is None:
            return ""
        for unit, div in (("ТБ", 1024 ** 4), ("ГБ", 1024 ** 3), ("МБ", 1024 ** 2), ("КБ", 1024)):
            if b >= div and b % div == 0:
                return f"{b // div} {unit}"
            if b >= div:
                return f"{b / div:.2f}".rstrip("0").rstrip(".") + f" {unit}"
        return f"{b} Б"

    _flt_parts = []
    if mask:
        _flt_parts.append(f"маска={mask}")
    if has_size_filter:
        if raw_expr:
            _flt_parts.append(f"размер {raw_expr}")
        else:
            if min_size is not None:
                _flt_parts.append(f"размер {'>' if min_strict else '>='} {_fmt_human_sz(min_size)}")
            if max_size is not None:
                _flt_parts.append(f"размер {'<' if max_strict else '<='} {_fmt_human_sz(max_size)}")
    if only_backups:
        _flt_parts.append("только бэкапы")
    if show_hidden:
        _flt_parts.append("вкл. скрытые")
    _flt_summary = ", ".join(_flt_parts)

    _abs = os.path.abspath(path)
    _header = f"📁 {_abs}"
    if os.path.normpath(_abs) != os.path.normpath(path):
        _header += f"  (из «{path}»)"
    if _flt_summary:
        _header += f"  [фильтр: {_flt_summary}]"
    out = [_header]
    _to_note = f" [⏱ прервано по таймауту {scan_timeout:g}с — показаны первые найденные]" if timed_out else ""
    _bak_note = ""
    if only_backups:
        _bak_note = " (только бэкапы)"
    elif hidden_bak_count > 0:
        _bak_note = f" (скрыто бэкапов: {hidden_bak_count} — показать: \"бэкапы\": true)"
    out.append(f"   папок: {len(dirs_all)}, файлов: {len(files_all)}, "
               f"всего: {total}"
               + (" (рекурсивно)" if recursive else "") + _bak_note + _to_note)
    if total_pages > 1:
        _to = min(end_idx, total)
        out.append(f"   страница {page}/{total_pages}, "
                   f"показано {start_idx + 1}–{_to}")
    out.append("")

    for kind, name, size, mtime in items_meta:
        if kind == "dir":
            out.append(f"  📁 {name}{os.sep}    {mtime}")
        else:
            sz = f"{size:>10} Б" if size is not None else "         ?"
            out.append(f"  📄 {name:<40} {sz}  {mtime}")

    if total == 0:
        if _flt_summary:
            out.append(f"   (ничего не найдено по фильтру: {_flt_summary})")
        else:
            out.append("   (пусто)")

    # --- навигация ---
    _win = str(path).replace(chr(92), chr(47))
    _win_json = _win.replace(chr(92), chr(92) * 2)
    import json as _json
    _nav_extra = ""
    if mask:
        _nav_extra += ', "маска": ' + _json.dumps(mask, ensure_ascii=False)
    if recursive:
        _nav_extra += ', "рекурсивно": true'
    if show_hidden:
        _nav_extra += ', "скрытые": true'
    if only_backups:
        _nav_extra += ', "бэкапы": true'
    if has_size_filter:
        if raw_expr:
            _nav_extra += ', "фильтр_размера": ' + _json.dumps(raw_expr, ensure_ascii=False)
        else:
            if min_size is not None:
                _nav_extra += f', "мин_размер": {min_size}'
            if max_size is not None:
                _nav_extra += f', "макс_размер": {max_size}'
    nav = []
    if page > 1:
        nav.append('◀ Назад:  {"список_файлов": {"путь": "' + _win_json
                   + '", "страница": ' + str(page - 1) + _nav_extra + '}}')
    if page < total_pages:
        nav.append('▶ Дальше: {"список_файлов": {"путь": "' + _win_json
                   + '", "страница": ' + str(page + 1) + _nav_extra + '}}')
    if nav:
        out.append("")
        out.extend(nav)

    return chr(10).join(out)

@register(["переписать", "перезаписать_файл", "записать_файл", "переписать_файл"])
def rewrite(args):
    """Перезаписать файл целиком.

    Запись в системные папки (C:\\Windows, C:\\Program Files и т.п.) запрещена.

    Параметры:
      путь                — путь к файлу (обязательный)
      содержание          — новый текст, алиасы: содержимое, текст
      из_файла            — путь к исходному файлу для копирования (делегирует в копировать_файл с перезаписью), алиасы: из, источник
      подтвердить_потерю  — true: разрешить перезапись, если новый текст меньше старого
      без_проверки        — true: пропустить проверку синтаксиса перед записью

    Пример:
      {"переписать": {"путь": "E:/out.txt", "содержание": "привет"}}

    Для многострочного текста используйте inline-heredoc.
    """
    from _actions.tools_files import write_file
    path = args.get("путь", "")
    ok, err = _check_write_path(path)
    if not ok:
        return f"⛔ Запись в системную папку {err} запрещена" if (":\\" in err or ":/" in err) else f"⛔ Запись запрещена: {err}"

    from pathlib import Path as _Path
    _src_file = args.get("из_файла") or args.get("из") or args.get("источник")
    if _src_file:
        try:
            if path and _Path(path).is_file():
                from _actions.tools_backups import create_backup
                _bk = create_backup({"путь": path})
                if not str(_bk).startswith("✅"):
                    return f"⛔ Бэкап не создан, запись отменена: {_bk}"
        except Exception as _e:
            return f"⛔ Бэкап не создан, запись отменена: {_e}"
        from _actions.files_ops import copy_item
        return copy_item({"откуда": _src_file, "куда": path, "перезаписать": True})
    
    _content = args.get("содержание")
    if _content is None:
        _content = args.get("содержимое")
    if _content is None:
        _content = args.get("текст", "")
        
    from pathlib import Path as _Path
    _skip_syn = bool(args.get("без_проверки"))
    if path and not _skip_syn:
        from _actions.files_replace import _check_code_syntax
        _syn_err = _check_code_syntax(str(_content), _Path(path))
        if _syn_err:
            return (
                _syn_err
                + "\n💡 Подсказка: не перезаписывай файл целиком — для ювелирной правки используй «заменить_текст» или «заменить_функцию»."
            )

    if path and _Path(path).is_file():
        _old_size = _Path(path).stat().st_size
        _new_size = len(str(_content).encode('utf-8'))
        if _new_size < _old_size and not args.get("подтвердить_потерю"):
            _p_clean = str(path).replace("\\", "/")
            return (
                f"⚠️ Новое содержимое ({_new_size} Б) меньше старого ({_old_size} Б).\n"
                f"Возможна случайная потеря данных — полное переписывание чревато новыми ошибками.\n"
                f"💡 Для точечной правки используй «заменить_текст» (или «заменить_функцию»):\n"
                f"   {{\"заменить_текст\": {{\"путь\": \"{_p_clean}\", \"найти\": \"...\", \"заменить\": \"...\"}}}}\n"
                f"Если сокращение файла намеренное, добавь параметр: \"подтвердить_потерю\": true."
            )

    # Бэкап существующего файла перед перезаписью (как у заменить_текст).
    # Если бэкап не удался — запись отменяем, файл не трогаем.
    try:
        if path and _Path(path).is_file():
            from _actions.tools_backups import create_backup
            _bk = create_backup({"путь": path})
            if not str(_bk).startswith("✅"):
                return f"⛔ Бэкап не создан, запись отменена: {_bk}"
    except Exception as _e:
        return f"⛔ Бэкап не создан, запись отменена: {_e}"
    return write_file(path, _content)


@register(["добавить", "дописать", "дописать_файл", "записать", "записать_в_файл", "создать_файл"])
def append_(args):
    """Дописать текст в конец файла (создаст, если файла нет).

    Если файла нет — создаст его.
    Родительские папки тоже создаются автоматически.

    Параметры:
      путь       — путь к файлу (обязательный)
      содержание — текст для добавления (обязательный)
                   алиасы: содержимое, текст
      склеить    — true: дописать вплотную без авто-перевода строки (по умолч. false)

    Обычный вызов (одна строка):
      {"добавить": {"путь": "E:/log.txt", "содержание": "новая строка"}}

    Многострочный текст — через inline-heredoc:
      значение поля оборачивается в <<< ... >>>

    Пример:
      ```text
      {"добавить": {"путь": "E:/log.txt", "содержание": <<<
      первая строка
      вторая строка
      "кавычки" и \\ обратные слэши — как есть
      >>>}}
      ```

    Альтернативное имя:
      {"записать_в_файл": {"путь": "E:/tmp/x.txt", "содержание": "привет"}}
      {"создать_файл": {"путь": "E:/tmp/new.txt"}}     — создать пустой файл

    Важно: команда ДОПИСЫВАЕТ в конец, не перезаписывает.
    Чтобы заменить содержимое — используйте "переписать".
    """
    from _actions.tools_files import append_to_file
    path = args.get("путь", "")
    ok, err = _check_write_path(path)
    if not ok:
        return f"⛔ Запись в системную папку {err} запрещена" if (":\\" in err or ":/" in err) else f"⛔ Запись запрещена: {err}"
    raw_join = bool(args.get("склеить") or args.get("без_переноса"))
    return append_to_file(path, args.get("содержание") or args.get("содержимое") or args.get("текст", ""), raw_join=raw_join)

