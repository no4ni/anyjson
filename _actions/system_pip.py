"""Установка Python-пакетов через pip (отдельная команда).

Запускается внутри процесса anyjson через subprocess — не через
команду "питон" и не через _py_guard. Whitelist "запуск" не
расширяется: pip туда по-прежнему не входит.

Защита от инъекций:
  • имя пакета матчит строгий regex (буквы, цифры, . _ -, [extras],
    опц. ==version);
  • любые shell-метасимволы, URL, слеши, пробелы в <имя> — блок;
  • вызов строго [sys.executable, "-m", "pip", "install", <имя>],
    без shell; опционально --index-url <whitelist>;
  • <индекс> — отдельный канал: только https, host из
    _ALLOWED_INDEX_HOSTS (pypi.org, download.pytorch.org).
    Расширение whitelist'а — задача оператора/LLM, не агента.
"""
import os
import re
import subprocess
import sys
import time

from _actions import register


_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.\-]*"           # имя пакета
    r"(\[[A-Za-z0-9_,\-]+\])?"                # опционально [extras]
    r"(==[A-Za-z0-9][A-Za-z0-9_.\-+*]*)?"     # опц. ==version
)                                              # (2.9.0, 2.9.0+cu128, 2.9.*)

_FORBIDDEN_SUBSTR = (
    "--target", "--index-url", "--extra-index-url",
    "--trusted-host", "--prefix", "--user",
    "--editable", "-e ", "-e=",
    "file://", "http://", "https://", "ftp://",
    "/", "\\",
    ";", "&", "|", ">", "<", "`", "$",
    " ", "\t", "\n", "\r",
)


_ALLOWED_INDEX_HOSTS = {
    "pypi.org",
    "download.pytorch.org",
}

_INDEX_SHORTCUTS = {
    "pypi": "https://pypi.org/simple/",
    "pytorch": "https://download.pytorch.org/whl/cu128",
}


def _installed_torch_version():
    try:
        import importlib.metadata as _im
        return _im.version("torch")
    except Exception:
        return ""


def _extract_cu_tag(pkg_spec):
    m = re.search(r"\+(cu\d+|cpu|rocm[\d.]*)", pkg_spec or "", re.I)
    return m.group(1).lower() if m else ""


def _validate_index_url(raw, pkg_spec=""):
    """Проверить и нормализовать URL индекса pip.

    Возвращает (url|None, error|None). None, None — индекс не задан.
    """
    from urllib.parse import urlparse, urlunparse
    s = (raw or "").strip()
    if not s:
        return None, None
    cu_tag = _extract_cu_tag(pkg_spec) or _extract_cu_tag(_installed_torch_version())
    if s.lower() in _INDEX_SHORTCUTS:
        s = _INDEX_SHORTCUTS[s.lower()]
        if cu_tag and "download.pytorch.org" in s:
            s = f"https://download.pytorch.org/whl/{cu_tag}"
    if "://" not in s:
        s = "https://" + s.lstrip("/")
    try:
        p = urlparse(s)
    except Exception as e:
        return None, f"❌ Не удалось разобрать индекс: {e}"
    if p.scheme != "https":
        return None, (f"❌ Индекс должен быть https, получено: {p.scheme!r}. "
                      f"Пример: https://pypi.org/simple/")
    if p.username or p.password:
        return None, "❌ Учётные данные в URL индекса запрещены."
    host = (p.hostname or "").lower()
    if host in ("pytorch.org", "www.pytorch.org"):
        host = "download.pytorch.org"
        p = p._replace(netloc=host)
    if host == "download.pytorch.org" and p.path.strip("/") in ("", "whl"):
        tag = cu_tag or "cu128"
        p = p._replace(path=f"/whl/{tag}")
    s = urlunparse(p)
    if host not in _ALLOWED_INDEX_HOSTS:
        return None, (f"❌ Домен индекса {host!r} не разрешён. "
                      f"Допустимо: {sorted(_ALLOWED_INDEX_HOSTS)}. "
                      f"Для PyTorch укажи \"индекс\": \"pytorch\" или "
                      f"\"https://download.pytorch.org/whl/{cu_tag or 'cu124'}\".")
    if ".." in (p.path or ""):
        return None, "❌ '..' в пути индекса запрещён."
    if p.query or p.fragment:
        return None, "❌ query/fragment в URL индекса запрещены."
    return s, None


@register(["установить_пакет", "поставить_пакет", "pip_install"])
def pip_install(args):
    """Установить Python-пакет через pip.

    Параметры:
      имя      — имя пакета (обязательно), с extras и опц. версией:
                 "thorvg-python", "thorvg-python[full]",
                 "torch==2.9.0", "torch==2.9.0+cu128", "numpy==2.1.*".
                 Поддерживается только "==" (фиксация/wildcard),
                 другие компараторы (>=, <=, ~=) — нет.
      индекс   — URL индекса pip (алиасы: index_url, источник).
                 https, домен из _ALLOWED_INDEX_HOSTS
                 (pypi.org, download.pytorch.org). Сокращения:
                 "pypi" → https://pypi.org/simple/,
                 "pytorch" → https://download.pytorch.org/whl/cu128.
                 Без индекса — дефолт pip (pypi.org).
      без_зависимостей — true: передать --no-deps (алиас: no_deps)
      тор      — true: качать через Tor (socks5h://127.0.0.1:9050);
                 по умолч. auto: при DNS/сетевом сбое pip сам пробует через Tor
      таймаут  — секунд (по умолч. 300, макс 1800)

    Принцип: никаких тихих операций. Поток pip идёт в консоль
    в реальном времени всегда; параметр "тихо" не поддерживается.

    Поведение pip:
      • Ставится ЛЮБАЯ другая версия → pip сам сносит старую и
        ставит новую. Это включает: новее, старее (даунгрейд) и
        смену local-тега ("2.9.0+cu121" → "2.9.0+cu128").
      • ТОЧНО та же строка уже стоит → "Requirement already
        satisfied", НЕ переустанавливает (--force-reinstall не
        поддерживается).
      • Фиксация версии: "имя==X.Y.Z" или "имя==X.Y.*" (wildcard).
      • Удалить пакет эта команда НЕ умеет (pip uninstall не
        вызывается). Для удаления — отдельная команда.

    Примеры:
      {"установить_пакет": {"имя": "thorvg-python[full]"}}
      {"установить_пакет": {"имя": "torch==2.9.0+cu128",
                            "индекс": "pytorch", "таймаут": 1800}}
    """
    name = (args.get("имя") or args.get("пакет")
            or args.get("name") or "").strip()
    if not name:
        return "Ошибка: не указано 'имя' пакета."

    if not _NAME_RE.match(name):
        return (f"❌ Некорректное имя пакета: {name!r}\n"
                f"   Допустимо: буквы, цифры, . _ -, опц. [extras],\n"
                f"   опц. ==версия (==2.9.0, ==2.9.0+cu128, ==2.9.*).\n"
                f"   Пример: thorvg-python[full] или torch==2.9.0+cu128")

    _low = name.lower()
    for _bad in _FORBIDDEN_SUBSTR:
        if _bad in _low:
            return (f"❌ В имени пакета недопустимая подстрока: {_bad!r}")

    try:
        timeout = int(args.get("таймаут", 300) or 300)
    except (TypeError, ValueError):
        timeout = 300
    timeout = max(30, min(timeout, 1800))

    index_raw = (args.get("индекс") or args.get("index_url")
                 or args.get("источник") or "")
    index_url, index_err = _validate_index_url(index_raw, name)
    if index_err:
        return index_err

    no_deps = args.get("без_зависимостей")
    if no_deps is None:
        no_deps = args.get("no_deps", False)
    if isinstance(no_deps, str):
        no_deps = no_deps.strip().lower() in ("1", "true", "да", "on")

    _tor_explicit = ("тор" in args) or ("tor" in args)
    use_tor = args.get("тор") if "тор" in args else args.get("tor")
    if isinstance(use_tor, str):
        use_tor = use_tor.strip().lower() not in ("0", "false", "нет", "off", "")
    else:
        use_tor = bool(use_tor)

    _tor_proxy = None
    if use_tor:
        try:
            from _tor import ensure_tor
            if ensure_tor():
                _tor_proxy = "socks5h://127.0.0.1:9050"
        except Exception:
            pass

    _upgrade = bool(args.get("_upgrade", False) or args.get("обновить", False))
    _pkg_base = re.split(r"[\[=]", name, maxsplit=1)[0].strip().lower()
    _has_exact_ver = "==" in name

    # Не переписываем/не обновляем уже установленный пакет без явной версии ==X.Y.Z или обновить=true
    if not _upgrade and not _has_exact_ver:
        try:
            import importlib.metadata as _im
            _cur_v = _im.version(_pkg_base)
            if _cur_v:
                return f"✅ Уже установлен: {_pkg_base}=={_cur_v} (не перезаписан; для принудительного обновления передай \"обновить\": true или точную версию \"{_pkg_base}==...\")."
        except Exception:
            pass

    # --progress-bar raw: rich-движок pip в non-TTY (пайп) молчит,
    # а raw печатает прогресс простыми строками — оператор видит.
    def _build_cmd(proxy_url=None):
        c = [sys.executable, "-m", "pip", "install"]
        if _upgrade:
            c.append("--upgrade")
        c += [name, "--progress-bar", "raw"]
        if no_deps:
            c.append("--no-deps")
        if index_url:
            c += ["--index-url", index_url]
        if proxy_url:
            c += ["--proxy", proxy_url]
        return c

    cmd = _build_cmd(_tor_proxy)

    # Защита зависимостей:
    # 1) При обновлении (_upgrade=True) без флага обновить_зависимости=True фиксируем версии
    #    ВСЕХ остальных установленных пакетов через --constraint, чтобы pip не сломал окружение
    #    (не откатил/не снёс numpy, torch, transformers и т.п.).
    # 2) При обычной установке фиксируем хотя бы установленный torch==<ver>.
    _keep_deps = bool(args.get("сохранить_зависимости", _upgrade)) and not bool(args.get("обновить_зависимости", False))
    _constraint_path = None
    if not no_deps:
        _pins = []
        if _keep_deps:
            try:
                import importlib.metadata as _im_c
                _skip_c = {_pkg_base, "pip", "setuptools", "wheel"}
                _seen_c = set()
                for _d in _im_c.distributions():
                    _dn = (_d.metadata["Name"] if _d.metadata and "Name" in _d.metadata else "") or getattr(_d, "name", "") or ""
                    _dn = str(_dn).strip()
                    _dl = _dn.lower()
                    if not _dn or _dl in _skip_c or _dl in _seen_c:
                        continue
                    _seen_c.add(_dl)
                    try:
                        _dv = str(_im_c.version(_dn) or "").strip()
                    except Exception:
                        _dv = str(_d.version or "").strip()
                    if _dv:
                        _pins.append(f"{_dn}=={_dv}")
            except Exception:
                pass
        elif _pkg_base != "torch":
            _tv = _installed_torch_version()
            if _tv:
                _pins.append(f"torch=={_tv}")
        if _pins:
            try:
                import tempfile as _tf
                _cf = _tf.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8")
                _cf.write("\n".join(_pins) + "\n")
                _cf.close()
                _constraint_path = _cf.name
                cmd += ["--constraint", _constraint_path]
            except Exception:
                pass

    _t0 = time.perf_counter()
    # PIP_PROGRESS_BAR=on: pip по умолчанию отключает прогресс-бар,
    # увидев, что stdout — пайп, а не TTY. Оператор должен видеть
    # прогресс (принцип «никаких тихих операций»).
    _env = dict(os.environ)
    _env["PIP_PROGRESS_BAR"] = "on"
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            env=_env,
        )
    except Exception as e:
        return f"❌ Запуск pip не удался: {e}"

    output_lines = []
    import threading as _th
    _prog_state = {"active": False}
    import re as _re_prog

    def _reader():
        # Читаем байты через os.read (без буферизации Python).
        # \r трактуем как \n: разбиваем строки по любому из них.
        # Строки "Progress N of M" не идут в результат — из них
        # рисуется \r-бар в консоли. Всё остальное — в output_lines
        # и в консоль с обычным \n.
        try:
            _buf = []
            _fd = proc.stdout.fileno()
            while True:
                chunk = os.read(_fd, 4096)
                if not chunk:
                    break
                s = chunk.decode("utf-8", errors="replace")
                for ch in s:
                    if ch in ("\n", "\r"):
                        line = "".join(_buf).strip()
                        _buf = []
                        if not line:
                            continue
                        _pm = _re_prog.match(r"Progress (\d+) of (\d+)", line)
                        if _pm:
                            _cur = int(_pm.group(1))
                            _tot = int(_pm.group(2)) or 1
                            _pct = 100.0 * _cur / _tot
                            _w = 25
                            _fill = int(_w * _pct / 100.0)
                            _bar = "=" * _fill + "-" * (_w - _fill)
                            try:
                                _bar_txt = (f"[{_bar}] {_pct:5.1f}% "
                                            f"({_cur/1048576:.0f}/{_tot/1048576:.0f} MB)")
                                if not _prog_state["active"]:
                                    sys.stdout.write("\n" + _bar_txt)
                                    _prog_state["active"] = True
                                else:
                                    sys.stdout.write("\r" + _bar_txt)
                                sys.stdout.flush()
                            except Exception:
                                pass
                            continue
                        # Обычная строка
                        if _prog_state["active"]:
                            try:
                                sys.stdout.write("\n")
                                sys.stdout.flush()
                            except Exception:
                                pass
                            _prog_state["active"] = False
                        output_lines.append(line)
                        try:
                            sys.stdout.write(line + "\n")
                            sys.stdout.flush()
                        except Exception:
                            pass
                    else:
                        _buf.append(ch)
            if _buf:
                line = "".join(_buf).strip()
                if line:
                    output_lines.append(line)
                    try:
                        sys.stdout.write(line + "\n")
                        sys.stdout.flush()
                    except Exception:
                        pass
            if _prog_state["active"]:
                try:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                except Exception:
                    pass
        except Exception:
            pass

    _t = _th.Thread(target=_reader, daemon=True)
    _t.start()

    _killed = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _killed = True
        try:
            proc.kill()
        except Exception:
            pass

    _t.join(timeout=2)
    output = "\n".join(output_lines)
    _net_err = any(k in output for k in (
        "NameResolutionError", "getaddrinfo failed", "connection-failed",
        "ConnectTimeoutError", "ReadTimeoutError", "Failed to resolve",
    ))
    _used_tor_fallback = False
    if not _killed and proc.returncode != 0 and not _tor_proxy and not _tor_explicit and _net_err:
        try:
            from _tor import ensure_tor
            if ensure_tor():
                _tor_proxy = "socks5h://127.0.0.1:9050"
                cmd2 = _build_cmd(_tor_proxy)
                if _constraint_path:
                    cmd2 += ["--constraint", _constraint_path]
                try:
                    sys.stdout.write("\n🌐 Сетевой/DNS сбой pip — повторяю через Tor (socks5h://127.0.0.1:9050)...\n")
                    sys.stdout.flush()
                except Exception:
                    pass
                output_lines.clear()
                _prog_state["active"] = False
                proc = subprocess.Popen(
                    cmd2, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    bufsize=0, env=_env,
                )
                _t2 = _th.Thread(target=_reader, daemon=True)
                _t2.start()
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _killed = True
                    try:
                        proc.kill()
                    except Exception:
                        pass
                _t2.join(timeout=2)
                _used_tor_fallback = True
                output = "\n".join(output_lines)
        except Exception:
            pass

    if _constraint_path:
        try:
            os.unlink(_constraint_path)
        except Exception:
            pass
    _dt = time.perf_counter() - _t0
    output = re.sub(r"\n{3,}", "\n\n", output)
    _lines = output.split("\n")

    if _killed:
        return (f"❌ Таймаут {timeout}с. pip install не завершился.\n"
                f"   Увеличь таймаут: {{\"установить_пакет\": "
                f"{{\"имя\": \"{name}\", \"таймаут\": {timeout * 2}}}}}")

    if proc.returncode == 0:
        _tor_tag = " (через Tor)" if (_tor_proxy or _used_tor_fallback) else ""
        _tail = "\n".join(_lines[-15:])
        return (f"✅ Установлено: {name}{_tor_tag}  ({_dt:.1f} сек)\n{_tail}")

    _tail = "\n".join(_lines[-25:])
    return (f"❌ pip install {name} вернул код {proc.returncode} "
            f"({_dt:.1f} сек)\n"
            f"```text\n{_tail}\n```")


@register(["обновить_пакет", "upgrade_package", "pip_upgrade_package"])
def package_upgrade(args):
    """Безопасно обновить Python-пакет без поломки установленных зависимостей.

    Фиксирует версии всех остальных пакетов через --constraint (не трогает torch,
    numpy и др.); если обновление требует сломать зависимости — откажется и покажет
    конфликт.

    Параметры:
      имя                  — имя пакета (обязательно), например "gguf"
      индекс               — "pypi" | "pytorch" | https-URL (опционально)
      обновить_зависимости — true: разрешить pip обновлять сопутствующие пакеты
                             (по умолч. false — зависимости зафиксированы)
      без_зависимостей     — true: передать --no-deps
      тор                  — true: качать через Tor
      таймаут              — секунд (по умолч. 300, макс 1800)
    """
    name = (args.get("имя") or args.get("пакет") or args.get("name") or "").strip()
    if not name:
        return "Ошибка: не указано 'имя' пакета."
    _pkg_base = re.split(r"[\[=]", name, maxsplit=1)[0].strip()
    if _pkg_base.lower() == "pip":
        return pip_upgrade(args)
    _old_ver = ""
    try:
        import importlib.metadata as _im
        _old_ver = _im.version(_pkg_base)
    except Exception:
        pass
    params = dict(args)
    params["имя"] = name
    params["_upgrade"] = True
    if "обновить_зависимости" not in params:
        params["сохранить_зависимости"] = True
    res = pip_install(params)
    try:
        import importlib.metadata as _im2
        _new_ver = _im2.version(_pkg_base)
        if _old_ver and _new_ver and _old_ver == _new_ver and res.startswith("✅"):
            return f"✅ Пакет {_pkg_base} уже актуальной версии ({_new_ver}) с учётом установленных зависимостей."
        if _old_ver and _new_ver and _old_ver != _new_ver and res.startswith("✅"):
            res = res.replace(f"✅ Установлено: {name}", f"✅ Обновлено: {_pkg_base} {_old_ver} → {_new_ver}", 1)
    except Exception:
        pass
    return res


@register(["пип_обновить", "обновить_пип", "pip_upgrade"])
def pip_upgrade(args):
    """Обновить сам pip до актуальной версии (python -m pip install --upgrade pip).

    Параметры (все опциональны):
      тор     — true: качать через Tor (по умолч. авто-фолбэк при сбое сети)
      таймаут — секунд (по умолч. 300, макс 1800)
    """
    params = {"имя": "pip", "_upgrade": True}
    if "тор" in args:
        params["тор"] = args["тор"]
    elif "tor" in args:
        params["tor"] = args["tor"]
    if "таймаут" in args:
        params["таймаут"] = args["таймаут"]
    return pip_install(params)


@register([
    "поиск_установленных_пакетов",
    "установленные_пакеты",
    "список_пакетов",
    "найти_пакет",
    "pip_list",
    "pip_show",
])
def search_installed_packages(args):
    """Поиск и список установленных Python-пакетов (через importlib.metadata, без subprocess).

    Параметры:
      запрос     — фильтр по имени пакета (подстрока без учёта регистра; можно несколько через «|» для выдачи всех подходящих; пусто = все);
                   алиасы: имя, поиск, пакет, query
      регулярка  — true: трактовать запрос как регулярное выражение (по умолч. false)
      количество — максимум пакетов в ответе (по умолч. 100, 0 = все); алиас: лимит
      подробно   — true: показать также описание (Summary) и путь установки

    Примеры:
      {"поиск_установленных_пакетов": {"запрос": "torch"}}
      {"поиск_установленных_пакетов": {"запрос": "numpy|scipy|librosa"}}
      {"поиск_установленных_пакетов": {}}
    """
    import importlib.metadata as _im

    q = (
        args.get("запрос")
        or args.get("имя")
        or args.get("поиск")
        or args.get("пакет")
        or args.get("query")
        or ""
    )
    q = str(q).strip()
    use_regex = bool(args.get("регулярка", False))
    verbose = bool(args.get("подробно", False))
    try:
        limit = int(args.get("количество", args.get("лимит", 100)))
    except (TypeError, ValueError):
        limit = 100

    rx = None
    terms = []
    if q:
        if use_regex:
            try:
                rx = re.compile(q, re.IGNORECASE)
            except re.error as e:
                return f"❌ Ошибка в регулярном выражении: {e}"
        else:
            terms = [t.strip() for t in q.split("|") if t.strip()]

    terms_low = [t.lower() for t in terms]
    matched_terms = set()
    seen = {}
    for dist in _im.distributions():
        try:
            meta = dist.metadata
            pkg_name = (meta["Name"] if meta and "Name" in meta else "") or getattr(dist, "name", "") or ""
            pkg_name = str(pkg_name).strip()
            if not pkg_name:
                continue
            ver = str(dist.version or "").strip()
            key = pkg_name.lower()
            if key in seen:
                continue
            if q:
                if rx is not None:
                    if not rx.search(pkg_name):
                        continue
                else:
                    hits = [tl for tl in terms_low if tl in key]
                    if not hits:
                        continue
                    matched_terms.update(hits)
            summary = (meta["Summary"] if (verbose and meta and "Summary" in meta) else "") or ""
            loc = str(dist.locate_file("")) if verbose else ""
            seen[key] = (pkg_name, ver, summary.strip(), loc)
        except Exception:
            continue

    items = sorted(seen.values(), key=lambda x: x[0].lower())
    total = len(items)
    if total == 0:
        if q:
            first_pkg = terms[0] if terms else q
            return (
                f"📦 Пакеты по запросу {q!r} не найдены.\n"
                f"💡 Установить пакет: {{\"установить_пакет\": {{\"имя\": \"{first_pkg}\"}}}}"
            )
        return "📦 Установленные пакеты не найдены."

    shown = items if limit <= 0 else items[:limit]
    lines = []
    for pkg_name, ver, summary, loc in shown:
        line = f"  • {pkg_name}=={ver}" if ver else f"  • {pkg_name}"
        if verbose:
            extra = []
            if summary:
                extra.append(summary)
            if loc:
                extra.append(loc)
            if extra:
                line += f"  — {' | '.join(extra)}"
        lines.append(line)

    hdr = (
        f"📦 Найдено пакетов по {q!r}: {total}"
        if q else f"📦 Всего установлено пакетов: {total}"
    )
    if len(shown) < total:
        hdr += f" (показаны первые {len(shown)}; для всех передай \"количество\": 0)"

    out = hdr + "\n" + "\n".join(lines)
    if terms and len(terms) > 1:
        missing = [t for t in terms if t.lower() not in matched_terms]
        if missing:
            out += (
                f"\n⚠️ Не найдены ({len(missing)}): {', '.join(missing)}\n"
                f"💡 Установить первый недостающий: {{\"установить_пакет\": {{\"имя\": \"{missing[0]}\"}}}}"
            )
    return out
