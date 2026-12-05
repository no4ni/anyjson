"""Единый 4-ступенчатый сетевой каскад для всех сетевых команд.

Порядок: 1/4 прямое -> 2/4 Zapret DPI -> 3/4 Tor (127.0.0.1:9050) -> 4/4 живой HTTPS-прокси.
"""
import os
import subprocess
import time
import urllib.parse

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/157.0.0.0 Safari/537.36"
)
CHROME_HEADERS = {
    "User-Agent": CHROME_UA,
    "sec-ch-ua": '"Not-A.Brand";v="99", "Google Chrome";v="157", "Chromium";v="157"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_TOR_PROXY_URL = "socks5h://127.0.0.1:9050"
_TOR_DOMAINS_CACHE = {}
_TOR_DOMAIN_TTL = 1800


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def domain_needs_bypass(url: str) -> bool:
    host = host_of(url)
    if not host:
        return False
    if _TOR_DOMAINS_CACHE.get(host, 0.0) > time.time():
        return True
    _TOR_DOMAINS_CACHE.pop(host, None)
    return False


def mark_domain_bypass(url: str) -> None:
    host = host_of(url)
    if host:
        _TOR_DOMAINS_CACHE[host] = time.time() + _TOR_DOMAIN_TTL


def _refresh_online_proxies(proxy_dir, trace_steps):
    """Подтянуть свежие прокси из публичных листов, отобрать живые HTTPS и сохранить в proxy_dir/auto_live.json."""
    import json
    from pathlib import Path
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import requests
    from _actions.tools_web import _test_proxy
    sources = [
        "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=8000&country=all",
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    ]
    cands = []
    seen = set()
    for src_u in sources:
        try:
            r = requests.get(src_u, timeout=6)
            if r.status_code == 200:
                for ln in r.text.splitlines():
                    s = ln.strip()
                    if ":" in s and not s.startswith("#"):
                        addr = s.split("://")[-1].strip()
                        if addr not in seen and addr.split(":")[-1].isdigit():
                            seen.add(addr)
                            cands.append(f"http://{addr}")
        except Exception:
            continue
    if not cands:
        trace_steps.append("  ⚠️ 4/4 авто-обновление прокси: не удалось скачать списки")
        return
    import random
    random.shuffle(cands)
    live_items = []
    ex = ThreadPoolExecutor(max_workers=48)
    try:
        futs = {ex.submit(_test_proxy, u, 3.5): u for u in cands[:180]}
        for fut in as_completed(futs, timeout=7.5):
            u = futs[fut]
            try:
                if fut.result():
                    hp = u.split("://", 1)[-1]
                    ip, port = hp.split(":", 1)
                    live_items.append({"ip": ip, "port": int(port), "protocol": "http", "https": True})
                    if len(live_items) >= 8:
                        break
            except Exception:
                pass
    except Exception:
        pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    if live_items and proxy_dir:
        pdir = Path(proxy_dir)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "auto_live.json").write_text(json.dumps({"value": live_items}, indent=2), encoding="utf-8")
        trace_steps.append(f"  🔄 4/4 авто-обновление прокси: найдено и сохранено {len(live_items)} живых HTTPS-прокси")
    else:
        trace_steps.append(f"  ⚠️ 4/4 авто-обновление прокси: из {min(180, len(cands))} проверенных ни один не прошёл TLS CONNECT")


def _refresh_online_proxies(proxy_dir, trace_steps):
    import json, random
    from pathlib import Path
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import requests
    from _actions.tools_web import _test_proxy
    sources = [
        "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=8000&country=all",
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    ]
    cands, seen = [], set()
    for src_u in sources:
        try:
            r = requests.get(src_u, timeout=6)
            if r.status_code == 200:
                for ln in r.text.splitlines():
                    addr = ln.strip().split("://")[-1].strip()
                    if ":" in addr and not addr.startswith("#") and addr not in seen and addr.split(":")[-1].isdigit():
                        seen.add(addr)
                        cands.append(f"http://{addr}")
        except Exception:
            continue
    if not cands:
        trace_steps.append("  ⚠️ 4/4 авто-обновление прокси: не удалось загрузить списки")
        return
    random.shuffle(cands)
    live_items = []
    ex = ThreadPoolExecutor(max_workers=48)
    try:
        futs = {ex.submit(_test_proxy, u, 3.5): u for u in cands[:180]}
        for fut in as_completed(futs, timeout=7.5):
            u = futs[fut]
            try:
                if fut.result():
                    ip, port = u.split("://", 1)[-1].split(":", 1)
                    live_items.append({"ip": ip, "port": int(port), "protocol": "http", "https": True})
                    if len(live_items) >= 8:
                        break
            except Exception:
                pass
    except Exception:
        pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    if live_items and proxy_dir:
        pdir = Path(proxy_dir)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "auto_live.json").write_text(json.dumps({"value": live_items}, indent=2), encoding="utf-8")
        trace_steps.append(f"  🔄 4/4 авто-обновление прокси: сохранено {len(live_items)} живых HTTPS-прокси")
    else:
        trace_steps.append(f"  ⚠️ 4/4 авто-обновление прокси: из {min(180, len(cands))} проверенных ни один не прошёл TLS")


def proxy_dict_from_url(proxy_url):
    return {"http": proxy_url, "https": proxy_url} if proxy_url else None


def ensure_zapret_for_url(url: str):
    import _actions.video as _vid_mod
    host_z = host_of(url)
    base_z = host_z.removeprefix("www.") if host_z else ""
    ul_path = os.path.join(_vid_mod._ZAPRET_LISTS, "list-general-user.txt")
    added_z = False
    if base_z and os.path.isfile(ul_path):
        cur_ul = open(ul_path, "r", encoding="utf-8", errors="ignore").read().splitlines()
        if base_z not in {x.strip().lower() for x in cur_ul if x.strip()}:
            with open(ul_path, "a", encoding="utf-8") as f_ul:
                f_ul.write("\n" + base_z + "\n")
            added_z = True
    if added_z:
        try:
            subprocess.run(["taskkill", "/F", "/IM", "winws.exe"], capture_output=True, timeout=4,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
        _vid_mod._zapret_started = False
    return _vid_mod._ensure_zapret()


def run_with_net_cascade(url: str, attempt_fn, *, auto_proxy=True, force_tor_only=False,
                         manual_proxy=None, status_cb=None, direct_timeouts=(6.0, 12.0),
                         bypass_timeouts=(8.0, 15.0)):
    trace_steps = []
    _st = lambda s: status_cb(s) if callable(status_cb) else None
    if manual_proxy:
        _st("🌐 ручной прокси")
        res = attempt_fn("ручной прокси", manual_proxy, bypass_timeouts, trace_steps)
        return res, (f" [через {manual_proxy}]" if res is not None else ""), trace_steps
    if not force_tor_only and not domain_needs_bypass(url):
        _st("🌐 1/4 прямое соединение")
        res = attempt_fn("1/4 прямое соединение", None, direct_timeouts, trace_steps)
        if res is not None or not auto_proxy:
            return res, "", trace_steps
        mark_domain_bypass(url)
    elif domain_needs_bypass(url) and not force_tor_only:
        trace_steps.append("  ⏭️ 1/4 прямое соединение: пропущено (домен в кэше недоступных)")
    if not force_tor_only:
        try:
            _st("🛡️ 2/4 запуск Zapret DPI")
            z_err = ensure_zapret_for_url(url)
            if z_err is None:
                res = attempt_fn("2/4 Zapret DPI (прямой)", None, bypass_timeouts, trace_steps)
                if res is not None:
                    return res, " [через Zapret DPI]", trace_steps
            else:
                trace_steps.append(f"  ⏭️ 2/4 Zapret DPI пропущен: {z_err}")
        except Exception as ze:
            trace_steps.append(f"  ⏭️ 2/4 Zapret DPI пропущен: {ze}")
    if auto_proxy:
        _st("🧅 3/4 проверка Tor")
        try:
            from _tor import ensure_tor, get_tor_status, get_tor_error, new_circuit
            tor_ok = ensure_tor()
            t_ready, _, t_reason = get_tor_status()
            if tor_ok and t_ready:
                res = attempt_fn("3/4 Tor (127.0.0.1:9050)", _TOR_PROXY_URL, bypass_timeouts, trace_steps)
                if res is not None:
                    return res, " [через Tor]", trace_steps
                if trace_steps and ("403" in trace_steps[-1] or "503" in trace_steps[-1]) and new_circuit(1.5):
                    res = attempt_fn("3/4 Tor (новая цепочка)", _TOR_PROXY_URL, bypass_timeouts, trace_steps)
                    if res is not None:
                        return res, " [через Tor]", trace_steps
            else:
                trace_steps.append(f"  ⏭️ 3/4 Tor пропущен: {t_reason or get_tor_error() or 'не готов'}")
        except Exception as te:
            trace_steps.append(f"  ⏭️ 3/4 Tor пропущен: {te}")
    if auto_proxy and not force_tor_only:
        _st("🔌 4/4 поиск живого HTTPS-прокси")
        try:
            from _actions.tools_web import get_working_proxy_dict, remove_local_proxy
            from _config import PROXY_DIR
            tried = set()
            for idx in range(1, 3):
                p_dict = get_working_proxy_dict(exclude=tried)
                if not p_dict and idx == 1:
                    _refresh_online_proxies(PROXY_DIR, trace_steps)
                    p_dict = get_working_proxy_dict(exclude=tried)
                if not p_dict:
                    trace_steps.append("  ⚠️ 4/4 резервный прокси: живых HTTPS-прокси не найдено (после авто-обновления)")
                    break
                p_url = p_dict.get("http") or p_dict.get("https") or ""
                tried.add(p_url)
                _st(f"🔌 4/4 прокси #{idx}: {p_url}")
                res = attempt_fn(f"4/4 прокси #{idx} ({p_url})", p_url, bypass_timeouts, trace_steps)
                if res is not None:
                    return res, f" [через {p_url}]", trace_steps
                if PROXY_DIR and p_url:
                    remove_local_proxy(PROXY_DIR, p_url)
        except Exception as pe:
            trace_steps.append(f"  ❌ 4/4 резервный прокси: {pe}")
    return None, "", trace_steps