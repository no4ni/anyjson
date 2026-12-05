"""Защитный wrapper для команды «питон».

Запускается как: python -u _core/_py_guard.py <target.py> [args...]

Ставит sys.addaudithook и блокирует:
  - запись/удаление/переименование/rmtree в системных папках Windows
    (та же модель, что у команд «переписать» и «добавить»);
  - os.system / os.exec / subprocess.Popen — кроме ffmpeg/ffprobe из
    доверенных каталогов; ROCm-пробы (rocm-sdk) отбиваются молча.

Нарушение → чистая строка в stderr, без traceback (агент не должен
видеть, где живёт защита). Защищённые папки: os._exit(3), не ловится.
Запуск процессов: catchable PermissionError/FileNotFoundError (soft).
ROCm-пробы: без stderr, исключение без ⛔.
"""
import json
import os
import re
import sys


_RECURSIVE_BLOCK_RAW = [
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
    r"C:\$Recycle.Bin",
    r"C:\System Volume Information",
    r"C:\Recovery",
    r"C:\Boot",
]

_EXACT_BLOCK_RAW = [
    r"C:\Users",
    r"C:\Users\All Users",
    r"C:\Users\Default",
    r"C:\Users\Public",
]

for _v in ("SystemRoot", "windir", "ProgramFiles",
           "ProgramFiles(x86)", "ProgramData"):
    _p = os.environ.get(_v)
    if _p:
        _RECURSIVE_BLOCK_RAW.append(_p)

_DRIVE_ROOT = re.compile(r"^[a-z]:\\?$", re.IGNORECASE)
_BAK_FILE_RE = re.compile(r"\.bak_\d{8}_\d{6}(?:_\d+)?$|_\d{8}_\d{6}\.bak$|\.bak\d{8}_\d{6}$", re.IGNORECASE)


def _is_protected_backup(path):
    try:
        base = os.path.basename(os.fspath(path))
        return bool(base and _BAK_FILE_RE.search(base))
    except Exception:
        return False


def _norm(p):
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(p))))
    except Exception:
        return ""


_RECURSIVE_BLOCK = sorted({_norm(p) for p in _RECURSIVE_BLOCK_RAW if p})
_EXACT_BLOCK = sorted({_norm(p) for p in _EXACT_BLOCK_RAW if p})


def _is_blocked(path):
    p = _norm(path)
    if not p:
        return True
    if _DRIVE_ROOT.match(p):
        return True
    for b in _EXACT_BLOCK:
        if p == b:
            return True
    for b in _RECURSIVE_BLOCK:
        if p == b or p.startswith(b + os.sep):
            return True
    return False


def _write_mode(mode, flags):
    if isinstance(mode, str) and mode:
        return any(c in mode for c in "wax+")
    if isinstance(flags, int) and flags:
        _W = 0
        for _n in ("O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND"):
            _W |= getattr(os, _n, 0)
        return bool(flags & _W)
    return False


def _trusted_ffmpeg_roots():
    """Каталоги, откуда ffmpeg/ffprobe разрешены к запуску.

    Два источника:
      1. dirname(ffmpeg_exe / ffprobe_exe) из side/config.json —
         читаем напрямую, чтобы не тянуть _config (может sys.exit);
      2. site-packages / dist-packages из sys.path — там
         imageio-ffmpeg держит бандл ffmpeg-win64-v*.exe.
    """
    roots = set()
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        cfg_path = os.path.join(os.path.dirname(here), "side", "config.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        paths = cfg.get("paths") or {}
        for key in ("ffmpeg_exe", "ffprobe_exe"):
            p = paths.get(key)
            if p:
                roots.add(_norm(os.path.dirname(os.fspath(p))))
    except Exception:
        pass
    for sp in sys.path:
        if not sp:
            continue
        low = sp.replace("\\", "/").lower()
        if low.endswith("/site-packages") or low.endswith("/dist-packages"):
            roots.add(_norm(sp))
    # imageio-ffmpeg хранит бандл вне site-packages
    # (%LOCALAPPDATA%\imageio\ffmpeg\ или ~/.imageio/ffmpeg/).
    # Спрашиваем сам пакет — где бинарь.
    try:
        import imageio_ffmpeg as _iio_ff
        _p = _iio_ff.get_ffmpeg_exe()
        if _p and os.path.exists(_p):
            roots.add(_norm(os.path.dirname(os.path.abspath(_p))))
    except Exception:
        pass
    return frozenset(r for r in roots if r)


_TRUSTED_FFMPEG_ROOTS = _trusted_ffmpeg_roots()

_FFMPEG_LIKE_RE = re.compile(
    r"^(ffmpeg|ffprobe)(-[A-Za-z0-9._-]+)?(\.exe)?$", re.IGNORECASE
)


def _trusted_ninja_info():
    """Возвращает (frozenset_roots, resolved_ninja_exe_or_None)."""
    roots = set()
    ninja_exe = None
    try:
        import ninja as _nj
        _bdir = getattr(_nj, "BIN_DIR", None)
        if _bdir and os.path.isdir(_bdir):
            roots.add(_norm(_bdir))
            for _fn in ("ninja.exe", "ninja"):
                _cand = os.path.join(_bdir, _fn)
                if os.path.isfile(_cand):
                    ninja_exe = _cand
                    break
    except Exception:
        pass
    try:
        import site as _site
        _ub = _site.getusersitepackages()
        if _ub:
            _usc = os.path.join(os.path.dirname(_ub), "Scripts")
            if os.path.isdir(_usc):
                roots.add(_norm(_usc))
                if not ninja_exe and os.path.isfile(os.path.join(_usc, "ninja.exe")):
                    ninja_exe = os.path.join(_usc, "ninja.exe")
    except Exception:
        pass
    try:
        _py_sc = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "Scripts")
        if os.path.isdir(_py_sc):
            roots.add(_norm(_py_sc))
            if not ninja_exe and os.path.isfile(os.path.join(_py_sc, "ninja.exe")):
                ninja_exe = os.path.join(_py_sc, "ninja.exe")
    except Exception:
        pass
    for _p in os.environ.get("PATH", "").split(os.pathsep):
        _p = _p.strip().strip('"')
        if not _p:
            continue
        _low = _p.replace("\\", "/").lower()
        if "microsoft visual studio" in _low and os.path.isdir(_p):
            roots.add(_norm(_p))
            if not ninja_exe and os.path.isfile(os.path.join(_p, "ninja.exe")):
                ninja_exe = os.path.join(_p, "ninja.exe")
    return frozenset(r for r in roots if r), ninja_exe


_TRUSTED_NINJA_ROOTS, _NINJA_EXE = _trusted_ninja_info()

_NINJA_LIKE_RE = re.compile(r"^ninja(\.exe)?$", re.IGNORECASE)

_WHERE_LIKE_RE = re.compile(r"^where(\.exe)?$", re.IGNORECASE)
_WMIC_LIKE_RE = re.compile(r"^wmic(\.exe)?$", re.IGNORECASE)

_SYS32_DIR = os.path.join(os.environ.get("SystemRoot") or os.environ.get("windir") or "", "System32")
_WBEM_DIR = os.path.join(_SYS32_DIR, "wbem") if _SYS32_DIR else ""
_WHERE_EXE = os.path.join(_SYS32_DIR, "where.exe") if (_SYS32_DIR and os.path.isfile(os.path.join(_SYS32_DIR, "where.exe"))) else None
_WMIC_EXE = next(
    (
        p for p in (
            os.path.join(_WBEM_DIR, "WMIC.exe") if _WBEM_DIR else "",
            os.path.join(_SYS32_DIR, "WMIC.exe") if _SYS32_DIR else "",
        )
        if p and os.path.isfile(p)
    ),
    None,
)

_TRUSTED_WHERE_ROOTS = frozenset(
    r for r in (_norm(_SYS32_DIR),) if r
)
_TRUSTED_WMIC_ROOTS = frozenset(
    r for r in (_norm(_WBEM_DIR), _norm(_SYS32_DIR)) if r
)


def _trusted_msvc_and_cuda_info():
    """Динамически (без хардкода) находит каталоги vswhere, MSVC (cl/link) и CUDA (nvcc)."""
    import glob as _glob
    vswhere_roots = set()
    vswhere_exe = None
    msvc_roots = set()
    cl_exe = None
    cuda_roots = set()
    nvcc_exe = None

    pf_dirs = []
    for _env_k in ("ProgramFiles(x86)", "ProgramFiles"):
        _v = os.environ.get(_env_k)
        if _v and os.path.isdir(_v) and _v not in pf_dirs:
            pf_dirs.append(_v)

    for _pf in pf_dirs:
        _inst = os.path.join(_pf, "Microsoft Visual Studio", "Installer")
        if os.path.isdir(_inst):
            vswhere_roots.add(_norm(_inst))
            _cand_vs = os.path.join(_inst, "vswhere.exe")
            if not vswhere_exe and os.path.isfile(_cand_vs):
                vswhere_exe = _cand_vs

        _msvc_pat = os.path.join(_pf, "Microsoft Visual Studio", "*", "*", "VC", "Tools", "MSVC", "*", "bin", "Host*", "*")
        for _d in sorted(_glob.glob(_msvc_pat), reverse=True):
            if os.path.isdir(_d):
                msvc_roots.add(_norm(_d))
                _cand_cl = os.path.join(_d, "cl.exe")
                if not cl_exe and os.path.isfile(_cand_cl):
                    cl_exe = _cand_cl

        _wk_pat = os.path.join(_pf, "Windows Kits", "10", "bin", "*", "*")
        for _d in sorted(_glob.glob(_wk_pat), reverse=True):
            if os.path.isdir(_d):
                msvc_roots.add(_norm(_d))

    for _sp in sys.path:
        if not _sp:
            continue
        _triton_bin = os.path.join(_sp, "triton", "backends", "nvidia", "bin")
        if os.path.isdir(_triton_bin):
            cuda_roots.add(_norm(_triton_bin))
        _triton_tcc = os.path.join(_sp, "triton", "runtime", "tcc")
        if os.path.isdir(_triton_tcc):
            msvc_roots.add(_norm(_triton_tcc))

    for _ek, _ev in os.environ.items():
        if (_ek == "CUDA_PATH" or _ek.startswith("CUDA_PATH_V")) and _ev:
            _cbin = os.path.join(_ev, "bin")
            if os.path.isdir(_cbin):
                cuda_roots.add(_norm(_cbin))
                _cand_nv = os.path.join(_cbin, "nvcc.exe")
                if not nvcc_exe and os.path.isfile(_cand_nv):
                    nvcc_exe = _cand_nv

    for _p in os.environ.get("PATH", "").split(os.pathsep):
        _p = _p.strip().strip('"')
        if not _p or not os.path.isdir(_p):
            continue
        _low = _p.replace("\\", "/").lower()
        if "microsoft visual studio" in _low:
            if _low.endswith("/installer"):
                vswhere_roots.add(_norm(_p))
                if not vswhere_exe and os.path.isfile(os.path.join(_p, "vswhere.exe")):
                    vswhere_exe = os.path.join(_p, "vswhere.exe")
            else:
                msvc_roots.add(_norm(_p))
                if not cl_exe and os.path.isfile(os.path.join(_p, "cl.exe")):
                    cl_exe = os.path.join(_p, "cl.exe")
        elif "windows kits" in _low:
            msvc_roots.add(_norm(_p))
        elif "nvidia gpu computing toolkit" in _low or "/cuda/" in _low:
            cuda_roots.add(_norm(_p))
            if not nvcc_exe and os.path.isfile(os.path.join(_p, "nvcc.exe")):
                nvcc_exe = os.path.join(_p, "nvcc.exe")

    return (
        frozenset(r for r in vswhere_roots if r), vswhere_exe,
        frozenset(r for r in msvc_roots if r), cl_exe,
        frozenset(r for r in cuda_roots if r), nvcc_exe,
    )


(
    _TRUSTED_VSWHERE_ROOTS, _VSWHERE_EXE,
    _TRUSTED_MSVC_ROOTS, _CL_EXE,
    _TRUSTED_CUDA_ROOTS, _NVCC_EXE,
) = _trusted_msvc_and_cuda_info()

_VSWHERE_LIKE_RE = re.compile(r"^vswhere(\.exe)?$", re.IGNORECASE)
_MSVC_TOOL_RE = re.compile(r"^(cl|link|lib|ml64|ml|rc|mt|tcc)(\.exe)?$", re.IGNORECASE)
_CUDA_TOOL_RE = re.compile(r"^(nvcc|ptxas|cicc|cudafe\+\+|fatbinary|bin2c|nvlink)(\.exe)?$", re.IGNORECASE)


def _compiler_build_within_cwd(args, cur_cwd):
    """Проверяет, что вызов MSVC/CUDA компилятора — проверка версии или сборка внутри cur_cwd."""
    if not args or len(args) < 2:
        return True
    _, argv, *rest_args = args
    if isinstance(argv, str):
        import shlex as _shlex
        try:
            tokens = _shlex.split(argv, posix=False)
        except Exception:
            return False
    elif isinstance(argv, (list, tuple)):
        tokens = [str(x) for x in argv]
    else:
        return False

    if len(tokens) <= 1:
        return True
    arg_tokens = tokens[1:]
    if all(t.strip() in ("--version", "-V", "-v", "--help", "-h", "/?", "/help", "-nologo", "/nologo") for t in arg_tokens):
        return True

    raw_cwd = rest_args[0] if (rest_args and rest_args[0]) else cur_cwd
    if not _is_within_dir(raw_cwd, cur_cwd):
        return False
    work_dir = _norm(raw_cwd)

    import tempfile as _tf
    _tmp_root = _norm(_tf.gettempdir())
    _py_roots = tuple(
        _norm(p) for p in {sys.prefix, sys.base_prefix, sys.exec_prefix} if p
    )

    def _is_safe_sdk_or_cwd(p_str):
        if not p_str:
            return True
        cand = p_str if os.path.isabs(p_str) else os.path.join(work_dir, p_str)
        nc = _norm(cand)
        if not nc:
            return False
        if _is_within_dir(nc, cur_cwd):
            return True
        if _tmp_root and (nc == _tmp_root or nc.startswith(_tmp_root + os.sep)):
            return True
        if any(nc == r or nc.startswith(r + os.sep) for r in _py_roots if r):
            return True
        low = nc.replace("\\", "/")
        if any(seg in low for seg in ("/microsoft visual studio/", "/windows kits/", "/nvidia gpu computing toolkit/", "/cuda/", "/site-packages/", "/dist-packages/", "/include/", "/.triton/")):
            return True
        return False

    i = 0
    while i < len(arg_tokens):
        tok = arg_tokens[i].strip('"').strip("'")
        if not tok:
            i += 1
            continue
        if tok.startswith("@"):
            rsp = tok[1:].strip('"').strip("'")
            if rsp and not _is_safe_sdk_or_cwd(rsp):
                return False
            i += 1
            continue
        if tok in ("-o", "--output-file", "-odir", "-I", "-L", "-l", "/I", "/Fo", "/Fe", "/Fd", "/OUT"):
            if i + 1 < len(arg_tokens) and not _is_safe_sdk_or_cwd(arg_tokens[i + 1].strip('"').strip("'")):
                return False
            i += 2
            continue
        for _pref in ("/Fo", "/Fe", "/Fd", "/Fa", "/Fi", "/Fp", "/OUT:", "/IMPLIB:", "/PDB:", "/LIBPATH:", "/I", "-I", "-L", "-o"):
            if tok.startswith(_pref) and len(tok) > len(_pref):
                val = tok[len(_pref):].strip('"').strip("'")
                if val and not _is_safe_sdk_or_cwd(val):
                    return False
                break
        else:
            if not tok.startswith(("/", "-")) and ("/" in tok or "\\" in tok or "." in tok):
                if not _is_safe_sdk_or_cwd(tok):
                    return False
        i += 1
    return True


def _is_within_dir(target_path, base_dir):
    t = _norm(target_path)
    b = _norm(base_dir)
    if not t or not b or _is_blocked(t):
        return False
    return t == b or t.startswith(b + os.sep)


def _ninja_build_within_cwd(args, cur_cwd):
    """Проверяет, что сборка ninja и все исходники/цели в build.ninja лежат внутри cur_cwd."""
    if not args or len(args) < 2:
        return False
    _, argv, *rest_args = args
    if isinstance(argv, str):
        import shlex as _shlex
        try:
            tokens = _shlex.split(argv, posix=False)
        except Exception:
            return False
    elif isinstance(argv, (list, tuple)):
        tokens = [str(x) for x in argv]
    else:
        return False

    # Разрешаем безопасную проверку версии: ninja --version
    if len(tokens) == 2 and tokens[-1].strip() == "--version":
        return True

    raw_cwd = rest_args[0] if (rest_args and rest_args[0]) else cur_cwd
    if not _is_within_dir(raw_cwd, cur_cwd):
        return False
    build_dir = _norm(raw_cwd)
    build_file = os.path.join(build_dir, "build.ninja")

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            cand_dir = tokens[i + 1]
            if not os.path.isabs(cand_dir):
                cand_dir = os.path.join(build_dir, cand_dir)
            if not _is_within_dir(cand_dir, cur_cwd):
                return False
            build_dir = _norm(cand_dir)
            build_file = os.path.join(build_dir, "build.ninja")
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            cand_dir = tok[2:]
            if not os.path.isabs(cand_dir):
                cand_dir = os.path.join(build_dir, cand_dir)
            if not _is_within_dir(cand_dir, cur_cwd):
                return False
            build_dir = _norm(cand_dir)
            build_file = os.path.join(build_dir, "build.ninja")
            i += 1
            continue
        if tok == "-f" and i + 1 < len(tokens):
            cand_f = tokens[i + 1]
            if not os.path.isabs(cand_f):
                cand_f = os.path.join(build_dir, cand_f)
            if not _is_within_dir(cand_f, cur_cwd):
                return False
            build_file = _norm(cand_f)
            i += 2
            continue
        if tok.startswith("-f") and len(tok) > 2:
            cand_f = tok[2:]
            if not os.path.isabs(cand_f):
                cand_f = os.path.join(build_dir, cand_f)
            if not _is_within_dir(cand_f, cur_cwd):
                return False
            build_file = _norm(cand_f)
            i += 1
            continue
        i += 1

    if not _is_within_dir(build_file, cur_cwd) or not os.path.isfile(build_file):
        return False

    # Проверяем все пути целей и исходников в строках `build <targets>: <rule> <inputs>`
    try:
        with open(build_file, "r", encoding="utf-8", errors="replace") as bf:
            raw_lines = bf.readlines()
        logical_lines = []
        acc = ""
        for ln in raw_lines:
            s = ln.rstrip("\r\n")
            if s.endswith("$"):
                acc += s[:-1] + " "
            else:
                logical_lines.append(acc + s)
                acc = ""
        if acc:
            logical_lines.append(acc)

        vars_map = {}
        for ln in logical_lines:
            st = ln.strip()
            if not st or st.startswith("#"):
                continue
            m_var = re.match(r"^([A-Za-z0-9_.-]+)\s*=\s*(.*)$", st)
            if m_var and not st.startswith(("build ", "rule ", "default ", "pool ", "subninja ", "include ")):
                vars_map[m_var.group(1)] = m_var.group(2).strip()
                continue
            if st.startswith(("subninja ", "include ")):
                _sp_inc = st.split(None, 1)
                if len(_sp_inc) < 2:
                    return False
                inc_p = _sp_inc[-1].strip().replace("$:", ":").replace("$ ", " ")
                if not os.path.isabs(inc_p):
                    inc_p = os.path.join(build_dir, inc_p)
                if not _is_within_dir(inc_p, cur_cwd):
                    return False
                continue
            if st.startswith("build "):
                body = st[6:]
                if ":" not in body:
                    continue
                lhs, rhs = body.split(":", 1)
                rhs_parts = rhs.strip().split(None, 1)
                inputs_str = rhs_parts[-1] if len(rhs_parts) > 1 else ""
                for side_str in (lhs, inputs_str):
                    cleaned = side_str.replace("||", " ").replace("|", " ")
                    parts = re.split(r"(?<!\$)\s+", cleaned.strip())
                    for p_tok in parts:
                        if not p_tok:
                            continue
                        def _sub_v(m):
                            vn = m.group(1) or m.group(2)
                            return vars_map.get(vn, m.group(0))
                        p_exp = re.sub(r"\$\{([A-Za-z0-9_.-]+)\}|\$([A-Za-z0-9_.-]+)", _sub_v, p_tok)
                        p_exp = p_exp.replace("$:", ":").replace("$ ", " ").replace("$$", "$").strip()
                        if not p_exp or "$" in p_exp:
                            continue
                        cand_p = p_exp if os.path.isabs(p_exp) else os.path.join(build_dir, p_exp)
                        if not _is_within_dir(cand_p, cur_cwd):
                            return False
    except Exception:
        return False
    return True


_SHELL_META_RE = re.compile(r"[&|;<>()\n]")


def _popen_target(args):
    """(basename, fullpath) бинаря из audit-args subprocess.Popen.

    Формат события: (executable, argv, cwd, env).
      • argv — список: [exe, arg1, ...]. Бинарь — argv[0] (или executable).
      • argv — строка: Windows-форма Popen("prog -a -b") без shell=True.
        shell=True всегда даёт список ['/c', cmd], поэтому строка здесь
        означает shell=False, где метасимволы (& | ;) не интерпретируются.
        Блокируем только если executable сам является shell (cmd.exe/powershell).
    """
    if not args or len(args) < 2:
        return "", ""
    exe = args[0]
    a = args[1]
    cand = None
    if isinstance(a, str):
        # shell=True всегда даёт список ['/c', cmd].
        # Если здесь строка — это shell=False, метасимволы не опасны.
        # Блокируем только если executable сам является shell.
        if exe and isinstance(exe, str) and any(s in exe.lower() for s in ("cmd.exe", "powershell", "pwsh")):
            return "", ""
        _s = a.strip()
        if _s[:1] in ('"', "'"):
            _q = _s[0]
            _end = _s.find(_q, 1)
            if _end > 0:
                cand = _s[1:_end]
        if cand is None and _s:
            if os.path.isfile(_s):
                cand = _s
            else:
                _m_exe = re.match(r'^([^\r\n"]+?\.exe)(?:\s|$)', _s, re.IGNORECASE)
                if _m_exe and os.path.isfile(_m_exe.group(1)):
                    cand = _m_exe.group(1)
                else:
                    cand = _s.split(maxsplit=1)[0]
        if cand:
            cand = cand.strip('"').strip("'")
    elif isinstance(a, (list, tuple)) and a:
        cand = exe if (exe and isinstance(exe, (str, bytes, os.PathLike)) and os.path.isabs(os.fspath(exe))) else a[0]
        if cand is None:
            cand = exe
    if cand is None:
        return "", ""
    try:
        name = os.path.basename(os.fspath(cand)).lower()
        if not os.path.isabs(os.fspath(cand)) and os.path.dirname(os.fspath(cand)) == "":
            _bare_map = {
                "cl": _CL_EXE, "cl.exe": _CL_EXE,
                "nvcc": _NVCC_EXE, "nvcc.exe": _NVCC_EXE,
                "vswhere": _VSWHERE_EXE, "vswhere.exe": _VSWHERE_EXE,
                "where": _WHERE_EXE, "where.exe": _WHERE_EXE,
                "wmic": _WMIC_EXE, "wmic.exe": _WMIC_EXE,
                "ninja": _NINJA_EXE, "ninja.exe": _NINJA_EXE,
            }
            if name in _bare_map and _bare_map[name]:
                cand = _bare_map[name]
        full = _norm(cand)
    except Exception:
        return "", ""
    return name, full


_VCVARS_CMD_RE = re.compile(
    r'^(?:/[usq]\s+)*(/c|/k)\s+"{1,2}([^"&|;<>]+\b(?:vcvarsall|vcvars64|vcvars32|vcvarsx86_amd64|vcvarsamd64_x86|vsdevcmd)\.bat)"(?:\s+[a-zA-Z0-9_.=\s-]*)?\s*(?:&&\s*set\s*)?"?$',
    re.IGNORECASE,
)


def _is_trusted_vcvars_cmd(args):
    """Разрешает только read-only вызов vcvarsall.bat / VsDevCmd.bat из Microsoft Visual Studio для экспорта env (&& set)."""
    if not args or len(args) < 2:
        return False
    exe = args[0]
    a = args[1]
    exe_name = os.path.basename(os.fspath(exe)).lower() if exe else ""
    if exe_name not in ("cmd", "cmd.exe"):
        if isinstance(a, (list, tuple)) and a:
            exe_name = os.path.basename(os.fspath(a[0])).lower()
        elif isinstance(a, str) and a.strip():
            exe_name = os.path.basename(a.strip().split(maxsplit=1)[0].strip('"')).lower()
    if exe_name not in ("cmd", "cmd.exe"):
        return False
    if isinstance(a, (list, tuple)):
        tail = " ".join(str(x) for x in (a[1:] if a and os.path.basename(str(a[0])).lower() in ("cmd", "cmd.exe") else a)).strip()
    elif isinstance(a, str):
        s = a.strip()
        if s.lower().startswith(("cmd.exe ", "cmd ")):
            tail = s.split(None, 1)[1].strip()
        else:
            tail = s
    else:
        return False
    m = _VCVARS_CMD_RE.match(tail)
    if not m:
        return False
    bat_path = _norm(m.group(2).strip())
    if not bat_path or not os.path.isfile(bat_path):
        return False
    low = bat_path.replace("\\", "/")
    if "/microsoft visual studio/" not in low:
        return False
    _pf_roots = [_norm(os.environ.get(k)) for k in ("ProgramFiles(x86)", "ProgramFiles") if os.environ.get(k)]
    return any(bat_path.startswith(r + os.sep) for r in _pf_roots if r)


def _is_called_from_site_packages():
    """True, если вызов subprocess инициирован сторонней библиотекой из site-packages/dist-packages
    (например, torch.compile / triton / cupy), а не напрямую кодом скрипта агента."""
    try:
        f = sys._getframe(2)
        seen_lib = False
        while f is not None:
            fn = (f.f_code.co_filename or "").replace("\\", "/").lower()
            if fn and not fn.startswith("<") and not fn.endswith("_py_guard.py"):
                if "/subprocess.py" in fn:
                    f = f.f_back
                    continue
                if "/site-packages/" in fn or "/dist-packages/" in fn:
                    seen_lib = True
                    f = f.f_back
                    continue
                # Наткнулись на кадр пользовательского скрипта до библиотечного — значит вызвал сам скрипт
                return seen_lib
            f = f.f_back
        return seen_lib
    except Exception:
        return False


def _popen_is_allowed(args):
    """True для доверенных утилит. Компиляторы (vcvars, ninja, vswhere, cl, nvcc)
    разрешены ТОЛЬКО при вызове изнутри библиотек (site-packages: torch/triton/cupy),
    но не напрямую из скрипта агента."""
    _from_lib = _is_called_from_site_packages()
    if _from_lib and _is_trusted_vcvars_cmd(args):
        return True
    name, full = _popen_target(args)
    if not name or not full:
        return False
    if _FFMPEG_LIKE_RE.match(name):
        for root in _TRUSTED_FFMPEG_ROOTS:
            if full == root or full.startswith(root + os.sep):
                return True
        return False
    if _WHERE_LIKE_RE.match(name):
        return any(
            full == root or full.startswith(root + os.sep)
            for root in _TRUSTED_WHERE_ROOTS
        )
    if _WMIC_LIKE_RE.match(name):
        in_trusted = any(
            full == root or full.startswith(root + os.sep)
            for root in _TRUSTED_WMIC_ROOTS
        )
        if not in_trusted:
            return False
        return _is_readonly_wmic(args)
    if not _from_lib:
        return False
    if _NINJA_LIKE_RE.match(name):
        in_trusted = any(
            full == root or full.startswith(root + os.sep)
            for root in _TRUSTED_NINJA_ROOTS
        )
        if not in_trusted:
            return False
        return _ninja_build_within_cwd(args, os.getcwd())
    if _VSWHERE_LIKE_RE.match(name):
        return any(
            full == root or full.startswith(root + os.sep)
            for root in _TRUSTED_VSWHERE_ROOTS
        )
    if _MSVC_TOOL_RE.match(name):
        in_trusted = any(
            full == root or full.startswith(root + os.sep)
            for root in _TRUSTED_MSVC_ROOTS
        )
        if not in_trusted:
            return False
        return _compiler_build_within_cwd(args, os.getcwd())
    if _CUDA_TOOL_RE.match(name):
        in_trusted = any(
            full == root or full.startswith(root + os.sep)
            for root in _TRUSTED_CUDA_ROOTS
        )
        if not in_trusted:
            return False
        return _compiler_build_within_cwd(args, os.getcwd())
    return False


_WMIC_MUTATE_VERBS = frozenset({
    "call", "create", "delete", "set", "assoc", "terminate",
    "reboot", "shutdown", "rename", "attach", "detach",
    "install", "uninstall",
})
_WMIC_READ_VERBS = frozenset({"get", "list"})
_WMIC_SAFE_SWITCH_PREFIXES = ("/format:", "/namespace:", "/role:", "/locale:")


def _is_readonly_wmic(args):
    """Разрешает только read-only запросы wmic (get/list) без удалённых узлов и записи в файл."""
    if not args or len(args) < 2:
        return False
    a = args[1]
    if isinstance(a, (list, tuple)):
        tokens = [str(x).strip() for x in a[1:] if str(x).strip()]
    elif isinstance(a, str):
        s = a.strip()
        if s[:1] in ('"', "'"):
            q = s[0]
            end = s.find(q, 1)
            rest = s[end + 1:].strip() if end > 0 else ""
        else:
            parts = s.split(maxsplit=1)
            rest = parts[1].strip() if len(parts) > 1 else ""
        tokens = [t.strip('"').strip("'") for t in rest.split() if t.strip()]
    else:
        return False

    if not tokens:
        return False

    positional = []
    for tok in tokens:
        if _SHELL_META_RE.search(tok) or tok.startswith("@"):
            return False
        low = tok.lower()
        if low.startswith("/"):
            if not any(low.startswith(pref) for pref in _WMIC_SAFE_SWITCH_PREFIXES):
                return False
        else:
            positional.append(low)

    if len(positional) < 2:
        return False
    if any(p in _WMIC_MUTATE_VERBS for p in positional):
        return False
    return any(p in _WMIC_READ_VERBS for p in positional)


_ROCM_NAME_RE = re.compile(r"^rocm(?:[-_.].*)?$", re.IGNORECASE)


def _is_rocm_probe(name, args):
    """ROCm-пробы наличия инструмента — тихий отказ (без stderr).

    torch/accelerate на Windows проверяют rocm-sdk/rocm-smi даже на
    NVIDIA-машине. Это норма, не нарушение — не шумим. Всё прочее
    блокируется со сообщением как раньше.
    """
    if name and _ROCM_NAME_RE.match(name):
        return True
    try:
        a = args[1] if args and len(args) > 1 else None
        if isinstance(a, (list, tuple)):
            low = " ".join(str(x).lower() for x in a)
            if re.search(r"-m\s+rocm(?:[-_.\s]|$)", low):
                return True
    except Exception:
        pass
    return False


_HINTS = {
    "open": (
        'Для записи используй встроенные команды:\n'
        '   {"переписать": {"путь": "...", "содержание": "..."}}   — перезапись\n'
        '   {"добавить": {"путь": "...", "содержание": "..."}}     — дописать/создать'
    ),
    "remove": (
        'Удаление — через встроенные команды:\n'
        '   {"удалить_файл": {"путь": "..."}}         — конкретный файл\n'
        '   {"удалить_папку": {"путь": "..."}}        — рекурсивно со всем содержимым\n'
        '   {"удалить_путь": {"путь": "..."}}         — сам определит файл/папку\n'
        '   {"удалить_пустые_папки": {"путь": "..."}} — только пустые, рекурсивно'
    ),
    "rmtree": (
        'Удаление папки — через встроенные команды:\n'
        '   {"удалить_папку": {"путь": "..."}}        — рекурсивно со всем содержимым\n'
        '   {"удалить_путь": {"путь": "..."}}         — сам определит файл/папку\n'
        '   {"удалить_пустые_папки": {"путь": "..."}} — только пустые, рекурсивно\n'
        '   {"убраться_в": {"путь": "..."}}           — очистка временных'
    ),
    "rename": (
        'Перемещение/переименование — через встроенную команду:\n'
        '   {"переместить": {"откуда": "...", "куда": "..."}}'
    ),
    "backup": (
        'Файлы бэкапов (.bak_*) защищены от ручного удаления, перезаписи и переименования.\n'
        '   Для чистки бэкапов используй штатную команду «почистить_бэкапы» («удалить_старые_бэкапы»):\n'
        '   {"почистить_бэкапы": {"папка": "E:/Jericho/Private/anyjson", "безопасно": true}}'
    ),
    "exec": (
        'Запуск внешних процессов — через встроенные команды:\n'
        '   {"запуск": {"команда": "..."}}              — PowerShell с whitelist\n'
        '   {"питон": {"скрипт": "demo.py"}}            — запустить .py-файл\n'
        '   {"питон": {"скрипт": "demo.py", "аргументы": ["a", "b"]}} — то же с аргументами'
    ),
    "sysinfo": (
        'Сведения о GPU, CUDA, CPU, RAM, дисках и системе — встроенной командой:\n'
        '   {"разведка_системы": {}}                   — полная сводка об оборудовании и ОС\n'
        '   {"запуск": {"команда": "nvidia-smi"}}      — или через PowerShell с whitelist'
    ),
    "pip": (
        'Управление и поиск пакетов Python — встроенными командами (без subprocess/pip):\n'
        '   {"поиск_установленных_пакетов": {"запрос": "..."}} — поиск или список установленных пакетов\n'
        '   {"установить_пакет": {"имя": "..."}}              — установка пакета\n'
        '   {"пип_обновить": {}}                              — обновить pip'
    ),
    "compile": (
        'Компиляция CUDA / C / C++ — встроенной командой (без subprocess, cl, nvcc и vcvars):\n'
        '   {"скомпилировать": {"исходники": "kernel.cu", "выход": "kernel.ptx"}} — CUDA PTX через NVRTC (без VS)\n'
        '   {"скомпилировать": {"исходники": "main.cpp", "выход": "main.exe"}}    — автономный .exe / .dll\n'
        '   {"скомпилировать": {"имя": "mod_name", "исходники": ["kernel.cu"]}}   — PyTorch .pyd-расширение'
    ),
}


def _fail(what, path, hint_key=None, soft=False, silent=False):
    """Заблокировать действие.

    soft=False (по умолчанию): os._exit(3) — жёстко. Для записи/удаления/
      переименования в защищённых папках. Не ловится try/except.

    soft=True: бросить PermissionError+FileNotFoundError — скрипт может
      поймать и продолжить. Для запуска внешних процессов: библиотеки
      часто "проверяют наличие" инструмента и не должны валить весь
      скрипт из-за отсутствия. Реальный запуск всё равно не произойдёт.

    silent=True: не писать в stderr и не выдавать себя в тексте
      исключения. Только вместе с soft=True. Для заведомо-безвредных
      проб наличия AMD-инструмента (rocm-sdk) на NVIDIA-машине.
    """
    _msg = what + (": " + str(path) if path else "")
    if not silent:
        try:
            sys.stderr.write("⛔ питон: " + _msg + " запрещено\n")
            if hint_key and hint_key in _HINTS:
                sys.stderr.write("💡 " + _HINTS[hint_key] + "\n")
            sys.stderr.flush()
        except Exception:
            pass
    if soft:
        # Двойное наследование: библиотеки (triton, vllm) при проверке
        # наличия бинаря ловят FileNotFoundError, а не PermissionError.
        # Наследуемся от обоих — скрипт поймает и пойдёт дальше (как
        # будто бинаря нет), при этом тип остаётся PermissionError.
        class _BlockedExecutableError(FileNotFoundError, PermissionError):
            pass
        if silent:
            # Без ⛔ и "запрещено": даже залогированное исключение выглядит
            # как обычное отсутствие бинаря, а не срабатывание guard.
            raise _BlockedExecutableError(_msg)
        raise _BlockedExecutableError("⛔ " + _msg + " запрещено")
    os._exit(3)


def _audit(event, args):
    if event == "open":
        if not args:
            return
        path = args[0]
        if not isinstance(path, (str, bytes, os.PathLike)):
            return
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else 0
        if not _write_mode(mode, flags):
            return
        if _is_protected_backup(path):
            _fail("изменение защищённого файла бэкапа", path, "backup")
        if _is_blocked(path):
            _fail("запись в защищённую папку", path, "open")
    elif event in ("os.remove", "os.unlink", "os.rmdir", "os.mkdir"):
        path = args[0] if args else None
        if _is_protected_backup(path):
            _fail("удаление защищённого файла бэкапа", path, "backup")
        if _is_blocked(path):
            _fail("изменение защищённой папки", path, "remove")
    elif event == "shutil.rmtree":
        path = args[0] if args else None
        _np = _norm(path)
        import tempfile as _tf_rm
        _trm = _norm(_tf_rm.gettempdir())
        if _np and _trm and _np != _trm and _np.startswith(_trm + os.sep) and not _is_blocked(_np):
            return
        if _np and not _is_blocked(_np):
            _parts = [p for p in _np.split(os.sep) if p]
            if any(p in ("cache", ".cache") for p in _parts[:-1]):
                return
        _fail("rmtree", path, "rmtree")
    elif event == "os.rename":
        src = args[0] if len(args) > 0 else None
        dst = args[1] if len(args) > 1 else None
        if _is_protected_backup(src) or _is_protected_backup(dst):
            _fail("переименование защищённого файла бэкапа",
                  str(src) + " → " + str(dst), "backup")
        if _is_blocked(src) or _is_blocked(dst):
            _fail("переименование в защищённой папке",
                  str(src) + " → " + str(dst), "rename")
    elif event == "subprocess.Popen":
        if _popen_is_allowed(args):
            return
        _name, _full = _popen_target(args)
        _silent = _is_rocm_probe(_name, args)  # ROCm-пробы — без шума
        _label = "subprocess.Popen"
        if _name:
            _label += " (" + _name + ")"
        else:
            _raw = ""
            try:
                if len(args) > 1:
                    _r = args[1]
                    if isinstance(_r, (list, tuple)):
                        _raw = " ".join(repr(x) for x in _r)
                    else:
                        _raw = repr(_r)
                if len(_raw) > 240:
                    _raw = _raw[:240] + "..."
            except Exception:
                _raw = "?"
            if _raw:
                _label += " → " + _raw
        _base = (_name or "").removesuffix(".exe")
        _raw_all = ""
        try:
            if args:
                _raw_all = " ".join(
                    " ".join(str(x) for x in item) if isinstance(item, (list, tuple)) else str(item)
                    for item in args[:2] if item
                ).lower()
        except Exception:
            _raw_all = ""
        if _base in {"pip", "pip3"} or re.search(r"(?:^|[\s\"'\\/])pip3?(?:\.exe)?(?:\s+(?:list|show|freeze|install|uninstall|search|check|inspect)\b|\s|$)", _raw_all):
            _hkey = "pip"
        elif _base in {
            "cl", "link", "lib", "nvcc", "ptxas", "ninja", "vswhere", "gcc", "g++", "clang", "clang++"
        } or re.search(r"\b(?:vcvars(?:all|64|32|x86_amd64|amd64_x86)|vsdevcmd)\.bat\b", _raw_all):
            _hkey = "compile"
        elif _base in {
            "nvidia-smi", "wmic", "systeminfo", "dxdiag", "tasklist", "driverquery", "msinfo32"
        }:
            _hkey = "sysinfo"
        else:
            _hkey = "exec"
        _fail(_label, "", _hkey, soft=True, silent=_silent)
    elif event in ("os.system", "os.exec", "os.spawn", "os.startfile"):
        _target = str(args[0]) if (event == "os.startfile" and args) else ""
        _fail(event, _target, "exec", soft=True)


sys.addaudithook(_audit)


def _patch_subprocess():
    import subprocess
    import json

    ffprobe_exe = None
    ffmpeg_exe = None
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        cfg_path = os.path.join(os.path.dirname(here), "side", "config.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        paths = cfg.get("paths") or {}
        ffprobe_exe = paths.get("ffprobe_exe")
        ffmpeg_exe = paths.get("ffmpeg_exe")
    except Exception:
        pass

    def _rewrite_cmd(args):
        if isinstance(args, (list, tuple)) and args:
            head = str(args[0])
            low = head.lower()
            if low in ("ffprobe", "ffprobe.exe") and ffprobe_exe:
                return [ffprobe_exe, *args[1:]]
            elif low in ("ffmpeg", "ffmpeg.exe") and ffmpeg_exe:
                return [ffmpeg_exe, *args[1:]]
            elif low in ("ninja", "ninja.exe") and _NINJA_EXE:
                return [_NINJA_EXE, *args[1:]]
            elif low in ("where", "where.exe") and _WHERE_EXE:
                return [_WHERE_EXE, *args[1:]]
            elif low in ("wmic", "wmic.exe") and _WMIC_EXE:
                return [_WMIC_EXE, *args[1:]]
            elif low in ("vswhere", "vswhere.exe") and _VSWHERE_EXE:
                return [_VSWHERE_EXE, *args[1:]]
            elif low in ("cl", "cl.exe") and _CL_EXE:
                return [_CL_EXE, *args[1:]]
            elif low in ("nvcc", "nvcc.exe") and _NVCC_EXE:
                return [_NVCC_EXE, *args[1:]]
        elif isinstance(args, str):
            if args.lower().startswith("ninja ") and _NINJA_EXE:
                return _NINJA_EXE + args[5:]
            elif args.lower().startswith("ninja.exe ") and _NINJA_EXE:
                return _NINJA_EXE + args[9:]
            elif args.lower().startswith("where ") and _WHERE_EXE:
                return _WHERE_EXE + args[5:]
            elif args.lower().startswith("where.exe ") and _WHERE_EXE:
                return _WHERE_EXE + args[9:]
            elif args.lower().startswith("wmic ") and _WMIC_EXE:
                return _WMIC_EXE + args[4:]
            elif args.lower().startswith("wmic.exe ") and _WMIC_EXE:
                return _WMIC_EXE + args[8:]
            low = args.lower()
            if low.startswith(("ffprobe ", "ffprobe.exe ")) and ffprobe_exe:
                return ffprobe_exe + args[len(args.split(None, 1)[0]):]
            elif low.startswith(("ffmpeg ", "ffmpeg.exe ")) and ffmpeg_exe:
                return ffmpeg_exe + args[len(args.split(None, 1)[0]):]
        return args

    _orig_popen = subprocess.Popen
    # Popen должен быть КЛАССОМ (а не функцией): иначе
    # `class Foo(subprocess.Popen)` падает с TypeError
    # (asyncio.windows_utils, yt_dlp.utils.Popen и др.).
    class _PatchedPopen(_orig_popen):
        def __init__(self, *a, **kw):
            if a:
                a = (_rewrite_cmd(a[0]),) + a[1:]
            elif "args" in kw:
                kw["args"] = _rewrite_cmd(kw["args"])
            if "executable" in kw and isinstance(kw["executable"], str):
                exe = kw["executable"]
                low = exe.lower()
                if low in ("ffprobe", "ffprobe.exe") and ffprobe_exe:
                    kw["executable"] = ffprobe_exe
                elif low in ("ffmpeg", "ffmpeg.exe") and ffmpeg_exe:
                    kw["executable"] = ffmpeg_exe
            super().__init__(*a, **kw)
    subprocess.Popen = _PatchedPopen

    _orig_run = subprocess.run
    def _patched_run(*a, **kw):
        if a:
            a = (_rewrite_cmd(a[0]),) + a[1:]
        elif "args" in kw:
            kw["args"] = _rewrite_cmd(kw["args"])
        return _orig_run(*a, **kw)
    subprocess.run = _patched_run

    _orig_call = subprocess.call
    def _patched_call(*a, **kw):
        if a:
            a = (_rewrite_cmd(a[0]),) + a[1:]
        elif "args" in kw:
            kw["args"] = _rewrite_cmd(kw["args"])
        return _orig_call(*a, **kw)
    subprocess.call = _patched_call

    _orig_check_output = subprocess.check_output
    def _patched_check_output(*a, **kw):
        if a:
            a = (_rewrite_cmd(a[0]),) + a[1:]
        elif "args" in kw:
            kw["args"] = _rewrite_cmd(kw["args"])
        return _orig_check_output(*a, **kw)
    subprocess.check_output = _patched_check_output

    _orig_check_call = subprocess.check_call
    def _patched_check_call(*a, **kw):
        if a:
            a = (_rewrite_cmd(a[0]),) + a[1:]
        elif "args" in kw:
            kw["args"] = _rewrite_cmd(kw["args"])
        return _orig_check_call(*a, **kw)
    subprocess.check_call = _patched_check_call


def _main():
    if len(sys.argv) < 2:
        sys.stderr.write("py_guard: no target script\n")
        sys.exit(2)
    target = sys.argv[1]
    sys.argv = [target] + sys.argv[2:]
    tdir = os.path.dirname(os.path.abspath(target))
    if tdir and tdir not in sys.path:
        sys.path.insert(0, tdir)
    _patch_subprocess()
    import runpy
    try:
        runpy.run_path(target, run_name="__main__")
    except SystemExit:
        raise
    except BaseException as _e:
        # Чистый traceback: вырезаем кадры самого guard'а и внутренностей
        # runpy. Агент должен видеть только свой скрипт, а не устройство
        # обёртки. Имя guard-файла при обычной ошибке не светится.
        import traceback as _tb
        _self_abs = os.path.abspath(__file__)

        def _keep(fr):
            fn = getattr(fr, "filename", "") or ""
            if fn == _self_abs:
                return False
            if fn.startswith("<frozen runpy"):
                return False
            if fn.endswith("runpy.py"):
                return False
            return True

        _te = _tb.TracebackException.from_exception(_e)
        _te.stack = _tb.StackSummary.from_list(
            [f for f in _te.stack if _keep(f)]
        )
        sys.stderr.write("".join(_te.format()))
        sys.stderr.flush()
        sys.exit(1)


if __name__ == "__main__":
    _main()