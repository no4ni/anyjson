import argparse
import glob
import os
import re
import time
import cv2
import numpy as np
import torch
import torch.nn.functional as F


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", os.path.basename(s))]


def make_gaussian_1d(ksize, device):
    sigma = 0.3 * ((ksize - 1) * 0.5 - 1) + 0.8
    ax = torch.arange(ksize, dtype=torch.float32, device=device) - (ksize - 1) / 2.0
    g = torch.exp(-(ax ** 2) / (2 * sigma ** 2))
    g = g / g.sum()
    return g.view(1, 1, 1, ksize), g.view(1, 1, ksize, 1)


class FrameMorpherGPU:
    def __init__(self, device=None):
        if device is None or device == "auto":
            self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        else:
            self.device = torch.device(device)
        self._gauss1d_cache = {}
        self._offset_cache = {}

    def _get_gauss1d(self, ksize):
        if ksize not in self._gauss1d_cache:
            self._gauss1d_cache[ksize] = make_gaussian_1d(ksize, self.device)
        return self._gauss1d_cache[ksize]

    def _get_circle_offsets(self, rs):
        if rs not in self._offset_cache:
            k = 2 * rs + 1
            oys, oxs = torch.meshgrid(
                torch.arange(-rs, rs + 1, device=self.device, dtype=torch.float32),
                torch.arange(-rs, rs + 1, device=self.device, dtype=torch.float32),
                indexing="ij",
            )
            d2 = (oxs * oxs + oys * oys).reshape(-1)
            valid = d2 <= (rs * rs)
            idx = torch.nonzero(valid, as_tuple=False).squeeze(1)
            self._offset_cache[rs] = (k, idx, oxs.reshape(-1)[idx], oys.reshape(-1)[idx], d2[idx])
        return self._offset_cache[rs]

    def _median_blur_5x5(self, x):
        pad = F.pad(x, (2, 2, 2, 2), mode="replicate")
        patches = pad.unfold(2, 5, 1).unfold(3, 5, 1).contiguous().view(1, 1, x.shape[2], x.shape[3], 25)
        return patches.median(dim=-1).values

    def _gauss_blur_sep(self, x, ksize):
        if ksize <= 1:
            return x
        kx, ky = self._get_gauss1d(ksize)
        p = ksize // 2
        x = F.conv2d(F.pad(x, (p, p, 0, 0), mode="replicate"), kx)
        x = F.conv2d(F.pad(x, (0, 0, p, p), mode="replicate"), ky)
        return x

    @torch.inference_mode()
    def morph_pair(self, f1_np, f2_np, alphas, radius=None, dist_weight=0.25, dup_penalty=8.0, patch_ksize=5, smooth_ksize=None, freq_blend=False):
        if not alphas:
            return []
        h, w, _ = f1_np.shape
        scale_res = max(1.0, w / 320.0)
        if radius is None:
            radius = max(14, int(round(14 * scale_res)))
        if smooth_ksize is None:
            smooth_ksize = 11

        t1 = torch.from_numpy(f1_np).to(self.device, dtype=torch.float32).permute(2, 0, 1).unsqueeze(0)
        t2 = torch.from_numpy(f2_np).to(self.device, dtype=torch.float32).permute(2, 0, 1).unsqueeze(0)

        if w > 1366:
            work_div = 3
        elif w >= 640:
            work_div = 2
        else:
            work_div = 1
        wh, ww = h // work_div, w // work_div
        w_radius = max(8, radius // work_div)

        if work_div > 1:
            wt1 = F.interpolate(t1, size=(wh, ww), mode="area")
            wt2 = F.interpolate(t2, size=(wh, ww), mode="area")
        else:
            wt1, wt2 = t1, t2

        # Этап 1: Грубый поиск с чанкингом кандидатов (пик VRAM < 40 МБ)
        hs, ws = wh // 2, ww // 2
        rs = max(6, w_radius // 2)

        s1_half = F.avg_pool2d(F.interpolate(wt1, size=(hs, ws), mode="area"), kernel_size=3, stride=1, padding=1)
        s2_half = F.avg_pool2d(F.interpolate(wt2, size=(hs, ws), mode="area"), kernel_size=3, stride=1, padding=1)

        k_win, valid_idx, ox_vec, oy_vec, d2_vec = self._get_circle_offsets(rs)
        unfolded_s2 = F.unfold(F.pad(s2_half, (rs, rs, rs, rs), mode="replicate"), kernel_size=k_win)
        unfolded_s2 = unfolded_s2.view(3, k_win * k_win, hs * ws)[:, valid_idx, :]
        s1_flat = s1_half.view(3, 1, hs * ws)

        n_cand = valid_idx.shape[0]
        chunk_size = 128
        min_cost = torch.full((hs * ws,), 1e12, dtype=torch.float32, device=self.device)
        best_idx = torch.zeros((hs * ws,), dtype=torch.int64, device=self.device)

        for c0 in range(0, n_cand, chunk_size):
            c1 = min(c0 + chunk_size, n_cand)
            diff = s1_flat - unfolded_s2[:, c0:c1, :]
            cost = (diff * diff).sum(dim=0) + (d2_vec[c0:c1, None] * 4.0) * dist_weight
            c_min, c_arg = cost.min(dim=0)
            upd = c_min < min_cost
            min_cost[upd] = c_min[upd]
            best_idx[upd] = c_arg[upd] + c0

        best_dx_s = (ox_vec[best_idx] * 2.0).view(1, 1, hs, ws)
        best_dy_s = (oy_vec[best_idx] * 2.0).view(1, 1, hs, ws)

        base_dx = torch.round(F.interpolate(best_dx_s, size=(wh, ww), mode="bilinear", align_corners=False)[0, 0]).to(torch.int64)
        base_dy = torch.round(F.interpolate(best_dy_s, size=(wh, ww), mode="bilinear", align_corners=False)[0, 0]).to(torch.int64)

        # Подсчёт дубликатов
        gy, gx = torch.meshgrid(
            torch.arange(wh, dtype=torch.int64, device=self.device),
            torch.arange(ww, dtype=torch.int64, device=self.device),
            indexing="ij",
        )
        tx_end = torch.clamp(gx + base_dx, 0, ww - 1)
        ty_end = torch.clamp(gy + base_dy, 0, wh - 1)
        hit_count = torch.bincount((ty_end * ww + tx_end).reshape(-1), minlength=wh * ww).view(wh, ww).to(torch.float32)

        # Этап 2: Попиксельное уточнение +-2 на рабочем разрешении
        pad_p = patch_ksize // 2
        s1 = F.avg_pool2d(wt1, kernel_size=patch_ksize, stride=1, padding=pad_p)[0]
        s2 = F.avg_pool2d(wt2, kernel_size=patch_ksize, stride=1, padding=pad_p)[0]

        best_cost = torch.full((wh, ww), 1e12, dtype=torch.float32, device=self.device)
        best_dx = base_dx.clone()
        best_dy = base_dy.clone()

        for oy in range(-2, 3):
            for ox in range(-2, 3):
                nx = torch.clamp(gx + base_dx + ox, 0, ww - 1)
                ny = torch.clamp(gy + base_dy + oy, 0, wh - 1)
                diff2 = s1 - s2[:, ny, nx]
                d2 = ((nx - gx) ** 2 + (ny - gy) ** 2).to(torch.float32)
                pen = torch.clamp(hit_count[ny, nx] - 1.0, min=0.0) * dup_penalty
                c2 = (diff2 * diff2).sum(dim=0) + d2 * dist_weight + pen
                mask = c2 < best_cost
                best_cost[mask] = c2[mask]
                best_dx[mask] = nx[mask] - gx[mask]
                best_dy[mask] = ny[mask] - gy[mask]

        eff_smooth = max(3, int(round(smooth_ksize * (ww / 320.0))))
        if eff_smooth % 2 == 0:
            eff_smooth += 1

        fdx_w = self._gauss_blur_sep(self._median_blur_5x5(best_dx.to(torch.float32).view(1, 1, wh, ww)), eff_smooth)
        fdy_w = self._gauss_blur_sep(self._median_blur_5x5(best_dy.to(torch.float32).view(1, 1, wh, ww)), eff_smooth)

        if work_div > 1:
            fdx = F.interpolate(fdx_w, size=(h, w), mode="bilinear", align_corners=False)[0, 0] * float(work_div)
            fdy = F.interpolate(fdy_w, size=(h, w), mode="bilinear", align_corners=False)[0, 0] * float(work_div)
        else:
            fdx = fdx_w[0, 0]
            fdy = fdy_w[0, 0]

        # Этап 3: Билинейный перенос в полном разрешении HxW
        fy, fx = torch.meshgrid(
            torch.arange(h, dtype=torch.float32, device=self.device),
            torch.arange(w, dtype=torch.float32, device=self.device),
            indexing="ij",
        )
        norm_x = 2.0 / max(w - 1, 1)
        norm_y = 2.0 / max(h - 1, 1)

        res = []
        for a in alphas:
            m1_x = (fx - a * fdx) * norm_x - 1.0
            m1_y = (fy - a * fdy) * norm_y - 1.0
            grid1 = torch.stack([m1_x, m1_y], dim=-1).unsqueeze(0)

            m2_x = (fx + (1.0 - a) * fdx) * norm_x - 1.0
            m2_y = (fy + (1.0 - a) * fdy) * norm_y - 1.0
            grid2 = torch.stack([m2_x, m2_y], dim=-1).unsqueeze(0)

            w1 = F.grid_sample(t1, grid1, mode="bilinear", padding_mode="border", align_corners=True)
            w2 = F.grid_sample(t2, grid2, mode="bilinear", padding_mode="border", align_corners=True)
            if freq_blend:
                base_w = w1 if a <= 0.5 else w2
                low_b = self._gauss_blur_sep(base_w.permute(1, 0, 2, 3), 15).permute(1, 0, 2, 3)
                low_1 = self._gauss_blur_sep(w1.permute(1, 0, 2, 3), 15).permute(1, 0, 2, 3)
                low_2 = self._gauss_blur_sep(w2.permute(1, 0, 2, 3), 15).permute(1, 0, 2, 3)
                blended = (base_w - low_b) + ((1.0 - a) * low_1 + a * low_2)
            else:
                blended = (1.0 - a) * w1 + a * w2
            out = blended[0].permute(1, 2, 0).clamp(0, 255).to(torch.uint8).cpu().numpy()
            res.append(out)

        return res


def iter_input_frames(input_path):
    if os.path.isdir(input_path):
        exts = ("*.png", "*.jpg", "*.jpeg", "*.bmp", "*.webp")
        files = []
        for ext in exts:
            files.extend(glob.glob(os.path.join(input_path, ext)))
        files.sort(key=natural_key)
        if len(files) < 2:
            raise ValueError(f"В папке {input_path} найдено меньше 2 изображений ({len(files)})")
        for p in files:
            img = cv2.imread(p, cv2.IMREAD_COLOR)
            if img is not None:
                yield img
    elif os.path.isfile(input_path):
        cap = cv2.VideoCapture(input_path)
        if not cap.isOpened():
            raise ValueError(f"Не удалось открыть видео: {input_path}")
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            yield frame
        cap.release()
    else:
        raise FileNotFoundError(f"Путь не найден: {input_path}")


class FrameSink:
    def __init__(self, output_path, fps, width, height, ext=".png"):
        self.is_video = os.path.splitext(output_path)[1].lower() in (".mp4", ".avi", ".mkv", ".mov")
        self.output_path = output_path
        self.ext = ext
        self.idx = 0
        if self.is_video:
            parent = os.path.dirname(os.path.abspath(output_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            self.writer = cv2.VideoWriter(output_path, fourcc, float(fps), (width, height))
        else:
            os.makedirs(output_path, exist_ok=True)
            self.writer = None
    def write(self, frame):
        if self.is_video:
            self.writer.write(frame)
        else:
            fname = os.path.join(self.output_path, f"{self.idx:06d}{self.ext}")
            cv2.imwrite(fname, frame)
        self.idx += 1

    def close(self):
        if self.writer is not None:
            self.writer.release()
def main():
    parser = argparse.ArgumentParser(description="Быстрый морфинг кадров / апскейл FPS (Гибрид V6 GPU)")
    parser.add_argument("-i", "--input", default=None, help="Папка с нумерованными кадрами или видеофайл")
    parser.add_argument("--start", default=None, help="Начальная картинка для парного морфинга")
    parser.add_argument("--end", default=None, help="Конечная картинка для парного морфинга")
    parser.add_argument("--sec", type=float, default=1.0, help="Длительность перехода в секундах для режима --start/--end (по умолчанию 1.0)")
    parser.add_argument("-o", "--output", required=True, help="Выходная папка для кадров или путь к .mp4")
    parser.add_argument("-m", "--mult", type=int, default=4, help="Множитель FPS для видео/папки (например, 4 для 5->20 FPS, по умолчанию 4)")
    parser.add_argument("--fps", type=float, default=20.0, help="Выходной FPS при сохранении в видеофайл (по умолчанию 20)")
    parser.add_argument("-r", "--radius", type=int, default=None, help="Радиус поиска сдвига в пикселях (по умолчанию auto)")
    parser.add_argument("-s", "--smooth", type=int, default=11, help="Размер окна сглаживания поля (по умолчанию 11)")
    parser.add_argument("--dup-penalty", type=float, default=8.0, help="Штраф за дубликаты попаданий (по умолчанию 8.0)")
    parser.add_argument("--device", default="auto", help="Устройство: auto / cuda / cpu")
    args = parser.parse_args()

    morpher = FrameMorpherGPU(device=args.device)

    if args.start is not None or args.end is not None:
        if not (args.start and args.end):
            raise ValueError("Нужно указать оба параметра: --start и --end")
        f1 = cv2.imread(args.start, cv2.IMREAD_COLOR)
        f2 = cv2.imread(args.end, cv2.IMREAD_COLOR)
        if f1 is None:
            raise FileNotFoundError(f"Не удалось прочитать --start: {args.start}")
        if f2 is None:
            raise FileNotFoundError(f"Не удалось прочитать --end: {args.end}")
        if f1.shape != f2.shape:
            f2 = cv2.resize(f2, (f1.shape[1], f1.shape[0]), interpolation=cv2.INTER_AREA)

        h, w, _ = f1.shape
        total_frames = max(2, int(round(args.sec * args.fps)))
        alphas = [k / float(total_frames - 1) for k in range(1, total_frames - 1)]

        t0 = time.perf_counter()
        print(f"Морфинг 2 кадров: {w}x{h} | {args.sec:.2f} с ({total_frames} кадров @ {args.fps} FPS) | устройство: {morpher.device}", flush=True)
        sink = FrameSink(args.output, args.fps, w, h)
        sink.write(f1)
        if alphas:
            interp_frames = morpher.morph_pair(
                f1,
                f2,
                alphas=alphas,
                radius=args.radius,
                dup_penalty=args.dup_penalty,
                smooth_ksize=args.smooth,
            )
            for f in interp_frames:
                sink.write(f)
        sink.write(f2)
        sink.close()
        total_time = time.perf_counter() - t0
        print(f"Готово! Сгенерировано {sink.idx} кадров за {total_time:.2f} с ({sink.idx / max(total_time, 1e-6):.1f} FPS) -> {args.output}", flush=True)
        return

    if args.input is None:
        raise ValueError("Укажите либо -i/--input (папка/видео), либо пару --start и --end")
    if args.mult < 2:
        raise ValueError("--mult должен быть >= 2")

    alphas = [k / float(args.mult) for k in range(1, args.mult)]
    frame_gen = iter_input_frames(args.input)
    prev_frame = next(frame_gen, None)
    if prev_frame is None:
        raise ValueError("Входной источник пуст")

    h, w, _ = prev_frame.shape
    sink = FrameSink(args.output, args.fps, w, h)
    sink.write(prev_frame)

    pairs = 0
    t0 = time.perf_counter()
    print(f"Старт морфинга: {w}x{h} | x{args.mult} FPS | устройство: {morpher.device}", flush=True)

    for curr_frame in frame_gen:
        interp_frames = morpher.morph_pair(
            prev_frame,
            curr_frame,
            alphas=alphas,
            radius=args.radius,
            dup_penalty=args.dup_penalty,
            smooth_ksize=args.smooth,
        )
        for f in interp_frames:
            sink.write(f)
        sink.write(curr_frame)
        prev_frame = curr_frame
        pairs += 1
        if pairs % 10 == 0:
            elapsed = time.perf_counter() - t0
            print(f"  Обработано пар: {pairs} | выходных кадров: {sink.idx} | скорость: {sink.idx / elapsed:.1f} FPS", flush=True)

    sink.close()
    total_time = time.perf_counter() - t0
    print(f"Готово! Пар: {pairs} -> выходных кадров: {sink.idx} за {total_time:.2f} с ({sink.idx / max(total_time, 1e-6):.1f} FPS) -> {args.output}", flush=True)
if __name__ == "__main__":
    main()