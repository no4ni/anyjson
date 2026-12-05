"""Замена текста в файлах: X → Y."""

import re
from pathlib import Path

from _actions import register
from _actions.files import _FORBIDDEN_WRITE_PREFIXES


def _is_forbidden(path: Path):
    try:
        s = str(path.resolve()).lower()
    except Exception:
        s = str(path).lower()
    for prefix in _FORBIDDEN_WRITE_PREFIXES:
        p = str(prefix).lower().rstrip("\\/")
        if s == p or s.startswith(p + "\\") or s.startswith(p + "/"):
            return prefix
    return None


def _read_text(path: Path):
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8-sig"
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le"), "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be"), "utf-16-be"
    for enc in ("utf-8", "cp1251"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8"


def _retry_io(fn, *args, **kwargs):
    """Повторяет файловую операцию при временной блокировке Windows (WinError 32 / PermissionError)."""
    import time as _t
    for _attempt in range(8):
        try:
            return fn(*args, **kwargs)
        except PermissionError:
            if _attempt == 7:
                raise
            _t.sleep(0.05 * (_attempt + 1))


def _write_text(path: Path, text: str, enc: str) -> None:
    def _do():
        if enc == "utf-8-sig":
            path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
        else:
            # newline="" обязателен: иначе Path.write_text на Windows сам
            # конвертирует \n -> \r\n, а код уже сделал это выше -> двойной CR.
            with open(path, "w", encoding=enc, newline="") as f:
                f.write(text)
    _retry_io(_do)


def _as_bool(v, default: bool) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("0", "false", "no", "нет", "off", ""):
        return False
    if s in ("1", "true", "yes", "да", "on"):
        return True
    return default


def _normalize_for_search(text):
    """Огрубление текста для нестрогого поиска.

    Что делает:
      • CRLF/CR -> LF (на случай, если что-то осталось);
      • NBSP и узкие/широкие пробелы -> обычный пробел;
      • тире (— – − ‒ ―) -> дефис "-";
      • умные кавычки « » „ ‟ ″ -> \", ' ' ‚ ‛ ′ -> ';
      • 3+ пустых строки -> 2.

    Табы НЕ трогает (в коде — значимые).
    """
    NL = chr(10)
    CR = chr(13)
    t = text.replace(CR + NL, NL).replace(CR, NL)
    for u in ("\u00a0", "\u202f", "\u2009", "\u2007",
              "\u2008", "\u200a", "\u2002", "\u2003", "\u3000"):
        t = t.replace(u, " ")
    for u in ("\u2014", "\u2013", "\u2212", "\u2012", "\u2015"):
        t = t.replace(u, "-")
    for u in ("\u201c", "\u201d", "\u201e", "\u2033",
              "\u00ab", "\u00bb"):
        t = t.replace(u, '"')
    for u in ("\u2018", "\u2019", "\u201a", "\u2032"):
        t = t.replace(u, "'")
    # 2+ идущих \n -> ОДНА \n (полностью убираем пустые строки).
    # Для нестрогого поиска это ключевое: 1/2/3 пустых строки между
    # абзацами — разные байты, но ищутся одинаково.
    import re as _re_norm
    t = _re_norm.sub(chr(10) + "{2,}", chr(10), t)
    return t


def _flexible_pattern(find_s: str) -> str:
    """Regex-паттерн для «гибкого» поиска find_s в ОРИГИНАЛЬНОМ тексте.

    Каждый типографский вариант символа из find_s превращается в класс:
      пробел  → [пробел|NBSP]
      дефис   → [дефис|–|—]
      "       → ["|«|»|“|”]
      '       → ['|‘|’]
    Остальные символы экранируются. Смысл: искать «смысл» find_s
    в оригинале БЕЗ перезаписи всего файла нормализованной версией
    (багфикс нестрогого режима в replace_text).
    """
    _map = {
        ' ': r'[ \u00A0]',
        '\u00A0': r'[ \u00A0]',
        '-': r'[-\u2013\u2014]',
        '\u2013': r'[-\u2013\u2014]',
        '\u2014': r'[-\u2013\u2014]',
        '"': r'["\u00AB\u00BB\u201C\u201D]',
        '\u00AB': r'["\u00AB\u00BB\u201C\u201D]',
        '\u00BB': r'["\u00AB\u00BB\u201C\u201D]',
        '\u201C': r'["\u00AB\u00BB\u201C\u201D]',
        '\u201D': r'["\u00AB\u00BB\u201C\u201D]',
        "'": r"['\u2018\u2019]",
        '\u2018': r"['\u2018\u2019]",
        '\u2019': r"['\u2018\u2019]",
        '(': r'\(',
        ')': r'\)',
        '[': r'\[',
        ']': r'\]',
        '{': r'\{',
        '}': r'\}',
        '+': r'\+',
        '*': r'\*',
        '?': r'\?',
        '^': r'\^',
        '$': r'\$',
        '\\': r'\\',
        '|': r'\|',
    }
    parts = []
    for ch in find_s:
        parts.append(_map.get(ch) or re.escape(ch))
    _pat = ''.join(parts)
    # Границы слова: если find_s — одно слово (\w+), не матчить подстроки.
    # Иначе «записать_файл» зацепит «перезаписать_файл», «файл» — «подфайл».
    # Для фраз/JSON (с пробелами, кавычками) границы не нужны.
    if re.fullmatch(r"\w+", find_s):
        return r"(?<!\w)" + _pat + r"(?!\w)"
    return _pat


def _build_diff_out(old_text, new_text, examples, limit=40):
    """Общий diff-хвост для боевого режима и предпросмотра.

    Единый источник формата: и предпросмотр, и запись показывают
    одни и те же @@ -A,B +C,D @@ блоки. Возвращает строку, начинающуюся
    с NL (или пустую, если диффить нечего и examples пуст).
    """
    NL = chr(10)
    out = ""
    try:
        import difflib as _df
        _old_lines = old_text.split(NL)
        _new_lines = new_text.split(NL)
        _diff = list(_df.unified_diff(_old_lines, _new_lines,
                                      lineterm="", n=2))
        # шапки ---/+++ не нужны — путь и так в заголовке
        _body = [_d for _d in _diff
                 if not _d.startswith("---")
                 and not _d.startswith("+++")]
        if _body:
            out += NL
            for _d in _body[:limit]:
                out += NL + "  " + _d
            if len(_body) > limit:
                out += (f"{NL}  … diff обрезан: "
                        f"{len(_body) - limit} строк")
        elif examples:
            # diff пуст (замена == поиск?): fallback на компактный показ
            for i, (b, a) in enumerate(examples, 1):
                out += f"{NL}  {i}) до:    {b}"
                out += f"{NL}     после: {a}"
    except Exception:
        if examples:
            for i, (b, a) in enumerate(examples, 1):
                out += f"{NL}  {i}) до:    {b}"
                out += f"{NL}     после: {a}"
    return out


def _check_py_syntax(text: str, path: Path):
    """Возвращает строку ошибки, если text — сломанный Python, иначе None.

    Только для *.py. Сообщение содержит строку/позицию/сниппет.
    """
    if path.suffix.lower() != ".py":
        return None
    try:
        compile(text, str(path), "exec")
    except SyntaxError as e:
        _loc = "строка " + str(e.lineno)
        if e.offset:
            _loc += ", поз. " + str(e.offset)
        _msg = "⛔ Синтаксическая ошибка в " + path.name + " (" + _loc + "): " + str(e.msg)
        if e.text:
            _msg += chr(10) + "    " + e.text.rstrip()
            if e.offset:
                _msg += chr(10) + "    " + " " * (e.offset - 1) + "^"
        if e.lineno:
            _src_lines = text.splitlines()
            _ctx_start = max(1, e.lineno - 4)
            _ctx_end = min(len(_src_lines), e.lineno + 4)
            _msg += chr(10) + "📋 Контекст вокруг строки " + str(e.lineno) + ":"
            for _ln_idx in range(_ctx_start, _ctx_end + 1):
                _mark = " -> " if _ln_idx == e.lineno else "    "
                _msg += chr(10) + f"{_mark}{_ln_idx:4d} | {_src_lines[_ln_idx - 1]}"
        _msg += chr(10) + "Файл НЕ изменён. Для промежуточной правки — «без_проверки»: true."
        return _msg
    except Exception as e:
        return "⛔ Ошибка компиляции " + path.name + ": " + str(e) + chr(10) + "Файл НЕ изменён."
    try:
        _actions_dir = Path(__file__).resolve().parent
        if path.resolve().parent == _actions_dir and not path.name.startswith("__"):
            from _core._validate_imports import check_source, format_report
            _bad = check_source(text)
            if _bad:
                return (
                    format_report({path.name: _bad})
                    + chr(10) + "💡 Файл НЕ изменён: сначала добавь пакет в ALLOWED_THIRD (_core/_validate_imports.py) или вынеси код в side/."
                )
    except Exception:
        pass
    return None


def _check_js_syntax(text: str, path: Path):
    """Возвращает строку ошибки, если text — сломанный JavaScript, иначе None."""
    if path.suffix.lower() != ".js":
        return None
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf

    _node = _sh.which("node")
    if _node:
        _tmp_path = None
        try:
            with _tf.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as _tfp:
                _tfp.write(text)
                _tmp_path = _tfp.name
            _res = _sp.run([_node, "--check", _tmp_path], capture_output=True, text=True, timeout=10)
            if _res.returncode != 0:
                _err = (_res.stderr or _res.stdout or "").strip()
                if _tmp_path:
                    _err = _err.replace(_tmp_path, path.name)
                return (
                    f"⛔ Синтаксическая ошибка JS в {path.name}:\n{_err}\n"
                    "Файл НЕ изменён. Используй «заменить_текст» для точечной правки или «без_проверки»: true."
                )
            return None
        except Exception:
            pass
        finally:
            if _tmp_path:
                try:
                    Path(_tmp_path).unlink(missing_ok=True)
                except Exception:
                    pass

    # Встроенный лексер-валидатор JS (если node не установлен в PATH)
    stack = []
    pairs = {"{": "}", "(": ")", "[": "]"}
    closing = {"}": "{", ")": "(", "]": "["}
    in_str = None
    in_line_comment = False
    in_block_comment = False
    line_no = 1
    col_no = 0
    n = len(text)
    i = 0

    for idx_l, raw_ln in enumerate(text.splitlines(), 1):
        if "${" in raw_ln and "`" not in raw_ln:
            return (
                f"⛔ Синтаксическая ошибка JS в {path.name} (строка {idx_l}): найден шаблон ${{...}} без обратных кавычек `...`:\n"
                f"    {raw_ln.strip()}\nФайл НЕ изменён. Используй «заменить_текст»."
            )
        if "/^(||||" in raw_ln:
            return (
                f"⛔ Синтаксическая ошибка JS в {path.name} (строка {idx_l}): повреждённое регулярное выражение:\n"
                f"    {raw_ln.strip()}\nФайл НЕ изменён. Используй «заменить_текст»."
            )

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "\n":
            if in_str in ("'", '"'):
                return (
                    f"⛔ Синтаксическая ошибка JS в {path.name} (строка {line_no}): незакрытый строковый литерал ({in_str}) до конца строки.\n"
                    "Файл НЕ изменён. Используй «заменить_текст»."
                )
            in_line_comment = False
            line_no += 1
            col_no = 0
            i += 1
            continue
        col_no += 1

        if in_line_comment:
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                col_no += 1
                continue
            i += 1
            continue
        if in_str:
            if ch == "\\":
                i += 2
                col_no += 1
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            col_no += 1
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            col_no += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            i += 1
            continue

        if ch in pairs:
            stack.append((ch, line_no, col_no))
        elif ch in closing:
            if not stack or stack[-1][0] != closing[ch]:
                exp = pairs[stack[-1][0]] if stack else "ничего"
                return (
                    f"⛔ Синтаксическая ошибка JS в {path.name} (строка {line_no}, поз. {col_no}): "
                    f"лишняя закрывающая '{ch}' (ожидалось '{exp}').\n"
                    "Файл НЕ изменён. Используй «заменить_текст»."
                )
            stack.pop()
        i += 1

    if in_str:
        return f"⛔ Синтаксическая ошибка JS в {path.name}: незакрытый литерал {in_str} в конце файла.\nФайл НЕ изменён."
    if stack:
        op, ln_o, col_o = stack[-1]
        return (
            f"⛔ Синтаксическая ошибка JS в {path.name} (строка {ln_o}, поз. {col_o}): "
            f"незакрытая скобка '{op}'.\nФайл НЕ изменён. Используй «заменить_текст»."
        )
    return None


def _check_code_syntax(text: str, path: Path):
    """Единая проверка синтаксиса для *.py и *.js перед записью."""
    suf = path.suffix.lower()
    if suf == ".py":
        return _check_py_syntax(text, path)
    if suf == ".js":
        return _check_js_syntax(text, path)
    return None


def _syn_ok_note(path: Path, skip_check: bool) -> str:
    """Пометка «· синтаксис OK» для .py/.js, когда проверка реально была."""
    if skip_check or path.suffix.lower() not in (".py", ".js"):
        return ""
    return " · синтаксис OK"


def _bak_note(name: str) -> str:
    """Хвост к сообщению об успехе: имя созданного бэкапа."""
    return " · бэкап: " + name if name else ""


def _backup_and_write(path, text: str, enc: str, no_backup: bool = False):
    """Бэкап оригинала + запись. Возвращает (имя_бэкапа, ошибка).

    Бэкап — копия файла НА ДИСКЕ (shutil.copy2), а не нормализованного
    текста: сохраняются CRLF, BOM, mtime. Имя .bak_YYYYMMDD_HHMMSS
    совместим с удалить_старые_бэкапы. При ошибке бэкапа запись
    отменяется — как в «переписать». Предпросмотр сюда не доходит.
    """
    if no_backup:
        try:
            _write_text(path, text, enc)
        except Exception as e:
            return "", "❌ Не удалось записать файл: " + str(e)
        return "", None

    from datetime import datetime
    import shutil

    _ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    _dst = path.with_name(path.name + ".bak_" + _ts)
    _i = 2
    while _dst.exists():
        _dst = path.with_name(path.name + ".bak_" + _ts + "_" + str(_i))
        _i += 1
    try:
        _retry_io(shutil.copy2, path, _dst)
    except Exception as e:
        return "", "❌ Бэкап не создан — запись отменена: " + str(e)
    try:
        _write_text(path, text, enc)
    except Exception as e:
        return _dst.name, "❌ Не удалось записать файл: " + str(e)
    return _dst.name, None


@register(["заменить_текст", "замена_текста", "заменить_в_тексте"])
def replace_text(args: dict) -> str:
    """Заменить X на Y в текстовом файле.

    Параметры:
      путь (обяз.)      — путь к файлу (или "память" / "memory" для файла памяти агента); алиас: файл
      найти (обяз.)     — что искать (X); алиасы: что, старое
      заменить (обяз.)  — на что заменить (Y); алиасы: на, новое, на_что
      все               — заменить все вхождения (по умолчанию false: заменяет первое и подсказывает, если нашлось больше)
      регулярка         — трактовать «найти» как regex (по умолчанию false)
      регистр           — учитывать регистр (по умолчанию true)
      предпросмотр      — не писать файл, только показать diff и счётчик
      без_бэкапа        — не создавать .bak_<TS> перед записью (по умолчанию false). Бэкап создаётся при любой реальной записи во всех режимах (обычный, CRLF, нестрогий); при ошибке бэкапа запись отменяется.
      показать_близкое  — при «не найдено» показать похожие строки (по умолчанию true)
      порог             — 0..1, минимальное сходство (по умолчанию 0.5)
      строк_в_контексте — сколько похожих строк показать (по умолчанию 3)
      без_проверки      — для *.py: отключить проверку синтаксиса перед записью (по умолчанию false; без неё сломанный код не пишется).
      без_отступов      — точечная замена по строкам без затрагивания ведущих пробелов (сравнение по lstrip() с сохранением оригинального отступа; требует равного числа строк).
      слабый_отступ     — ведущие пробелы/табы в каждой строке якоря
                          трактуются как [ \\t]* при поиске (не пересекает строки). По умолчанию
                          false для .py, true для остальных. Включай явно
                          для .py, если отступы в якоре и файле расходятся.
                          Замена должна содержать корректные отступы.

    Нестрогий поиск (fallback): NBSP/пробел, тире/дефис и кавычки «»/""/'' взаимозаменяемы; правится только найденный фрагмент.

    Пример:
      {"заменить_текст": {"путь": "C:/temp/a.txt", "найти": "foo", "заменить": "bar"}}
    """
    file_arg = args.get("путь") or args.get("файл")
    if not file_arg:
        return "❌ Не указан параметр «путь»"

    find_arg = args.get("найти")
    if find_arg is None:
        find_arg = args.get("что") or args.get("старое")
    if find_arg is None:
        return "❌ Не указан параметр «найти» (X)"

    repl_arg = args.get("заменить")
    if repl_arg is None:
        repl_arg = args.get("на") or args.get("новое") or args.get("на_что")
    if repl_arg is None:
        return "❌ Не указан параметр «заменить» (Y)"

    find_s = str(find_arg)
    repl_s = str(repl_arg)
    use_regex = _as_bool(args.get("регулярка", args.get("regex")), False)
    replace_all = _as_bool(args.get("все"), False)
    total_found = 0
    case_sensitive = _as_bool(args.get("регистр"), True)
    preview = _as_bool(args.get("предпросмотр"), False)
    skip_check = _as_bool(args.get("без_проверки"), False)
    # Авто-бэкап оригинала перед записью — паритет с «переписать».
    no_backup = _as_bool(args.get("без_бэкапа", args.get("no_backup")), False)

    _is_memory_alias = str(file_arg).strip().lower() in ("память", "memory", "память_агента")
    if _is_memory_alias:
        from _storage import MEMLIST_FILE as _MEM_FILE
        path = Path(_MEM_FILE)
    else:
        path = Path(file_arg).expanduser()

    # Слабый отступ: ведущие пробелы в каждой строке якоря → [ \t]* (не пересекает строки)
    # По умолчанию false для .py (отступ = синтаксис), true для остальных.
    flex_indent = args.get("слабый_отступ", args.get("flex_indent"))
    if flex_indent is None:
        flex_indent = not path.suffix.lower() in (".py", ".pyw")
    flex_indent = _as_bool(flex_indent, flex_indent)
    no_indent = _as_bool(args.get("без_отступов", args.get("no_indent")), False)
    if not path.exists():
        return f"❌ Файл не найден: {path}"
    if not path.is_file():
        from _utils import not_a_file_msg
        return not_a_file_msg(path)

    forbidden = _is_forbidden(path)
    if forbidden:
        return f"❌ Запись в {forbidden} запрещена"

    try:
        text, enc = _read_text(path)
    except Exception as e:
        return f"❌ Не удалось прочитать файл: {e}"

    if _is_memory_alias:
        import json as _json_mem
        try:
            _mem_items = _json_mem.loads(text)
        except Exception as _je:
            return f"⛔ Ошибка чтения JSON в {path.name}: {_je}"
        if not isinstance(_mem_items, list):
            return f"⛔ Ожидался список в {path.name}, получено: {type(_mem_items).__name__}"

        _flags_m = 0 if case_sensitive else re.IGNORECASE
        _find_candidates = []
        _raw_f = find_s.strip()
        if _raw_f.endswith(","):
            _raw_f_nocomma = _raw_f[:-1].strip()
        else:
            _raw_f_nocomma = _raw_f
        for _cand_raw in (find_s, _raw_f, _raw_f_nocomma):
            if _cand_raw and _cand_raw not in _find_candidates:
                _find_candidates.append(_cand_raw)
            if len(_cand_raw) >= 2 and _cand_raw.startswith('"') and _cand_raw.endswith('"'):
                try:
                    _unq = _json_mem.loads(_cand_raw)
                    if isinstance(_unq, str) and _unq not in _find_candidates:
                        _find_candidates.append(_unq)
                except Exception:
                    pass

        _repl_clean = repl_s
        _rs_strip = repl_s.strip()
        if _rs_strip.endswith(","):
            _rs_strip = _rs_strip[:-1].strip()
        if len(_rs_strip) >= 2 and _rs_strip.startswith('"') and _rs_strip.endswith('"'):
            try:
                _unq_r = _json_mem.loads(_rs_strip)
                if isinstance(_unq_r, str):
                    _repl_clean = _unq_r
            except Exception:
                pass

        def _apply_mem_pattern(_pat_obj, _limit_one):
            _new_list = []
            _total_cnt = 0
            _ex_m = []
            _removed_cnt = 0
            for _item in _mem_items:
                if not isinstance(_item, str):
                    _new_list.append(_item)
                    continue
                if _limit_one and _total_cnt >= 1:
                    _new_list.append(_item)
                    continue
                _rem_limit = (1 - _total_cnt) if _limit_one else 0
                _repl_arg_m = _repl_clean if use_regex else (lambda m: _repl_clean)
                _updated, _c = _pat_obj.subn(_repl_arg_m, _item, count=_rem_limit)
                if _c > 0:
                    _total_cnt += _c
                    if len(_ex_m) < 5:
                        _ex_m.append((_item, _updated if _updated.strip() else "<удалено>"))
                    if _updated.strip():
                        _new_list.append(_updated)
                    else:
                        _removed_cnt += 1
                else:
                    _new_list.append(_item)
            return _new_list, _total_cnt, _ex_m, _removed_cnt

        _matched_items = None
        _cnt_m = 0
        _total_found_m = 0
        _examples_m = []
        _removed_m = 0
        _used_fuzzy_m = False

        for _cand in _find_candidates:
            if use_regex:
                try:
                    _pat_m = re.compile(_cand, _flags_m)
                except re.error as _re_err:
                    return f"❌ Ошибка в регулярном выражении: {_re_err}"
            else:
                _pat_m = re.compile(re.escape(_cand), _flags_m)
            _, _tot_c, _, _ = _apply_mem_pattern(_pat_m, False)
            if _tot_c > 0:
                _total_found_m = _tot_c
                _matched_items, _cnt_m, _examples_m, _removed_m = _apply_mem_pattern(_pat_m, not replace_all)
                break

        if _cnt_m == 0 and not use_regex:
            for _cand in _find_candidates:
                _flex_m = _flexible_pattern(_cand) if _cand else ""
                if not _flex_m:
                    continue
                try:
                    _pat_mf = re.compile(_flex_m, _flags_m)
                except re.error:
                    continue
                _, _tot_c, _, _ = _apply_mem_pattern(_pat_mf, False)
                if _tot_c > 0:
                    _total_found_m = _tot_c
                    _matched_items, _cnt_m, _examples_m, _removed_m = _apply_mem_pattern(_pat_mf, not replace_all)
                    _used_fuzzy_m = True
                    break

        if _cnt_m > 0:
            _new_mem_text = _json_mem.dumps(_matched_items, ensure_ascii=False, indent=2) + "\n"
            _multi_hint_m = (
                f'\n💡 Найдено вхождений: {_total_found_m} (заменено только первое). Чтобы заменить все, передай "все": true.'
                if (not replace_all and _total_found_m > 1) else ""
            )
            _fuzzy_note = " (гибкий поиск)" if _used_fuzzy_m else ""
            _rem_note = f", удалено пустых записей: {_removed_m}" if _removed_m else ""
            if preview:
                _out = f"👁 [предпросмотр] Заменилось бы {_cnt_m} вхождений в {path.name}{_fuzzy_note}{_rem_note}:"
                return _out + _multi_hint_m + _build_diff_out(text, _new_mem_text, _examples_m)
            _bak, _berr = _backup_and_write(path, _new_mem_text, enc, no_backup)
            if _berr:
                return _berr
            _out = f"✅ Заменено {_cnt_m} вхождений в {path.name} (кодировка {enc}{_fuzzy_note}{_rem_note})" + _bak_note(_bak) + _multi_hint_m
            return _out + _build_diff_out(text, _new_mem_text, _examples_m)

    # Файл может быть CRLF. Нормализуем до LF — иначе поиск
    # по «найти» из JSON (без \r) не совпадает. При записи вернём обратно.
    _orig_crlf = "\r\n" in text
    if _orig_crlf:
        text = text.replace("\r\n", "\n").replace("\r", "\n")

    if no_indent:
        # Умная замена: игнорируем отступы при поиске, авто-выравниваем замену,
        # поддерживаем вставку/удаление строк (разное количество строк в найти/заменить)
        find_lines = find_s.split('\n')
        repl_lines = repl_s.split('\n')
        
        # Строим regex для поиска блока, игнорируя ведущие пробелы в каждой строке якоря
        esc_lines = []
        for ln in find_lines:
            stripped = ln.lstrip()
            if stripped:
                esc_lines.append(r'\s*' + re.escape(stripped))
            else:
                esc_lines.append(r'\s*') # Пустая строка в якоре
        pattern_str = '\n'.join(esc_lines)
        
        try:
            pattern = re.compile(pattern_str)
        except re.error as e:
            return f"❌ Ошибка в регулярном выражении (без_отступов): {e}"
            
        match = pattern.search(text)
        if not match:
            return "❌ Совпадений не найдено в " + path.name + " (без_отступов)"
            
        # Определяем базовый отступ первой строки найденного блока в файле
        matched_text = match.group(0)
        first_matched_line = matched_text.split('\n')[0]
        base_indent = first_matched_line[:len(first_matched_line) - len(first_matched_line.lstrip())]
        
        # Применяем этот базовый отступ ко всем строкам замены (включая вставленные)
        indented_repl_lines = [base_indent + ln if ln.strip() else ln for ln in repl_lines]
        replacement_text = '\n'.join(indented_repl_lines)
        
        # Выполняем замену (только первое вхождение, если replace_all=False)
        count = 1 if not replace_all else 0
        new_text = pattern.sub(lambda m: replacement_text, text, count=count)
        cnt = 1 if new_text != text else 0
        
        if cnt == 0:
            return "❌ Совпадений не найдено в " + path.name + " (без_отступов)"

    flags = 0 if case_sensitive else re.IGNORECASE
    cnt = 0
    examples = []          # (до, после) с контекстом
    CTX = 25               # символов контекста слева/справа
    MAX_SAMPLES = 3        # сколько разных фрагментов показывать

    def _snip(s, pos, length):
        a = max(0, pos - CTX)
        b = min(len(s), pos + length + CTX)
        left = "…" if a > 0 else ""
        right = "…" if b < len(s) else ""
        return left + s[a:b].replace(chr(10), "⏎") + right

    def _ctx_pair(src, pos, match_len, repl_s):
        """Снимки «до» и «после» с CTX символами контекста.

        Оба строятся из СЫРОГО текста — поэтому «после» гарантированно
        отличается от «до» даже когда find/repl содержит переводы строк.
        Подмена \n на ⏎ применяется в самом конце, после нарезки.
        """
        a = max(0, pos - CTX)
        b = min(len(src), pos + match_len + CTX)
        left = "…" if a > 0 else ""
        right = "…" if b < len(src) else ""

        before_raw = src[a:b]
        after_raw = src[a:pos] + repl_s + src[pos + match_len:b]

        def _fmt(x):
            return left + x.replace(chr(10), "⏎") + right

        return _fmt(before_raw), _fmt(after_raw)

    if no_indent:
        # Точечная замена подстрок без затрагивания ведущих пробелов
        find_lines = find_s.split('\n')
        repl_lines = repl_s.split('\n')
        if len(find_lines) != len(repl_lines):
            return "❌ При без_отступов: количество строк в «найти» и «заменить» должно совпадать"
        
        text_lines = text.split('\n')
        new_text_lines = []
        replacements_made = 0
        find_idx = 0
        
        for line in text_lines:
            if find_idx < len(find_lines):
                find_line = find_lines[find_idx]
                find_stripped = find_line.lstrip()
                line_stripped = line.lstrip()
                
                if line_stripped == find_stripped:
                    # Совпадение — заменяем непробельную часть, сохраняя отступ
                    leading = line[:len(line) - len(line_stripped)]
                    new_text_lines.append(leading + repl_lines[find_idx])
                    replacements_made += 1
                    find_idx += 1
                    if not replace_all:
                        # Добавляем остальные строки текста
                        new_text_lines.extend(text_lines[text_lines.index(line) + 1:])
                        break
                else:
                    new_text_lines.append(line)
            else:
                new_text_lines.append(line)
        
        if replacements_made == len(find_lines):
            new_text = '\n'.join(new_text_lines)
            cnt = replacements_made
            # Продолжаем с проверкой синтаксиса и записью (код ниже)
        else:
            return "❌ Совпадений не найдено в " + path.name + " (без_отступов)"
    
    if use_regex:
        try:
            pattern = re.compile(find_s, flags)
        except re.error as e:
            return f"❌ Ошибка в регулярном выражении: {e}"
        _limit = 0 if replace_all else 1
        def _repl(m):
            if len(examples) < MAX_SAMPLES:
                examples.append(_ctx_pair(text, m.start(),
                                          m.end() - m.start(), repl_s))
            return repl_s
        new_text, cnt = pattern.subn(_repl, text, count=_limit)
        if cnt > 0:
            total_found = cnt if replace_all else len(pattern.findall(text))
    else:
        # Точный поиск — через regex, с теми же границами слова.
        # Так «записать_файл» не цепляет «перезаписать_файл»,
        # а «файл» — «подфайл». Фразы/JSON не затрагиваются.
        if flex_indent:
            # Ведущие пробелы/табы в начале каждой строки → [ \t]* (не пересекает строки)
            _lines = find_s.split('\n')
            _esc_lines = []
            for _ln in _lines:
                _m = re.match(r'^([ \t]+)(.*)', _ln, re.DOTALL)
                if _m:
                    _esc_lines.append(r'[ \t]*' + re.escape(_m.group(2)))
                else:
                    _esc_lines.append(re.escape(_ln))
            _pat_src = '\n'.join(_esc_lines)
        else:
            # Багфикс: раньше компилировался сырой find_s как regex —
            # падало на Python-коде со скобками/квадратными скобками
            # (re.PatternError: unbalanced parenthesis). Экранируем.
            _pat_src = re.escape(find_s)
        # Границы слова проверяем по ИСХОДНОМУ find_s (не по _pat_src):
        # иначе на экранированной строке re.fullmatch(r"\w+") не сработает.
        _word_find = bool(re.fullmatch(r"\w+", find_s))
        if _word_find:
            _pat_src = r"(?<!\w)" + _pat_src + r"(?!\w)"
        _pat_plain = re.compile(_pat_src, flags)
        _limit_plain = 0 if replace_all else 1

        def _repl_plain(m):
            if len(examples) < MAX_SAMPLES:
                examples.append(_ctx_pair(text, m.start(),
                                          m.end() - m.start(), repl_s))
            return repl_s

        new_text, cnt = _pat_plain.subn(_repl_plain, text, count=_limit_plain)
        if cnt > 0:
            total_found = cnt if replace_all else len(_pat_plain.findall(text))

    if cnt == 0:
        # --- попытка 2: нормализация переводов строк (CRLF <-> LF) ---
        NL = chr(10)
        CR = chr(13)
        if NL in find_s:
            _variants = []
            if CR + NL in find_s:
                _variants.append(find_s.replace(CR + NL, NL))
            else:
                _variants.append(find_s.replace(NL, CR + NL))
            for _v in _variants:
                if not _v or _v == find_s:
                    continue
                if _v in text:
                    _total2 = text.count(_v)
                    _cnt2 = _total2 if replace_all else 1
                    _multi_hint2 = (
                        f'\n💡 Найдено вхождений: {_total2} (заменено только первое). Чтобы заменить все, передай "все": true.'
                        if (not replace_all and _total2 > 1) else ""
                    )
                    if replace_all:
                        _new2 = text.replace(_v, repl_s)
                    else:
                        _new2 = text.replace(_v, repl_s, 1)
                    if preview:
                        _out = ("👁 [предпросмотр] Заменилось бы " + str(_cnt2)
                                + " вхождений в " + path.name
                                + " (нашлось после нормализации переводов строк):")
                        if not skip_check:
                            _pe = _check_py_syntax(_new2, path)
                            if _pe:
                                _out = _pe + "\n\n" + _out
                            else:
                                _out += _syn_ok_note(path, skip_check)
                        return _out + _multi_hint2 + _build_diff_out(text, _new2, [])
                    if not skip_check:
                        _we = _check_py_syntax(_new2, path)
                        if _we:
                            return _we
                    # Багфикс: CRLF восстанавливается, как в двух других путях.
                    _new2w = _new2.replace(NL, CR + NL) if _orig_crlf else _new2
                    _bak, _berr = _backup_and_write(path, _new2w, enc, no_backup)
                    if _berr:
                        return _berr
                    return ("✅ Заменено " + str(_cnt2) + " вхождений в "
                            + path.name + " (нашлось после нормализации "
                            "переводов строк)" + _syn_ok_note(path, skip_check)
                            + _bak_note(_bak) + _multi_hint2)

        # --- попытка 3: нестрогий поиск (всегда как fallback) ---
        # ВАЖНО (багфикс): раньше здесь нормализовали ВЕСЬ файл и
        # записывали нормализованную версию — терялась типографика
        # (тире, кавычки, NBSP) во всём файле, а не только в месте
        # правки. Теперь строим «гибкий» regex из find_s и ищем его
        # в ОРИГИНАЛЬНОМ тексте. Замена — только в найденном
        # фрагменте, остальной файл не трогается.
        if not use_regex:
            _flex = _flexible_pattern(find_s) if find_s else ""
            _pat = None
            if _flex:
                try:
                    _pat = re.compile(_flex, flags)
                except re.error:
                    _pat = None
            if _pat is not None:
                _limit3 = 0 if replace_all else 1
                _ex3 = []
                def _repl3(m):
                    if len(_ex3) < MAX_SAMPLES:
                        _ex3.append(_ctx_pair(text, m.start(),
                                              m.end() - m.start(), repl_s))
                    return repl_s
                _new3, _cnt3 = _pat.subn(_repl3, text, count=_limit3)
                if _cnt3 > 0:
                    _total3 = _cnt3 if replace_all else len(_pat.findall(text))
                    _multi_hint3 = (
                        f'\n💡 Найдено вхождений: {_total3} (заменено только первое). Чтобы заменить все, передай "все": true.'
                        if (not replace_all and _total3 > 1) else ""
                    )
                    if preview:
                        _out = ("👁 [предпросмотр, нестрого] Заменилось бы "
                                + str(_cnt3) + " вхождений в " + path.name
                                + " (гибкий поиск: NBSP/тире/кавычки):")
                        if not skip_check:
                            _pe = _check_py_syntax(_new3, path)
                            if _pe:
                                _out = _pe + "\n\n" + _out
                            else:
                                _out += _syn_ok_note(path, skip_check)
                        return _out + _multi_hint3 + _build_diff_out(text, _new3, _ex3)
                    if not skip_check:
                        _we = _check_py_syntax(_new3, path)
                        if _we:
                            return _we
                    _new3w = _new3.replace(NL, CR + NL) if _orig_crlf else _new3
                    _bak, _berr = _backup_and_write(path, _new3w, enc, no_backup)
                    if _berr:
                        return _berr
                    return ("✅ Заменено " + str(_cnt3) + " вхождений в "
                            + path.name + " (нестрогий режим — гибкий "
                            "поиск NBSP/тире/кавычек; остальной файл "
                            "не изменён)"
                            + _syn_ok_note(path, skip_check) + _bak_note(_bak) + _multi_hint3)

        # --- попытка 4: показать похожие строки ---
        out = "❌ Совпадений не найдено в " + path.name
        show_close = _as_bool(args.get("показать_близкое"), True)
        if not show_close:
            return out

        try:
            threshold = float(args.get("порог", 0.5))
        except (TypeError, ValueError):
            threshold = 0.5
        try:
            max_n = int(args.get("строк_в_контексте", 3))
        except (TypeError, ValueError):
            max_n = 3
        if max_n < 1:
            max_n = 3

        needle_first = ""
        for _l in find_s.split(NL):
            if _l.strip():
                needle_first = _l.strip()
                break
        if not needle_first:
            return out + NL + NL + "(«найти» пустой)"

        try:
            import difflib as _df
        except Exception:
            return out

        text_lines = text.split(NL)
        candidates = []
        for _i, _line in enumerate(text_lines):
            _ls = _line.strip()
            if not _ls:
                continue
            _r = _df.SequenceMatcher(None, needle_first, _ls).ratio()
            if _r >= threshold:
                candidates.append((_r, _i, _ls))
        candidates.sort(key=lambda x: -x[0])
        candidates = candidates[:max_n]

        if not candidates:
            out += NL + NL + ("(похожих строк не найдено — проверь кодировку "
                              "файла или невидимые символы)")
            return out

        _find_lines = find_s.split(NL)

        def _line_div(a, b):
            """Вернуть (kind, pos, extra) для пары строк или None."""
            _m = min(len(a), len(b))
            for _ci in range(_m):
                if a[_ci] != b[_ci]:
                    return ("char", _ci, None)
            if len(a) > len(b):
                return ("tail_find", _m, a[_m:])
            if len(b) > len(a):
                return ("tail_file", _m, b[_m:])
            return None

        _summary = []
        _r0, _i0, _ls0 = candidates[0]
        _block_end0 = min(len(text_lines), _i0 + len(_find_lines))
        _file_block0 = text_lines[_i0:_block_end0]
        _n_cmp = min(len(_find_lines), len(_file_block0))
        for _k in range(_n_cmp):
            _a = _find_lines[_k]
            _b = _file_block0[_k]
            if _a == _b:
                continue
            _d = _line_div(_a, _b)
            if _d is None:
                continue
            _kind, _pos, _extra = _d
            _ln = _i0 + 1 + _k
            if _kind == "char":
                _summary.append(
                    "🔍 Первое расхождение: стр. " + str(_ln)
                    + ", поз. " + str(_pos))
                _summary.append("    в «ищем»:  " + repr(_a[_pos])
                                + "  (U+" + format(ord(_a[_pos]), "04X") + ")")
                _summary.append("    в файле:   " + repr(_b[_pos])
                                + "  (U+" + format(ord(_b[_pos]), "04X") + ")")
            elif _kind == "tail_find":
                _summary.append(
                    "🔍 Первое расхождение: стр. " + str(_ln)
                    + " — в «ищем» +" + str(len(_extra)) + " симв.")
                _tail = _extra[:80] + ("…" if len(_extra) > 80 else "")
                _summary.append("    лишнее:  " + repr(_tail))
                _head = _b[:40] + ("…" if len(_b) > 40 else "")
                _summary.append("    в файле: " + repr(_head))
            else:
                _summary.append(
                    "🔍 Первое расхождение: стр. " + str(_ln)
                    + " — в файле +" + str(len(_extra)) + " симв.")
                _tail = _extra[:80] + ("…" if len(_extra) > 80 else "")
                _summary.append("    лишнее:  " + repr(_tail))
                _head = _a[:40] + ("…" if len(_a) > 40 else "")
                _summary.append("    в «ищем»: " + repr(_head))
            break
        else:
            if len(_find_lines) > len(_file_block0):
                _k = _n_cmp
                _summary.append(
                    "🔍 В «ищем» есть строка, которой нет в файле "
                    "(после стр. " + str(_i0 + _k) + "):")
                _summary.append("    L" + str(_k + 1) + ": "
                                + repr(_find_lines[_k][:120]))
            elif len(_file_block0) > len(_find_lines):
                _k = _n_cmp
                _summary.append(
                    "🔍 В файле есть строка, которой нет в «ищем» "
                    + "(после стр. " + str(_i0 + _k) + "):")
                _summary.append("    в файле L" + str(_k + 1) + ": "
                                + repr(_file_block0[_k][:120]))

        out += NL + NL
        if _summary:
            for _s in _summary:
                out += NL + _s
            out += NL + NL

        _c0_r, _c0_i, _ = next(iter(candidates))
        _c0_block = text_lines[_c0_i:min(len(text_lines), _c0_i + len(_find_lines))]
        if _c0_block == _find_lines:
            out += "⚠️ Строки идентичны по тексту — проверь невидимые символы (NBSP, tab, trailing spaces)." + NL + NL
        elif len(_find_lines) > len(_c0_block):
            out += ("⚠️ В файле после стр. " + str(_c0_i + 1) + " только "
                    + str(len(_c0_block)) + " строк(и), а в «найти» — " + str(len(_find_lines)) + "." + NL + NL)[0]
        _c0_start = max(1, _c0_i + 1)
        _c0_end = min(len(text_lines), _c0_i + max(len(_find_lines), 5))
        _exact_snip = NL.join(text_lines[_c0_start - 1:_c0_end])
        _bt3 = chr(96) * 3
        out += (
            NL + NL + "📋 Точный фрагмент в файле (стр. "
            + str(_c0_start) + "-" + str(_c0_end) + ", бери якорь отсюда):"
            + NL + _bt3 + "text" + NL + _exact_snip + NL + _bt3
            + NL + "💡 Или прочитай шире: "
            + '{"читать": {"путь": "' + str(path).replace("\\", "/")
            + '", "начало": ' + str(max(1, _c0_start - 10))
            + ', "конец": ' + str(min(len(text_lines), _c0_end + 15)) + "}}"
        )
        return out

    _multi_hint = (
        f'\n💡 Найдено вхождений: {total_found} (заменено только первое). Чтобы заменить все, передай "все": true.'
        if (not replace_all and total_found > 1) else ""
    )
    if preview:
        _out = f"👁 [предпросмотр] Заменилось бы {cnt} вхождений в {path.name}:"
        if not skip_check:
            _pe = _check_code_syntax(new_text, path)
            if _pe:
                _out = _pe + "\n\n" + _out
            else:
                _out += _syn_ok_note(path, skip_check)
        return _out + _multi_hint + _build_diff_out(text, new_text, examples)

    if not skip_check:
        _we = _check_code_syntax(new_text, path)
        if _we:
            return _we

    if _is_memory_alias or path.suffix.lower() == ".json":
        import json as _json_chk
        try:
            _parsed_mem = _json_chk.loads(new_text)
        except Exception:
            if not use_regex and '"' in repl_s and '\\"' not in repl_s:
                _fixed_repl = repl_s.replace('"', '\\"')
                _alt_text = new_text.replace(repl_s, _fixed_repl)
                try:
                    _parsed_mem = _json_chk.loads(_alt_text)
                    new_text = _alt_text
                except Exception as _je:
                    return f"⛔ Ошибка JSON после замены в {path.name}: {_je}"
            else:
                return f"⛔ Ошибка JSON после замены в {path.name} — замена отменена"
        if _is_memory_alias and isinstance(_parsed_mem, list):
            _cleaned = [x for x in _parsed_mem if not (isinstance(x, str) and not x.strip())]
            if len(_cleaned) != len(_parsed_mem):
                new_text = _json_chk.dumps(_cleaned, ensure_ascii=False, indent=2)

    _new_to_write = new_text.replace("\n", "\r\n") if _orig_crlf else new_text
    _bak, _berr = _backup_and_write(path, _new_to_write, enc, no_backup)
    if _berr:
        return _berr

    _out = (f"✅ Заменено {cnt} вхождений в {path.name} (кодировка {enc})"
            + _syn_ok_note(path, skip_check) + _bak_note(_bak) + _multi_hint)
    return _out + _build_diff_out(text, new_text, examples)


def _parse_ranges(ranges_arg, total_lines):
    """Парсит «диапазоны». Возвращает (список (start,end), ошибка)."""
    if ranges_arg is None:
        return None, "❌ Не указан параметр «диапазоны»"
    if isinstance(ranges_arg, (list, tuple)):
        parts = []
        for item in ranges_arg:
            if isinstance(item, (int, float)):
                parts.append(str(int(item)))
            else:
                parts.extend(re.split(r"[;,]", str(item)))
    elif isinstance(ranges_arg, (int, float)):
        parts = [str(int(ranges_arg))]
    else:
        parts = re.split(r"[;,]", str(ranges_arg))
    parts = [p.strip() for p in parts if p and p.strip()]
    if not parts:
        return None, "❌ Пустой параметр «диапазоны»"
    pairs = []
    for p in parts:
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", p)
        if m:
            s, e = int(m.group(1)), int(m.group(2))
        elif re.fullmatch(r"\d+", p):
            s = e = int(p)
        else:
            return None, f"❌ Неверный формат диапазона: {p!r} (ожидается N или N-M)"
        if s < 1:
            return None, f"❌ Номер строки должен быть ≥ 1: {p}"
        if s > e:
            return None, f"❌ Начало диапазона больше конца: {p}"
        if e > total_lines:
            return None, f"❌ Диапазон {p} за пределами файла (строк: {total_lines})"
        pairs.append((s, e))
    return pairs, None


@register(["изменить_отступы", "сдвинуть_отступы"])
def change_indents(args: dict) -> str:
    """Сдвинуть отступы у строк файла в указанных диапазонах.

    Параметры:
      путь (обяз.)      — путь к файлу; алиас: файл
      диапазоны (обяз.) — "1-100;300-400", ["1-100","300"], "17" или 17;
                          номера 1-базные, включительно
      сдвиг (обяз.)     — целое, например 4 (добавить) или -4 (убрать);
                          таб в начале = 4 пробела. Пустые строки не трогаются.
      предпросмотр      — не писать файл, только diff (по умолч. false)
      без_бэкапа        — не создавать .bak_<TS> (по умолч. false)
      без_проверки      — для *.py отключить проверку синтаксиса (по умолч. false)
    """
    file_arg = args.get("путь") or args.get("файл")
    if not file_arg:
        return "❌ Не указан параметр «путь»"

    ranges_arg = args.get("диапазоны", args.get("диапазон", args.get("range")))
    if ranges_arg is None:
        return "❌ Не указан параметр «диапазоны»"

    shift_raw = args.get("сдвиг", args.get("shift"))
    if shift_raw is None:
        return "❌ Не указан параметр «сдвиг»"
    try:
        shift = int(shift_raw)
    except (TypeError, ValueError):
        return f"❌ «сдвиг» должен быть целым числом, получено: {shift_raw!r}"
    if shift == 0:
        return "❌ «сдвиг» не может быть 0"

    preview = _as_bool(args.get("предпросмотр"), False)
    skip_check = _as_bool(args.get("без_проверки"), False)
    no_backup = _as_bool(args.get("без_бэкапа", args.get("no_backup")), False)

    path = Path(file_arg).expanduser()
    if not path.exists():
        return f"❌ Файл не найден: {path}"
    if not path.is_file():
        from _utils import not_a_file_msg
        return not_a_file_msg(path)
    forbidden = _is_forbidden(path)
    if forbidden:
        return f"❌ Запись в {forbidden} запрещена"

    try:
        text, enc = _read_text(path)
    except Exception as e:
        return f"❌ Не удалось прочитать файл: {e}"

    _orig_crlf = "\r\n" in text
    if _orig_crlf:
        text = text.replace("\r\n", "\n").replace("\r", "\n")

    lines = text.split("\n")
    total = len(lines)
    pairs, err = _parse_ranges(ranges_arg, total)
    if err:
        return err

    touched = 0
    changed = 0
    for (s, e) in pairs:
        for i in range(s - 1, e):
            ln = lines[i]
            if not ln.strip():
                continue
            touched += 1
            if shift > 0:
                new_ln = " " * shift + ln
            else:
                stripped = ln.lstrip(" ")
                lead = len(ln) - len(stripped)
                if not stripped:
                    continue
                cut = min(lead, -shift)
                new_ln = ln[cut:]
            if new_ln != ln:
                lines[i] = new_ln
                changed += 1

    if changed == 0:
        return f"ℹ️ Нечего менять в {path.name}: сдвиг {shift:+d} не затронул ни одной непустой строки"

    new_text = "\n".join(lines)

    if preview:
        _out = (f"👁 [предпросмотр] Сдвиг {shift:+d} затронул бы {changed} из "
                f"{touched} непустых строк в {path.name}:")
        if not skip_check:
            _pe = _check_code_syntax(new_text, path)
            if _pe:
                _out = _pe + "\n\n" + _out
            else:
                _out += _syn_ok_note(path, skip_check)
        return _out + _build_diff_out(text, new_text, [])

    if not skip_check:
        _we = _check_code_syntax(new_text, path)
        if _we:
            return _we

    _new_to_write = new_text.replace("\n", "\r\n") if _orig_crlf else new_text
    _bak, _berr = _backup_and_write(path, _new_to_write, enc, no_backup)
    if _berr:
        return _berr

    _out = (f"✅ Сдвинуты отступы у {changed} из {touched} непустых строк "
            f"в {path.name} (сдвиг {shift:+d}, кодировка {enc})"
            + _syn_ok_note(path, skip_check) + _bak_note(_bak))
    return _out + _build_diff_out(text, new_text, [])