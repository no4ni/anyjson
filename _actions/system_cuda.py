"""Компиляция нативных CUDA / C++ расширений PyTorch без ручного subprocess в скриптах."""
import glob
import importlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from _actions import register
from _actions.files import _check_write_path


def _find_vcvars64():
    """Находит vcvars64.bat (или vcvarsall.bat) через vswhere.exe или стандартные пути VS."""
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    vswhere = os.path.join(pf86, "Microsoft Visual Studio", "Installer", "vswhere.exe")
    roots = []
    if os.path.isfile(vswhere):
        try:
            r = subprocess.run(
                [vswhere, "-latest", "-products", "*", "-property", "installationPath"],
                capture_output=True, text=True, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    p = line.strip()
                    if p and os.path.isdir(p):
                        roots.append(p)
        except Exception:
            pass

    for base in (pf, pf86):
        vs_dir = os.path.join(base, "Microsoft Visual Studio")
        if os.path.isdir(vs_dir):
            for pattern in ("*/*/VC/Auxiliary/Build/vcvars64.bat", "*/*/VC/Auxiliary/Build/vcvarsall.bat"):
                for match in sorted(glob.glob(os.path.join(vs_dir, pattern)), reverse=True):
                    return match

    for root in roots:
        for rel in (r"VC\Auxiliary\Build\vcvars64.bat", r"VC\Auxiliary\Build\vcvarsall.bat"):
            cand = os.path.join(root, rel)
            if os.path.isfile(cand):
                return cand
    return None


def _load_msvc_env():
    """Подгружает переменные окружения MSVC (PATH, INCLUDE, LIB) в os.environ."""
    if shutil.which("cl.exe") and os.environ.get("INCLUDE") and os.environ.get("LIB"):
        return True, "cl.exe уже в окружении"
    vcvars = _find_vcvars64()
    if not vcvars:
        return False, "Не найден vcvars64.bat / vcvarsall.bat (Visual Studio Build Tools)"
    arg = " x64" if vcvars.lower().endswith("vcvarsall.bat") else ""
    cmd = f'call "{vcvars}"{arg} >nul && set'
    try:
        r = subprocess.run(
            cmd, shell=True,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except Exception as e:
        return False, f"Ошибка запуска {os.path.basename(vcvars)}: {e}"
    if r.returncode != 0:
        return False, f"{os.path.basename(vcvars)} вернул код {r.returncode}: {(r.stderr or r.stdout)[:400]}"
    applied = 0
    for line in r.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k:
                os.environ[k] = v
                applied += 1
    return True, f"{os.path.basename(vcvars)} ({applied} переменных)"


def _ensure_cuda_path():
    """Проверяет CUDA_HOME / CUDA_PATH и добавляет bin с nvcc.exe в PATH."""
    if shutil.which("nvcc.exe"):
        nvcc = shutil.which("nvcc.exe")
        cuda_root = str(Path(nvcc).resolve().parent.parent)
        os.environ.setdefault("CUDA_HOME", cuda_root)
        os.environ.setdefault("CUDA_PATH", cuda_root)
        return cuda_root
    base = r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA"
    if os.path.isdir(base):
        versions = sorted(os.listdir(base), reverse=True)
        for ver in versions:
            cand = os.path.join(base, ver)
            if os.path.isfile(os.path.join(cand, "bin", "nvcc.exe")):
                os.environ["CUDA_HOME"] = cand
                os.environ["CUDA_PATH"] = cand
                os.environ["PATH"] = os.path.join(cand, "bin") + os.pathsep + os.environ.get("PATH", "")
                return cand
    return None


def _detect_gpu_arch():
    """Через nvcuda.dll определяет (arch_str, gpu_name) видеокарты без хардкода."""
    import ctypes
    try:
        nvcuda = ctypes.WinDLL("nvcuda.dll") if sys.platform == "win32" else ctypes.CDLL("libcuda.so.1")
        if nvcuda.cuInit(0) != 0:
            return "6.1", ""
        dev = ctypes.c_int(0)
        if nvcuda.cuDeviceGet(ctypes.byref(dev), 0) != 0:
            return "6.1", ""
        maj = ctypes.c_int(0)
        mino = ctypes.c_int(0)
        nvcuda.cuDeviceComputeCapability(ctypes.byref(maj), ctypes.byref(mino), dev)
        name_buf = ctypes.create_string_buffer(256)
        nvcuda.cuDeviceGetName(name_buf, 256, dev)
        arch_str = f"{maj.value}.{mino.value}" if maj.value > 0 else "6.1"
        return arch_str, name_buf.value.decode("utf-8", "replace").strip()
    except Exception:
        return "6.1", ""


def _validate_ptx_jit(ptx_bytes):
    """Проверяет загрузку PTX через cuModuleLoadDataEx и возвращает (ok, jit_error_log)."""
    try:
        import ctypes
        nvcuda = ctypes.WinDLL("nvcuda.dll") if sys.platform == "win32" else ctypes.CDLL("libcuda.so.1")
        if nvcuda.cuInit(0) != 0:
            return True, ""
        dev = ctypes.c_int(0)
        if nvcuda.cuDeviceGet(ctypes.byref(dev), 0) != 0:
            return True, ""
        ctx = ctypes.c_void_p()
        created_ctx = False
        nvcuda.cuCtxGetCurrent.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        nvcuda.cuCtxGetCurrent(ctypes.byref(ctx))
        if not ctx.value:
            nvcuda.cuDevicePrimaryCtxRetain.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int]
            nvcuda.cuCtxSetCurrent.argtypes = [ctypes.c_void_p]
            if nvcuda.cuDevicePrimaryCtxRetain(ctypes.byref(ctx), dev) == 0 and ctx.value:
                nvcuda.cuCtxSetCurrent(ctx)
                created_ctx = True
        try:
            err_buf = ctypes.create_string_buffer(4096)
            err_sz = ctypes.c_uint(4096)
            opt_keys = (ctypes.c_int * 2)(6, 5)  # CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES=6, CU_JIT_ERROR_LOG_BUFFER=5
            opt_vals = (ctypes.c_void_p * 2)(
                ctypes.cast(ctypes.byref(err_sz), ctypes.c_void_p),
                ctypes.cast(err_buf, ctypes.c_void_p),
            )
            nvcuda.cuModuleLoadDataEx.argtypes = [
                ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                ctypes.c_uint, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_void_p),
            ]
            nvcuda.cuModuleUnload.argtypes = [ctypes.c_void_p]
            mod = ctypes.c_void_p()
            res = nvcuda.cuModuleLoadDataEx(ctypes.byref(mod), ptx_bytes, 2, opt_keys, opt_vals)
            if res == 0:
                if mod.value:
                    nvcuda.cuModuleUnload(mod)
                return True, ""
            jit_msg = err_buf.value.decode("utf-8", "replace").strip()
            return False, f"код {res}" + (f": {jit_msg}" if jit_msg else "")
        finally:
            if created_ctx:
                nvcuda.cuCtxSetCurrent(None)
                nvcuda.cuDevicePrimaryCtxRelease.argtypes = [ctypes.c_int]
                nvcuda.cuDevicePrimaryCtxRelease(dev)
    except Exception:
        return True, ""


def _compile_nvrtc_ptx(sources, out_ptx, arch="6.1", extra_flags=None):
    """Компилирует .cu в .ptx напрямую через nvrtc64_*.dll без Visual Studio / STL."""
    import ctypes
    cuda_root = _ensure_cuda_path()
    if not cuda_root:
        return False, "Не найден CUDA Toolkit (nvrtc64_*.dll)."
    dlls = sorted(glob.glob(os.path.join(cuda_root, "bin", "nvrtc64_*.dll")))
    dlls = [d for d in dlls if ".alt." not in os.path.basename(d).lower()]
    if not dlls:
        return False, f"В {cuda_root}\\bin не найден nvrtc64_*.dll."

    nvrtc = ctypes.CDLL(dlls[0])
    nvrtc.nvrtcGetErrorString.restype = ctypes.c_char_p
    nvrtc.nvrtcGetErrorString.argtypes = [ctypes.c_int]

    def _chk(res, step):
        if res != 0:
            err = nvrtc.nvrtcGetErrorString(res)
            raise RuntimeError(f"{step}: {err.decode('utf-8', 'replace') if err else res}")

    parts = []
    for s in sources:
        with open(s, "r", encoding="utf-8", errors="replace") as f:
            parts.append(f'// --- {os.path.basename(s)} ---\n' + f.read())
    src_bytes = "\n\n".join(parts).encode("utf-8")
    name_bytes = os.path.basename(sources[0]).encode("utf-8")

    prog = ctypes.c_void_p()
    _chk(nvrtc.nvrtcCreateProgram(ctypes.byref(prog), src_bytes, name_bytes, 0, None, None), "nvrtcCreateProgram")

    try:
        comp_tag = "compute_" + arch.replace(".", "")
        inc_dir = os.path.join(cuda_root, "include")
        opts = [f"--gpu-architecture={comp_tag}", f"-I{inc_dir}"]
        for fl in (extra_flags or []):
            if fl.startswith(("-I", "-D", "--use_fast_math", "--fmad", "-std=", "--gpu-architecture", "-arch")):
                if fl.startswith("-arch=sm_"):
                    opts.append("--gpu-architecture=compute_" + fl.split("sm_", 1)[1])
                else:
                    opts.append(fl)
        c_opts = (ctypes.c_char_p * len(opts))(*[o.encode("utf-8") for o in opts])
        comp_res = nvrtc.nvrtcCompileProgram(prog, len(opts), c_opts)

        log_sz = ctypes.c_size_t()
        nvrtc.nvrtcGetProgramLogSize(prog, ctypes.byref(log_sz))
        comp_log = ""
        if log_sz.value > 1:
            buf = ctypes.create_string_buffer(log_sz.value)
            nvrtc.nvrtcGetProgramLog(prog, buf)
            comp_log = buf.value.decode("utf-8", "replace").strip()

        if comp_res != 0:
            err = nvrtc.nvrtcGetErrorString(comp_res).decode("utf-8", "replace")
            return False, f"NVRTC ошибка ({err}):\n{comp_log[:2500]}"

        ptx_sz = ctypes.c_size_t()
        _chk(nvrtc.nvrtcGetPTXSize(prog, ctypes.byref(ptx_sz)), "nvrtcGetPTXSize")
        ptx_buf = ctypes.create_string_buffer(ptx_sz.value)
        _chk(nvrtc.nvrtcGetPTX(prog, ptx_buf), "nvrtcGetPTX")
        ptx_data = ptx_buf.raw[:max(0, ptx_sz.value - 1)]
        ok_jit, jit_err = _validate_ptx_jit(ptx_data)
        if not ok_jit:
            return False, f"JIT-валидация драйвера не пройдена ({jit_err})" + (f"\nЛог NVRTC: {comp_log[:800]}" if comp_log else "")
        os.makedirs(os.path.dirname(out_ptx), exist_ok=True)
        with open(out_ptx, "wb") as f:
            f.write(ptx_data)
        return True, (os.path.basename(dlls[0]), comp_log)
    finally:
        nvrtc.nvrtcDestroyProgram(ctypes.byref(prog))


@register(["скомпилировать", "собрать_расширение"])
def compile_code(args):
    """Скомпилировать CUDA / C / C++ исходники в .ptx (NVRTC без VS), .pyd (PyTorch), .exe или .dll.

    Режимы:
      1) CUDA PTX без Visual Studio (.ptx): задай «исходники» и «выход» с .ptx (или «формат»: "ptx").
      2) PyTorch-расширение (.pyd): задай «имя» и «исходники».
      3) Автономный бинарник (.exe / .dll): задай «исходники» и «выход».

    Параметры:
      исходники    — путь или список путей к .cu/.c/.cpp (обязательный)
      формат       — "ptx" для компиляции через NVRTC без MSVC/STL
      имя          — имя Python-модуля (.pyd через cpp_extension.load)
      выход        — путь к выходному .ptx, .exe или .dll (без «имя»)
      папка_сборки — каталог для .pyd и кэша сборки
      архитектура  — архитектура CUDA (по умолч. "6.1")
      флаги_cuda   — список флагов nvcc/nvrtc
      флаги_cpp    — список флагов cl/g++ (по умолч. ["/O2"])
      пересобрать  — true: очистить папку_сборки перед компиляцией
    """
    a = args or {}
    raw_src = a.get("исходники") or a.get("файлы") or a.get("sources") or a.get("путь") or ""
    if isinstance(raw_src, str):
        raw_src = [raw_src] if raw_src.strip() else []
    sources = [str(Path(s).resolve()) for s in raw_src if str(s).strip()]
    if not sources:
        return "❌ Укажи 'исходники' (.cu / .c / .cpp файл или список файлов)."
    for s in sources:
        if not os.path.isfile(s):
            return f"❌ Исходник не найден: {s}"

    has_cuda = any(s.lower().endswith((".cu", ".cuh")) for s in sources)
    det_arch, gpu_name = _detect_gpu_arch()
    arch = str(a.get("архитектура") or a.get("arch") or det_arch).strip()
    fmt = str(a.get("формат") or a.get("format") or "").strip().lower()
    out_raw = str(a.get("выход") or a.get("out") or a.get("куда") or "").strip()

    # Режим 1: CUDA PTX через NVRTC (без зависимости от Visual Studio / STL)
    if fmt == "ptx" or a.get("ptx") or out_raw.lower().endswith(".ptx"):
        out_ptx = str(Path(out_raw).resolve()) if out_raw else str(Path(sources[0]).with_suffix(".ptx"))
        ok_w, bad_prefix = _check_write_path(out_ptx)
        if not ok_w:
            return f"❌ Запись в системную папку запрещена: {bad_prefix}"
        t0 = time.time()
        ok_p, info_p = _compile_nvrtc_ptx(
            sources, out_ptx, arch=arch,
            extra_flags=a.get("флаги_cuda") or a.get("extra_cuda_cflags"),
        )
        dt = time.time() - t0
        if not ok_p:
            return f"❌ Ошибка NVRTC ({dt:.2f} с):\n{info_p}"
        dll_name, comp_log = info_p
        sz = os.path.getsize(out_ptx)
        gpu_tag = f" | GPU: {gpu_name}" if gpu_name else ""
        ptx_tag = ""
        msg = (
            f"✅ PTX скомпилирован за {dt:.2f} с: {out_ptx} ({sz} Б)\n"
            f"   Движок: {dll_name} (без Visual Studio) | compute_{arch.replace('.', '')}{ptx_tag}{gpu_tag}\n"
            f"💡 В скрипте: mod = cupy.RawModule(path=r'{out_ptx}'); fn = mod.get_function('имя_ядра')"
        )
        if comp_log:
            msg += f"\n   Лог NVRTC: {comp_log[:600]}"
        return msg
    sm_tag = "sm_" + arch.replace(".", "")
    _win_compat_nvcc = []
    if sys.platform == "win32":
        _win_compat_nvcc = [
            "-std=c++17",
            "-allow-unsupported-compiler",
            "-D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH",
            "-D_ENABLE_EXTENDED_ALIGNED_STORAGE",
            "-Xcompiler", "/std:c++17,/Zc:__cplusplus",
        ]
    _win_compat_cl = ["/O2", "/D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH", "/D_ENABLE_EXTENDED_ALIGNED_STORAGE"] if sys.platform == "win32" else ["-O3"]
    extra_cuda = list(a.get("флаги_cuda") or a.get("extra_cuda_cflags") or ["-O3", "--use_fast_math", *_win_compat_nvcc])
    extra_cpp = list(a.get("флаги_cpp") or a.get("extra_cflags") or _win_compat_cl)

    if sys.platform == "win32":
        ok_vc, vc_info = _load_msvc_env()
        if not ok_vc:
            return f"❌ MSVC не готов: {vc_info}"
    else:
        vc_info = "POSIX toolchain"

    cuda_root = None
    if has_cuda or a.get("имя") or a.get("name"):
        cuda_root = _ensure_cuda_path()
        if has_cuda and not cuda_root:
            return "❌ Не найден nvcc.exe (проверь установку NVIDIA CUDA Toolkit)."

    name = str(a.get("имя") or a.get("name") or "").strip()
    if name:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            return "❌ Некорректное 'имя' модуля (только латиница, цифры и _)."
        build_dir_raw = a.get("папка_сборки") or a.get("build_directory") or a.get("куда") or ""
        build_dir = str(Path(str(build_dir_raw)).resolve()) if build_dir_raw else str(Path(sources[0]).parent / "cuda_build")
        ok_w, bad_prefix = _check_write_path(build_dir)
        if not ok_w:
            return f"❌ Запись в системную папку запрещена: {bad_prefix}"
        if a.get("пересобрать") and os.path.isdir(build_dir):
            shutil.rmtree(build_dir, ignore_errors=True)
        os.makedirs(build_dir, exist_ok=True)
        os.environ["TORCH_CUDA_ARCH_LIST"] = arch

        try:
            cpp_ext = importlib.import_module("torch.utils.cpp_extension")
        except Exception as e:
            return f"❌ Не удалось импортировать torch.utils.cpp_extension: {e}"

        t0 = time.time()
        try:
            mod = cpp_ext.load(
                name=name,
                sources=sources,
                build_directory=build_dir,
                extra_cuda_cflags=extra_cuda,
                extra_cflags=extra_cpp,
                verbose=False,
            )
        except Exception as e:
            return f"❌ Ошибка компиляции {name} ({time.time() - t0:.1f} с):\n{str(e)[-2500:]}"

        dt = time.time() - t0
        mod_file = getattr(mod, "__file__", "") or build_dir
        return (
            f"✅ Модуль '{name}' скомпилирован за {dt:.2f} с\n"
            f"   Файл: {mod_file}\n"
            f"   Сборка: {build_dir}\n"
            f"   Окружение: {vc_info} | CUDA: {cuda_root or 'не требовалась'} | arch={arch}\n"
            f"💡 В скрипте добавь sys.path.insert(0, r'{build_dir}') и делай import {name} без cpp_extension."
        )

    out_raw = str(a.get("выход") or a.get("out") or a.get("куда") or "").strip()
    out_path = str(Path(out_raw).resolve()) if out_raw else str(Path(sources[0]).with_suffix(".exe" if sys.platform == "win32" else ""))
    ok_w, bad_prefix = _check_write_path(out_path)
    if not ok_w:
        return f"❌ Запись в системную папку запрещена: {bad_prefix}"
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    is_dll = out_path.lower().endswith((".dll", ".so"))

    t0 = time.time()
    if has_cuda:
        nvcc = shutil.which("nvcc.exe") or shutil.which("nvcc")
        cuda_flags = extra_cuda if any(f.startswith(("-arch", "--gpu-architecture", "-gencode")) for f in extra_cuda) else [f"-arch={sm_tag}", *extra_cuda]
        cmd = [nvcc, *cuda_flags, *sources, "-o", out_path]
        if is_dll:
            cmd.append("--shared")
        if extra_cpp:
            cmd.extend(["-Xcompiler", ",".join(extra_cpp)])
        work_dir = os.path.dirname(out_path)
    else:
        cl = shutil.which("cl.exe")
        if not cl:
            return "❌ Не найден cl.exe после инициализации MSVC."
        obj_dir = os.path.join(os.path.dirname(out_path), "_obj_build")
        os.makedirs(obj_dir, exist_ok=True)
        cmd = [cl, "/nologo", "/EHsc", "/utf-8", *extra_cpp, f"/Fo{obj_dir}\\", f"/Fe{out_path}", *sources]
        if is_dll:
            cmd.insert(2, "/LD")
        work_dir = obj_dir

    try:
        r = subprocess.run(
            cmd, cwd=work_dir, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except Exception as e:
        return f"❌ Ошибка запуска компилятора: {e}"

    dt = time.time() - t0
    out_log = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    if r.returncode != 0 or not os.path.isfile(out_path):
        return f"❌ Ошибка компиляции (код {r.returncode}, {dt:.1f} с):\n{out_log[:2500]}"

    return (
        f"✅ Скомпилировано за {dt:.2f} с: {out_path} ({os.path.getsize(out_path)} Б)\n"
        f"   Окружение: {vc_info}" + (f" | CUDA: {cuda_root} (arch={arch})" if has_cuda else "")
    )