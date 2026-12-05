"""Пайплайн смены стиля / нейроапскейла видео: прореживание -> 1/N -> Real-ESRGAN (Forge) -> морфинг (Гибрид V6 GPU)."""
import importlib.util
import time
from pathlib import Path

from _actions import register


def _load_morph_module():
    morph_file = Path(__file__).resolve().parent.parent / "side" / "morph_frames.py"
    spec = importlib.util.spec_from_file_location("_frame_interp_morph", str(morph_file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_img2img_pass(sd_mod, key_paths, styled_dir, prompt, neg_prompt, sd_model, denoise_strength, sd_steps, sd_seed, short_side, sd_sampler, control_ref):
    total_keys = len(key_paths)
    print(f"[2/4] Модель img2img: {sd_model} | сила={denoise_strength} | шаги={sd_steps} | зерно={sd_seed}", flush=True)
    done_times = []
    for idx_u, p_in in enumerate(key_paths, 1):
        t_step = time.perf_counter()
        p_out = styled_dir / p_in.name
        if p_out.is_file() and p_out.stat().st_size > 1024:
            if idx_u % 25 == 0 or idx_u == total_keys:
                print(f"[3/4] Пропуск готовых: {idx_u}/{total_keys}", flush=True)
            continue
        i2i_args = {
            "путь": str(p_in),
            "промпт": str(prompt),
            "негатив": str(neg_prompt),
            "модель": sd_model,
            "сила": denoise_strength,
            "шаги": sd_steps,
            "зерно": sd_seed,
            "короткая": short_side,
            "сэмплер": sd_sampler,
            "в_контекст": False,
            "сохранить": str(p_out),
        }
        if control_ref:
            if isinstance(control_ref, dict) and not any(k in control_ref for k in ("поза", "референс", "image")):
                ref_copy = dict(control_ref)
                ref_copy["референс"] = str(p_in)
                i2i_args["референс"] = ref_copy
            else:
                i2i_args["референс"] = control_ref

        res = sd_mod.sd_img2img(i2i_args)
        if not p_out.is_file():
            return f"Сбой img2img на кадре {p_in.name}: {res}"
        dt_s = time.perf_counter() - t_step
        done_times.append(dt_s)
        avg_s = sum(done_times[-10:]) / len(done_times[-10:])
        eta_m = (total_keys - idx_u) * avg_s / 60.0
        pct = idx_u * 100.0 / total_keys
        print(f"[3/4] Перерисовка: {idx_u}/{total_keys} ({pct:.1f}%) | кадр {dt_s:.1f}с | осталось ~{eta_m:.1f} мин", flush=True)
    return None


@register(["сменить_стиль_видео", "морфинг_видео", "стилизовать_видео"])
def change_video_style(args: dict) -> str:
    """Сменить стиль видео через Forge (img2img / Real-ESRGAN) + плавный морфинг кадров (Гибрид V6 GPU)."""
    import cv2
    import _actions.stabledif as sd_mod
    from _actions.image_upscale import upscale as anyjson_upscale

    src_raw = args.get("видео") or args.get("путь") or args.get("файл") or args.get("input")
    if not src_raw:
        return "Ошибка: не указан входной видеофайл (параметр «видео»)"
    src_path = Path(src_raw)
    if not src_path.is_file():
        return f"Ошибка: видеофайл не найден: {src_path}"

    out_raw = args.get("куда") or args.get("сохранить") or args.get("выход") or args.get("output")
    if out_raw:
        out_path = Path(out_raw)
        if out_path.suffix.lower() in (".mp4", ".mkv", ".avi", ".mov"):
            final_video = out_path
            work_dir = out_path.parent / (out_path.stem + "_work")
        else:
            work_dir = out_path
            final_video = work_dir / "final_styled.mp4"
    else:
        work_dir = src_path.parent / (src_path.stem + "_styled_work")
        final_video = src_path.with_name(src_path.stem + "_styled.mp4")

    start_sec = float(args.get("старт") or args.get("start") or 0.0)
    duration_sec = float(args.get("длительность") or args.get("секунды") or args.get("duration") or 0.0)
    target_fps = float(args.get("опорный_fps") or args.get("fps_in") or 5.0)
    mult = int(args.get("множитель") or args.get("mult") or 2)
    downscale = int(args.get("сжатие") or args.get("downscale") or 4)
    upscale_factor = int(args.get("масштаб") or args.get("upscale") or 4)
    method = str(args.get("метод") or args.get("method") or "forge:RealESRGAN_x4plus").strip()
    smooth = int(args.get("сглаживание") or args.get("smooth") or 21)
    radius_raw = args.get("радиус") or args.get("radius")
    radius = int(radius_raw) if radius_raw is not None else None
    device = str(args.get("устройство") or args.get("device") or "auto").strip()
    timeout_s = int(args.get("таймаут") or 120)
    batch_size = max(1, int(args.get("батч") or args.get("batch") or 2))
    trailer_sec = float(args.get("трейлер") or args.get("trailer") or 0.0)
    trailer_frames = int(args.get("кадров_трейлера") or args.get("trailer_frames") or 20)
    fps_out_override = float(args.get("выходной_fps") or args.get("fps_out") or 20.0)

    prompt = args.get("промпт") or args.get("prompt") or args.get("запрос")
    use_img2img = bool(prompt)
    neg_prompt = args.get("негатив") or args.get("negative") or (
        "3d render, cgi, video game, lowres, plastic skin, cartoon, anime, blurry, deformed, ugly"
    )
    sd_model = str(args.get("модель") or args.get("model") or "realisticVisionV60B1_v51VAE").strip()
    denoise_strength = float(
        args.get("сила") if args.get("сила") is not None else (args.get("strength") if args.get("strength") is not None else 0.50)
    )
    sd_steps = int(args.get("шаги") or args.get("steps") or 12)
    sd_seed = int(args.get("зерно") if args.get("зерно") is not None else (args.get("seed") if args.get("seed") is not None else 42))
    short_side = int(args.get("короткая") or args.get("short_side") or 384)
    sd_sampler = str(args.get("сэмплер") or args.get("sampler") or "Euler a").strip()
    control_ref = args.get("референс") or args.get("контроль")

    if trailer_sec <= 0 and (target_fps <= 0 or mult < 2):
        return "Ошибка: опорный_fps должен быть > 0, а множитель >= 2"

    lowres_dir = work_dir / "key_in"
    styled_dir = work_dir / "key_styled"
    lowres_dir.mkdir(parents=True, exist_ok=True)
    styled_dir.mkdir(parents=True, exist_ok=True)
    final_video.parent.mkdir(parents=True, exist_ok=True)

    cap = cv2.VideoCapture(str(src_path))
    if not cap.isOpened():
        return f"Ошибка: не удалось открыть видео {src_path}"
    src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total_dur = total_frames / src_fps if src_fps > 0 else 0.0

    start_sec = max(0.0, start_sec)
    end_sec = total_dur if duration_sec <= 0 else min(total_dur, start_sec + duration_sec)
    if end_sec <= start_sec:
        cap.release()
        return f"Ошибка: некорректный диапазон {start_sec:.2f}..{end_sec:.2f} с (длительность видео {total_dur:.2f} с)"

    if use_img2img:
        scale_k = short_side / float(min(src_w, src_h))
        in_w = max(8, int(round((src_w * scale_k) / 8.0)) * 8)
        in_h = max(8, int(round((src_h * scale_k) / 8.0)) * 8)
    else:
        in_w = max(8, src_w // downscale)
        in_h = max(8, src_h // downscale)

    t_start_all = time.perf_counter()
    key_paths = []
    target_entries = []  # (frame_no, timestamp_ms)

    if trailer_sec > 0:
        n_keys = max(3, trailer_frames)
        span = end_sec - start_sec
        margin = span * 0.03 if duration_sec <= 0 else 0.0
        t0_sample = start_sec + margin
        t1_sample = max(t0_sample + 0.1, end_sec - margin)
        for i in range(n_keys):
            t_curr = t0_sample + (t1_sample - t0_sample) * i / float(n_keys - 1)
            fn = min(int(round(t_curr * src_fps)), max(0, total_frames - 1))
            target_entries.append((fn, int(round(t_curr * 1000.0))))
    else:
        step_sec = 1.0 / target_fps
        t_curr = start_sec
        while t_curr <= end_sec + 1e-6:
            fn = min(int(round(t_curr * src_fps)), max(0, total_frames - 1))
            target_entries.append((fn, int(round(t_curr * 1000.0))))
            t_curr += step_sec

    if target_entries:
        first_fn = target_entries[0][0]
        last_fn = target_entries[-1][0]
        if first_fn > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, first_fn)
        cur_fn = first_fn
        t_idx = 0
        total_targets = len(target_entries)
        while cur_fn <= last_fn and t_idx < total_targets:
            if cur_fn == target_entries[t_idx][0]:
                ret, frame = cap.read()
                if not ret:
                    break
                while t_idx < total_targets and target_entries[t_idx][0] == cur_fn:
                    ts_ms = target_entries[t_idx][1]
                    p_in = lowres_dir / f"t_{ts_ms:09d}ms.png"
                    if not (p_in.is_file() and p_in.stat().st_size > 512):
                        if frame.shape[1] == in_w and frame.shape[0] == in_h:
                            proc_f = frame
                        elif in_w > frame.shape[1]:
                            proc_f = cv2.bilateralFilter(cv2.resize(frame, (in_w, in_h), interpolation=cv2.INTER_LANCZOS4), 5, 22, 22)
                        else:
                            proc_f = cv2.resize(frame, (in_w, in_h), interpolation=cv2.INTER_AREA)
                        cv2.imwrite(str(p_in), proc_f)
                    key_paths.append(p_in)
                    t_idx += 1
                    if t_idx % 50 == 0 or t_idx == total_targets:
                        print(f"[1/4] Нарезка кадров: {t_idx}/{total_targets} ({in_w}x{in_h})", flush=True)
            else:
                if not cap.grab():
                    break
            cur_fn += 1
    cap.release()

    if len(key_paths) < 2:
        return f"Ошибка: слишком мало опорных кадров ({len(key_paths)}) для морфинга"

    print(f"\n[1/4] Подготовлено {len(key_paths)} опорных кадров ({in_w}x{in_h})", flush=True)

    if (use_img2img or method.lower().startswith("forge:")) and not sd_mod._is_alive():
        print("[2/4] Запуск Forge API...", flush=True)
        startup_msg = sd_mod._ensure_forge()
        if not sd_mod._is_alive():
            return f"Не удалось запустить Forge API: {startup_msg}"

    t_neural = time.perf_counter()
    total_keys = len(key_paths)

    if use_img2img:
        err = _run_img2img_pass(
            sd_mod, key_paths, styled_dir, prompt, neg_prompt,
            sd_model, denoise_strength, sd_steps, sd_seed, min(short_side, in_h, in_w), sd_sampler, control_ref
        )
        if err:
            return err
        stage_desc = f"img2img ({sd_model}, сила={denoise_strength})"
    else:
        for idx_u, p_low in enumerate(key_paths, 1):
            t_step = time.perf_counter()
            p_out = styled_dir / p_low.name
            if p_out.is_file() and p_out.stat().st_size > 1024:
                print(f"[3/4] Апскейл: {idx_u}/{total_keys} уже готов (пропуск)", flush=True)
                continue
            res = anyjson_upscale({
                "картинка": str(p_low),
                "масштаб": upscale_factor,
                "метод": method,
                "сохранить": str(p_out),
                "перезаписать": True,
                "таймаут": timeout_s,
                })
            if str(res).startswith("Ошибка") or str(res).startswith("Не удалось"):
                return f"Сбой апскейла на кадре {p_low.name}: {res}"
            print(f"[3/4] Апскейл: обработано {idx_u}/{total_keys} ({time.perf_counter() - t_step:.1f}с)", flush=True)
        stage_desc = f"сжатие 1/{downscale} ({in_w}x{in_h}) -> {method} x{upscale_factor}"

    dt_neural = time.perf_counter() - t_neural
    print("[4/4] Запуск GPU-морфинга кадров...", flush=True)

    morph_mod = _load_morph_module()
    t_morph = time.perf_counter()
    if trailer_sec > 0:
        out_fps = fps_out_override
        n_pairs = len(key_paths) - 1
        total_out_target = max(n_pairs + 1, int(round(trailer_sec * out_fps)))
        mult = max(2, int(round((total_out_target - 1) / float(n_pairs))))
        target_fps = out_fps / float(mult)
    else:
        out_fps = target_fps * mult
    morpher = morph_mod.FrameMorpherGPU(device=device)
    alphas = [k / float(mult) for k in range(1, mult)]
    gen = morph_mod.iter_input_frames(str(styled_dir))
    prev_f = next(gen)
    fh, fw, _ = prev_f.shape
    sink = morph_mod.FrameSink(str(final_video), out_fps, fw, fh)
    sink.write(prev_f)
    for curr_f in gen:
        interps = morpher.morph_pair(prev_f, curr_f, alphas=alphas, radius=radius, smooth_ksize=smooth, freq_blend=use_img2img)
        for f in interps:
            sink.write(f)
        sink.write(curr_f)
        prev_f = curr_f

    sink.close()
    dt_morph = time.perf_counter() - t_morph

    # Перенос оригинальной аудиодорожки (если не режим трейлера) + перекодирование в H.264
    audio_note = "без звука"
    if trailer_sec <= 0:
        import subprocess as _sp
        tmp_vid = final_video.with_name(final_video.stem + "_nosound.mp4")
        try:
            if tmp_vid.exists():
                tmp_vid.unlink()
            final_video.replace(tmp_vid)
            ff_cmd = [
                "ffmpeg", "-y",
                "-i", str(tmp_vid),
                "-ss", f"{start_sec:.3f}",
                "-i", str(src_path),
                "-map", "0:v:0", "-map", "1:a:0?",
                "-c:v", "libx264", "-crf", "18", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-shortest",
                str(final_video),
            ]
            r_ff = _sp.run(ff_cmd, capture_output=True, text=True, timeout=180)
            if r_ff.returncode == 0 and final_video.is_file() and final_video.stat().st_size > 1024:
                tmp_vid.unlink(missing_ok=True)
                audio_note = "со звуком (H.264 + AAC)"
            else:
                if tmp_vid.is_file():
                    tmp_vid.replace(final_video)
        except Exception:
            if tmp_vid.is_file() and not final_video.is_file():
                tmp_vid.replace(final_video)

    dt_total = time.perf_counter() - t_start_all
    return (
        f"Готово: {final_video} ({audio_note})\n"
        f"  Исходник: {src_w}x{src_h} -> {stage_desc} -> итог {fw}x{fh}\n"
        f"  Опорных кадров: {len(key_paths)} ({target_fps:.2f} FPS) -> итоговых кадров: {sink.idx} ({out_fps:.1f} FPS)\n"
        f"  Время: нейросеть {dt_neural:.1f}с + морфинг ({morpher.device}) {dt_morph:.2f}с = {dt_total:.1f}с"
    )
