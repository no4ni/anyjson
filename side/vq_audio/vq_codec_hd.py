import argparse
import glob
import os
import time
from math import gcd
import numpy as np
import soundfile as sf
from scipy.signal import resample, resample_poly, stft, istft
from scipy.spatial.distance import cdist
from sklearn.cluster import MiniBatchKMeans

NOTE_FREQS = {
    "C2": 65.4064, "D2": 73.4162, "E2": 82.4069, "F2": 87.3071,
    "G2": 97.9989, "A2": 110.0000, "B2": 123.4708, "C3": 130.8128,
    "D3": 146.8324, "E3": 164.8138, "A3": 220.0000, "A4": 440.0000,
}

F0_MIN = 80.0
F0_MAX = 340.0
PITCH_LEVELS = 16   # 4 бита (15 полутоновых ступеней + 0 глухой)
GAIN_LEVELS = 16    # 4 бита


def parse_pitch(val: str) -> float:
    v = val.strip().upper()
    if v in NOTE_FREQS:
        return NOTE_FREQS[v]
    return float(v)


def load_audio_mono(path: str, target_sr: int) -> np.ndarray:
    try:
        data, sr = sf.read(path, dtype="float32", always_2d=True)
        mono = np.mean(data, axis=1)
    except Exception:
        from pydub import AudioSegment
        seg = AudioSegment.from_file(path)
        sr = seg.frame_rate
        samples = np.array(seg.get_array_of_samples(), dtype=np.float32)
        if seg.channels > 1:
            samples = samples.reshape((-1, seg.channels)).mean(axis=1)
        mono = samples / float(1 << (8 * seg.sample_width - 1))

    if sr != target_sr:
        g = gcd(sr, target_sr)
        mono = resample_poly(mono, target_sr // g, sr // g).astype(np.float32)
    return mono


def find_zero_crossing_up(wave: np.ndarray, from_end: bool = False) -> int:
    limit = max(2, len(wave) // 10)
    if not from_end:
        for i in range(1, limit):
            if wave[i - 1] <= 0.0 and wave[i] > 0.0:
                return i
        return 0
    else:
        for i in range(len(wave) - 1, len(wave) - limit, -1):
            if wave[i - 1] <= 0.0 and wave[i] > 0.0:
                return i
        return len(wave)


def estimate_f0_and_voicing(wave: np.ndarray, sr: int, default_f0: float) -> tuple[float, float]:
    min_lag = max(2, int(sr / F0_MAX))
    max_lag = min(len(wave) - 4, int(sr / F0_MIN))
    if max_lag <= min_lag:
        return default_f0, 0.0
    n = len(wave)
    best_voicing = 0.0
    best_lag = min_lag
    for lag in range(min_lag, max_lag):
        a = wave[: n - lag]
        b = wave[lag:]
        denom = float(np.sqrt(np.dot(a, a) * np.dot(b, b))) + 1e-8
        v = float(np.dot(a, b)) / denom
        if v > best_voicing:
            best_voicing = v
            best_lag = lag
    if best_voicing < 0.28:
        return default_f0, best_voicing
    return float(np.clip(sr / best_lag, F0_MIN, F0_MAX)), best_voicing


def estimate_f0(wave: np.ndarray, sr: int, default_f0: float) -> float:
    f0, _ = estimate_f0_and_voicing(wave, sr, default_f0)
    return f0


def fast_pitch_shift(wave: np.ndarray, sr: int, rate: float, f0_in_hint: float = 0.0) -> np.ndarray:
    """Точный TD-PSOLA питч-шифт по опорным точкам периода: задаёт целевой F0 без сдвига формант."""
    target_len = len(wave)
    if abs(rate - 1.0) < 0.015:
        out = wave.copy()
        out[0] = 0.0
        return out

    f0_in = f0_in_hint if f0_in_hint > 0 else estimate_f0(wave, sr, 123.4708)
    f0_target = float(np.clip(f0_in * rate, F0_MIN, F0_MAX))
    t_in = max(24, int(round(sr / f0_in)))
    t_out = max(24, int(round(sr / f0_target)))

    marks = []
    idx = int(np.argmax(wave[: min(target_len, t_in)]))
    marks.append(idx)
    while idx + t_in // 2 < target_len:
        lo = min(target_len - 1, idx + int(t_in * 0.7))
        hi = min(target_len, idx + int(t_in * 1.35))
        if hi <= lo:
            break
        idx = lo + int(np.argmax(wave[lo:hi]))
        marks.append(idx)

    if len(marks) < 2:
        marks = list(range(0, target_len, t_in))

    win_len = min(target_len, max(48, t_in * 2))
    half_w = win_len // 2
    win = np.hanning(win_len).astype(np.float32)

    out = np.zeros(target_len, dtype=np.float32)
    norm = np.zeros(target_len, dtype=np.float32)

    out_mark = marks[0]
    for m_out in range(out_mark, target_len + half_w, t_out):
        nearest_in = min(marks, key=lambda m: abs(m - m_out))
        s_in = nearest_in - half_w
        e_in = s_in + win_len
        grain = np.zeros(win_len, dtype=np.float32)
        g_start = max(0, -s_in)
        g_end = win_len - max(0, e_in - target_len)
        w_start = max(0, s_in)
        w_end = min(target_len, e_in)
        if w_end > w_start and g_end > g_start:
            grain[g_start:g_end] = wave[w_start:w_end]
        grain *= win

        s_out = m_out - half_w
        e_out = s_out + win_len
        o_start = max(0, s_out)
        o_end = min(target_len, e_out)
        go_start = o_start - s_out
        go_end = go_start + (o_end - o_start)
        if o_end > o_start:
            out[o_start:o_end] += grain[go_start:go_end]
            norm[o_start:o_end] += win[go_start:go_end]

    mask = norm > 1e-4
    out[mask] /= norm[mask]
    out[0] = 0.0
    return out


def gate_sustained_silence(wave: np.ndarray, sr: int, threshold: float, min_silence_sec: float = 0.01) -> np.ndarray:
    """Обнуляет только непрерывные участки тишины длительностью >= min_silence_sec (0.01 с),
    не трогая естественные переходы живой волны через ноль."""
    min_len = max(2, int(round(sr * min_silence_sec)))
    quiet = np.abs(wave) < threshold
    if not np.any(quiet):
        return wave
    out = wave.copy()
    padded = np.concatenate(([False], quiet, [False]))
    diffs = np.diff(padded.astype(np.int8))
    starts = np.flatnonzero(diffs == 1)
    ends = np.flatnonzero(diffs == -1)
    for s, e in zip(starts, ends):
        if (e - s) >= min_len:
            out[s:e] = 0.0
    return out


def process_chunk(raw_chunk: np.ndarray, sr: int, chunk_len: int, gate: float, base_f0: float):
    # Убираем постоянное смещение (DC offset), чтобы волна проходила строго симметрично через 0.0
    centered = raw_chunk - float(np.mean(raw_chunk))
    start = find_zero_crossing_up(centered, from_end=False)
    end = find_zero_crossing_up(centered, from_end=True)
    trimmed = centered[start:end] if (end - start >= sr // 100) else centered

    stretched = resample(trimmed, chunk_len)
    raw_peak = float(np.max(np.abs(stretched)))
    rms = float(np.sqrt(np.mean(stretched ** 2)))
    if raw_peak < 0.015 or rms < 0.005:
        return np.zeros(chunk_len, dtype=np.float32), 0, 0

    gain_norm = np.clip(raw_peak, 0.0, 1.0)
    gain_idx = int(np.round((gain_norm ** 0.5) * (GAIN_LEVELS - 1)))

    # Нормализуем пик в 1.0 и гасим только устойчивую тишину длительностью >= 0.01 с
    normalized = stretched / raw_peak
    normalized = gate_sustained_silence(normalized, sr, threshold=gate, min_silence_sec=0.01)
    peak2 = float(np.max(np.abs(normalized)))
    if peak2 == 0.0:
        return np.zeros(chunk_len, dtype=np.float32), 0, 0
    normalized = normalized / peak2
    f0, voicing = estimate_f0_and_voicing(normalized, sr, base_f0)

    if voicing < 0.28:
        # Глухие/шипящие согласные (с, ш, т, к, п): оставляем спектр как есть, не навязывая тон B2!
        pitch_idx = 0
        pitched = normalized
    else:
        log_pos = np.log2(f0 / F0_MIN) / np.log2(F0_MAX / F0_MIN)
        pitch_idx = int(np.clip(np.round(log_pos * (PITCH_LEVELS - 2)) + 1, 1, PITCH_LEVELS - 1))
        rate = float(np.clip(base_f0 / f0, 0.4, 2.5))
        pitched = fast_pitch_shift(normalized, sr, rate, f0_in_hint=f0)
    pitched = resample(pitched, chunk_len)
    p_peak = np.max(np.abs(pitched))
    if p_peak > 0:
        pitched = pitched / p_peak

    return pitched.astype(np.float32), gain_idx, pitch_idx


def decode_chunk(centroid: np.ndarray, gain_idx: int, pitch_idx: int, sr: int, chunk_len: int, base_f0: float, use_meta: bool) -> np.ndarray:
    if not use_meta:
        return centroid.astype(np.float32)
    if gain_idx == 0 or np.max(np.abs(centroid)) == 0.0:
        return np.zeros(chunk_len, dtype=np.float32)

    gain = (gain_idx / (GAIN_LEVELS - 1)) ** 2
    if pitch_idx == 0:
        # Невокализованный звук буквы: отдаём эталон без питч-сдвига
        restored = centroid.copy()
    else:
        target_f0 = F0_MIN * ((F0_MAX / F0_MIN) ** ((pitch_idx - 1) / (PITCH_LEVELS - 2)))
        actual_centroid_f0 = estimate_f0(centroid, sr, base_f0)
        rate_back = float(np.clip(target_f0 / actual_centroid_f0, 0.4, 2.5))
        restored = fast_pitch_shift(centroid, sr, rate_back, f0_in_hint=actual_centroid_f0)
    restored = resample(restored, chunk_len)
    r_peak = np.max(np.abs(restored))
    if r_peak > 0:
        restored = restored / r_peak

    return (restored * gain).astype(np.float32)


def resolve_inputs(inputs: list[str], exclude_substrings: list[str]) -> list[str]:
    files = []
    for item in inputs:
        if os.path.isdir(item):
            for ext in ("*.wav", "*.mp3", "*.ogg", "*.flac", "*.mp4", "*.mkv", "*.avi"):
                files.extend(glob.glob(os.path.join(item, ext)))
        elif any(ch in item for ch in "*?[]"):
            files.extend(glob.glob(item))
        else:
            files.append(item)
    filtered = []
    for f in sorted(set(files)):
        name_low = os.path.basename(f).lower()
        if any(ex.lower() in name_low for ex in exclude_substrings):
            continue
        filtered.append(f)
    return filtered


def spectral_features(waves: np.ndarray) -> np.ndarray:
    """Формантный мел-спектр с предыскажением (pre-emphasis) для чёткого разделения Р / И / В / Е."""
    if waves.ndim == 1:
        waves = waves[None, :]
    waves = waves - 0.95 * np.roll(waves, 1, axis=1)
    waves[:, 0] = 0.0
    n_samples = waves.shape[1]
    win = np.hanning(n_samples).astype(np.float32)
    spec = np.abs(np.fft.rfft(waves * win, axis=1))
    n_bins = spec.shape[1]
    edges = np.unique(np.geomspace(2, max(3, n_bins - 1), num=37).astype(int))
    bands = []
    for i in range(len(edges) - 1):
        b0, b1 = edges[i], max(edges[i] + 1, edges[i + 1])
        bands.append(spec[:, b0:b1].mean(axis=1))
    banded = np.stack(bands, axis=1) if bands else spec
    feat = np.log1p(banded * 15.0)
    feat = feat - feat.mean(axis=1, keepdims=True)
    norms = np.linalg.norm(feat, axis=1, keepdims=True) + 1e-8
    return (feat / norms).astype(np.float32)


def extract_chunks_from_sources(paths: list[str], sr: int, chunk_len: int, gate: float, base_f0: float, max_sec: float = 0.0):
    all_chunks = []
    all_gains = []
    all_pitches = []
    max_chunks = int(max_sec / (chunk_len / sr)) if max_sec > 0 else 0
    for p in paths:
        print(f"  Читаю: {p} ...", flush=True)
        try:
            audio = load_audio_mono(p, sr)
        except Exception as e:
            print(f"  [Пропуск — нет аудиодорожки]: {os.path.basename(p)} ({e})", flush=True)
            continue
        n_chunks = len(audio) // chunk_len
        if max_chunks > 0:
            n_chunks = min(n_chunks, max_chunks)
        print(f"  Чанков к обработке: {n_chunks} ({n_chunks * chunk_len / sr:.1f} с)", flush=True)
        for i in range(n_chunks):
            c, g, pt = process_chunk(audio[i * chunk_len : (i + 1) * chunk_len], sr, chunk_len, gate, base_f0)
            all_chunks.append(c)
            all_gains.append(g)
            all_pitches.append(pt)
            if (i + 1) % 1000 == 0:
                print(f"    Обработано {i + 1}/{n_chunks} чанков...", flush=True)
    if not all_chunks:
        raise RuntimeError("Не удалось извлечь ни одного чанка из входных файлов!")
    return (
        np.array(all_chunks, dtype=np.float32),
        np.array(all_gains, dtype=np.uint8),
        np.array(all_pitches, dtype=np.uint8),
    )


def _resolve_vq_paths() -> dict[str, str]:
    import json as _json
    here_dir = os.path.dirname(os.path.abspath(__file__))
    side_dir = os.path.abspath(os.path.join(here_dir, ".."))
    root_dir = os.path.abspath(os.path.join(side_dir, ".."))
    defaults = {
        "labels": os.path.join(here_dir, "labels_256_20ms.json"),
        "codebook": os.path.join(here_dir, "speech256_20ms.npy"),
        "etalons": os.path.join(root_dir, "data", "etalons"),
        "hear": os.path.join(side_dir, "external", "hear"),
    }
    cfg_path = os.path.join(side_dir, "config.json")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as cf:
                paths_cfg = _json.load(cf).get("paths", {})
            for key, cfg_key in (
                ("labels", "vq_labels"),
                ("codebook", "vq_codebook"),
                ("etalons", "vq_etalons_dir"),
                ("hear", "vq_hear_dir"),
            ):
                rel_val = paths_cfg.get(cfg_key, "")
                if rel_val:
                    defaults[key] = os.path.abspath(os.path.join(root_dir, rel_val)) if not os.path.isabs(rel_val) else rel_val
        except Exception:
            pass
    return defaults


def main():
    vq_paths = _resolve_vq_paths()
    parser = argparse.ArgumentParser(description="VQ-аудиокодек на стандартизированных волновых чанках")
    parser.add_argument("mode", choices=["train", "encode", "decode", "roundtrip", "transcribe", "rich-text", "auto-label"], help="Режим работы")
    parser.add_argument("-i", "--input", nargs="+", required=True, help="Входной файл(ы), маска или папка")
    parser.add_argument("-o", "--output", default="", help="Выходной файл (.npy / .bin / .wav / .txt)")
    parser.add_argument("-l", "--labels", default=vq_paths["labels"], help="JSON-файл с разметкой букв для эталонов")
    parser.add_argument("-c", "--codebook", default=vq_paths["codebook"], help="Путь к словарю эталонов (.npy)")
    parser.add_argument("-k", "--clusters", type=int, default=256, help="Число кластеров/эталонов для HD-режима (128 или 256)")
    parser.add_argument("--overcluster", type=int, default=3, help="Множитель первичной кластеризации перед отбором топ-K речевых эталонов (по умолчанию 3)")
    parser.add_argument("--chunk", type=float, default=0.02, help="Длина чанка в секундах (по умолчанию 0.02)")
    parser.add_argument("--sr", type=int, default=16000, help="Частота дискретизации (по умолчанию 16000)")
    parser.add_argument("--gate", type=float, default=0.025, help="Порог гейта амплитуды (по умолчанию 0.025)")
    parser.add_argument("--no-phonetics", action="store_true", help="Не выводить метку фонетики (когда текст из субтитров)")
    parser.add_argument("--pitch", default="B2", help="Опорный тон нота или Гц (по умолчанию B2 = 123.47)")
    parser.add_argument("--exclude", nargs="*", default=[], help="Исключить файлы по подстроке в имени")
    parser.add_argument("--max-sec", type=float, default=0.0, help="Максимум секунд с каждого файла (0 = весь файл)")
    parser.add_argument("--no-meta", action="store_true", help="Декодировать голые эталоны без громкости и питча")
    parser.add_argument("--start", type=float, default=0.0, help="Начало отрезка в секундах (для rich-text)")
    parser.add_argument("--end", type=float, default=0.0, help="Конец отрезка в секундах (0 = до конца)")
    parser.add_argument("--text", default="", help="Текст расшифровки Whisper для выравнивания в rich-text")
    args = parser.parse_args()

    t0 = time.time()
    base_f0 = parse_pitch(args.pitch)
    chunk_len = int(args.sr * args.chunk)
    use_meta = not args.no_meta

    if args.mode == "train":
        src_files = resolve_inputs(args.input, args.exclude)
        if not src_files:
            raise FileNotFoundError("Не найдено ни одного входного файла для обучения!")
        print(f"[TRAIN] Файлов: {len(src_files)}, кластеров: {args.clusters}, чанк: {args.chunk}с, гейт: {args.gate}, тон: {base_f0:.2f} Гц", flush=True)
        chunks, _, _ = extract_chunks_from_sources(src_files, args.sr, chunk_len, args.gate, base_f0, args.max_sec)
        non_silent = chunks[np.max(np.abs(chunks), axis=1) > 0]
        print(f"  Всего чанков: {len(chunks)}, ненулевых для обучения: {len(non_silent)}", flush=True)
        # 1. Набираем расширенный пул (например, 256 кластеров), затем отфильтровываем топ-64 самых речевых эталона!
        target_k = min(max(1, args.clusters), len(non_silent))
        raw_k = min(max(target_k, target_k * max(1, args.overcluster)), len(non_silent))
        feats = spectral_features(non_silent)
        kmeans = MiniBatchKMeans(n_clusters=raw_k, random_state=42, batch_size=512, n_init=10)
        labels = kmeans.fit_predict(feats)

        freqs = np.fft.rfftfreq(chunk_len, d=1.0 / args.sr)
        speech_band = (freqs >= 120.0) & (freqs <= 6500.0)
        candidates = []
        for idx in range(raw_k):
            member_idx = np.where(labels == idx)[0]
            count = len(member_idx)
            if count == 0:
                continue
            sub_feats = feats[member_idx]
            d = np.sum((sub_feats - kmeans.cluster_centers_[idx]) ** 2, axis=1)
            medoid = non_silent[member_idx[int(np.argmin(d))]]
            spec = np.abs(np.fft.rfft(medoid * np.hanning(chunk_len))) ** 2
            total_e = float(np.sum(spec)) + 1e-12
            speech_ratio = float(np.sum(spec[speech_band]) / total_e)
            if speech_ratio >= 0.65:
                score = count * (speech_ratio ** 2)
                candidates.append((score, medoid))

        candidates.sort(key=lambda x: x[0], reverse=True)
        # Расталкиваем центры (MaxMin Diversity): запрещаем эталонам быть близко друг к другу!
        if len(candidates) <= target_k:
            selected = [c[1] for c in candidates]
        else:
            cand_waves = np.array([c[1] for c in candidates], dtype=np.float32)
            cand_scores = np.array([c[0] for c in candidates], dtype=np.float32)
            cand_scores = (cand_scores / (np.max(cand_scores) + 1e-8)) ** 0.35
            cand_feats = spectral_features(cand_waves)
            chosen_idx = [0]
            min_dists = np.sum((cand_feats - cand_feats[0]) ** 2, axis=1)
            for _ in range(target_k - 1):
                # Комбинация: максимально далеко от уже выбранных + достаточная частота встречаемости
                diversity_score = min_dists * cand_scores
                diversity_score[chosen_idx] = -1.0
                nxt = int(np.argmax(diversity_score))
                chosen_idx.append(nxt)
                new_d = np.sum((cand_feats - cand_feats[nxt]) ** 2, axis=1)
                min_dists = np.minimum(min_dists, new_d)
            selected = [cand_waves[i] for i in chosen_idx]
        print(f"  Отбор речевого алфавита (MaxMin расталкивание): из {raw_k} -> {len(candidates)} речевых -> {len(selected)} разнесённых эталонов", flush=True)
        codebook = np.array(selected, dtype=np.float32)
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        np.save(args.output, codebook)
        print(f"[TRAIN] Словарь ({codebook.shape[0]}x{codebook.shape[1]}) сохранён в {args.output} за {time.time()-t0:.2f} с", flush=True)

    elif args.mode in ("encode", "roundtrip"):
        codebook = np.load(args.codebook)
        if codebook.shape[1] != chunk_len:
            raise ValueError(f"Размер чанка в словаре ({codebook.shape[1]}) не совпадает с --chunk/--sr ({chunk_len})")
        src_files = resolve_inputs(args.input, args.exclude)
        chunks, gains, pitches = extract_chunks_from_sources(src_files, args.sr, chunk_len, args.gate, base_f0)
        dists = cdist(spectral_features(chunks), spectral_features(codebook), metric="sqeuclidean")
        codes = np.argmin(dists, axis=1).astype(np.uint8)

        packed = (
            (codes.astype(np.uint16) & 0xFF)
            | ((gains.astype(np.uint16) & 0x0F) * 256)
            | ((pitches.astype(np.uint16) & 0x0F) * 4096)
        )
        if args.mode == "encode":
            os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
            packed.tofile(args.output)
            print(f"[ENCODE] Сжато {len(packed)} чанков ({os.path.getsize(args.output)} байт) -> {args.output} за {time.time()-t0:.2f} с", flush=True)
        else:
            out_chunks = [decode_chunk(codebook[int(c)], int(g), int(p), args.sr, chunk_len, base_f0, use_meta) for c, g, p in zip(codes, gains, pitches)]
            # Плавное перекрытие на 15% длины чанка (Overlap-Add): убирает щелчки, но сохраняет резкость взрывных согласных
            fade = min(int(chunk_len * 0.22), chunk_len // 2)
            if fade > 2 and len(out_chunks) > 1:
                t = np.linspace(0.0, np.pi * 0.5, fade, dtype=np.float32)
                ramp_up = np.sin(t) ** 2
                ramp_dn = np.cos(t) ** 2
                total_len = chunk_len + (len(out_chunks) - 1) * (chunk_len - fade)
                reconstructed = np.zeros(total_len, dtype=np.float32)
                pos = 0
                for k, ch in enumerate(out_chunks):
                    seg = ch.copy()
                    if k > 0:
                        seg[:fade] *= ramp_up
                    if k < len(out_chunks) - 1:
                        seg[-fade:] *= ramp_dn
                    reconstructed[pos : pos + chunk_len] += seg
                    pos += (chunk_len - fade)
                reconstructed = resample(reconstructed, len(out_chunks) * chunk_len).astype(np.float32)
            else:
                reconstructed = np.concatenate(out_chunks)
            os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
            sf.write(args.output, reconstructed, args.sr)
            mse = float(np.mean((chunks - codebook[codes]) ** 2))
            print(f"[ROUNDTRIP] Файл: {args.output} | Уникальных кластеров: {len(np.unique(codes))}/{len(codebook)} | MSE={mse:.5f} | Время: {time.time()-t0:.2f} с", flush=True)

    elif args.mode == "transcribe":
        import json
        codebook = np.load(args.codebook)
        if codebook.shape[1] != chunk_len:
            raise ValueError(f"Размер чанка в словаре ({codebook.shape[1]}) не совпадает с --chunk/--sr ({chunk_len})")
        with open(args.labels, "r", encoding="utf-8") as f:
            label_map = json.load(f)
        src_files = resolve_inputs(args.input, args.exclude)
        chunks, gains, pitches = extract_chunks_from_sources(src_files, args.sr, chunk_len, args.gate, base_f0, args.max_sec)
        dists = cdist(spectral_features(chunks), spectral_features(codebook), metric="sqeuclidean")
        codes = np.argmin(dists, axis=1).astype(int)
        raw_tokens = []
        n_frames = len(codes)
        for idx_t in range(n_frames):
            c = int(codes[idx_t])
            g = int(gains[idx_t])
            if g == 0:
                tok = " "
            elif g <= 3:
                # Короткая смычка (закрытие рта/языка перед взрывным согласным)
                tok = "-"
            else:
                entry = label_map.get(str(c), {})
                if isinstance(entry, dict):
                    tok = entry.get("label", f"[{c}]") or f"[{c}]"
                    # Контекст по громкости в окне +-3 кадра (60 мс): ямка громкости между гласными (например, Р -> В)
                    left_g = int(np.max(gains[max(0, idx_t - 3):idx_t])) if idx_t > 0 else 0
                    right_g = int(np.max(gains[idx_t + 1:min(n_frames, idx_t + 4)])) if idx_t + 1 < n_frames else 0
                    if "if_dip" in entry and entry["if_dip"] and left_g >= 11 and right_g >= 12 and g <= max(left_g, right_g) - 1:
                        tok = entry["if_dip"]
                    if "if_quiet" in entry and entry["if_quiet"] and g <= int(entry.get("quiet_max_gain", 4)):
                        tok = entry["if_quiet"]
                    p_val = int(pitches[idx_t])
                    f0_val = 0.0 if p_val == 0 else F0_MIN * ((F0_MAX / F0_MIN) ** ((p_val - 1) / (PITCH_LEVELS - 2)))
                    if "if_high_f0" in entry and entry["if_high_f0"] and f0_val >= float(entry.get("high_f0_hz", 210.0)):
                        tok = entry["if_high_f0"]
                else:
                    tok = str(entry) if entry else f"[{c}]"
            raw_tokens.append(tok)

        # Схлопываем повторы и игнорируем короткие смычки (1-2 кадра тишины = 20-40 мс) внутри слов
        collapsed = []
        i_tok = 0
        while i_tok < len(raw_tokens):
            if raw_tokens[i_tok] == " ":
                j_tok = i_tok
                while j_tok < len(raw_tokens) and raw_tokens[j_tok] == " ":
                    j_tok += 1
                # Реальный пробел между словами — от 2 кадров тишины (>= 40 мс)
                if (j_tok - i_tok) >= 2 and collapsed and collapsed[-1] != " ":
                    if collapsed[-1] == "-":
                        collapsed.pop()
                    collapsed.append(" ")
                i_tok = j_tok
            elif raw_tokens[i_tok] in "аеёиоуыэюя" and int(gains[i_tok]) <= 6 and (i_tok + 1 == len(raw_tokens) or raw_tokens[i_tok + 1] not in "аеёиоуыэюя") and collapsed and collapsed[-1] in "аеёиоуыэюя":
                # Отбрасываем 1-кадровый переходный призвук гласной на спаде громкости перед паузой/согласной
                i_tok += 1
            else:
                tok = raw_tokens[i_tok]
                if not collapsed or collapsed[-1] != tok:
                    collapsed.append(tok)
                i_tok += 1
        text_out = "".join(collapsed).strip()
        # Орфографическая сборка гласных после мягких согласных ('э -> е, 'а -> я, 'у -> ю, 'о -> ё)
        for soft_pair, letter in (("'э", "е"), ("'а", "я"), ("'у", "ю"), ("'о", "ё")):
            text_out = text_out.replace(soft_pair, letter)
        print(f"[TRANSCRIBE] Сжатая последовательность: {text_out}", flush=True)
        print(f"[TRANSCRIBE] Почасово (сырые токены): {'|'.join(raw_tokens[:80])}{'...' if len(raw_tokens) > 80 else ''}", flush=True)
        if args.output:
            os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(text_out + "\n")

    elif args.mode == "decode":
        codebook = np.load(args.codebook)
        packed = np.fromfile(args.input[0], dtype=np.uint16)
        codes = packed & 0xFF
        gains = (packed // 256) & 0x0F
        pitches = (packed // 4096) & 0x0F
        out_chunks = [decode_chunk(codebook[int(c)], int(g), int(p), args.sr, chunk_len, base_f0, use_meta) for c, g, p in zip(codes, gains, pitches)]
        fade = min(int(chunk_len * 0.22), chunk_len // 2)
        if fade > 2 and len(out_chunks) > 1:
            t = np.linspace(0.0, np.pi * 0.5, fade, dtype=np.float32)
            ramp_up = np.sin(t) ** 2
            ramp_dn = np.cos(t) ** 2
            total_len = chunk_len + (len(out_chunks) - 1) * (chunk_len - fade)
            reconstructed = np.zeros(total_len, dtype=np.float32)
            pos = 0
            for k, ch in enumerate(out_chunks):
                seg = ch.copy()
                if k > 0:
                    seg[:fade] *= ramp_up
                if k < len(out_chunks) - 1:
                    seg[-fade:] *= ramp_dn
                reconstructed[pos : pos + chunk_len] += seg
                pos += (chunk_len - fade)
            reconstructed = resample(reconstructed, len(out_chunks) * chunk_len).astype(np.float32)
        else:
            reconstructed = np.concatenate(out_chunks)
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        sf.write(args.output, reconstructed, args.sr)
        print(f"[DECODE] Восстановлено {len(packed)} чанков -> {args.output} за {time.time()-t0:.2f} с", flush=True)


    elif args.mode == "auto-label":
        import json as _json
        import re as _re
        from collections import Counter, defaultdict
        if not os.path.isfile(args.codebook):
            raise FileNotFoundError(f"Не найден словарь эталонов: {args.codebook}")
        cb = np.load(args.codebook)
        cb_feats = spectral_features(cb)
        lmap = {}
        if os.path.isfile(args.labels):
            with open(args.labels, "r", encoding="utf-8") as lf:
                lmap = _json.load(lf)
        src_files = resolve_inputs(args.input, args.exclude)
        if not src_files:
            raise FileNotFoundError("Не найдены входные файлы для auto-label!")

        # Загружаем модель Whisper (если --text не задан вручную)
        whisper_model = None
        if not args.text.strip():
            cfg_p = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json"))
            w_dir = ""
            if os.path.isfile(cfg_p):
                try:
                    with open(cfg_p, "r", encoding="utf-8") as cf:
                        w_dir = _json.load(cf).get("paths", {}).get("whisper_dir", "")
                except Exception:
                    pass
            from faster_whisper import WhisperModel
            whisper_model = WhisperModel(w_dir if (w_dir and os.path.isdir(w_dir)) else "large-v3-turbo", device="auto", compute_type="int8")

        vowels_ru = set("аеёиоуыэюя")
        sibilants_ru = set("сзцшщжч")
        votes = defaultdict(Counter)

        def _text_to_phones(txt: str) -> list:
            t = _re.sub(r"[^а-яА-ЯёЁ]", "", txt).lower()
            t = t.replace("е", "э").replace("ё", "о").replace("я", "а").replace("ю", "у").replace("й", "и").replace("ь", "").replace("ъ", "")
            out_p = []
            for ch in t:
                if not out_p or out_p[-1] != ch:
                    out_p.append(ch)
            return out_p

        for fpath in src_files:
            audio = load_audio_mono(fpath, args.sr)
            if args.max_sec > 0:
                audio = audio[:int(args.max_sec * args.sr)]
            segments_list = []
            if args.text.strip():
                segments_list.append((0.0, len(audio) / args.sr, args.text.strip()))
            else:
                segs, _ = whisper_model.transcribe(audio, language="ru", vad_filter=True)
                for s in segs:
                    if args.max_sec > 0 and s.start >= args.max_sec:
                        break
                    segments_list.append((float(s.start), float(min(s.end, len(audio) / args.sr)), s.text.strip()))

            for s_t0, s_t1, s_txt in segments_list:
                phones = _text_to_phones(s_txt)
                if len(phones) < 2:
                    continue
                i0, i1 = max(0, int(s_t0 * args.sr)), min(len(audio), int(s_t1 * args.sr))
                seg_a = audio[i0:i1]
                n_c = len(seg_a) // chunk_len
                if n_c < len(phones):
                    continue
                ch_list, g_list = [], []
                for k in range(n_c):
                    c, g, _ = process_chunk(seg_a[k * chunk_len:(k + 1) * chunk_len], args.sr, chunk_len, args.gate, base_f0)
                    if g > 0:
                        ch_list.append(c)
                        g_list.append(g)
                if len(ch_list) < len(phones):
                    continue
                cids = np.argmin(cdist(spectral_features(np.array(ch_list, dtype=np.float32)), cb_feats, metric="sqeuclidean"), axis=1)
                # Монотонное DP-выравнивание M кадров по N фонемам с учётом акустического типа кластера
                M, N = len(cids), len(phones)
                dp_m = [[-1e9 for _ in range(N + 1)] for _ in range(M + 1)]
                pr_m = [[0 for _ in range(N + 1)] for _ in range(M + 1)]
                dp_m.pop(0)
                row0 = [-1e9 for _ in range(N + 1)]
                row0.pop(0)
                row0.insert(0, 0.0)
                dp_m.insert(0, row0)
                for mi in range(1, M + 1):
                    cid_m = int(cids[mi - 1])
                    ent_m = lmap.get(str(cid_m), {})
                    voic_m = float(ent_m.get("voicing", 0.5)) if isinstance(ent_m, dict) else 0.5
                    cur_lbl = ent_m.get("label", "") if isinstance(ent_m, dict) else ""
                    prev_row = dp_m.__getitem__(mi - 1)
                    cur_row = dp_m.__getitem__(mi)
                    cur_pr = pr_m.__getitem__(mi)
                    for ni in range(1, min(mi, N) + 1):
                        ph = phones[ni - 1]
                        ac_sc = 0.0
                        if ph in vowels_ru:
                            ac_sc = 1.0 if voic_m >= 0.55 else -0.8
                        elif ph in sibilants_ru:
                            ac_sc = 1.0 if voic_m <= 0.45 else -0.6
                        else:
                            ac_sc = 0.4 if voic_m <= 0.65 else -0.2
                        if cur_lbl and cur_lbl.rstrip("'") == ph:
                            ac_sc += 0.8
                        s_stay = prev_row.__getitem__(ni) + ac_sc * 0.7
                        s_step = prev_row.__getitem__(ni - 1) + ac_sc
                        if s_step >= s_stay:
                            cur_row.__setitem__(ni, s_step)
                            cur_pr.__setitem__(ni, ni - 1)
                        else:
                            cur_row.__setitem__(ni, s_stay)
                            cur_pr.__setitem__(ni, ni)
                if dp_m.__getitem__(M).__getitem__(N) > -1e8:
                    cur_n = N
                    for mi in range(M, 0, -1):
                        cid_m = int(cids[mi - 1])
                        g_w = max(1, int(g_list[mi - 1]) // 4)
                        votes.__getitem__(cid_m).__setitem__(phones[cur_n - 1], votes.__getitem__(cid_m).__getitem__(phones[cur_n - 1]) + g_w)
                        cur_n = pr_m.__getitem__(mi).__getitem__(cur_n)

        updated_cnt = 0
        for cid, cntr in sorted(votes.items()):
            top_lbl, top_v = cntr.most_common(1).pop()
            tot_v = sum(cntr.values())
            if top_v >= 4 and (top_v / max(1, tot_v)) >= 0.38:
                key_s = str(cid)
                if key_s not in lmap or not isinstance(lmap[key_s], dict):
                    lmap[key_s] = {"label": top_lbl}
                old_l = lmap[key_s].get("label", "")
                if old_l != top_lbl:
                    lmap[key_s]["label"] = top_lbl
                    updated_cnt += 1

        out_lbl_path = args.output if args.output else args.labels
        os.makedirs(os.path.dirname(os.path.abspath(out_lbl_path)), exist_ok=True)
        with open(out_lbl_path, "w", encoding="utf-8") as out_f:
            _json.dump(lmap, out_f, ensure_ascii=False, indent=2)
        print(f"[AUTO-LABEL] Обработано файлов: {len(src_files)}, кластеров с голосами: {len(votes)}, обновлено меток: {updated_cnt} -> {out_lbl_path}", flush=True)

    elif args.mode == "rich-text":
        import re
        import json as _json
        # Подключаем эталоны тембров и голоса/фона из относительного пути конфига (без хардкода)
        _etalon_items = []
        _et_dir = vq_paths["etalons"] if os.path.isdir(vq_paths["etalons"]) else ""
        if _et_dir:
            for _reg in ("tembr", "speech"):
                _rdir = os.path.join(_et_dir, _reg)
                if os.path.isdir(_rdir):
                    for _fp in glob.glob(os.path.join(_rdir, "*.json")):
                        try:
                            with open(_fp, "r", encoding="utf-8") as _ef:
                                _ed = _json.load(_ef)
                            _mn = np.array(_ed["min"], dtype=np.float32)
                            _mx = np.array(_ed["max"], dtype=np.float32)
                            if _mn.shape == (100, 3) and _mx.shape == (100, 3):
                                _nm = os.path.splitext(os.path.basename(_fp))[0]
                                if _nm.lower() not in ("none", "null"):
                                    _etalon_items.append({"name": _nm, "region": _reg, "min": _mn, "max": _mx})
                        except Exception:
                            pass

        _hear_dir = vq_paths["hear"]
        _rgb_260 = None
        if _etalon_items and os.path.isdir(_hear_dir):
            try:
                import sys as _sys
                if _hear_dir not in _sys.path:
                    _sys.path.insert(0, _hear_dir)
                from spectrogram_calculator import SpectrogramCalculator as _SpecCalc
                from spectrumrgb import MultiChannelTransformer as _MCT, get_default_points as _gdp, enhance_mid_frequencies as _emf
                _calc = _SpecCalc(target_fps=200.0)
                _calc.samples = load_audio_mono(args.input[0], 16000)
                _calc.sr = 16000
                _s_data, _i200, _i300, _i3400, _ = _calc.compute_spectrogram()
                _s_data = _s_data.astype(np.float32, copy=False)
                _tr = _MCT(target_rows=650, target_fps=260.0)
                _fc, _fw = _tr.build_frequency_axes(16000, _s_data, _i200, _i300, _i3400)
                _pr, _pg, _pb = _gdp()
                _wr, _wg, _wb = _tr.build_weights(_fc, _fw, _pr, _pg, _pb)
                _dur_full = len(_calc.samples) / 16000.0
                _tf260 = max(1, int(_dur_full * 260.0))
                _to = np.linspace(0, _dur_full, _s_data.shape[1], dtype=np.float32)
                _tt = np.linspace(0, _dur_full, _tf260, dtype=np.float32)
                _si = np.array([np.interp(_tt, _to, _s_data[f, :]) for f in range(_s_data.shape[0])], dtype=np.float32)
                _rr = np.clip(_wr @ _si, 0, 255).astype(np.uint8)
                _gg = np.clip(_wg @ _si, 0, 255).astype(np.uint8)
                _bb = np.clip(_wb @ _si, 0, 255).astype(np.uint8)
                _rr, _gg, _bb = _emf(_rr, _gg, _bb)
                _rgb_260 = np.stack([_rr, _gg, _bb], axis=-1)
            except Exception:
                _rgb_260 = None

        _VOICE_ETALON_MARKERS = (
            "голос", "речь", "рассказ", "передача", "диктор", "закадр",
            "вокал", "рэп", "дуэт", "жен", "муж", "девоч", "девуш",
            "детск", "female", "male", "кавай", "м рэп", "мж дуэт",
        )

        def _match_etalons_span(t0_s: float, t1_s: float, is_music: bool = False) -> str:
            if _rgb_260 is None or not _etalon_items:
                return ""
            f0 = max(0, int(t0_s * 260.0))
            f1 = min(_rgb_260.shape[1], max(f0 + 1, int(t1_s * 260.0)))
            sl = _rgb_260[:, f0:f1, :]
            if sl.shape[1] == 0:
                return ""
            mn_t = sl.min(axis=1)
            mx_t = sl.max(axis=1)
            out_parts = []
            for reg, r0, r1, label_ru in (("tembr", 0, 300, "тембр"), ("speech", 520, 650, "тип")):
                nr = r1 - r0
                oi = np.linspace(0, nr - 1, nr)
                ni = np.linspace(0, nr - 1, 100)
                mn_r = np.column_stack([np.interp(ni, oi, mn_t[r0:r1, c]) for c in range(3)])
                mx_r = np.column_stack([np.interp(ni, oi, mx_t[r0:r1, c]) for c in range(3)])
                best = []
                for et in _etalon_items:
                    if et["region"] != reg:
                        continue
                    if is_music:
                        nm_low = et["name"].lower()
                        if any(mk in nm_low for mk in _VOICE_ETALON_MARKERS):
                            continue
                    rmse = float(np.sqrt(np.mean(((mn_r - et["min"]) ** 2 + (mx_r - et["max"]) ** 2) * 0.5)))
                    sim_pct = int(round(max(0.0, (1.0 - rmse / 85.0)) * 100.0))
                    if sim_pct >= 68:
                        best.append((-sim_pct, f"{et['name']} ({sim_pct}%)"))
                best.sort(key=lambda x: x[0])
                if best:
                    names_top = "/".join(x[1] for x in best[:2])
                    out_parts.append(f"{label_ru}={names_top}")
            return (", " + ", ".join(out_parts)) if out_parts else ""
        src_path = args.input[0]
        audio = load_audio_mono(src_path, args.sr)
        s_idx = max(0, int(round(args.start * args.sr)))
        e_idx = len(audio) if args.end <= 0 else min(len(audio), int(round(args.end * args.sr)))
        seg = audio[s_idx:e_idx]
        n_frames = len(seg) // chunk_len
        if n_frames == 0:
            raise ValueError("Указанный отрезок слишком короткий!")

        gains = np.zeros(n_frames, dtype=np.int32)
        raw_rms = np.zeros(n_frames, dtype=np.float32)
        f0s = np.zeros(n_frames, dtype=np.float32)
        sharpness = np.zeros(n_frames, dtype=np.float32)
        rgb_bands = np.zeros((n_frames, 3), dtype=np.float32)  # R=Бас (60..300), G=Середина (300..2500), B=Верх (2500..8000)
        proc_chunks = np.zeros((n_frames, chunk_len), dtype=np.float32)
        freqs = np.fft.rfftfreq(chunk_len, d=1.0 / args.sr)
        win = np.hanning(chunk_len)
        m_r = (freqs >= 60.0) & (freqs < 300.0)
        m_g = (freqs >= 300.0) & (freqs < 2500.0)
        m_b = (freqs >= 2500.0) & (freqs <= 8000.0)
        for i in range(n_frames):
            raw = seg[i * chunk_len : (i + 1) * chunk_len]
            raw_rms[i] = float(np.sqrt(np.mean(raw ** 2)))
            c, g, p = process_chunk(raw, args.sr, chunk_len, args.gate, base_f0)
            proc_chunks[i] = c
            gains[i] = g
            if p > 0:
                f0s[i] = F0_MIN * ((F0_MAX / F0_MIN) ** ((p - 1) / (PITCH_LEVELS - 2)))
            if g > 0:
                spec = np.abs(np.fft.rfft(raw * win)) ** 2
                tot_e = float(np.sum(spec)) + 1e-12
                sharpness[i] = float(np.sum(freqs * np.sqrt(spec)) / (np.sum(np.sqrt(spec)) + 1e-8))
                rgb_bands[i, 0] = float(np.sum(spec[m_r]) / tot_e)
                rgb_bands[i, 1] = float(np.sum(spec[m_g]) / tot_e)
                rgb_bands[i, 2] = float(np.sum(spec[m_b]) / tot_e)

        def hz_to_note(hz: float) -> str:
            if hz <= 0:
                return "-"
            names = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
            midi = int(round(69 + 12 * np.log2(hz / 440.0)))
            return f"{names[midi % 12]}{(midi // 12) - 1}"

        nz_all = gains[gains > 0]
        p20 = int(np.percentile(nz_all, 20)) if len(nz_all) else 0
        p85 = int(np.percentile(nz_all, 85)) if len(nz_all) else 0
        has_music_bed = (p20 >= 3 and len(nz_all) > 25)

        def _build_islands(mod_thr: int, span_thr: int):
            sp_mask = np.zeros(n_frames, dtype=bool)
            for k in range(n_frames):
                if gains[k] == 0:
                    continue
                if not has_music_bed or mod_thr <= 0:
                    sp_mask[k] = True
                else:
                    w0, w1 = max(0, k - 6), min(n_frames, k + 7)
                    loc_g = gains[w0:w1]
                    loc_mod = int(np.max(loc_g) - np.min(loc_g))
                    sp_mask[k] = (loc_mod >= mod_thr) or (gains[k] >= p85 + 2)
            raw_isl, idx_i = [], 0
            while idx_i < n_frames:
                if not sp_mask[idx_i]:
                    idx_j = idx_i
                    while idx_j < n_frames and not sp_mask[idx_j]:
                        idx_j += 1
                    k_bg = "bg" if np.max(gains[idx_i:idx_j]) > 0 else "pause"
                    raw_isl.append((k_bg, idx_i, idx_j))
                    idx_i = idx_j
                else:
                    idx_j, z_run = idx_i, 0
                    while idx_j < n_frames:
                        if not sp_mask[idx_j]:
                            z_run += 1
                            if z_run >= 4:
                                idx_j -= (z_run - 1)
                                break
                        else:
                            z_run = 0
                        idx_j += 1
                    s_nz = gains[idx_i:idx_j][gains[idx_i:idx_j] > 0]
                    g_sp = int(np.max(s_nz) - np.min(s_nz)) if len(s_nz) else 0
                    if has_music_bed and span_thr > 0 and ((idx_j - idx_i) < 8 or g_sp <= span_thr):
                        raw_isl.append(("bg", idx_i, idx_j))
                    else:
                        # Запрещаем речевые островки длиннее 10 секунд (500 кадров): режем по самой тихой/ровной впадине
                        cur_s = idx_i
                        while (idx_j - cur_s) > 500:
                            w_lo, w_hi = cur_s + 200, min(idx_j - 100, cur_s + 500)
                            if w_hi <= w_lo:
                                cut = cur_s + 500
                            else:
                                sub_g = gains[w_lo:w_hi]
                                cut = w_lo + int(np.argmin(sub_g))
                            raw_isl.append(("speech", cur_s, cut))
                            cur_s = cut
                        if idx_j > cur_s:
                            raw_isl.append(("speech", cur_s, idx_j))
                    idx_i = idx_j
            merged = []
            for kd, aa, bb in raw_isl:
                if merged:
                    lk, la, _ = merged.pop()
                    if lk == "bg" and kd == "bg":
                        merged.append(("bg", la, bb))
                    else:
                        merged.append((lk, la, _))
                        merged.append((kd, aa, bb))
                else:
                    merged.append((kd, aa, bb))
            return merged
        is_speech_frame = np.zeros(n_frames, dtype=bool)
        for k in range(n_frames):
            if gains[k] == 0:
                continue
            if not has_music_bed:
                is_speech_frame[k] = True
            else:
                w0, w1 = max(0, k - 6), min(n_frames, k + 7)
                loc_g = gains[w0:w1]
                loc_mod = int(np.max(loc_g) - np.min(loc_g))
                is_speech_frame[k] = (loc_mod >= 4) or (gains[k] >= p85 + 2)

        # Выделяем все сегменты (паузы/музыку и речевые островки) без пропусков от начала до конца отрезка
        raw_islands = []
        i = 0
        while i < n_frames:
            if not is_speech_frame[i]:
                j = i
                while j < n_frames and not is_speech_frame[j]:
                    j += 1
                kind_bg = "bg" if np.max(gains[i:j]) > 0 else "pause"
                raw_islands.append((kind_bg, i, j))
                i = j
            else:
                j = i
                zero_run = 0
                while j < n_frames:
                    if not is_speech_frame[j]:
                        zero_run += 1
                        if zero_run >= 4:
                            j -= (zero_run - 1)
                            break
                    else:
                        zero_run = 0
                    j += 1
                seg_nz_g = gains[i:j][gains[i:j] > 0]
                g_span = int(np.max(seg_nz_g) - np.min(seg_nz_g)) if len(seg_nz_g) else 0
                if has_music_bed and ((j - i) < 8 or g_span <= 2):
                    raw_islands.append(("bg", i, j))
                else:
                    raw_islands.append(("speech", i, j))
                i = j

        islands = _build_islands(4, 2)

        frame_phones = [""] * n_frames
        has_vq_phones = False
        if os.path.isfile(args.codebook) and os.path.isfile(args.labels):
            try:
                _cb_rt = np.load(args.codebook)
                with open(args.labels, "r", encoding="utf-8") as _lf:
                    _lmap_rt = _json.load(_lf)
                if _cb_rt.shape[1] == chunk_len:
                    _c_rt = np.argmin(cdist(spectral_features(proc_chunks), spectral_features(_cb_rt), metric="sqeuclidean"), axis=1)
                    for _fi in range(n_frames):
                        if gains[_fi] > 0:
                            _ent = _lmap_rt.get(str(int(_c_rt[_fi])), {})
                            _lbl = _ent.get("label", "") if isinstance(_ent, dict) else str(_ent)
                            _lbl = re.sub(r"[^а-яА-ЯёЁa-zA-Z]", "", _lbl).lower()
                            if _lbl:
                                frame_phones[_fi] = _lbl
                    has_vq_phones = any(frame_phones)
            except Exception:
                has_vq_phones = False

        def _phonetic_match_pct(exp_text: str, obs_phones: str, n_chunks: int = 0, strict_for_align: bool = False) -> int:
            tr = str.maketrans({"е": "э", "ё": "о", "я": "а", "ю": "у", "й": "и", "ь": "", "ъ": ""})
            grp = {"б": "п", "в": "ф", "г": "к", "д": "т", "ж": "ш", "з": "с", "щ": "ш", "ы": "и"}
            def _norm(s):
                s = re.sub(r"[^а-яА-ЯёЁa-zA-Z]", "", s).lower().translate(tr)
                r = []
                for c in s:
                    c = grp.get(c, c)
                    if not r or r[-1] != c:
                        r.append(c)
                return r
            eg, og = _norm(exp_text), _norm(obs_phones)
            if not eg:
                return 100
            if not og:
                return 0
            dp = np.zeros(len(og) + 1, dtype=int)
            for c1 in eg:
                prev = 0
                for j, c2 in enumerate(og, 1):
                    tmp = int(dp[j])
                    dp[j] = (prev + 1) if c1 == c2 else max(int(dp[j]), int(dp[j - 1]))
                    prev = tmp
            matches = int(dp[-1])
            if strict_for_align:
                sym_score = (2.0 * matches) / (len(eg) + len(og))
                chunk_scale = min(1.0, n_chunks / max(1.0, len(eg) * 2.2)) if n_chunks > 0 else 1.0
                return int(round(100.0 * sym_score * chunk_scale))
            return int(round(100.0 * matches / max(1, len(eg))))

        words = [w for w in args.text.strip().split() if w]

        def _eval_island_split(islands):
            speech_islands = [(a, b) for kind, a, b in islands if kind == "speech"]
            island_obs_phones = ["".join(frame_phones[a:b]) for a, b in speech_islands]

            # Группируем слова по знакам препинания (паузы речи совпадают с запятыми, точками, вопросами)
            word_bins = [[] for _ in speech_islands]
            if words and speech_islands:
                clauses = []
                cur_c = []
                for w in words:
                    cur_c.append(w)
                    if w[-1] in ",.!?;:":
                        clauses.append(cur_c)
                        cur_c = []
                if cur_c:
                    clauses.append(cur_c)
                # Если Whisper не расставил знаки препинания (живая речь сплошным потоком), распределяем по словам
                if len(clauses) < len(speech_islands):
                    clauses = [[w] for w in words]

                vowels_set = set("аеёиоуыэюяАЕЁИОУЫЭЮЯaeiouyAEIOUY")
                durs = np.array([max(1.0, 0.4 * (b - a) + 0.6 * int(np.sum(gains[a:b] >= 8))) for a, b in speech_islands], dtype=np.float64)
                c_weights = []
                for cl in clauses:
                    w_sum = 0.0
                    for w in cl:
                        clean_w = re.sub(r"[^а-яА-ЯёЁa-zA-Z0-9]", "", w)
                        n_vow = sum(1 for ch in clean_w if ch in vowels_set)
                        w_sum += max(1.0, 0.35 * len(clean_w) + 1.2 * n_vow)
                    c_weights.append(w_sum)
                c_weights = np.array(c_weights, dtype=np.float64)
                cum_d = np.cumsum(durs) / np.sum(durs)
                cum_w = np.cumsum(c_weights) / np.sum(c_weights)
                if has_vq_phones and len(clauses) >= len(speech_islands):
                    K, M = len(speech_islands), len(clauses)
                    dp_al = np.full((K + 1, M + 1), -1e9, dtype=np.float64)
                    par_al = np.zeros((K + 1, M + 1), dtype=np.int32)
                    dp_al[0, 0] = 0.0
                    for ki in range(1, K + 1):
                        obs_p = island_obs_phones[ki - 1]
                        exp_share = durs[ki - 1] / np.sum(durs)
                        for mi in range(ki, M - (K - ki) + 1):
                            for prev_m in range(ki - 1, mi):
                                if dp_al[ki - 1, prev_m] <= -1e8:
                                    continue
                                cand = [w for cl in clauses[prev_m:mi] for w in cl]
                                ph_sc = _phonetic_match_pct(" ".join(cand), obs_p) / 100.0
                                w_share = float(np.sum(c_weights[prev_m:mi])) / np.sum(c_weights)
                                sc = dp_al[ki - 1, prev_m] + ph_sc * 2.0 - abs(w_share - exp_share) * 1.2
                                if sc > dp_al[ki, mi]:
                                    dp_al[ki, mi] = sc
                                    par_al[ki, mi] = prev_m
                    if dp_al[K, M] > -1e8:
                        cur_m = M
                        for ki in range(K, 0, -1):
                            pm = int(par_al[ki, cur_m])
                            word_bins[ki - 1] = [w for cl in clauses[pm:cur_m] for w in cl]
                            cur_m = pm
                if not any(word_bins):
                    for ci, cl in enumerate(clauses):
                        target_pos = (cum_w[ci] - 0.5 * (c_weights[ci] / np.sum(c_weights)))
                        bi = min(len(speech_islands) - 1, max(0, int(np.searchsorted(cum_d, target_pos))))
                        word_bins[bi].extend(cl)
            pcts = []
            for (aa, bb), wb_i, op in zip(speech_islands, word_bins, island_obs_phones):
                if not wb_i:
                    continue
                raw_p = _phonetic_match_pct(" ".join(wb_i), op, bb - aa, strict_for_align=True)
                max_exp_frames = max(40, len(wb_i) * 45)
                dur_ratio = min(1.0, max_exp_frames / max(1, (bb - aa)))
                pcts.append(int(round(raw_p * dur_ratio)))
            return speech_islands, island_obs_phones, word_bins, (min(pcts) if pcts else 100), (float(np.mean(pcts)) if pcts else 100.0)

        speech_islands, island_obs_phones, word_bins, min_ph, avg_ph = _eval_island_split(islands)
        if has_vq_phones and has_music_bed and words and min_ph < 25:
            best_min, best_avg = min_ph, avg_ph
            best_pack = (islands, speech_islands, island_obs_phones, word_bins)
            for m_t, s_t in ((4, 1), (3, 2), (3, 1)):
                c_isl = _build_islands(m_t, s_t)
                if any((bb - aa) > 500 for kd, aa, bb in c_isl if kd == "speech"):
                    continue
                sp_c, obs_c, wb_c, mn_c, av_c = _eval_island_split(c_isl)
                if (mn_c, av_c) > (best_min, best_avg):
                    best_min, best_avg = mn_c, av_c
                    best_pack = (c_isl, sp_c, obs_c, wb_c)
                if mn_c >= 25:
                    break
            islands, speech_islands, island_obs_phones, word_bins = best_pack

        def stretch_vowels_in_phrase(words_list: list[str], max_vowel_ms: int, rel_pos: float) -> tuple[str, str]:
            phrase_str = " ".join(words_list)
            if max_vowel_ms < 240 or not words_list:
                return phrase_str, ""
            extra = min(6, (max_vowel_ms - 180) // 70)
            if extra <= 0:
                return phrase_str, ""
            vowels = "аеёиоуыэюяАЕЁИОУЫЭЮЯaeiouyAEIOUY"
            stop_particles = {"ли", "бы", "же", "не", "ни", "и", "а", "но", "да", "в", "на", "с", "у", "к", "о", "по", "из", "за", "от", "до", "то", "ну"}
            pref_idx = min(len(words_list) - 1, max(0, int(round(rel_pos * (len(words_list) - 1)))))
            content_indices = [idx for idx, w in enumerate(words_list) if re.sub(r"[^а-яА-ЯёЁa-zA-Z]", "", w).lower() not in stop_particles]
            w_idx = min(content_indices, key=lambda idx: abs(idx - pref_idx)) if content_indices else pref_idx
            target_w = words_list[w_idx]
            pos_list = [idx for idx, ch in enumerate(target_w) if ch in vowels]
            if not pos_list:
                return phrase_str, f"тянется {max_vowel_ms}ms"
            # Тянем гласную в середине/ударной части выбранного слова, а не слепо в конце фразы
            p_idx = pos_list[len(pos_list) // 2]
            stretched_w = target_w[:p_idx + 1] + (target_w[p_idx] * extra) + target_w[p_idx + 1:]
            new_words = words_list[:w_idx] + [stretched_w] + words_list[w_idx + 1:]
            return " ".join(new_words), f"растянуто '{target_w}' ({max_vowel_ms}ms)"

        lines = []

        sp_idx = 0
        for kind, a, b in islands:
            t_a = args.start + a * args.chunk
            t_b = args.start + b * args.chunk
            dur_ms = int(round((b - a) * args.chunk * 1000))
            if kind in ("pause", "bg"):
                if kind == "bg":
                    if dur_ms < 500:
                        continue
                    bg_f0 = f0s[a:b]
                    bg_g = gains[a:b]
                    nz_bg_g = bg_g[bg_g > 0]
                    low_g_thr = max(1, int(np.percentile(nz_bg_g, 20))) if len(nz_bg_g) else 1
                    voiced_pts = [(idx_f, hz_to_note(float(hv))) for idx_f, hv in enumerate(bg_f0) if hv > 0 and bg_g[idx_f] > 1]
                    raw_runs = []
                    if voiced_pts:
                        cur_n, start_f, prev_f, hit_cnt = voiced_pts[0][1], voiced_pts[0][0], voiced_pts[0][0], 1
                        for idx_f, nn in voiced_pts[1:]:
                            gap_len = idx_f - prev_f - 1
                            gap_slice = bg_g[prev_f + 1 : idx_f]
                            has_rest = gap_len >= 4 or (gap_len >= 2 and len(gap_slice) > 0 and int(np.min(gap_slice)) <= low_g_thr)
                            if nn == cur_n and not has_rest and (idx_f - prev_f) <= 3:
                                prev_f = idx_f
                                hit_cnt += 1
                            else:
                                rest_frames = gap_len if has_rest else 0
                                if hit_cnt >= 2:
                                    if raw_runs and raw_runs[-1][0] == cur_n and raw_runs[-1][2] == 0:
                                        raw_runs[-1] = (cur_n, raw_runs[-1][1] + hit_cnt, rest_frames)
                                    else:
                                        raw_runs.append((cur_n, hit_cnt, rest_frames))
                                elif raw_runs and rest_frames > 0:
                                    raw_runs[-1] = (raw_runs[-1][0], raw_runs[-1][1], raw_runs[-1][2] + rest_frames)
                                cur_n, start_f, prev_f, hit_cnt = nn, idx_f, idx_f, 1
                        if hit_cnt >= 2:
                            if raw_runs and raw_runs[-1][0] == cur_n and raw_runs[-1][2] == 0:
                                raw_runs[-1] = (cur_n, raw_runs[-1][1] + hit_cnt, 0)
                            else:
                                raw_runs.append((cur_n, hit_cnt, 0))

                    med_span = float(np.median([cnt for _, cnt, _ in raw_runs])) if raw_runs else 5.0
                    med_span = max(med_span, 3.0)
                    def _rel_note_len(frames: int) -> str:
                        ratio = frames / med_span
                        table = [
                            (8.0, "/1"), (6.0, "/2."), (4.0, "/2"), (3.0, "/4."),
                            (2.0, "/4"), (1.5, "/8."), (1.0, ""), (0.55, "/16"),
                        ]
                        best = min(table, key=lambda x: abs(x[0] - ratio))
                        return best[1]

                    def _join_notes(items):
                        parts = []
                        for idx_n, (n, cnt, rest_f) in enumerate(items):
                            parts.append(f"{n}{_rel_note_len(cnt)}")
                            if idx_n < len(items) - 1:
                                if rest_f > 0:
                                    r_len = _rel_note_len(rest_f) or "/8"
                                    parts.append(f" _{r_len} ")
                                else:
                                    parts.append("-")
                        return "".join(parts)

                    if len(raw_runs) > 28:
                        melody_str = _join_notes(raw_runs[:14]) + "..." + _join_notes(raw_runs[-14:])
                    else:
                        melody_str = _join_notes(raw_runs)
                    nz_bg_rgb = rgb_bands[a:b][gains[a:b] > 0]
                    if len(nz_bg_rgb):
                        br_p = int(round(float(np.mean(nz_bg_rgb[:, 0])) * 100))
                        bg_p = int(round(float(np.mean(nz_bg_rgb[:, 1])) * 100))
                        bb_p = max(0, 100 - br_p - bg_p)
                        bg_rgb_str = f", спектр=Б:{br_p}%/С:{bg_p}%/В:{bb_p}%"
                    else:
                        bg_rgb_str = ""
                    et_bg = _match_etalons_span(t_a, t_b, is_music=True)
                    m_part = f" {melody_str}" if melody_str else ""
                    lines.append(f"  [{t_a:5.2f}-{t_b:5.2f}s] (музыка{m_part}, {dur_ms}ms{bg_rgb_str}{et_bg})")
                else:
                    sil_tag = "SIL" if dur_ms < 80 else f"пауза {dur_ms}ms"
                    lines.append(f"  [{t_a:5.2f}-{t_b:5.2f}s] <{sil_tag}>")
                continue

            seg_g = gains[a:b]
            nz_g = seg_g[seg_g > 0]
            g_start = int(nz_g[0]) if len(nz_g) else 0
            g_peak = int(np.max(nz_g)) if len(nz_g) else 0
            g_end = int(nz_g[-1]) if len(nz_g) else 0
            vol_str = f"{g_start}->{g_peak}->{g_end}" if g_peak > max(g_start, g_end) else f"{g_start}->{g_end}"

            # Максимальная непрерывная протяжённость гласного ядра (gain >= 8 с допуском 1-кадрового вибрато) + позиция во фразе
            max_v_frames = 0
            best_v_end = 0
            cur_v = 0
            dip_allow = 1
            for idx_g, gv in enumerate(seg_g):
                if gv >= 8:
                    cur_v += 1
                    dip_allow = 1
                    if cur_v > max_v_frames:
                        max_v_frames = cur_v
                        best_v_end = idx_g
                elif gv >= 6 and cur_v > 0 and dip_allow > 0:
                    cur_v += 1
                    dip_allow = 0
                    if cur_v > max_v_frames:
                        max_v_frames = cur_v
                        best_v_end = idx_g
                else:
                    cur_v = 0
                    dip_allow = 1
            max_v_ms = int(round(max_v_frames * args.chunk * 1000))
            best_v_center = max(0.0, best_v_end - 0.5 * max_v_frames)
            rel_v_pos = float(best_v_center / max(1, len(seg_g) - 1))

            seg_f0 = f0s[a:b]
            nz_f0 = seg_f0[seg_f0 > 0]
            if len(nz_f0) >= 2:
                f_start, f_end = float(nz_f0[0]), float(nz_f0[-1])
                f_mid = float(np.max(nz_f0))
                if f_end - f_start >= 18:
                    arrow = "↗ (тон вверх)"
                elif f_start - f_end >= 18:
                    arrow = "↘ (тон вниз)"
                elif f_mid - max(f_start, f_end) >= 20:
                    arrow = "↗↘ (волна/акцент)"
                else:
                    arrow = "→ (ровно)"
                st_diff = int(round(12.0 * np.log2(max(f_end, 1.0) / max(f_start, 1.0))))
                st_str = f"{st_diff:+d} пт" if st_diff != 0 else "0 пт"
                # Компактный контур относительной смены тона (сглаженный от октавных скачков, шаги >= 3 пт)
                smooth_f0 = [float(np.median(nz_f0[max(0, k - 2):min(len(nz_f0), k + 3)])) for k in range(len(nz_f0))]
                step_deltas = []
                anchor_hz = smooth_f0[0]
                for cur_hz in smooth_f0[1:]:
                    d_st = int(round(12.0 * np.log2(max(cur_hz, 1.0) / max(anchor_hz, 1.0))))
                    if abs(d_st) >= 3:
                        step_deltas.append(f"{d_st:+d}пт")
                        anchor_hz = cur_hz
                if len(step_deltas) > 6:
                    step_deltas = step_deltas[:5] + ["..."]
                delta_str = f", дельта={' '.join(step_deltas)}" if step_deltas else ""
                pitch_str = f"{st_str}{delta_str}, {f_start:.0f}->{f_end:.0f}Hz {arrow}"
            elif len(nz_f0) == 1:
                pitch_str = f"{nz_f0[0]:.0f}Hz →"
            else:
                pitch_str = "без тона (шум/шёпот)"

            # RGB-баланс частот (как цвета спектрограммы: Б=Бас, С=Середина/голос, В=Верх/шипение)
            nz_rgb = rgb_bands[a:b][seg_g > 0]
            if len(nz_rgb):
                r_pct = int(round(float(np.mean(nz_rgb[:, 0])) * 100))
                g_pct = int(round(float(np.mean(nz_rgb[:, 1])) * 100))
                b_pct = max(0, 100 - r_pct - g_pct)
                rgb_str = f"Б:{r_pct}%/С:{g_pct}%/В:{b_pct}%"
            else:
                rgb_str = "Б:0%/С:0%/В:0%"

            # Характер подачи + детектор стабильных нот и широкополосного шума/ударов
            nz_sh = sharpness[a:b][seg_g > 0]
            mean_sh = float(np.mean(nz_sh)) if len(nz_sh) else 0.0
            unvoiced_ratio = float(np.sum((seg_g > 0) & (seg_f0 == 0))) / max(1, int(np.sum(seg_g > 0)))
            cur_words_list = word_bins[sp_idx] if sp_idx < len(word_bins) else []
            cur_obs_phones = island_obs_phones[sp_idx] if sp_idx < len(island_obs_phones) else ""
            sp_idx += 1
            no_ph = getattr(args, "no_phonetics", False)
            ph_pct = None
            if cur_words_list and has_vq_phones and not no_ph:
                ph_pct = _phonetic_match_pct(" ".join(cur_words_list), cur_obs_phones, b - a)

            tags = []
            if len(nz_f0) >= 10 and dur_ms >= 350 and (ph_pct is None or ph_pct >= 25):
                # Берём верхнюю половину вокализованного ядра (устойчивее к начальному подъёму с музыки)
                core_f0 = nz_f0[nz_f0 >= np.percentile(nz_f0, 35)] if len(nz_f0) >= 12 else nz_f0
                med_f0 = float(np.median(core_f0))
                q25, q75 = float(np.percentile(core_f0, 25)), float(np.percentile(core_f0, 75))
                iqr_st = 12.0 * np.log2(max(q75, 1.0) / max(q25, 1.0))
                voiced_ratio = 1.0 - unvoiced_ratio
                if med_f0 < 165.0:
                    v_label = "муж"
                    dist_st = 12.0 * np.log2(165.0 / max(med_f0, 50.0))
                elif med_f0 <= 260.0:
                    v_label = "жен"
                    dist_st = min(12.0 * np.log2(med_f0 / 165.0), 12.0 * np.log2(260.0 / med_f0))
                else:
                    v_label = "реб"
                    dist_st = 12.0 * np.log2(med_f0 / 260.0)
                conf = min(1.0, dist_st / 3.4)
                conf *= max(0.0, 1.0 - max(0.0, iqr_st - 3.0) / 7.5)
                conf *= min(1.0, len(nz_f0) / 14.0)
                conf *= (0.50 + 0.50 * voiced_ratio)
                conf_pct = int(round(conf * 100))
                if conf_pct >= 70:
                    tags.append(f"{v_label} {conf_pct}% (~{int(round(med_f0))}Hz)")
            if len(nz_f0) >= 7:
                diffs = np.abs(12.0 * np.log2(np.maximum(nz_f0[1:], 1.0) / np.maximum(nz_f0[:-1], 1.0)))
                run_st, max_st = 1, 1
                for df in diffs:
                    if df <= 1.0:
                        run_st += 1
                        max_st = max(max_st, run_st)
                    else:
                        run_st = 1
                if max_st >= 7:
                    med_hz = int(round(float(np.median(nz_f0))))
                    tags.append(f"ровный тон {med_hz}Hz ({max_st * 20}ms)")
            if unvoiced_ratio >= 0.75 and g_peak >= 9:
                tags.append("широкополосный шум/резкий удар")
            active_rms = raw_rms[gains > 0]
            ref_rms = float(np.percentile(active_rms, 90)) if len(active_rms) else 0.1
            isl_rms = float(np.percentile(raw_rms[a:b][seg_g > 0], 85)) if np.any(seg_g > 0) else 0.0
            if isl_rms >= max(0.18, ref_rms * 1.03):
                tags.append("громко/акцент")
            elif isl_rms > 0 and isl_rms <= min(0.035, ref_rms * 0.42):
                tags.append("тихо/шёпот")
            if mean_sh >= 1650:
                tags.append("резко/чётко")
            elif 0 < mean_sh <= 850:
                tags.append("мягко/глубоко")

            if cur_words_list:
                chunk_words, stretch_tag = stretch_vowels_in_phrase(cur_words_list, max_v_ms, rel_v_pos)
                if ph_pct is not None and not getattr(args, "no_phonetics", False):
                    ph_warn = " (низкое!)" if ph_pct < 25 else ""
                    tags.append(f"фонетика={ph_pct}%{ph_warn}")
            else:
                chunk_words, stretch_tag = "<вокализация/неразборчиво>", (f"тянется {max_v_ms}ms" if max_v_ms >= 240 else "")
            if stretch_tag:
                tags.append(stretch_tag)
            et_str = _match_etalons_span(t_a, t_b)
            tag_str = (", " + ", ".join(tags)) if tags else ""
            lines.append(f"  [{t_a:5.2f}-{t_b:5.2f}s] {chunk_words} {{dur={dur_ms}ms, vol={vol_str}, тон={pitch_str}, спектр={rgb_str}{et_str}{tag_str}}}")

        out_txt = "\n".join(lines)
        print(out_txt, flush=True)
        if args.output:
            os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(out_txt + "\n")

if __name__ == "__main__":
    main()