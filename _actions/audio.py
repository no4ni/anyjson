"""Слух: визуализация аудио и нот."""
import subprocess
import sys
from pathlib import Path

from _actions import register
from _config import HEAR_CLI, MY_DIR, PIPER_EXE, PIPER_VOICES


@register(["слушать_аудио", "слушать_звук", "аудио"])
def listen_audio(args):
    """RGB-спектрограмма + линия нот + подписи на таймлайне на указанной секунде.

    Параметры:
      путь       — файл аудио (.mp3/.wav/.flac)
      секунда    — момент в секундах (по умолчанию 0.0)
      размер     — WxH, по умолчанию 1370x675
      сохранить  — путь для дополнительного сохранения PNG
      в_контекст — положить в контекст (по умолч. true)
    """
    audio = args.get("путь") or args.get("файл")
    if not audio:
        return 'Укажи путь: {"слушать_аудио": {"путь": "...", "секунда": 30}}'

    if not HEAR_CLI.exists():
        return f"❌ Скрипт не найден: {HEAR_CLI}"

    sec = float(args.get("секунда", args.get("sec", 0.0)) or 0.0)

    to_ctx = args.get("в_контекст")
    if to_ctx is None:
        to_ctx = args.get("в_буфер", True)
    if isinstance(to_ctx, str):
        to_ctx = to_ctx.strip().lower() not in ("0", "false", "нет", "off", "")

    cmd = [sys.executable, "-u", str(HEAR_CLI), str(audio), "--секунда", str(sec)]

    if args.get("размер"):
        cmd += ["--размер", str(args["размер"])]
    save_arg = args.get("сохранить")
    if save_arg:
        cmd += ["--сохранить", str(save_arg)]
    elif not to_ctx:
        # некуда девать результат — автосохраняем в MY_DIR/audio_out/
        import time as _time
        ts = _time.strftime("%Y%m%d-%H%M%S")
        auto_dir = MY_DIR / "audio_out"
        auto_dir.mkdir(parents=True, exist_ok=True)
        save_arg = auto_dir / (ts + ".png")
        cmd += ["--сохранить", str(save_arg)]
    if not to_ctx:
        cmd.append("--no-clip")

    import time as _t_sub
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        import threading as _th_sub
        _err_lines = []
        def _drain_err():
            try:
                for _ln in proc.stderr:
                    _s = _ln.strip()
                    if _s:
                        _err_lines.append(_s)
                        print(f"\n   [hear] {_s}", flush=True)
            except (ValueError, OSError):
                pass
        _t_err = _th_sub.Thread(target=_drain_err, daemon=True)
        _t_err.start()
        try:
            stdout_data, _ = proc.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            proc.kill()
            return "❌ Таймаут 600с (первый запуск считает спектрограмму долго)"
        _t_err.join(timeout=1.0)
    except Exception as _sub_e:
        return f"❌ Ошибка запуска hear: {_sub_e}"

    out = (stdout_data or "").strip()
    text = out or ("\n".join(_err_lines).strip()) or f"Готово (код {proc.returncode})"
    if to_ctx and "CLIP:" in text:
        text = "[BUF] " + text
    elif not to_ctx and "CLIP:" in text:
        text = text.replace(" -> буфер обмена", "")
    return text

@register(["озвучить", "синтез_речи", "сказать", "tts"])
def say_tts(args: dict) -> str:
    """Озвучить текст (Piper TTS, офлайн).

    Параметры:
      текст    — что сказать (обязательно)
      голос    — irina / denis / ruslan / dmitri (по умолч. irina)
      скорость — length_scale, 1.0 = норма (по умолч. 1.0)
      путь     — куда сохранить WAV (иначе MY_DIR/tts_out/<TS>.wav)
      gpu     — CUDA для генерации (по умолч. true; gpu: false — CPU)
    """
    import os
    import time
    import tempfile

    text = args.get("текст") or args.get("text") or args.get("содержимое")
    if not text:
        return "Ошибка: не указан текст"

    _alias = {
        "ирина": "irina",
        "денис": "denis",
        "руслан": "ruslan",
        "дмитрий": "dmitri",
        "дмитри": "dmitri",
    }
    voice = str(args.get("голос") or "irina").strip().lower()
    voice = _alias.get(voice, voice)
    speed = float(args.get("скорость") or 1.0)
    use_gpu = bool(args.get("gpu", True))
    out_arg = args.get("путь")

    model = PIPER_VOICES / "ru" / "ru_RU" / voice / "medium" / ("ru_RU-" + voice + "-medium.onnx")
    if not model.is_file():
        return "Ошибка: голос не найден: " + str(model)
    cfg = model.parent / (model.name + ".json")
    if not cfg.is_file():
        return "Ошибка: нет config для голоса: " + str(cfg)

    if out_arg:
        out_path = Path(out_arg)
    else:
        ts = time.strftime("%Y%m%d-%H%M%S")
        out_path = MY_DIR / "tts_out" / (ts + ".wav")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    txt_fd, txt_path = tempfile.mkstemp(suffix=".txt", prefix="piper_")
    os.close(txt_fd)
    try:
        Path(txt_path).write_text(str(text), encoding="utf-8")
        cmd = [str(PIPER_EXE), "-m", str(model), "-c", str(cfg),
               "-i", txt_path, "-f", str(out_path)]
        if speed != 1.0:
            cmd.extend(["--length-scale", str(speed)])
        if use_gpu:
            cmd.append("--cuda")
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", timeout=300)
        if r.returncode != 0:
            err = (r.stderr or "")[-500:]
            return "Ошибка piper (код " + str(r.returncode) + "): " + err
    finally:
        try:
            os.unlink(txt_path)
        except OSError:
            pass

    if not out_path.is_file():
        return "Ошибка: файл не создан: " + str(out_path)
    size = out_path.stat().st_size
    dur_sec = None
    try:
        import wave
        with wave.open(str(out_path), "rb") as wf:
            _n = wf.getnframes()
            _r = wf.getframerate()
            if _r > 0:
                dur_sec = _n / float(_r)
    except Exception:
        dur_sec = None
    _dur_suffix = ""
    if dur_sec is not None and dur_sec > 0:
        _dur_suffix = ", " + ("%.2f" % dur_sec) + " сек"
    return ("Готово: " + str(out_path)
            + " (" + str(size // 1024) + " КБ, голос " + voice
            + _dur_suffix + ")")


def _parse_subs_file(sub_path: Path):
    """Распарсить .srt / .vtt / .ass в список (start_sec, end_sec, text)."""
    import re
    from _actions.subtitles import _to_sec
    try:
        raw = sub_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    items = []
    if sub_path.suffix.lower() == ".ass":
        for line in raw.splitlines():
            if line.startswith("Dialogue:"):
                parts = line.split(",", 9)
                if len(parts) >= 10:
                    try:
                        s, e = _to_sec(parts[1].strip()), _to_sec(parts[2].strip())
                        txt = re.sub(r"\{[^}]*\}", "", parts[9]).replace("\\N", " ").replace("\\n", " ").strip()
                        if txt:
                            items.append((s, e, txt))
                    except Exception:
                        pass
        return items
    ts_line = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?[,.]\d+)\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[,.]\d+)")
    for blk in re.split(r"\r?\n\s*\r?\n", raw.strip()):
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        m, ts_idx = None, -1
        for idx, ln in enumerate(lines[:3]):
            m = ts_line.search(ln)
            if m:
                ts_idx = idx
                break
        if m:
            try:
                s, e = _to_sec(m.group(1)), _to_sec(m.group(2))
                txt = " ".join(re.sub(r"<[^>]+>", "", ln).strip() for ln in lines[ts_idx + 1:] if ln.strip()).strip()
                if txt:
                    items.append((s, e, txt))
            except Exception:
                pass
    return items


def _find_and_read_subtitles(src_path: Path, lang: str = "auto", explicit_subs=None):
    """Найти внешние (.srt/.vtt/.ass) или встроенные субтитры без запуска Whisper."""
    if explicit_subs is False:
        return [], None
    if isinstance(explicit_subs, str) and explicit_subs.strip():
        sp = Path(explicit_subs.strip())
        if sp.is_file():
            items = _parse_subs_file(sp)
            if items:
                return items, f"субтитры: {sp.name}"
    parent, stem, exts = src_path.parent, src_path.stem, (".srt", ".vtt", ".ass")
    candidates = []
    if parent.is_dir():
        lang_low = (lang or "").strip().lower()
        for f in sorted(parent.iterdir()):
            if f.is_file() and f.suffix.lower() in exts and (f.stem == stem or f.stem.startswith(stem + ".")):
                score = (-10 if lang_low not in ("", "auto", "авто", "none") and f".{lang_low}" in f.stem.lower() else 0)
                score += (-5 if ".ru" in f.stem.lower() else 0) + (-2 if f.suffix.lower() == ".srt" else 0)
                candidates.append((score, f))
        candidates.sort(key=lambda x: (x[0], len(x[1].name)))
        for _, cand in candidates:
            items = _parse_subs_file(cand)
            if items:
                return items, f"субтитры: {cand.name}"
    if src_path.suffix.lower() in (".mkv", ".mp4", ".webm", ".mov", ".avi", ".ts", ".m4v"):
        import os, tempfile
        from _actions.auto_subs import _ffmpeg_exe
        tmp_fd, tmp_srt = tempfile.mkstemp(suffix=".srt", prefix="emb_sub_")
        os.close(tmp_fd)
        try:
            r = subprocess.run([_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path), "-map", "0:s:0", "-f", "srt", tmp_srt], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            sp = Path(tmp_srt)
            if r.returncode == 0 and sp.is_file() and sp.stat().st_size > 0:
                items = _parse_subs_file(sp)
                if items:
                    return items, f"встроенные субтитры ({src_path.name})"
        except Exception:
            pass
        finally:
            try:
                os.unlink(tmp_srt)
            except OSError:
                pass
    return [], None


@register(["слушать_партитуру", "слушать_детально", "аудио_партитура", "rich_audio"])
def listen_rich_audio(args: dict) -> str:
    """Распознать речь (Whisper) + построить физическую партитуру (громкость, тон F0, растяжки, паузы) для LLM.

    Параметры:
      путь     — файл аудио или видео (обязательно), алиас: файл, видео
      страница — номер 10-секундного окна (1 = 0..10 с, 2 = 10..20 с и т.д.), алиас: page
      шаг      — длительность одной страницы в секундах (по умолч. 10.0), алиас: окно, размер
      начало   — старт отрезка в секундах (если не задана страница; по умолч. 0.0), алиас: start
      конец    — конец отрезка в секундах (по умолч. 0 = весь файл), алиас: end
      язык     — код языка для Whisper ('auto' для автоопределения, 'ru', 'en' и т.д.; по умолч. 'auto')
      субтитры — путь к .srt/.vtt/.ass или false для принудительного Whisper (по умолч. автопоиск)
    """
    if isinstance(args, str):
        args = {"путь": args} if args.strip() else {}
    elif not isinstance(args, dict):
        args = {}

    src = args.get("путь") or args.get("файл") or args.get("видео")
    if not src:
        return 'Укажи путь: {"слушать_партитуру": {"путь": "...", "страница": 1}}'
    src_path = Path(src)
    if not src_path.exists():
        return f"❌ Файл не найден: {src_path}"

    page_raw = args.get("страница", args.get("page"))
    step_sec = float(args.get("шаг", args.get("окно", args.get("размер", 10.0))) or 10.0)
    if step_sec <= 0:
        step_sec = 10.0
    start_sec = float(args.get("начало", args.get("start", 0.0)) or 0.0)
    end_sec = float(args.get("конец", args.get("end", 0.0)) or 0.0)
    lang = str(args.get("язык") or "auto")
    explicit_subs = args.get("субтитры", args.get("subs"))

    hd_script = Path(__file__).resolve().parent.parent / "side" / "vq_audio" / "vq_codec_hd.py"
    if not hd_script.is_file():
        return f"❌ Не найден скрипт кодека: {hd_script}"

    import math
    import os
    import re
    import tempfile
    import wave
    import numpy as np
    from _actions.auto_subs import _decode_audio, _transcribe_core

    audio, err = _decode_audio(str(src_path), sr=16000)
    if err:
        return f"❌ {err}"
    if audio is None or len(audio) == 0:
        return "❌ Пустое аудио"

    total_sec = len(audio) / 16000.0
    page_footer = ""
    if page_raw is not None:
        try:
            page_num = int(page_raw)
        except (TypeError, ValueError):
            page_num = 1
        if page_num < 1:
            page_num = 1
        total_pages = max(1, math.ceil(total_sec / step_sec))
        start_sec = (page_num - 1) * step_sec
        if start_sec >= total_sec:
            return f"❌ Страница {page_num} выходит за пределы файла (всего страниц: {total_pages}, длительность: {total_sec:.2f} с)"
        end_sec = min(total_sec, page_num * step_sec)
        nav_parts = [f"📄 Страница {page_num}/{total_pages} ({start_sec:.1f}..{end_sec:.1f} с из {total_sec:.1f} с)"]
        if page_num < total_pages:
            nav_parts.append(f'➡️ Дальше: {{"слушать_партитуру": {{"путь": "{src_path.as_posix()}", "страница": {page_num + 1}}}}}')
        if page_num > 1:
            nav_parts.append(f'⬅️ Назад: {{"слушать_партитуру": {{"путь": "{src_path.as_posix()}", "страница": {page_num - 1}}}}}')
        page_footer = "\n\n" + "\n".join(nav_parts)

    s_idx = max(0, int(round(start_sec * 16000)))
    e_idx = len(audio) if end_sec <= 0 else min(len(audio), int(round(end_sec * 16000)))
    if e_idx <= s_idx:
        return "❌ Некорректный отрезок времени (конец <= начало)"
    seg_audio = audio[s_idx:e_idx]
    seg_end_abs = e_idx / 16000.0
    sub_items, sub_source = _find_and_read_subtitles(src_path, lang=lang, explicit_subs=explicit_subs)
    text_source_note = ""

    tmp_fd, tmp_wav = tempfile.mkstemp(suffix=".wav", prefix="rich_seg_")
    os.close(tmp_fd)
    try:
        pcm16 = np.clip(seg_audio * 32767.0, -32768, 32767).astype(np.int16)
        with wave.open(tmp_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm16.tobytes())
        if sub_items:
            seg_texts = [t for s, e, t in sub_items if e > start_sec and s < seg_end_abs]
            whisper_text = " ".join(seg_texts).strip()
            text_source_note = f"\n📝 Источник текста: {sub_source} (без запуска Whisper)"
        else:
            res, w_err = _transcribe_core({"путь": tmp_wav, "язык": lang})
            whisper_text = " ".join(t for _, _, t in res["items"]) if (not w_err and res) else ""
            if whisper_text:
                text_source_note = "\n🎙️ Источник текста: Whisper"

        import importlib.util
        import io
        import contextlib
        spec_hd = importlib.util.spec_from_file_location("vq_codec_hd", str(hd_script))
        mod_hd = importlib.util.module_from_spec(spec_hd)
        spec_hd.loader.exec_module(mod_hd)
        argv_bak = sys.argv[:]
        buf = io.StringIO()
        try:
            sys.argv = [str(hd_script), "rich-text", "-i", tmp_wav, "--start", "0.0", "--end", str(len(seg_audio) / 16000.0)]
            if whisper_text:
                sys.argv.extend(["--text", whisper_text])
            if sub_items:
                sys.argv.append("--no-phonetics")
            with contextlib.redirect_stdout(buf):
                mod_hd.main()
        finally:
            sys.argv = argv_bak
        out = buf.getvalue().strip()
        if not out:
            return "❌ Пустой вывод rich-text"
        out = out.replace(Path(tmp_wav).name, src_path.name)
        if start_sec > 0.0:
            def _shift_ts(m):
                a = float(m.group(1)) + start_sec
                b = float(m.group(2)) + start_sec
                return f"[{a:5.2f}-{b:5.2f}s]"
            def _shift_hdr(m):
                a = float(m.group(1)) + start_sec
                b = float(m.group(2)) + start_sec
                return f"| {a:.2f}..{b:.2f}s |"
            out = re.sub(r"\|\s*(\d+\.\d+)\.\.(\d+\.\d+)s\s*\|", _shift_hdr, out)
            out = re.sub(r"\[\s*(\d+\.\d+)-\s*(\d+\.\d+)s\]", _shift_ts, out)
        return out + text_source_note + page_footer
    finally:
        try:
            os.unlink(tmp_wav)
        except OSError:
            pass

