import ctypes
import datetime
import hashlib
import json
import os
import time

LOCALAPPDATA = os.environ.get("LOCALAPPDATA", r"C:\Users\rapha\AppData\Local")
APPDATA = os.environ.get("APPDATA", r"C:\Users\rapha\AppData\Roaming")
USERPROFILE = os.environ.get("USERPROFILE", r"C:\Users\rapha")

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

DEFAULT_CONFIG = {
    "ssd_alert_threshold_gb": 25.0,
    "auto_clean_safe_on_low_disk": False,
    "pause_during_render": True,
    "auto_render_priority": True,
    "auto_ram_purge_enabled": False,
    "auto_ram_purge_pct": 78,
    "auto_zombie_guard": False,
    "zombie_blacklist": [],
    "lite_mode": False,
    "window_ram_limit_mb": 1500,
    "check_interval_seconds": 60,
    "custom_channel_paths": [
        os.path.join(USERPROFILE, "shorts"),
        r"C:\tmp",
    ],
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                cfg.update(data)
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def fast_dir_size(path: str, max_seconds: float = 0.8) -> tuple[int, int, bool]:
    """
    Fast non-blocking directory scanner that skips OneDrive Cloud-Only placeholders
    and symlinks. Returns (total_bytes, file_count, was_capped).
    """
    if not os.path.exists(path):
        return 0, 0, False
    try:
        if os.path.isfile(path):
            st = os.stat(path, follow_symlinks=False)
            return st.st_size, 1, False
    except Exception:
        return 0, 0, False

    total = 0
    files = 0
    steps = 0
    t0 = time.perf_counter()
    stack = [path]

    while stack:
        curr = stack.pop()
        try:
            with os.scandir(curr) as it:
                for entry in it:
                    steps += 1
                    if (steps & 255) == 0 and (time.perf_counter() - t0) > max_seconds:
                        return total, files, True
                    try:
                        st = entry.stat(follow_symlinks=False)
                        attrs = getattr(st, "st_file_attributes", 0)
                        # Skip OneDrive cloud-only files (0x400000 or 0x1000)
                        if attrs & (0x400000 | 0x1000):
                            continue
                        if entry.is_file(follow_symlinks=False):
                            total += st.st_size
                            files += 1
                        elif entry.is_dir(follow_symlinks=False) and not (attrs & 0x400):
                            stack.append(entry.path)
                    except Exception:
                        pass
        except Exception:
            pass
    return total, files, False


# Temp files younger than this may belong to a render or installer that is still running.
TEMP_MIN_AGE_SECONDS = 24 * 3600


def _scan_temp_entry(path: str, max_seconds: float = 2.0) -> tuple[int, int, float, bool]:
    """
    Returns (bytes, files, newest_change_ts, capped) for a temp file or folder.
    Creation time counts too: extracted files keep an old modification date.
    """
    total = files = 0
    newest = 0.0
    t0 = time.perf_counter()
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return 0, 0, time.time(), False
    newest = max(st.st_mtime, st.st_ctime)
    if not os.path.isdir(path) or os.path.islink(path):
        return st.st_size, 1, newest, False
    stack = [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    if (time.perf_counter() - t0) > max_seconds:
                        return total, files, newest, True
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    newest = max(newest, st.st_mtime, st.st_ctime)
                    if entry.is_dir(follow_symlinks=False):
                        if not (getattr(st, "st_file_attributes", 0) & 0x400):
                            stack.append(entry.path)
                    else:
                        total += st.st_size
                        files += 1
        except OSError:
            continue
    return total, files, newest, False


def _temp_units(cat: dict) -> list[str]:
    """Splits a temp category into the files/folders that are kept or deleted as a whole."""
    units = []
    for p in cat.get("paths", []):
        if p in cat.get("container_paths", []):
            try:
                units.extend(e.path for e in os.scandir(p))
            except OSError:
                pass
        elif os.path.lexists(p):
            units.append(p)
    return units


def _old_temp_units(cat: dict, budget: float = 4.0) -> tuple[list[tuple[str, int, int]], bool]:
    """Returns the (path, bytes, files) entries untouched for 24 h, and whether time ran out."""
    limit = time.time() - TEMP_MIN_AGE_SECONDS
    old = []
    t0 = time.perf_counter()
    for path in _temp_units(cat):
        left = budget - (time.perf_counter() - t0)
        if left <= 0:
            return old, True
        size, files, newest, capped = _scan_temp_entry(path, max_seconds=left)
        if not capped and newest < limit:
            old.append((path, size, files))
    return old, False


def format_size(size_bytes: int, capped: bool = False) -> str:
    plus = "+" if capped else ""
    mb = size_bytes / (1024 ** 2)
    if mb >= 1000:
        gb = size_bytes / (1024 ** 3) if size_bytes >= 1024 ** 3 else mb / 1000.0
        return f"{gb:.2f} GB{plus}"
    if size_bytes >= 1024 ** 2:
        return f"{mb:.1f} MB{plus}"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f} KB{plus}"
    return f"{size_bytes} B"


def get_safe_categories() -> list[dict]:
    """
    Returns the definition of Tier-1 SAFE cleanup categories
    ('Arquivos que consigo apagar sem risco para projetos ou senhas').
    """
    temp_root = os.path.join(LOCALAPPDATA, "Temp")

    # Dynamically partition Temp into Claude Temp, Remotion/Render Bundles, and General Temp
    remotion_paths = []
    general_temp_paths = []
    claude_temp_path = os.path.join(temp_root, "claude")

    if os.path.exists(temp_root):
        try:
            for e in os.scandir(temp_root):
                nl = e.name.lower()
                if nl == "claude":
                    continue
                elif (
                    nl.startswith("remotion-")
                    or nl.startswith("puppeteer_")
                    or nl.startswith("playwright")
                    or nl.startswith("etilqs_")
                    or nl.startswith("ffmpeg")
                ):
                    remotion_paths.append(e.path)
                else:
                    general_temp_paths.append(e.path)
        except Exception:
            pass

    # Chrome all profiles cache paths
    chrome_user_data = os.path.join(LOCALAPPDATA, "Google", "Chrome", "User Data")
    chrome_caches = []
    if os.path.exists(chrome_user_data):
        try:
            for e in os.scandir(chrome_user_data):
                if e.is_dir() and (e.name == "Default" or e.name.startswith("Profile ")):
                    for sub in (
                        "Cache",
                        "Code Cache",
                        "GPUCache",
                        os.path.join("Service Worker", "CacheStorage"),
                        os.path.join("Service Worker", "ScriptCache"),
                    ):
                        p = os.path.join(e.path, sub)
                        if os.path.exists(p):
                            chrome_caches.append(p)
        except Exception:
            pass

    # Opera & Opera GX caches (both root and \Default\ profile)
    opera_caches = [
        p
        for p in [
            os.path.join(LOCALAPPDATA, "Opera Software", "Opera Stable", "Cache"),
            os.path.join(LOCALAPPDATA, "Opera Software", "Opera Stable", "Default", "Cache"),
            os.path.join(LOCALAPPDATA, "Opera Software", "Opera Stable", "System Cache"),
            os.path.join(LOCALAPPDATA, "Opera Software", "Opera Stable", "Default", "System Cache"),
            os.path.join(APPDATA, "Opera Software", "Opera Stable", "Cache"),
            os.path.join(APPDATA, "Opera Software", "Opera Stable", "Default", "Code Cache"),
            os.path.join(APPDATA, "Opera Software", "Opera Stable", "Default", "GPUCache"),
            os.path.join(LOCALAPPDATA, "Opera Software", "Opera GX Stable", "Cache"),
            os.path.join(LOCALAPPDATA, "Opera Software", "Opera GX Stable", "Default", "Cache"),
            os.path.join(LOCALAPPDATA, "Opera Software", "Opera GX Stable", "Default", "System Cache"),
            os.path.join(APPDATA, "Opera Software", "Opera GX Stable", "Default", "Code Cache"),
            os.path.join(APPDATA, "Opera Software", "Opera GX Stable", "Default", "GPUCache"),
            os.path.join(APPDATA, "Opera Software", "Opera GX Stable", "Default", "Service Worker", "CacheStorage"),
            os.path.join(APPDATA, "Opera Software", "Opera GX Stable", "Default", "Service Worker", "ScriptCache"),
            os.path.join(APPDATA, "Opera Software", "Opera GX Stable", "GrShaderCache"),
            os.path.join(APPDATA, "Opera Software", "Opera GX Stable", "ShaderCache"),
        ]
        if os.path.exists(p)
    ]

    categories = [
        {
            "id": "onedrive_internal",
            "title": "OneDrive: Cache Interno ListSync & Logs",
            "desc": "Logs e banco temporário ListSync do OneDrive que incham ocultamente em AppData (NÃO apaga seus arquivos).",
            "paths": [
                os.path.join(LOCALAPPDATA, "Microsoft", "OneDrive", "ListSync"),
                os.path.join(LOCALAPPDATA, "Microsoft", "OneDrive", "logs"),
                os.path.join(LOCALAPPDATA, "Microsoft", "OneDrive", "setup", "logs"),
            ],
            "default_checked": True,
            "action_type": "delete_contents",
        },
        {
            "id": "temp_claude",
            "title": "Temp: Arquivos Temporários do Claude",
            "desc": "Arquivos temporários acumulados em AppData\\Local\\Temp\\claude.",
            "paths": [claude_temp_path],
            "container_paths": [claude_temp_path],
            "only_old": True,
            "default_checked": True,
            "action_type": "delete_contents",
        },
        {
            "id": "temp_remotion",
            "title": "Temp: Bundles de Renderização (Remotion / Puppeteer / SQLite)",
            "desc": "Bundles webpack do Remotion, perfis headless e arquivos etilqs_* deixados por renderizações anteriores.",
            "paths": remotion_paths,
            "only_old": True,
            "open_dir": temp_root,
            "default_checked": True,
            "action_type": "delete_paths",
        },
        {
            "id": "temp_general",
            "title": "Temp: Arquivos Temporários Gerais do Windows",
            "desc": "Restante da pasta AppData\\Local\\Temp e C:\\Windows\\Temp (poupa o que mudou nas últimas 24 horas).",
            "container_paths": [r"C:\Windows\Temp"],
            "only_old": True,
            "paths": general_temp_paths + ([r"C:\Windows\Temp"] if os.path.exists(r"C:\Windows\Temp") else []),
            "open_dir": temp_root,
            "default_checked": True,
            "action_type": "delete_paths",
        },
        {
            "id": "gpu_shaders",
            "title": "GPU: Shader Cache (NVIDIA DXCache / GLCache / AMD / DirectX)",
            "desc": "Caches de shaders compilados da RTX 4050 e Radeon. Limpar devolve GBs e corrige engasgos de vídeo.",
            "paths": [
                os.path.join(LOCALAPPDATA, "NVIDIA", "DXCache"),
                os.path.join(LOCALAPPDATA, "NVIDIA", "GLCache"),
                os.path.join(LOCALAPPDATA, "NVIDIA Corporation", "NV_Cache"),
                os.path.join(LOCALAPPDATA, "AMD", "DxCache"),
                os.path.join(LOCALAPPDATA, "AMD", "GLCache"),
                os.path.join(LOCALAPPDATA, "D3DSCache"),
            ],
            "default_checked": True,
            "action_type": "delete_contents",
        },
        {
            "id": "recycle_bin",
            "title": "Sistema: Lixeira do Windows (C:\\$Recycle.Bin)",
            "desc": "Arquivos que você já apagou das pastas mas ainda estão ocupando espaço real no SSD.",
            "paths": [r"C:\$Recycle.Bin"],
            "default_checked": True,
            "action_type": "empty_recycle_bin",
        },
        {
            "id": "browser_chrome",
            "title": "Navegador: Cache de Mídia do Google Chrome (Mantém Logins)",
            "desc": "Limpa apenas vídeos/imagens em cache de disco do Chrome. NÃO desconecta contas nem apaga senhas.",
            "paths": chrome_caches,
            "open_dir": chrome_user_data,
            "default_checked": True,
            "action_type": "delete_contents",
        },
        {
            "id": "browser_opera",
            "title": "Navegador: Cache de Mídia do Opera (Mantém Logins)",
            "desc": "Limpa apenas cache de disco/GPU do Opera. NÃO desconecta suas contas nem apaga favoritos.",
            "paths": opera_caches,
            "open_dir": os.path.join(APPDATA, "Opera Software"),
            "default_checked": True,
            "action_type": "delete_contents",
        },
        {
            "id": "dark_apps_cache",
            "title": "Apps Dark & Editores: Caches, Updaters e CrashDumps",
            "desc": "Instaladores antigos do DarkPlanner, SquirrelTemp, CrashDumps, Adobe Media Cache e Discord Cache.",
            "paths": [
                os.path.join(LOCALAPPDATA, "darkplanner-updater"),
                os.path.join(LOCALAPPDATA, "SquirrelTemp"),
                os.path.join(LOCALAPPDATA, "CrashDumps"),
                os.path.join(APPDATA, "Adobe", "Common", "Media Cache Files"),
                os.path.join(APPDATA, "Adobe", "Common", "Media Cache"),
                os.path.join(APPDATA, "discord", "Cache"),
                os.path.join(APPDATA, "discord", "Code Cache"),
                os.path.join(APPDATA, "discord", "GPUCache"),
                os.path.join(APPDATA, "slobs-client", "Cache"),
                os.path.join(APPDATA, "slobs-client", "Code Cache"),
            ],
            "default_checked": True,
            "action_type": "delete_contents",
        },
        {
            "id": "dev_package_caches",
            "title": "Caches de Pacotes (NPM / PNPM / PIP / UV / WinGet)",
            "desc": "Instaladores baixados em cache (não desinstala bibliotecas dos seus projetos, apenas limpa o cache de download).",
            "paths": [
                os.path.join(LOCALAPPDATA, "npm-cache"),
                os.path.join(LOCALAPPDATA, "pnpm-cache"),
                os.path.join(LOCALAPPDATA, "pip", "Cache"),
                os.path.join(LOCALAPPDATA, "uv", "cache"),
                os.path.join(LOCALAPPDATA, "Microsoft", "WinGet", "Cache"),
            ],
            "default_checked": True,
            "action_type": "delete_contents",
        },
    ]
    return categories


def scan_safe_categories() -> list[dict]:
    """Calculates live sizes for each Tier-1 SAFE cleanup category."""
    cats = get_safe_categories()
    results = []
    for cat in cats:
        total_bytes = 0
        total_files = 0
        any_capped = False
        existing_paths = []
        if cat.get("only_old"):
            existing_paths = [p for p in cat["paths"] if os.path.exists(p)]
            units, any_capped = _old_temp_units(cat)
            total_bytes = sum(u[1] for u in units)
            total_files = sum(u[2] for u in units)
        for p in [] if cat.get("only_old") else cat["paths"]:
            if os.path.exists(p):
                existing_paths.append(p)
                sz, fc, cap = fast_dir_size(p, max_seconds=0.6)
                total_bytes += sz
                total_files += fc
                any_capped = any_capped or cap

        cat_copy = dict(cat)
        cat_copy["size_bytes"] = total_bytes
        cat_copy["size_str"] = format_size(total_bytes, any_capped)
        cat_copy["file_count"] = total_files
        cat_copy["existing_paths"] = existing_paths
        results.append(cat_copy)
    return results


def _calc_days_old(mtime_ts: float) -> tuple[int, bool]:
    days = max(0, int((time.time() - mtime_ts) // 86400))
    return days, days >= 15


def scan_permission_items(custom_roots: list[str] | None = None) -> list[dict]:
    """
    Scans Tier-2 PERMISSION items ('Arquivos que pode apagar mas precisa da minha permissão'):
    - Every channel/project inside C:\\Users\\rapha\\shorts (and custom folders)
    - Build caches inside channels (node_modules, .venv, out, build*)
    - Subfolders inside C:\\tmp (e.g. C:\\tmp\\wz)
    - AI Models & Runtimes in .cache (huggingface, codex-runtimes)
    - Sandboxes / VMs (Claude-Data, ms-playwright, VirtualBox VMs)
    - Heavy files in Downloads / Videos
    """
    if custom_roots is None:
        custom_roots = load_config().get("custom_channel_paths", DEFAULT_CONFIG["custom_channel_paths"])

    items = []

    # 1. Scan Custom Channel / Project Roots (e.g. C:\Users\rapha\shorts and C:\tmp)
    for root in custom_roots:
        if not os.path.exists(root):
            continue
        root_name = os.path.basename(root.rstrip("\\/")) or root
        try:
            for entry in os.scandir(root):
                try:
                    sz, fc, cap = fast_dir_size(entry.path, max_seconds=0.8)
                    if sz < 25 * 1024 * 1024:  # Show items >= 25 MB
                        continue
                    st = entry.stat(follow_symlinks=False)
                    mtime = datetime.datetime.fromtimestamp(st.st_mtime)
                    days_old, is_old = _calc_days_old(st.st_mtime)
                    is_tmp = root.lower().startswith("c:\\tmp")
                    category = "Pasta Temporária Raiz (C:\\tmp)" if is_tmp else f"Canal / Projeto Dark ({root_name})"
                    risk_note = (
                        "Subpasta de trabalho em C:\\tmp. Verifique se o processamento já terminou antes de apagar."
                        if is_tmp
                        else "Pasta de canal/projeto Dark (contém episódios, b-rolls, áudios ou código). Revise antes de apagar!"
                    )
                    items.append(
                        {
                            "id": f"custom::{entry.path}",
                            "name": f"[{root_name}] {entry.name}",
                            "category": category,
                            "path": entry.path,
                            "size_bytes": sz,
                            "size_str": format_size(sz, cap),
                            "file_count": fc,
                            "modified_str": mtime.strftime("%d/%m/%Y %H:%M"),
                            "days_old": days_old,
                            "is_old": is_old,
                            "risk_note": risk_note,
                            "can_drilldown": entry.is_dir(follow_symlinks=False),
                        }
                    )
                except Exception:
                    pass
        except Exception:
            pass

    # 2. Scan AI Models & Runtimes (.cache, ms-playwright, Claude-Data, VirtualBox VMs)
    special_candidates = [
        (
            os.path.join(USERPROFILE, ".cache", "huggingface"),
            "Modelos de IA (HuggingFace Cache)",
            "Pesos de modelos de IA baixados (Whisper/TTS/Transformers). Se apagar, libera ~7 GB e só baixa de novo se usar o modelo.",
        ),
        (
            os.path.join(USERPROFILE, ".cache", "codex-runtimes"),
            "Runtimes & Ambientes (.cache\\codex-runtimes)",
            "Runtimes em cache. Pode ser recriado quando necessário.",
        ),
        (
            os.path.join(LOCALAPPDATA, "Claude-Data"),
            "Sandbox / VM Local (Claude-Data)",
            "Dados locais/imagem do pacote Claude Desktop (12.6 GB). Apagar redefine o ambiente local do app.",
        ),
        (
            os.path.join(LOCALAPPDATA, "ms-playwright"),
            "Browsers de Automação (ms-playwright)",
            "Navegadores Chromium/Firefox do Playwright. Se apagar, rode 'npx playwright install' quando precisar.",
        ),
        (
            os.path.join(LOCALAPPDATA, "ms-playwright-mcp"),
            "Browsers de Automação (ms-playwright-mcp)",
            "Navegadores headless do Playwright MCP.",
        ),
        (
            os.path.join(USERPROFILE, "VirtualBox VMs"),
            "Máquinas Virtuais (VirtualBox VMs)",
            "Discos virtuais do VirtualBox. Apague apenas se não usar mais essas VMs.",
        ),
    ]

    for sp_path, sp_cat, sp_note in special_candidates:
        if os.path.exists(sp_path):
            try:
                sz, fc, cap = fast_dir_size(sp_path, max_seconds=0.8)
                if sz >= 30 * 1024 * 1024:
                    st = os.stat(sp_path)
                    mtime = datetime.datetime.fromtimestamp(st.st_mtime)
                    days_old, is_old = _calc_days_old(st.st_mtime)
                    items.append(
                        {
                            "id": f"special::{sp_path}",
                            "name": os.path.basename(sp_path),
                            "category": sp_cat,
                            "path": sp_path,
                            "size_bytes": sz,
                            "size_str": format_size(sz, cap),
                            "file_count": fc,
                            "modified_str": mtime.strftime("%d/%m/%Y %H:%M"),
                            "days_old": days_old,
                            "is_old": is_old,
                            "risk_note": sp_note,
                            "can_drilldown": os.path.isdir(sp_path),
                        }
                    )
            except Exception:
                pass

    # 3. Scan Large Files (>50 MB) in Downloads and Videos
    for media_dir_name in ("Downloads", "Videos"):
        m_dir = os.path.join(USERPROFILE, media_dir_name)
        if not os.path.exists(m_dir):
            continue
        try:
            for entry in os.scandir(m_dir):
                try:
                    sz, fc, cap = fast_dir_size(entry.path, max_seconds=0.4)
                    if sz >= 50 * 1024 * 1024:
                        st = entry.stat(follow_symlinks=False)
                        mtime = datetime.datetime.fromtimestamp(st.st_mtime)
                        days_old, is_old = _calc_days_old(st.st_mtime)
                        items.append(
                            {
                                "id": f"media::{entry.path}",
                                "name": f"[{media_dir_name}] {entry.name}",
                                "category": f"Arquivo/Pasta Grande em {media_dir_name}",
                                "path": entry.path,
                                "size_bytes": sz,
                                "size_str": format_size(sz, cap),
                                "file_count": fc,
                                "modified_str": mtime.strftime("%d/%m/%Y %H:%M"),
                                "days_old": days_old,
                                "is_old": is_old,
                                "risk_note": f"Item grande na pasta {media_dir_name}. Confirme se já foi publicado/usado.",
                                "can_drilldown": entry.is_dir(follow_symlinks=False),
                            }
                        )
                except Exception:
                    pass
        except Exception:
            pass

    items.sort(key=lambda x: x["size_bytes"], reverse=True)
    return items


def scan_subfolders_of(parent_path: str, min_bytes: int = 0) -> list[dict]:
    """
    Drills down into any folder (e.g. channel, episode, cache, or shader dir)
    so the user can inspect and delete individual files/subfolders.
    """
    rows = []
    if not os.path.exists(parent_path):
        return rows
    if os.path.isfile(parent_path):
        try:
            st = os.stat(parent_path, follow_symlinks=False)
            mtime = datetime.datetime.fromtimestamp(st.st_mtime)
            days_old, is_old = _calc_days_old(st.st_mtime)
            rows.append(
                {
                    "name": os.path.basename(parent_path),
                    "path": parent_path,
                    "kind": "Arquivo",
                    "is_recreatable": False,
                    "size_bytes": st.st_size,
                    "size_str": format_size(st.st_size, False),
                    "file_count": 1,
                    "modified_str": mtime.strftime("%d/%m/%Y %H:%M"),
                    "days_old": days_old,
                    "is_old": is_old,
                    "is_dir": False,
                }
            )
        except Exception:
            pass
        return rows

    try:
        for entry in os.scandir(parent_path):
            try:
                sz, fc, cap = fast_dir_size(entry.path, max_seconds=0.35)
                if sz < min_bytes or sz == 0:
                    continue
                st = entry.stat(follow_symlinks=False)
                mtime = datetime.datetime.fromtimestamp(st.st_mtime)
                days_old, is_old = _calc_days_old(st.st_mtime)
                is_recreatable = entry.name.lower() in (
                    "node_modules",
                    ".venv",
                    ".remotion",
                    ".next",
                    ".cache",
                    "__pycache__",
                )
                kind = (
                    "Dependência Recriável (npm/venv)"
                    if is_recreatable
                    else ("Pasta" if entry.is_dir(follow_symlinks=False) else "Arquivo")
                )
                rows.append(
                    {
                        "name": entry.name,
                        "path": entry.path,
                        "kind": kind,
                        "is_recreatable": is_recreatable,
                        "size_bytes": sz,
                        "size_str": format_size(sz, cap),
                        "file_count": fc,
                        "modified_str": mtime.strftime("%d/%m/%Y %H:%M"),
                        "days_old": days_old,
                        "is_old": is_old,
                        "is_dir": entry.is_dir(follow_symlinks=False),
                    }
                )
            except Exception:
                pass
    except Exception:
        pass
    rows.sort(key=lambda x: x["size_bytes"], reverse=True)
    return rows[:120]


def inspect_multiple_paths(paths: list[str]) -> list[dict]:
    """
    Lists the files and subfolders inside one or more paths (e.g. for Safe Categories,
    GPU Shader Caches, or System Root files C:\\pagefile.sys / C:\\hiberfil.sys).
    """
    rows = []
    if len(paths) == 1 and os.path.isdir(paths[0]):
        return scan_subfolders_of(paths[0], min_bytes=0)

    for p in paths:
        if not os.path.exists(p):
            continue
        try:
            st = os.stat(p, follow_symlinks=False)
            mtime = datetime.datetime.fromtimestamp(st.st_mtime)
            days_old, is_old = _calc_days_old(st.st_mtime)
            is_d = os.path.isdir(p)
            if is_d and len(paths) <= 6:
                # Expand children of each directory so user sees the actual files inside
                sub_rows = scan_subfolders_of(p, min_bytes=0)
                if sub_rows:
                    parent_tag = os.path.basename(p.rstrip("\\/"))
                    for sr in sub_rows[:40]:
                        sr["name"] = f"[{parent_tag}] {sr['name']}"
                        rows.append(sr)
                    continue
            sz, fc, cap = fast_dir_size(p, max_seconds=0.35) if is_d else (st.st_size, 1, False)
            if sz == 0:
                continue
            rows.append(
                {
                    "name": os.path.basename(p.rstrip("\\/")) or p,
                    "path": p,
                    "kind": "Pasta" if is_d else "Arquivo de Sistema / Cache",
                    "is_recreatable": False,
                    "size_bytes": sz,
                    "size_str": format_size(sz, cap),
                    "file_count": fc,
                    "modified_str": mtime.strftime("%d/%m/%Y %H:%M"),
                    "days_old": days_old,
                    "is_old": is_old,
                    "is_dir": is_d,
                }
            )
        except Exception:
            pass

    rows.sort(key=lambda x: x["size_bytes"], reverse=True)
    return rows[:120]


def _partial_file_hash(filepath: str, size: int) -> str | None:
    """Fast 64KB head + 64KB tail blake2b hash to pre-filter same-sized files."""
    try:
        h = hashlib.blake2b(digest_size=16)
        with open(filepath, "rb") as f:
            h.update(f.read(65536))
            if size > 131072:
                f.seek(max(0, size - 65536))
                h.update(f.read(65536))
        return h.hexdigest()
    except Exception:
        return None


_full_hash_cache: dict[tuple[str, int, int], str] = {}


def _full_file_hash(filepath: str, deadline: float) -> str | None:
    """Hashes the whole file. Returns None on a read error or when the deadline passes."""
    try:
        st = os.stat(filepath)
        key = (os.path.normcase(filepath), st.st_size, st.st_mtime_ns)
        if key in _full_hash_cache:
            return _full_hash_cache[key]
        h = hashlib.blake2b(digest_size=20)
        with open(filepath, "rb") as f:
            while chunk := f.read(4 * 1024 * 1024):
                if time.perf_counter() > deadline:
                    return None
                h.update(chunk)
        if len(_full_hash_cache) > 5000:
            _full_hash_cache.clear()
        _full_hash_cache[key] = h.hexdigest()
        return _full_hash_cache[key]
    except OSError:
        return None


def _group_identical(paths: list[str], deadline: float) -> list[tuple[str, list[str]]]:
    """Groups files with the same full content, counting hard links to one file only once."""
    by_hash: dict[str, list[str]] = {}
    seen_inodes = set()
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_ino and (st.st_dev, st.st_ino) in seen_inodes:
            continue
        seen_inodes.add((st.st_dev, st.st_ino))
        full = _full_file_hash(p, deadline)
        if full:
            by_hash.setdefault(full, []).append(p)
    return [(h, ps) for h, ps in by_hash.items() if len(ps) > 1]


def scan_duplicate_files(custom_roots: list[str] | None = None, min_size_mb: int = 10) -> list[dict]:
    """
    Duplicate file finder (size, head/tail hash, then the whole file) across Dark channels, Downloads, Videos, and Music.
    Finds identical B-rolls, audio tracks, renders, and assets >= min_size_mb.
    Returns duplicate groups with wasted space and paths of extra copies.
    """
    if custom_roots is None:
        custom_roots = load_config().get("custom_channel_paths", DEFAULT_CONFIG["custom_channel_paths"])

    scan_dirs = list(custom_roots) + [
        os.path.join(USERPROFILE, "Downloads"),
        os.path.join(USERPROFILE, "Videos"),
        os.path.join(USERPROFILE, "Music"),
    ]
    min_bytes = min_size_mb * 1024 * 1024
    skip_dirs = {"node_modules", ".git", ".venv", "__pycache__", ".next"}

    by_size: dict[int, list[str]] = {}
    t0 = time.perf_counter()

    for root_dir in scan_dirs:
        if not os.path.exists(root_dir):
            continue
        stack = [root_dir]
        while stack:
            if (time.perf_counter() - t0) > 6.0:
                break
            curr = stack.pop()
            try:
                with os.scandir(curr) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                            attrs = getattr(st, "st_file_attributes", 0)
                            if attrs & (0x400000 | 0x1000 | 0x400):
                                continue
                            if entry.is_file(follow_symlinks=False):
                                if st.st_size >= min_bytes:
                                    by_size.setdefault(st.st_size, []).append(entry.path)
                            elif entry.is_dir(follow_symlinks=False):
                                if entry.name.lower() not in skip_dirs:
                                    stack.append(entry.path)
                        except Exception:
                            pass
            except Exception:
                pass

    groups = []
    deadline = time.perf_counter() + 90.0
    # Biggest files first: they waste the most space if the time budget runs out.
    for sz, paths in sorted(by_size.items(), reverse=True):
        if len(paths) < 2:
            continue
        # Deduplicate normalized paths
        unique_paths = list({os.path.normcase(p): p for p in paths}.values())
        if len(unique_paths) < 2:
            continue

        by_partial: dict[str, list[str]] = {}
        for p in unique_paths:
            ph = _partial_file_hash(p, sz)
            if ph:
                by_partial.setdefault(ph, []).append(p)

        identical = []
        for candidates in by_partial.values():
            if len(candidates) > 1:
                identical.extend(_group_identical(candidates, deadline))

        for ph, dup_list in identical:
            dup_list_sorted = sorted(dup_list, key=lambda x: len(x))
            original = dup_list_sorted[0]
            extras = dup_list_sorted[1:]
            wasted_bytes = sz * len(extras)
            groups.append(
                {
                    "id": f"dup::{ph}",
                    "name": os.path.basename(original),
                    "file_size_bytes": sz,
                    "file_size_str": format_size(sz),
                    "wasted_bytes": wasted_bytes,
                    "wasted_str": format_size(wasted_bytes),
                    "copies_count": len(dup_list_sorted),
                    "original_path": original,
                    "extra_paths": extras,
                    "all_paths": dup_list_sorted,
                }
            )

    groups.sort(key=lambda x: x["wasted_bytes"], reverse=True)
    return groups[:60]


def empty_windows_recycle_bin() -> tuple[bool, str]:
    """Empties the Windows Recycle Bin silently using shell32.SHEmptyRecycleBinW."""
    SHERB_NOCONFIRMATION = 0x00000001
    SHERB_NOPROGRESSUI = 0x00000002
    SHERB_NOSOUND = 0x00000004
    try:
        ctypes.windll.shell32.SHEmptyRecycleBinW(
            None, None, SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND
        )
        return True, "Lixeira esvaziada com sucesso."
    except Exception as e:
        return False, str(e)


def _delete_tree_best_effort(target_path: str, delete_root: bool = False) -> tuple[int, int, int]:
    """
    Deletes files inside target_path while safely skipping any file currently locked by Windows.
    Returns (freed_bytes, deleted_files_count, skipped_locked_count).
    """
    if not os.path.exists(target_path):
        return 0, 0, 0

    freed = 0
    deleted = 0
    skipped = 0

    if os.path.isfile(target_path) or os.path.islink(target_path):
        try:
            sz = os.path.getsize(target_path)
            os.chmod(target_path, 0o777)
            os.remove(target_path)
            return sz, 1, 0
        except Exception:
            return 0, 0, 1

    for root, dirs, files in os.walk(target_path, topdown=False):
        for f in files:
            fp = os.path.join(root, f)
            try:
                sz = os.path.getsize(fp)
                os.chmod(fp, 0o777)
                os.remove(fp)
                freed += sz
                deleted += 1
            except Exception:
                skipped += 1
        for d in dirs:
            dp = os.path.join(root, d)
            try:
                os.rmdir(dp)
            except Exception:
                pass

    if delete_root:
        try:
            os.rmdir(target_path)
        except Exception:
            pass

    return freed, deleted, skipped


def clean_safe_category_detailed(cat: dict) -> tuple[int, int, int]:
    """
    Executes verified cleanup for a single Tier-1 SAFE category.
    Returns (real_freed_bytes, deleted_files, skipped_locked_files).
    """
    action = cat.get("action_type", "delete_contents")
    if action == "empty_recycle_bin":
        sz_before, fc_before, _ = fast_dir_size(r"C:\$Recycle.Bin", max_seconds=0.6)
        empty_windows_recycle_bin()
        sz_after, fc_after, _ = fast_dir_size(r"C:\$Recycle.Bin", max_seconds=0.6)
        real_freed = max(0, sz_before - sz_after)
        real_deleted = max(0, fc_before - fc_after)
        return real_freed, real_deleted, fc_after

    total_freed = 0
    total_deleted = 0
    total_skipped = 0
    delete_root = action == "delete_paths"

    if cat.get("only_old"):
        targets = [u[0] for u in _old_temp_units(cat, budget=8.0)[0]]
        delete_root = True
    else:
        targets = cat.get("paths", [])

    for p in targets:
        if os.path.exists(p):
            fr, dl, sk = _delete_tree_best_effort(p, delete_root=delete_root)
            total_freed += fr
            total_deleted += dl
            total_skipped += sk

    return total_freed, total_deleted, total_skipped


def clean_safe_category(cat: dict) -> tuple[int, int]:
    """Backward-compatible wrapper returning (freed_bytes, deleted_files)."""
    fr, dl, _ = clean_safe_category_detailed(cat)
    return fr, dl


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path)).rstrip("\\/")


def _protected_roots() -> tuple[set[str], list[str]]:
    """Returns (folders that cannot be deleted themselves, folders whose contents are off limits too)."""
    env = os.environ.get
    windir = env("SystemRoot", r"C:\Windows")
    drive = env("SystemDrive", "C:") + "\\"
    program_dirs = [env("ProgramFiles", r"C:\Program Files"), env("ProgramFiles(x86)", r"C:\Program Files (x86)")]
    program_data = env("ProgramData", r"C:\ProgramData")
    app_dir = os.path.dirname(os.path.abspath(__file__))

    exact = [os.path.dirname(USERPROFILE), USERPROFILE, os.path.dirname(LOCALAPPDATA), LOCALAPPDATA, APPDATA, program_data]
    exact += program_dirs
    exact += [os.path.join(LOCALAPPDATA, "Temp"), os.path.join(LOCALAPPDATA, "Programs"), os.path.join(LOCALAPPDATA, "Packages")]
    onedrive = env("OneDrive") or os.path.join(USERPROFILE, "OneDrive")
    for base in (USERPROFILE, onedrive):
        exact.append(base)
        for name in ("Desktop", "Documents", "Documentos", "Downloads", "Pictures", "Imagens", "Videos", "Music", "OneDrive"):
            exact.append(os.path.join(base, name))
    parent = app_dir
    while os.path.dirname(parent) != parent:
        exact.append(parent)
        parent = os.path.dirname(parent)

    tree = [windir, app_dir, os.path.join(program_data, "Microsoft")]
    tree += [os.path.join(d, sub) for d in program_dirs for sub in ("Common Files", "WindowsApps", "Windows Defender")]
    tree += [os.path.join(drive, n) for n in ("$Recycle.Bin", "System Volume Information", "Recovery", "Boot", "EFI")]
    tree += [os.path.join(drive, n) for n in ("pagefile.sys", "hiberfil.sys", "swapfile.sys", "bootmgr")]
    tree += [os.path.join(USERPROFILE, ".ssh"), os.path.join(USERPROFILE, "NTUSER.DAT")]
    return {_norm(p) for p in exact}, [_norm(p) for p in tree]


def protected_path_reason(target_path: str) -> str | None:
    """Explains why a path must never be deleted, or returns None when deleting it is allowed."""
    if not target_path or not os.path.isabs(target_path):
        return "Caminho inválido."
    norm = _norm(target_path)
    if os.path.dirname(norm) == norm or len(norm) <= 2:
        return "A raiz de um disco não pode ser apagada."
    exact, tree = _protected_roots()
    if norm in exact:
        return "Esta é uma pasta principal do Windows, do seu usuário ou do DarkBooster."
    for root in tree:
        if norm == root or norm.startswith(root + os.sep) or root.startswith(norm + os.sep):
            return "Esta pasta pertence ao Windows ou ao DarkBooster."
    if any(p.startswith(norm + os.sep) for p in exact):
        return "Esta pasta contém pastas principais do Windows ou do seu usuário."
    return None


def delete_permission_item(target_path: str) -> tuple[int, int]:
    """Deletes a user-authorized Tier-2 item and returns (freed_bytes, deleted_files)."""
    if protected_path_reason(target_path):
        return 0, 0
    fr, dl, _ = _delete_tree_best_effort(target_path, delete_root=True)
    return fr, dl


def get_full_disk_shortcuts() -> list[dict]:
    """Returns full-access root shortcuts across all drives and key hidden system folders."""
    roots = [
        ("💾 Disco Local C:\\ (Raiz Completa)", "C:\\"),
        ("👤 Perfil de Usuário (C:\\Users\\...)", USERPROFILE),
        ("👻 AppData\\Local (Caches Ocultos)", LOCALAPPDATA),
        ("👻 AppData\\Roaming", APPDATA),
        ("📦 C:\\ProgramData", r"C:\ProgramData"),
        ("🛠️ C:\\Program Files", r"C:\Program Files"),
        ("🛠️ C:\\Program Files (x86)", r"C:\Program Files (x86)"),
    ]
    # Add any extra drive letters (D:\, E:\, etc.)
    for letter in "DEFGHIJK":
        drv = f"{letter}:\\"
        if os.path.exists(drv):
            roots.append((f"💽 Unidade {letter}:\\", drv))
    return [{"label": lbl, "path": p} for lbl, p in roots if os.path.exists(p)]
