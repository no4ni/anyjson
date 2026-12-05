"""Веб и прокси: прокси-менеджер, Pastebin, Wikipedia, view_page.

Пути (wikiget, canonical_all) — через _tools_core.
"""
import json
import random
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from _actions import register, _tools_core


# ---------- Прокси ----------
_LIVE_PROXY_CACHE = {"ts": 0.0, "list": []}
_LIVE_PROXY_TTL = 600.0  # 10 минут


def _test_proxy(proxy_str, timeout=4.0):
    """True, если прокси реально держит HTTPS (TLS CONNECT), а не HTTP-заглушку."""
    proxies = {"http": proxy_str, "https": proxy_str}
    try:
        resp = requests.get("https://www.google.com/generate_204", proxies=proxies, timeout=timeout, allow_redirects=False)
        if resp.status_code == 204:
            return True
    except Exception:
        pass
    try:
        resp = requests.get("https://api.ipify.org?format=json", proxies=proxies, timeout=timeout, allow_redirects=False)
        return resp.status_code == 200 and '"ip"' in resp.text
    except Exception:
        return False


def _is_proxy_item(item, ip, port):
    if not isinstance(item, dict):
        return False
    item_ip = item.get("ip")
    item_port = item.get("port")
    return (item_ip == ip and
            (item_port == port or str(item_port) == str(port)))


def _remove_proxy_from_data(data, ip, port):
    modified = False
    if isinstance(data, dict):
        if "value" in data and isinstance(data["value"], list):
            new_list = []
            for item in data["value"]:
                if _is_proxy_item(item, ip, port):
                    modified = True
                    continue
                new_list.append(item)
            data["value"] = new_list
        for key, value in data.items():
            if isinstance(value, (list, dict)):
                modified |= _remove_proxy_from_data(value, ip, port)
    elif isinstance(data, list):
        new_list = []
        for item in data:
            if isinstance(item, dict) and _is_proxy_item(item, ip, port):
                modified = True
                continue
            if isinstance(item, (list, dict)):
                modified |= _remove_proxy_from_data(item, ip, port)
            new_list.append(item)
        data[:] = new_list
    return modified


def get_local_proxies(proxy_dir, count=5, check=False, proxy_type=None, max_sec=10.0):
    """Читает локальные JSON и TXT файлы с прокси; при check=True проверяет параллельно до count штук."""
    import time as _tm
    from concurrent.futures import ThreadPoolExecutor, as_completed

    proxy_dir = Path(proxy_dir)
    if not proxy_dir.exists():
        return []

    ptype_filter = str(proxy_type).strip().lower() if proxy_type else None
    proxies = []
    seen = set()

    _json_files = sorted(
        proxy_dir.rglob("*.json"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )
    for jf in _json_files:
        try:
            with open(jf, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue

        items = []
        if isinstance(data, dict) and "value" in data:
            items = data["value"]
        elif isinstance(data, list):
            items = data

        for item in items:
            if not isinstance(item, dict):
                continue
            ip = item.get("ip")
            port = item.get("port")
            protocol = (item.get("protocol") or ("https" if item.get("https") else "http")).lower()
            if protocol == "socks5":
                protocol = "socks5h"
            elif protocol == "socks4":
                protocol = "socks4a"
            if not ip or not port:
                continue
            if ptype_filter and ptype_filter not in protocol:
                continue
            key = (protocol, str(ip), str(port))
            if key not in seen:
                seen.add(key)
                proxies.append(f"{protocol}://{ip}:{port}")

    for tf in proxy_dir.rglob("*.txt"):
        default_proto = "socks5h" if "socks" in tf.name.lower() else "http"
        try:
            lines = tf.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            continue
        for raw in lines:
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            if "://" in s:
                proto, addr = s.split("://", 1)
                proto = proto.lower()
                if proto == "socks5":
                    proto = "socks5h"
                elif proto == "socks4":
                    proto = "socks4a"
            else:
                proto, addr = default_proto, s
            if ":" not in addr:
                continue
            ip, port = addr.split(":", 1)
            ip, port = ip.strip(), port.strip()
            if not ip or not port.isdigit():
                continue
            if ptype_filter and ptype_filter not in proto:
                continue
            key = (proto, ip, port)
            if key not in seen:
                seen.add(key)
                proxies.append(f"{proto}://{ip}:{port}")

    if not proxies:
        return []

    target_n = max(1, int(count)) if count else 5

    if check:
        now = _tm.monotonic()
        cached = [p for p in _LIVE_PROXY_CACHE["list"] if (not ptype_filter or ptype_filter in p.lower())]
        if cached and (now - _LIVE_PROXY_CACHE["ts"]) < _LIVE_PROXY_TTL and len(cached) >= target_n:
            return cached[:target_n]

        # Файлы уже отсортированы от самых свежих к старым — берём свежайшие первыми!
        socks_cands = [p for p in proxies if p.startswith("socks")]
        other_cands = [p for p in proxies if not p.startswith("socks")]
        # Перемешиваем только внутри свежей головы (первые 300), не разбавляя старьём
        _head_s = socks_cands[:300]
        _head_o = other_cands[:300]
        random.shuffle(_head_s)
        random.shuffle(_head_o)
        candidates = (_head_s + _head_o)[:max(target_n * 50, 200)]
        tested = []
        deadline = _tm.monotonic() + float(max_sec)

        ex = ThreadPoolExecutor(max_workers=48)
        try:
            futs = {ex.submit(_test_proxy, p, 3.5): p for p in candidates}
            for fut in as_completed(futs, timeout=float(max_sec)):
                if _tm.monotonic() >= deadline:
                    break
                p = futs[fut]
                try:
                    if fut.result():
                        tested.append(p)
                        if len(tested) >= target_n:
                            break
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

        if tested:
            _LIVE_PROXY_CACHE["ts"] = _tm.monotonic()
            # Добавляем свежие живые в начало кэша без дублей
            merged = tested + [x for x in _LIVE_PROXY_CACHE["list"] if x not in tested]
            _LIVE_PROXY_CACHE["list"] = merged[:20]
        return tested[:target_n]

    if len(proxies) > target_n:
        return random.sample(proxies, target_n)
    return proxies


def get_working_proxy_dict(proxy_dir=None, exclude=None):
    """Возвращает {'http': url, 'https': url} первого живого прокси из кэша или локального пула."""
    exclude = set(exclude or [])
    if not proxy_dir:
        try:
            from _config import PROXY_DIR as _PD
            proxy_dir = _PD
        except Exception:
            return None
    if not proxy_dir:
        return None
    live = get_local_proxies(str(proxy_dir), count=3, check=True, max_sec=8.0)
    for p in live:
        if p not in exclude:
            return {"http": p, "https": p}
    return None


def remove_local_proxy(proxy_dir, target_proxy):
    """Физически удаляет прокси (ip:port) из всех JSON-файлов."""
    proxy_dir = Path(proxy_dir)
    if not proxy_dir.exists():
        return 0

    clean = target_proxy.split("://")[-1]
    if ":" not in clean:
        return 0
    ip, port_str = clean.split(":", 1)
    try:
        port = int(port_str)
    except ValueError:
        return 0

    files_removed = 0
    _json_files = sorted(
        proxy_dir.rglob("*.json"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )
    for jf in _json_files:
        try:
            with open(jf, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if _remove_proxy_from_data(data, ip, port):
            try:
                with open(jf, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=4)
                files_removed += 1
            except Exception:
                pass
    return files_removed


def fetch_free_proxies(max_count=5, timeout=10):
    sources = [
        "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=10000&country=all",
        "https://api.proxyscrape.com/v2/?request=getproxies&protocol=https&timeout=10000&country=all",
    ]
    proxies = []
    for url in sources:
        try:
            resp = requests.get(url, timeout=timeout)
            if resp.status_code == 200:
                lines = resp.text.strip().split("\r\n")
                for line in lines:
                    if ":" in line:
                        ip, port = line.split(":")[:2]
                        proxies.append({
                            "http": f"http://{ip}:{port}",
                            "https": f"http://{ip}:{port}",
                        })
                        if len(proxies) >= max_count:
                            return proxies
        except Exception:
            continue
    return proxies if proxies else [None]


# ---------- Pastebin ----------
def pastebin_post(api_key, text, title="", syntax="text", expiration="1D"):
    # ЗАЩИТА
    try:
        from _actions.tools_leak_guard import scan_for_secrets, format_report
        _hits = scan_for_secrets(text)
        if _hits:
            return format_report(_hits)
    except ImportError:
        pass
    """Публикует текст на Pastebin.com и возвращает URL."""
    if not api_key:
        return "❌ Нет API-ключа Pastebin (api_keys.json → pastebin)."
    try:
        data = {
            "api_dev_key": api_key,
            "api_option": "paste",
            "api_paste_code": text,
            "api_paste_name": title,
            "api_paste_format": syntax,
            "api_paste_expire_date": expiration,
            "api_paste_private": "1",
        }
        resp = requests.post("https://pastebin.com/api/api_post.php",
                             data=data, timeout=30)
        if resp.status_code == 200 and resp.text.startswith("https://pastebin.com/"):
            return resp.text.strip()
        return f"Ошибка Pastebin: {resp.text.strip()}"
    except Exception as e:
        return f"Ошибка запроса к Pastebin: {e}"


# ---------- Wikipedia ----------
def find_canonical(query):
    """Ищет каноничное имя статьи по редиректам."""
    canonical_path = _tools_core.get_canonical_all_path()
    if not canonical_path or not canonical_path.exists():
        return None
    query_lower = query.lower()
    with open(canonical_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t", 1)
            if len(parts) != 2:
                continue
            canon_name = parts[0].strip()
            rest = parts[1].strip()
            if canon_name.lower() == query_lower:
                return canon_name
            rest_parts = rest.split()
            if len(rest_parts) >= 2:
                redirects = rest_parts[1:]
                for r in redirects:
                    if r.lower() == query_lower:
                        return canon_name
    return None


def get_wikipedia_article(article_name):
    """Читает статью через wikiget.exe."""
    import subprocess
    import os
    wikiget_path = _tools_core.get_wikiget_path()
    if not wikiget_path or not wikiget_path.exists():
        return "❌ wikiget не найден. Укажите путь к wikiget.exe в config.json."
    try:
        result = subprocess.run(
            [str(wikiget_path), article_name],
            capture_output=True,
            text=False,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        output = None
        for enc in ["utf-8", "cp866", "cp1251", "latin-1"]:
            try:
                output = result.stdout.decode(enc).strip()
                break
            except UnicodeDecodeError:
                continue
        if output is None:
            output = result.stdout.decode("utf-8", errors="replace").strip()
        if len(output) > 1536:
            return output[:1536] + "\n... (обрезано, используйте 'осмотреть' для полного текста)"
        return output
    except Exception as e:
        return f"❌ Ошибка вызова wikiget: {e}"


# ---------- view_page ----------
def view_page(url, max_length=2048, proxies=None, verify=True):
    # ЗАЩИТА
    try:
        from _actions.tools_leak_guard import scan_for_secrets, format_report
        _hits = scan_for_secrets(url)
        if _hits:
            return format_report(_hits)
    except ImportError:
        pass
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        resp = requests.get(url, headers=headers, timeout=30,
                            proxies=proxies, verify=verify)
        if resp.status_code != 200:
            return f"Ошибка HTTP {resp.status_code}"
        soup = BeautifulSoup(resp.text, "html.parser")
        for script in soup(["script", "style"]):
            script.decompose()
        text = soup.get_text(separator="\n", strip=True)
        links = []
        for a in soup.find_all("a", href=True):
            href = a["href"]
            link_text = a.get_text(strip=True) or href
            links.append(f"{link_text}: {href}")
        result = text
        if links:
            result += "\n\nСсылки:\n" + "\n".join(links[:50])
        if max_length and len(result) > max_length:
            result = result[:max_length] + "..."
        return result
    except ImportError:
        return "Библиотеки requests или BeautifulSoup не установлены."
    except Exception as e:
        return f"Ошибка загрузки страницы: {e}"


# ---------- Штатная актуализация пула прокси ----------
@register(["актуализировать_прокси", "обновить_прокси", "проверить_прокси"])
def refresh_proxies_cmd(args):
    """Проверить все локальные и свежие прокси (HTTP, HTTPS, SOCKS4, SOCKS5), удалить мёртвые и сохранить живые в proxy/live_verified.json."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from _config import PROXY_DIR

    pdir = Path(str(PROXY_DIR)) if PROXY_DIR else None
    if not pdir:
        return "❌ PROXY_DIR не задан в config.json."
    pdir.mkdir(parents=True, exist_ok=True)

    cands = []
    seen = set()

    def _add(proto, ip, port):
        proto = (proto or "http").strip().lower()
        if proto == "socks5":
            proto = "socks5h"
        elif proto == "socks4":
            proto = "socks4a"
        ip = str(ip).strip()
        try:
            port_i = int(str(port).strip())
        except ValueError:
            return
        if not ip or not (1 <= port_i <= 65535):
            return
        key = (proto, ip, port_i)
        if key not in seen:
            seen.add(key)
            cands.append(key)

    # 1. Локальные JSON и TXT из PROXY_DIR (все протоколы)
    for jf in sorted(pdir.rglob("*.json"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            items = data.get("value", data) if isinstance(data, dict) else data
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and it.get("ip") and it.get("port"):
                        _add(it.get("protocol") or ("https" if it.get("https") else "http"), it["ip"], it["port"])
        except Exception:
            continue

    for tf in pdir.rglob("*.txt"):
        low = tf.name.lower()
        def_proto = "socks5h" if "socks5" in low else ("socks4a" if "socks4" in low else "http")
        try:
            lines = tf.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            continue
        for ln in lines:
            s = ln.strip()
            if not s or s.startswith("#") or ":" not in s:
                continue
            if "://" in s:
                pr, addr = s.split("://", 1)
            else:
                pr, addr = def_proto, s
            ip, port_s = addr.split(":", 1)
            _add(pr, ip, port_s)

    local_cnt = len(cands)

    # 2. Подгрузка свежих списков по всем протоколам
    if bool(args.get("скачать_новые", True)):
        import sys as _sys_p
        _sys_p.stderr.write("\r📥 Загружаю свежие списки прокси...\n")
        _sys_p.stderr.flush()
        sources = [
            ("http", "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=8000&country=all"),
            ("socks5h", "https://api.proxyscrape.com/v2/?request=getproxies&protocol=socks5&timeout=8000&country=all"),
            ("socks4a", "https://api.proxyscrape.com/v2/?request=getproxies&protocol=socks4&timeout=8000&country=all"),
            ("http", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt"),
            ("socks5h", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt"),
            ("socks4a", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks4.txt"),
        ]
        for def_pr, src_u in sources:
            try:
                r = requests.get(src_u, timeout=(3.0, 5.0))
                if r.status_code == 200:
                    for ln in r.text.splitlines():
                        s = ln.strip()
                        if ":" in s and not s.startswith("#"):
                            addr = s.split("://")[-1]
                            ip, port_s = addr.split(":", 1)
                            _add(def_pr, ip, port_s)
            except Exception:
                continue

    if not cands:
        return "❌ Список кандидатов пуст и не удалось загрузить свежие списки прокси."

    try:
        max_check = int(args.get("лимит") or args.get("макс") or 1200)
    except (TypeError, ValueError):
        max_check = 1200
    fetched_cnt = max(0, len(cands) - local_cnt)
    if max_check > 0 and len(cands) > max_check:
        new_part = cands[local_cnt:]
        old_part = cands[:local_cnt]
        random.shuffle(new_part)
        random.shuffle(old_part)
        cands = (new_part + old_part)[:max_check]

    # 3. Параллельная проверка TLS CONNECT с живым прогрессом и быстрым Ctrl+C
    import sys as _sys_p, time as _tm_p
    from concurrent.futures import TimeoutError as _FutTimeout
    alive = []
    proto_stats = {}
    total_n = len(cands)
    done_n = 0
    last_print = 0.0

    def _probe(item):
        proto, ip, port_i = item
        u = f"{proto}://{ip}:{port_i}"
        if _test_proxy(u, timeout=3.0):
            return {"ip": ip, "port": port_i, "protocol": proto, "https": True}
        return None

    ex = ThreadPoolExecutor(max_workers=100)
    try:
        pending = {ex.submit(_probe, it) for it in cands}
        while pending:
            try:
                for fut in as_completed(pending, timeout=0.25):
                    pending.discard(fut)
                    done_n += 1
                    try:
                        res = fut.result()
                    except Exception:
                        res = None
                    if res:
                        alive.append(res)
                        pr = res["protocol"]
                        proto_stats[pr] = proto_stats.get(pr, 0) + 1
                    now = _tm_p.monotonic()
                    if now - last_print >= 2.0 or done_n == total_n:
                        last_print = now
                        st = ", ".join(f"{k}:{v}" for k, v in sorted(proto_stats.items())) or "0"
                        _sys_p.stderr.write(f"\r" + " " * 65 + f"\r🔍 Прокси: {done_n}/{total_n} · живых: {len(alive)} ({st})\n")
                        _sys_p.stderr.flush()
            except _FutTimeout:
                pass
    finally:
        _sys_p.stderr.write("\n")
        _sys_p.stderr.flush()
        ex.shutdown(wait=False, cancel_futures=True)

    # 4. Точечное переписывание JSON/TXT: удаляем только проверенные и не прошедшие проверку узлы
    alive_keys = {(x["protocol"], x["ip"], x["port"]) for x in alive}
    dead_keys = set(cands) - alive_keys
    dead_ips_ports = {(ip, port) for (_, ip, port) in dead_keys}
    rewritten_files = 0
    removed_entries = 0

    for jf in list(pdir.rglob("*.json")):
        if jf.name == "live_verified.json":
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            changed = False
            for _, ip, port in dead_keys:
                if _remove_proxy_from_data(data, ip, port):
                    changed = True
                    removed_entries += 1
            if changed:
                jf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                rewritten_files += 1
        except Exception:
            pass

    for tf in list(pdir.rglob("*.txt")):
        try:
            orig_lines = tf.read_text(encoding="utf-8", errors="ignore").splitlines()
            kept = []
            changed = False
            for ln in orig_lines:
                s = ln.strip()
                if s and not s.startswith("#") and ":" in s:
                    addr = s.split("://")[-1]
                    ip_s, port_s = addr.split(":", 1)
                    if port_s.strip().isdigit() and (ip_s.strip(), int(port_s.strip())) in dead_ips_ports:
                        changed = True
                        removed_entries += 1
                        continue
                kept.append(ln)
            if changed:
                tf.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
                rewritten_files += 1
        except Exception:
            pass

    # Объединяем новые живые с ранее сохранёнными в live_verified.json (исключая умершие)
    out_f = pdir / "live_verified.json"
    merged_alive = []
    seen_alive = set()
    for item in alive:
        k = (item["protocol"], item["ip"], item["port"])
        if k not in seen_alive:
            seen_alive.add(k)
            merged_alive.append(item)
    if out_f.exists():
        try:
            prev_data = json.loads(out_f.read_text(encoding="utf-8"))
            for item in prev_data.get("value", []):
                k = (item.get("protocol"), item.get("ip"), item.get("port"))
                if k not in dead_keys and k not in seen_alive:
                    seen_alive.add(k)
                    merged_alive.append(item)
        except Exception:
            pass

    out_f.write_text(json.dumps({"value": merged_alive}, ensure_ascii=False, indent=2), encoding="utf-8")
    _LIVE_PROXY_CACHE["ts"] = 0.0
    _LIVE_PROXY_CACHE["list"] = [f"{x['protocol']}://{x['ip']}:{x['port']}" for x in merged_alive[:20]]

    st_str = ", ".join(f"{k}: {v}" for k, v in sorted(proto_stats.items())) or "нет"
    return (
        f"✅ Актуализация прокси завершена:\n"
        f"   • проверено: {len(cands)} (в пуле было: {local_cnt}, подгружено новых: {fetched_cnt})\n"
        f"   • живых в этом прогоне: {len(alive)} ({st_str}) · всего в базе живых: {len(merged_alive)}\n"
        f"   • точечно очищено: {removed_entries} мёртвых записей в {rewritten_files} файлах\n"
        f"   • база живых: {out_f}"
    )