"""Скачать файл по URL через единый 4-ступенчатый сетевой каскад (_core/_net.py) на базе curl."""
import shutil
import subprocess
import sys
from pathlib import Path

from _actions import register
from _net import proxy_dict_from_url, run_with_net_cascade
import _net as _net_mod

CHROME_UA = getattr(
    _net_mod,
    "CHROME_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
)


def _fmt_size(b):
    if b is None:
        return "?"
    if b > 1024 * 1024:
        return format(b / (1024 * 1024), ".1f") + " МБ"
    if b > 1024:
        return format(b / 1024, ".1f") + " КБ"
    return str(b) + " Б"


def _download_curl(url, dst_p, proxy_url, timeout, connect_to=10):
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if not curl:
        return None, None, "curl не найден"
    if dst_p.exists():
        try:
            dst_p.unlink()
        except Exception:
            pass
    args = [
        curl, "-f", "-L", "-4",
        "--connect-timeout", str(int(connect_to)),
        "--max-time", str(int(timeout)),
        "-w", "\n%{url_effective}",
        "-A", CHROME_UA,
        "-H", 'sec-ch-ua: "Not-A.Brand";v="99", "Google Chrome";v="157", "Chromium";v="157"',
        "-H", "sec-ch-ua-mobile: ?0",
        "-H", 'sec-ch-ua-platform: "Windows"',
        "-o", str(dst_p), url,
    ]
    if proxy_url:
        args[1:1] = ["--socks5-hostname", proxy_url.split("://", 1)[-1]] if proxy_url.startswith("socks") else ["--proxy", proxy_url]
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        eff = (p.stdout or "").strip().splitlines()
        final_url = eff[-1].strip() if eff else url
        err_lines = [ln.strip() for ln in (p.stderr or "").splitlines() if "curl:" in ln or "HTTP" in ln]
        return p.returncode, final_url, (err_lines[-1] if err_lines else f"exit={p.returncode}")
    except KeyboardInterrupt:
        return False, None, "Ctrl+C"
    except Exception as e:
        return None, None, f"{type(e).__name__}: {e}"


@register(["скачать", "скачай"])
def download_file(args):
    """Скачать файл по URL через 4-ступенчатый сетевой каскад (прямое → Zapret DPI → Tor → HTTPS/SOCKS-прокси)."""
    url = (args.get("адрес") or args.get("url") or args.get("ссылка") or args.get("target") or "").strip()
    if not url:
        _site = (args.get("сайт") or args.get("site") or "").strip()
        _sub = (args.get("путь_на_сайте") or args.get("path") or "").strip()
        if _site:
            _site = _site if _site.startswith(("http://", "https://")) else "https://" + _site
            url = (_site.rstrip("/") + "/" + _sub.lstrip("/")) if _sub else _site
    if not url or not url.startswith(("http://", "https://")):
        return "Укажи корректный URL (http:// или https://) и путь сохранения."
    dst = (args.get("путь") or args.get("сохранить_в") or args.get("сохранить_как") or args.get("куда") or "").strip()
    if not dst:
        return "Укажи путь сохранения."
    dst_p = Path(dst).expanduser()
    if dst_p.exists() and dst_p.is_dir():
        dst_p = dst_p / (url.rstrip("/").split("/")[-1].split("?")[0] or "download.bin")
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    timeout = int(args.get("таймаут") or 300)
    raw_tor = args.get("тор", args.get("tor"))
    auto_proxy = True if raw_tor is None else bool(raw_tor)
    force_tor_only = bool(raw_tor) if raw_tor is not None else False
    manual_proxy = (args.get("прокси") or args.get("proxy") or "").strip() or None
    aborted = [False]

    def _log(msg):
        sys.stderr.write(f"\r{' ' * 65}\r{msg}\n")
        sys.stderr.flush()

    def _attempt(step_label, proxy_url, timeouts, trace_steps):
        conn_to = timeouts[0] if isinstance(timeouts, tuple) else 8
        read_to = min(timeout, 20)
        _log(f"   ⏳ {step_label}: curl (connect={int(conn_to)}с, max={int(read_to)}с)...")
        rc, f_url, c_err = _download_curl(url, dst_p, proxy_url, read_to, connect_to=conn_to)
        if rc is False:
            aborted[0] = True
            return "ABORT"
        if rc == 0 and dst_p.exists() and dst_p.stat().st_size > 0:
            return f"✅ Скачано: {_fmt_size(dst_p.stat().st_size)} · {f_url} -> {dst_p}"
        trace_steps.append(f"  ❌ {step_label}: {c_err}")
        return None

    res, via_note, trace_steps = run_with_net_cascade(
        url, _attempt, auto_proxy=auto_proxy, force_tor_only=force_tor_only, manual_proxy=manual_proxy, status_cb=_log
    )
    if aborted[0] or res == "ABORT":
        return "⏹ Скачивание прервано (Ctrl+C)."
    if res:
        return res.replace(" -> ", via_note + " -> ", 1) if via_note and " -> " in res else res + via_note
    return f"❌ Не удалось скачать {url}. Что произошло по этапам:\n" + "\n".join(trace_steps)