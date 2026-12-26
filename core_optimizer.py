import ctypes
from ctypes import wintypes
import gc
import json
import os
import subprocess
import time
import psutil

CREATE_NO_WINDOW = 0x08000000

RENDER_PROCESS_NAMES = {
    "ffmpeg.exe",
    "afterfx.exe",
    "adobe premiere pro.exe",
    "capcut.exe",
    "blender.exe",
    "resolve.exe",
    "vegas190.exe",
    "vegas200.exe",
    "vegas210.exe",
    "handbrake.exe",
    "handbrakecli.exe",
}

ZOMBIE_CANDIDATE_NAMES = {
    "chrome.exe",
    "chrome-headless-shell.exe",
    "node.exe",
    "ffmpeg.exe",
    "msedgewebview2.exe",
    "opera.exe",
    "discord.exe",
    "claude.exe",
}


def trim_self_memory() -> None:
    """Frees all unused memory from our own Python process so background RAM stays ~2-5 MB."""
    try:
        gc.collect()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
        psapi.EmptyWorkingSet.restype = wintypes.BOOL
        kernel32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
        kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL

        handle = kernel32.GetCurrentProcess()
        psapi.EmptyWorkingSet(handle)
        kernel32.SetProcessWorkingSetSize(handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1))
    except Exception:
        pass


def optimize_system_ram() -> dict:
    """
    Uses native Windows PSAPI EmptyWorkingSet across user/background processes
    to flush idle memory pages from physical RAM in < 0.2s without touching
    protected kernel services or the active DarkBooster UI window.
    """
    mem_before = psutil.virtual_memory().available
    trimmed_count = 0
    my_pid = os.getpid()

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_SET_QUOTA = 0x0100

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
    psapi.EmptyWorkingSet.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    skip_names = PROTECTED_SYSTEM_PROCESSES | {"pythonw.exe", "python.exe", "msedgewebview2.exe"}

    candidates = []
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            pid = proc.info.get("pid")
            if not pid or pid in (0, 4, my_pid):
                continue
            pname = (proc.info.get("name") or "").lower()
            if pname in skip_names:
                continue
            mem_info = proc.info.get("memory_info")
            rss = mem_info.rss if mem_info else 0
            if rss < 20 * 1024 * 1024:
                continue
            candidates.append((rss, pid))
        except Exception:
            continue

    # Trim biggest RAM consumers first with a strict 1.5s budget so it never hangs
    candidates.sort(reverse=True)
    t0 = time.perf_counter()
    for _, pid in candidates:
        if (time.perf_counter() - t0) > 1.5:
            break
        try:
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SET_QUOTA, False, pid)
            if handle:
                try:
                    if psapi.EmptyWorkingSet(handle):
                        trimmed_count += 1
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            continue

    time.sleep(0.1)
    mem_after = psutil.virtual_memory().available
    freed_bytes = max(0, mem_after - mem_before)
    return {
        "trimmed_processes": trimmed_count,
        "freed_mb": round(freed_bytes / (1024 * 1024), 1),
        "available_gb": round(mem_after / (1024 ** 3), 2),
        "percent_used": psutil.virtual_memory().percent,
    }


BACKGROUND_THROTTLE_NAMES = {
    "opera.exe",
    "chrome.exe",
    "msedge.exe",
    "msedgewebview2.exe",
    "discord.exe",
    "spotify.exe",
}


def apply_render_priority_boost(enable: bool = True) -> dict:
    """
    Boosts active rendering/encoding processes (FFmpeg, Remotion, Premiere, Blender, CapCut)
    to HIGH_PRIORITY_CLASS and lowers heavy background browsers to BELOW_NORMAL_PRIORITY_CLASS.
    When enable=False (or when no render is active), restores background apps to NORMAL_PRIORITY_CLASS.
    """
    boosted = []
    throttled = []
    restored = []

    rendering, _ = is_rendering_active()

    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmd = " ".join(proc.info.get("cmdline") or []).lower()
            is_render_proc = name in RENDER_PROCESS_NAMES or (
                name in ("node.exe", "chrome-headless-shell.exe") and ("remotion" in cmd or "render" in cmd)
            )

            if enable and is_render_proc:
                p = psutil.Process(proc.info["pid"])
                if p.nice() != psutil.HIGH_PRIORITY_CLASS:
                    p.nice(psutil.HIGH_PRIORITY_CLASS)
                boosted.append(proc.info.get("name") or name)
            elif name in BACKGROUND_THROTTLE_NAMES and not is_render_proc:
                p = psutil.Process(proc.info["pid"])
                if enable and rendering:
                    if p.nice() != psutil.BELOW_NORMAL_PRIORITY_CLASS:
                        p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                    throttled.append(proc.info.get("name") or name)
                else:
                    if p.nice() == psutil.BELOW_NORMAL_PRIORITY_CLASS:
                        p.nice(psutil.NORMAL_PRIORITY_CLASS)
                        restored.append(proc.info.get("name") or name)
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            continue

    return {
        "rendering_active": rendering,
        "boosted_count": len(boosted),
        "boosted_apps": sorted(set(boosted)),
        "throttled_count": len(throttled),
        "throttled_apps": sorted(set(throttled)),
        "restored_count": len(restored),
    }


import threading

_render_cache = {"ts": 0.0, "active": False, "apps": []}
_gpu_cache = {
    "ts": 0.0,
    "refreshing": False,
    "data": {
        "available": False,
        "name": "GPU",
        "vram_total_mb": 0,
        "vram_used_mb": 0,
        "vram_free_mb": 0,
        "temp_c": None,
        "util_percent": 0,
        "clock_mhz": 0,
        "cpu_temp_c": None,
        "cpu_percent": None,
        "cpu_freq_mhz": None,
        "processes": [],
    },
}


RENDER_CPU_RATIO = 0.05  # 5% of one core
RENDER_GRACE_SECONDS = 60
_render_seen: dict[tuple[int, float], dict] = {}


def _render_label(proc: psutil.Process, raw_name: str) -> str | None:
    name = raw_name.lower()
    if name in RENDER_PROCESS_NAMES:
        return raw_name
    if name == "chrome-headless-shell.exe":
        return "Headless Render"
    if name == "node.exe" and "remotion" in " ".join(proc.cmdline()).lower():
        return "node.exe (Remotion)"
    return None


def is_rendering_active() -> tuple[bool, list[str]]:
    """
    Detects a render in progress: a known program that is really using the CPU.
    A process seen for the first time counts as rendering until it proves idle, and short
    pauses are ignored for RENDER_GRACE_SECONDS. An editor or browser left open does not count.
    """
    now = time.time()
    if (now - _render_cache["ts"]) < 10.0:
        return _render_cache["active"], _render_cache["apps"]

    active = set()
    current = {}
    for proc in psutil.process_iter(["name"]):
        try:
            label = _render_label(proc, proc.info.get("name") or "")
            if not label:
                continue
            key = (proc.pid, proc.create_time())
            cpu = sum(proc.cpu_times()[:2])
        except (psutil.Error, OSError):
            continue
        old = _render_seen.get(key)
        busy_at = now
        if old and cpu - old["cpu"] < (now - old["ts"]) * RENDER_CPU_RATIO:
            busy_at = old["busy_at"]
        current[key] = {"cpu": cpu, "ts": now, "busy_at": busy_at}
        if now - busy_at < RENDER_GRACE_SECONDS:
            active.add(label)
    _render_seen.clear()
    _render_seen.update(current)
    _render_cache.update(ts=now, active=bool(active), apps=sorted(active))
    return _render_cache["active"], _render_cache["apps"]


PROTECTED_SYSTEM_PROCESSES = {
    "system",
    "registry",
    "memcompression",
    "svchost.exe",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "services.exe",
    "lsass.exe",
    "winlogon.exe",
    "dwm.exe",
    "explorer.exe",
    "fontdrvhost.exe",
    "WmiPrvSE.exe",
    "wmiprvse.exe",
    "spoolsv.exe",
    "sihost.exe",
    "taskhostw.exe",
    "ctfmon.exe",
    "runtimebroker.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "audiodg.exe",
}


def get_top_ram_processes(limit: int = 18) -> list[dict]:
    """Lists top RAM-consuming user applications grouped by application name in < 15ms."""
    grouped = {}
    my_pid = os.getpid()
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            pid = proc.info["pid"]
            if pid == my_pid or pid in (0, 4):
                continue
            name = proc.info["name"] or "Desconhecido"
            name_low = name.lower()
            if name_low in PROTECTED_SYSTEM_PROCESSES:
                continue
            mem = proc.info["memory_info"].rss if proc.info.get("memory_info") else 0
            if mem < 5 * 1024 * 1024:
                continue
            is_headless = name_low == "chrome-headless-shell.exe"
            key = f"{name} [Headless/Render]" if is_headless else name
            if key not in grouped:
                grouped[key] = {
                    "display_name": key,
                    "raw_name": name,
                    "pids": [],
                    "rss_bytes": 0,
                    "is_headless": is_headless,
                    "is_candidate": name_low in ZOMBIE_CANDIDATE_NAMES or is_headless,
                }
            grouped[key]["pids"].append(pid)
            grouped[key]["rss_bytes"] += mem
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    rows = sorted(grouped.values(), key=lambda x: x["rss_bytes"], reverse=True)[:limit]
    for r in rows:
        r["ram_mb"] = round(r["rss_bytes"] / (1024 * 1024), 1)
        r["count"] = len(r["pids"])
    return rows


def inspect_process_details(pids: list[int]) -> list[dict]:
    """Returns detailed info (exe path, cmdline, individual RAM) for a group of PIDs."""
    details = []
    for pid in pids:
        try:
            p = psutil.Process(pid)
            exe = ""
            try:
                exe = p.exe()
            except Exception:
                pass
            cmd = ""
            try:
                cmd = " ".join(p.cmdline()[:4])
            except Exception:
                pass
            rss = p.memory_info().rss
            details.append(
                {
                    "pid": pid,
                    "name": p.name(),
                    "exe": exe or cmd or p.name(),
                    "ram_mb": round(rss / (1024 * 1024), 1),
                    "rss_bytes": rss,
                }
            )
        except Exception:
            pass
    details.sort(key=lambda x: x["rss_bytes"], reverse=True)
    return details


def kill_process_group(pids: list[int]) -> tuple[int, int]:
    """Terminates a list of PIDs safely and returns (killed_count, freed_mb)."""
    freed = 0
    killed = 0
    my_pid = os.getpid()
    for pid in pids:
        if pid == my_pid:
            continue
        try:
            p = psutil.Process(pid)
            if p.name().lower() in PROTECTED_SYSTEM_PROCESSES:
                continue
            rss = p.memory_info().rss
            p.terminate()
            freed += rss
            killed += 1
        except Exception:
            pass
    return killed, round(freed / (1024 * 1024), 1)


# Only these programs can ever be treated as abandoned. Everything else is left alone.
ORPHAN_WORKER_NAMES = {"node.exe", "ffmpeg.exe", "ffprobe.exe", "chrome-headless-shell.exe"}
AUTOMATION_BROWSER_NAMES = {"chrome.exe", "msedge.exe", "chromium.exe"}
AUTOMATION_MARKERS = ("puppeteer_dev_chrome_profile", "ms-playwright", "playwright_chromiumdev_profile")
ORPHAN_IDLE_SECONDS = 180
ORPHAN_IDLE_CPU_RATIO = 0.005


class OrphanTracker:
    """
    Finds worker processes that were really abandoned. All of these must be true:
    - the name is in the short worker list (or it is a browser started by automation);
    - the parent process is gone (a reused parent PID counts as gone);
    - the whole process tree used almost no CPU for ORPHAN_IDLE_SECONDS;
    - nothing in the tree has a visible window or listens on a network port.
    Idle time is measured between calls to update(), so a first look never condemns anything.
    """

    def __init__(self, idle_seconds: float = ORPHAN_IDLE_SECONDS):
        self.idle_seconds = idle_seconds
        self._lock = threading.Lock()
        self._seen: dict[tuple[int, float], dict] = {}

    @staticmethod
    def _parent_is_gone(proc: psutil.Process) -> bool:
        ppid = proc.ppid()
        if ppid in (0, 4):
            return False
        try:
            return psutil.Process(ppid).create_time() > proc.create_time() + 1.0
        except psutil.NoSuchProcess:
            return True
        except psutil.AccessDenied:
            return False

    @staticmethod
    def _is_worker(proc: psutil.Process, name: str) -> bool:
        if name in ORPHAN_WORKER_NAMES:
            return True
        if name in AUTOMATION_BROWSER_NAMES:
            cmd = " ".join(proc.cmdline()).lower()
            return any(m in cmd for m in AUTOMATION_MARKERS)
        return False

    def update(self) -> list[dict]:
        """Takes one CPU sample and returns the processes confirmed as abandoned."""
        with self._lock:
            now = time.time()
            visible = visible_window_pids()
            current = {}
            confirmed = []
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    name = (proc.info.get("name") or "").lower()
                    if name not in ORPHAN_WORKER_NAMES and name not in AUTOMATION_BROWSER_NAMES:
                        continue
                    if not self._parent_is_gone(proc) or not self._is_worker(proc, name):
                        continue
                    tree = [proc] + proc.children(recursive=True)
                    if any(p.pid in visible or _listens_on_port(p) for p in tree):
                        continue
                    cpu = sum(sum(p.cpu_times()[:2]) for p in tree)
                    ram = sum(p.memory_info().rss for p in tree)
                    key = (proc.pid, proc.create_time())
                except (psutil.Error, OSError):
                    continue  # What cannot be inspected is never condemned

                old = self._seen.get(key)
                idle_since = now
                if old:
                    used = cpu - old["cpu"]
                    elapsed = max(0.001, now - old["ts"])
                    # A child that exits lowers the total: that is activity too.
                    if 0 <= used <= elapsed * ORPHAN_IDLE_CPU_RATIO:
                        idle_since = old["idle_since"]
                current[key] = {"cpu": cpu, "ts": now, "idle_since": idle_since}
                if now - idle_since >= self.idle_seconds:
                    confirmed.append(
                        {
                            "pid": key[0],
                            "create_time": key[1],
                            "name": proc.info["name"],
                            "count": len(tree),
                            "ram_mb": round(ram / (1024 * 1024), 1),
                            "idle_minutes": int((now - idle_since) // 60),
                        }
                    )
            self._seen = current
            confirmed.sort(key=lambda x: x["ram_mb"], reverse=True)
            return confirmed

    def kill_confirmed(self) -> tuple[int, float, list[str]]:
        """Re-checks every candidate right now, then ends it with its children."""
        killed = 0
        freed = 0.0
        names = []
        for item in self.update():
            try:
                if psutil.Process(item["pid"]).create_time() != item["create_time"]:
                    continue
            except psutil.Error:
                continue
            count, mb = kill_process_tree_group([item["pid"]], item["name"])
            if count:
                killed += count
                freed += mb
                names.append(item["name"])
        return killed, round(freed, 1), names


def _listens_on_port(proc: psutil.Process) -> bool:
    get = getattr(proc, "net_connections", None) or proc.connections
    return any(c.status == psutil.CONN_LISTEN for c in get(kind="inet"))


def visible_window_pids() -> set[int]:
    """PIDs that own a visible top-level window with a title."""
    pids: set[int] = set()
    try:
        user32 = ctypes.windll.user32
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                pids.add(pid.value)
            return True

        user32.EnumWindows(enum_proc(callback), 0)
    except Exception:
        pass
    return pids


orphan_tracker = OrphanTracker()


def kill_orphan_render_workers() -> tuple[int, float]:
    """Ends only the workers confirmed as abandoned. A render in progress is never touched."""
    killed, freed, _names = orphan_tracker.kill_confirmed()
    return killed, freed


class _PDH_FMT_VALUE(ctypes.Structure):
    # The union inside PDH_FMT_COUNTERVALUE is 8-byte aligned
    _fields_ = [("CStatus", ctypes.c_uint32), ("_pad", ctypes.c_uint32), ("doubleValue", ctypes.c_double)]


class _PDH_FMT_ITEM(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PDH_FMT_VALUE)]


_pdh_state: dict = {"query": None, "counter": None, "failed": False}


def kelvin_tenths_to_celsius(raw: float) -> int | None:
    """Converts the counter's tenths of a kelvin, rejecting readings no laptop CPU can have."""
    celsius = round(raw / 10.0 - 273.15)
    return int(celsius) if 5 <= celsius <= 115 else None


def read_cpu_temperature() -> int | None:
    """Hottest Windows thermal zone in Celsius, or None when the PC does not report one."""
    if _pdh_state["failed"]:
        return None
    try:
        pdh = ctypes.windll.pdh
        if _pdh_state["query"] is None:
            query = ctypes.c_void_p()
            counter = ctypes.c_void_p()
            path = "\\Thermal Zone Information(*)\\High Precision Temperature"
            if pdh.PdhOpenQueryW(None, None, ctypes.byref(query)) != 0:
                raise OSError("PdhOpenQuery")
            if pdh.PdhAddEnglishCounterW(query, ctypes.c_wchar_p(path), None, ctypes.byref(counter)) != 0:
                pdh.PdhCloseQuery(query)
                raise OSError("PdhAddEnglishCounter")
            _pdh_state["query"] = query
            _pdh_state["counter"] = counter
        if pdh.PdhCollectQueryData(_pdh_state["query"]) != 0:
            return None
        size = wintypes.DWORD(0)
        count = wintypes.DWORD(0)
        fmt_double = 0x00000200
        pdh.PdhGetFormattedCounterArrayW(
            _pdh_state["counter"], fmt_double, ctypes.byref(size), ctypes.byref(count), None
        )
        if not size.value:
            return None
        buf = (ctypes.c_byte * size.value)()
        if pdh.PdhGetFormattedCounterArrayW(
            _pdh_state["counter"], fmt_double, ctypes.byref(size), ctypes.byref(count), ctypes.byref(buf)
        ):
            return None
        items = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_ITEM))
        temps = [
            kelvin_tenths_to_celsius(items[i].FmtValue.doubleValue)
            for i in range(count.value)
            if items[i].FmtValue.CStatus in (0, 1)
        ]
        return max((t for t in temps if t is not None), default=None)
    except Exception:
        _pdh_state["failed"] = True
        return None


def _refresh_gpu_telemetry_bg() -> None:
    try:
        info = dict(_gpu_cache["data"])
        # 1. CPU percent & frequency (instant via psutil)
        info["cpu_percent"] = round(psutil.cpu_percent(interval=0.2), 1)
        try:
            cf = psutil.cpu_freq()
            if cf:
                info["cpu_freq_mhz"] = int(cf.current)
        except Exception:
            pass

        # 2. GPU telemetry + core clock via nvidia-smi
        try:
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,memory.used,memory.free,temperature.gpu,utilization.gpu,clocks.gr",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
                creationflags=CREATE_NO_WINDOW,
            )
            if res.returncode == 0 and res.stdout.strip():
                line = res.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 6:
                    info["available"] = True
                    info["name"] = parts[0]
                    info["vram_total_mb"] = int(float(parts[1]))
                    info["vram_used_mb"] = int(float(parts[2]))
                    info["vram_free_mb"] = int(float(parts[3]))
                    info["temp_c"] = int(float(parts[4]))
                    info["util_percent"] = int(float(parts[5]))
                    if len(parts) >= 7 and parts[6].replace(".", "", 1).isdigit():
                        info["clock_mhz"] = int(float(parts[6]))
        except Exception:
            pass

        # 3. CPU thermal zone, read in this process (no PowerShell per sample)
        info["cpu_temp_c"] = read_cpu_temperature()

        _gpu_cache["data"] = info
    except Exception:
        pass
    finally:
        _gpu_cache["ts"] = time.time()
        _gpu_cache["refreshing"] = False


def get_gpu_telemetry() -> dict:
    """
    Returns GPU + CPU + System thermal telemetry instantaneously from cache (<0.1ms)
    and triggers a non-blocking background refresh at most once every 8s.
    """
    now = time.time()
    if not _gpu_cache["refreshing"] and (now - _gpu_cache["ts"]) > 8.0:
        _gpu_cache["refreshing"] = True
        threading.Thread(target=_refresh_gpu_telemetry_bg, daemon=True).start()
    return _gpu_cache["data"]


_root_files_cache: dict = {"ts": 0.0, "data": None}


def get_system_root_files_info() -> dict:
    """Checks the exact size of C:\\pagefile.sys and C:\\hiberfil.sys (at most once a minute)."""
    if _root_files_cache["data"] and time.time() - _root_files_cache["ts"] < 60:
        return _root_files_cache["data"]
    result = {"pagefile_gb": 0.0, "hiberfil_gb": 0.0}
    try:
        for entry in os.scandir("C:\\"):
            name_low = entry.name.lower()
            if name_low == "pagefile.sys":
                result["pagefile_gb"] = round(entry.stat(follow_symlinks=False).st_size / (1024 ** 3), 2)
            elif name_low == "hiberfil.sys":
                result["hiberfil_gb"] = round(entry.stat(follow_symlinks=False).st_size / (1024 ** 3), 2)
    except Exception:
        pass
    _root_files_cache.update(ts=time.time(), data=result)
    return result


def is_user_admin() -> bool:
    """Checks if the current process has Windows Administrator privileges."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def open_windows_system_tool(tool_id: str) -> tuple[bool, str]:
    """Opens native Windows system management tools directly from the app."""
    tools = {
        "taskmgr": ("taskmgr.exe", "Gerenciador de Tarefas aberto."),
        "diskmgmt": ("diskmgmt.msc", "Gerenciador de Discos e Partições aberto."),
        "storagesense": ("ms-settings:storagesense", "Configurações de Armazenamento do Windows abertas."),
        "gpu_settings": ("ms-settings:display-advancedgraphics", "Configurações Avançadas de GPU do Windows abertas."),
        "powercfg": ("powercfg.cpl", "Opções de Energia do Windows abertas."),
        "cleanmgr": ("cleanmgr.exe", "Limpeza de Disco Nativa do Windows aberta."),
    }
    if tool_id not in tools:
        return False, "Ferramenta desconhecida."
    target, msg = tools[tool_id]
    try:
        os.startfile(target)
        return True, msg
    except Exception as e:
        return False, str(e)


def run_admin_command(command: str, args: str) -> bool:
    """Runs an elevated command with Windows UAC prompt (ShellExecuteW 'runas')."""
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", command, args, None, 1)
        return int(ret) > 32
    except Exception:
        return False


def disable_hibernation_admin() -> bool:
    """Disables Windows Hibernation (deletes C:\\hiberfil.sys and frees ~12.5 GB immediately)."""
    return run_admin_command("cmd.exe", "/c powercfg -h off")


def enable_hibernation_admin() -> bool:
    """Re-enables Windows Hibernation if requested."""
    return run_admin_command("cmd.exe", "/c powercfg -h on")


def shrink_pagefile_admin(initial_mb: int = 4096, max_mb: int = 8192) -> bool:
    """
    Configures C: pagefile.sys to a controlled size (4 GB - 8 GB instead of bloated 37.6 GB)
    on a 32 GB RAM machine. Takes effect on next reboot and frees ~29.5 GB of SSD.
    """
    ps_script = (
        "$cs = Get-CimInstance Win32_ComputerSystem; "
        "if ($cs.AutomaticManagedPagefile) { "
        "Set-CimInstance -InputObject $cs -Property @{AutomaticManagedPagefile=$false} "
        "}; "
        "$pf = Get-CimInstance Win32_PageFileSetting | Where-Object { $_.Name -like 'C:*' }; "
        f"if ($pf) {{ Set-CimInstance -InputObject $pf -Property @{{InitialSize={initial_mb}; MaximumSize={max_mb}}} }} "
        f"else {{ New-CimInstance -ClassName Win32_PageFileSetting -Property @{{Name='C:\\pagefile.sys'; InitialSize={initial_mb}; MaximumSize={max_mb}}} }}; "
        "Write-Host 'Pagefile ajustado com sucesso para 4GB-8GB! Reinicie o PC para liberar ~30 GB no SSD.' -ForegroundColor Green; "
        "Pause"
    )
    return run_admin_command("powershell.exe", f'-NoProfile -ExecutionPolicy Bypass -Command "{ps_script}"')


def run_ssd_trim_admin() -> bool:
    """Runs NVMe TRIM optimization on C: drive."""
    ps_script = (
        "Optimize-Volume -DriveLetter C -ReTrim -Verbose; "
        "Write-Host 'TRIM do SSD concluido com sucesso!' -ForegroundColor Green; "
        "Start-Sleep -Seconds 3"
    )
    return run_admin_command("powershell.exe", f'-NoProfile -ExecutionPolicy Bypass -Command "{ps_script}"')


def reset_gpu_driver_admin() -> bool:
    """Restarts display drivers safely via pnputil."""
    ps_script = (
        "Get-PnpDevice -Class Display -Status OK | ForEach-Object { "
        "pnputil /restart-device $_.InstanceId "
        "}; "
        "Write-Host 'Drivers de GPU reiniciados com sucesso!' -ForegroundColor Green; "
        "Start-Sleep -Seconds 2"
    )
    return run_admin_command("powershell.exe", f'-NoProfile -ExecutionPolicy Bypass -Command "{ps_script}"')


def free_onedrive_local_cache(folder_path: str) -> tuple[bool, str]:
    """
    Uses Windows 'attrib +U -P /s' on a OneDrive folder to mark synced files as Cloud-Only
    (frees local SSD space without deleting anything from OneDrive cloud).
    """
    if not os.path.exists(folder_path):
        return False, "Pasta do OneDrive não encontrada."
    try:
        subprocess.run(
            ["attrib", "+U", "-P", f"{folder_path}\\*", "/S", "/D"],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        return True, "Arquivos sincronizados marcados como 'Somente Nuvem' (espaço local liberado sem apagar da nuvem)."
    except Exception as e:
        return False, str(e)


# =============================================================================
# 5 NEW GENERAL PC / GAMER / STARTUP / DNS / DEBLOATER / BATTERY & THERMAL TOOLS
# =============================================================================
import socket
import winreg

GAME_PROCESS_NAMES = {
    "valorant-win64-shipping.exe",
    "valorant.exe",
    "cs2.exe",
    "robloxplayerbeta.exe",
    "gta5.exe",
    "fortniteclient-win64-shipping.exe",
    "r5apex.exe",
    "overwatch.exe",
    "cod.exe",
    "eldenring.exe",
    "cyberpunk2077.exe",
    "javaw.exe",
    "minecraft.windows.exe",
    "league of legends.exe",
    "dota2.exe",
}


def activate_gamer_mode(enable: bool = True) -> dict:
    """
    1. Flushes DNS cache for stable ping
    2. Switches Windows power plan to High Performance (when enable=True) or Balanced
    3. Boosts any running game to HIGH_PRIORITY_CLASS and lowers background browsers
    4. Trims idle RAM via EmptyWorkingSet
    """
    try:
        subprocess.run(["ipconfig", "/flushdns"], capture_output=True, timeout=3, creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass

    scheme = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c" if enable else "381b4222-f694-41f0-9685-ff5bb260df2e"
    try:
        subprocess.run(["powercfg", "/setactive", scheme], capture_output=True, timeout=3, creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass

    boosted_games = []
    throttled_bg = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            raw_name = proc.info.get("name") or ""
            nl = raw_name.lower()
            if nl in GAME_PROCESS_NAMES:
                p = psutil.Process(proc.info["pid"])
                p.nice(psutil.HIGH_PRIORITY_CLASS if enable else psutil.NORMAL_PRIORITY_CLASS)
                boosted_games.append(raw_name)
            elif nl in BACKGROUND_THROTTLE_NAMES:
                p = psutil.Process(proc.info["pid"])
                p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if enable else psutil.NORMAL_PRIORITY_CLASS)
                throttled_bg.append(raw_name)
        except Exception:
            continue

    ram_res = optimize_system_ram() if enable else {"freed_mb": 0, "available_gb": round(psutil.virtual_memory().available / (1024 ** 3), 2)}
    apply_debloat_tweak("game_dvr", True)

    if enable:
        games_txt = f"Jogos em Alta Prioridade: {', '.join(set(boosted_games))} | " if boosted_games else ""
        return {
            "title": "🎮 Modo Gamer (FPS & Ping Boost) Ativado!",
            "message": f"{games_txt}DNS limpo, Energia em Desempenho Máximo, Game DVR desativado e {ram_res['available_gb']} GB de RAM livres!",
        }
    return {
        "title": "⚖️ Modo Normal Restaurado",
        "message": "Prioridades de processos e plano de energia equilibrado restaurados.",
    }


def get_startup_apps() -> list[dict]:
    """
    Lists Windows Startup apps from HKCU\\...\\Run and DarkBooster's disabled backup key,
    plus Startup folder items.
    """
    apps = []
    run_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    disabled_path = r"Software\DarkBooster\DisabledStartup"

    # 1. Active HKCU Run entries
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_path, 0, winreg.KEY_READ)
        i = 0
        while True:
            try:
                name, val, _ = winreg.EnumValue(key, i)
                apps.append(
                    {
                        "name": name,
                        "command": str(val),
                        "enabled": True,
                        "source": "HKCU",
                    }
                )
                i += 1
            except OSError:
                break
        winreg.CloseKey(key)
    except Exception:
        pass

    # 2. Disabled HKCU Run entries (stored safely in Software\DarkBooster\DisabledStartup)
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, disabled_path, 0, winreg.KEY_READ)
        i = 0
        while True:
            try:
                name, val, _ = winreg.EnumValue(key, i)
                apps.append(
                    {
                        "name": name,
                        "command": str(val),
                        "enabled": False,
                        "source": "HKCU",
                    }
                )
                i += 1
            except OSError:
                break
        winreg.CloseKey(key)
    except Exception:
        pass

    # 3. Active Startup Folder shortcuts
    startup_folder = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
    disabled_folder = os.path.join(os.environ.get("APPDATA", ""), "DarkBooster_DisabledStartup")
    if os.path.exists(startup_folder):
        for e in os.scandir(startup_folder):
            if e.name.lower() == "desktop.ini":
                continue
            apps.append(
                {
                    "name": e.name,
                    "command": e.path,
                    "enabled": True,
                    "source": "FOLDER",
                }
            )
    if os.path.exists(disabled_folder):
        for e in os.scandir(disabled_folder):
            if e.name.lower() == "desktop.ini":
                continue
            apps.append(
                {
                    "name": e.name,
                    "command": e.path,
                    "enabled": False,
                    "source": "FOLDER",
                }
            )

    apps.sort(key=lambda x: (not x["enabled"], x["name"].lower()))
    return apps


def toggle_startup_app(name: str, enable: bool, source: str = "HKCU") -> tuple[bool, str]:
    """Enables or disables a startup app losslessly so it can always be re-enabled."""
    run_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    disabled_path = r"Software\DarkBooster\DisabledStartup"

    try:
        if source == "FOLDER":
            startup_folder = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
            disabled_folder = os.path.join(os.environ.get("APPDATA", ""), "DarkBooster_DisabledStartup")
            os.makedirs(disabled_folder, exist_ok=True)
            src = os.path.join(disabled_folder if enable else startup_folder, name)
            dst = os.path.join(startup_folder if enable else disabled_folder, name)
            if os.path.exists(src):
                os.replace(src, dst)
            return True, f"'{name}' {'ativado' if enable else 'desativado'} na inicialização do Windows."

        # HKCU Registry toggle
        src_key_path = disabled_path if enable else run_path
        dst_key_path = run_path if enable else disabled_path

        src_key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, src_key_path)
        dst_key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, dst_key_path)
        val, reg_type = winreg.QueryValueEx(src_key, name)
        winreg.SetValueEx(dst_key, name, 0, reg_type, val)
        winreg.DeleteValue(src_key, name)
        winreg.CloseKey(src_key)
        winreg.CloseKey(dst_key)
        return True, f"'{name}' {'ativado' if enable else 'desativado'} na inicialização do Windows."
    except Exception as e:
        return False, str(e)


def benchmark_dns_servers() -> list[dict]:
    """
    Tests real TCP latency (ms) to the top 4 DNS providers in parallel (< 0.4s total).
    """
    providers = [
        {"id": "cloudflare", "name": "Cloudflare DNS (Gamer & Ultra-Rápido)", "primary": "1.1.1.1", "secondary": "1.0.0.1"},
        {"id": "google", "name": "Google Public DNS (Estável Global)", "primary": "8.8.8.8", "secondary": "8.8.4.4"},
        {"id": "quad9", "name": "Quad9 DNS (Segurança & Anti-Malware)", "primary": "9.9.9.9", "secondary": "149.112.112.112"},
        {"id": "opendns", "name": "Cisco OpenDNS (Alta Disponibilidade)", "primary": "208.67.222.222", "secondary": "208.67.220.220"},
    ]

    def ping_ip(ip: str) -> float:
        samples = []
        for _ in range(2):
            t0 = time.perf_counter()
            try:
                with socket.create_connection((ip, 53), timeout=0.6):
                    samples.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                samples.append(999.0)
        return round(min(samples), 1)

    threads = []
    for p in providers:
        def worker(item=p):
            item["ping_ms"] = ping_ip(item["primary"])
        t = threading.Thread(target=worker)
        t.start()
        threads.append(t)

    for t in threads:
        t.join(timeout=1.5)

    providers.sort(key=lambda x: x.get("ping_ms", 999.0))
    if providers:
        providers[0]["is_fastest"] = True
    return providers


def apply_network_dns(provider_id: str) -> tuple[bool, str]:
    """Applies the chosen DNS server or runs a complete network flush/reset."""
    if provider_id == "flush_reset":
        try:
            subprocess.run(["ipconfig", "/flushdns"], capture_output=True, timeout=4, creationflags=CREATE_NO_WINDOW)
            return True, "Cache de DNS limpo (ipconfig /flushdns) e tabelas de rota atualizadas!"
        except Exception as e:
            return False, str(e)

    dns_map = {
        "cloudflare": ("1.1.1.1", "1.0.0.1", "Cloudflare (1.1.1.1)"),
        "google": ("8.8.8.8", "8.8.4.4", "Google (8.8.8.8)"),
        "quad9": ("9.9.9.9", "149.112.112.112", "Quad9 (9.9.9.9)"),
        "opendns": ("208.67.222.222", "208.67.220.220", "OpenDNS (208.67.222.222)"),
    }

    if provider_id == "dhcp":
        ps_cmd = (
            "Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object { "
            "Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ResetServerAddresses "
            "}; ipconfig /flushdns"
        )
        run_admin_command("powershell.exe", f'-NoProfile -ExecutionPolicy Bypass -Command "{ps_cmd}"')
        return True, "DNS restaurado para Automático (Provedor DHCP)!"

    if provider_id not in dns_map:
        return False, "Provedor DNS desconhecido."

    p1, p2, label = dns_map[provider_id]
    ps_cmd = (
        "Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object { "
        f"Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ServerAddresses ('{p1}','{p2}') "
        "}; ipconfig /flushdns"
    )
    run_admin_command("powershell.exe", f'-NoProfile -ExecutionPolicy Bypass -Command "{ps_cmd}"')
    return True, f"DNS {label} aplicado na sua placa de rede ativa!"


DEBLOAT_TWEAKS_DEF = [
    {
        "id": "game_dvr",
        "title": "Desativar Gravação Xbox Game DVR em 2º Plano",
        "desc": "Impede que o Xbox grave a tela escondido, aumentando o FPS em jogos e liberando o encoder NVENC da RTX 4050.",
        "reg_path": r"System\GameConfigStore",
        "reg_name": "GameDVR_Enabled",
        "opt_val": 0,
        "def_val": 1,
        "reg_type": winreg.REG_DWORD,
    },
    {
        "id": "widgets",
        "title": "Desativar Widgets & Notícias Pesadas da Barra de Tarefas",
        "desc": "Evita que o processo Widgets.exe (WebView2) consuma ~250 MB de RAM e rede com notícias do MSN.",
        "reg_path": r"Software\Microsoft\Windows\CurrentVersion\Dsh",
        "reg_name": "TaskbarDa",
        "opt_val": 0,
        "def_val": 1,
        "reg_type": winreg.REG_DWORD,
    },
    {
        "id": "bing_start",
        "title": "Desativar Busca Web do Bing no Menu Iniciar",
        "desc": "Faz a pesquisa do Menu Iniciar do Windows 11 abrir instantaneamente buscando apenas arquivos locais.",
        "reg_path": r"Software\Policies\Microsoft\Windows\Explorer",
        "reg_name": "DisableSearchBoxSuggestions",
        "opt_val": 1,
        "def_val": 0,
        "reg_type": winreg.REG_DWORD,
    },
    {
        "id": "telemetry_ads",
        "title": "Bloquear ID de Anúncios e Sugestões Patrocinadas da Microsoft",
        "desc": "Desativa rastreamento de anúncios personalizados e sugestões no Windows Explorer.",
        "reg_path": r"Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo",
        "reg_name": "Enabled",
        "opt_val": 0,
        "def_val": 1,
        "reg_type": winreg.REG_DWORD,
    },
    {
        "id": "fast_menus",
        "title": "Resposta Instantânea de Menus (Zero Atraso Visual)",
        "desc": "Reduz o tempo de espera de menus do Windows de 400ms para 10ms.",
        "reg_path": r"Control Panel\Desktop",
        "reg_name": "MenuShowDelay",
        "opt_val": "10",
        "def_val": "400",
        "reg_type": winreg.REG_SZ,
    },
]


def get_debloat_tweaks() -> list[dict]:
    """Reads the current status of the 5 safe Windows 11 performance/debloat tweaks."""
    results = []
    for t in DEBLOAT_TWEAKS_DEF:
        is_opt = False
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, t["reg_path"], 0, winreg.KEY_READ)
            val, _ = winreg.QueryValueEx(key, t["reg_name"])
            winreg.CloseKey(key)
            is_opt = str(val) == str(t["opt_val"])
        except Exception:
            is_opt = False

        results.append(
            {
                "id": t["id"],
                "title": t["title"],
                "desc": t["desc"],
                "optimized": is_opt,
            }
        )
    return results


def apply_debloat_tweak(tweak_id: str, optimize: bool = True) -> tuple[bool, str]:
    """Applies or reverts a Windows 11 debloat tweak in HKCU."""
    if tweak_id == "all":
        for t in DEBLOAT_TWEAKS_DEF:
            apply_debloat_tweak(t["id"], True)
        return True, "Todos os 5 Tweaks Seguros de Desempenho & Anti-Telemetria foram ativados!"

    for t in DEBLOAT_TWEAKS_DEF:
        if t["id"] == tweak_id:
            try:
                key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, t["reg_path"])
                target_val = t["opt_val"] if optimize else t["def_val"]
                winreg.SetValueEx(key, t["reg_name"], 0, t["reg_type"], target_val)
                winreg.CloseKey(key)
                # Extra key for GameDVR
                if tweak_id == "game_dvr":
                    k2 = winreg.CreateKey(
                        winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\GameDVR"
                    )
                    winreg.SetValueEx(k2, "AppCaptureEnabled", 0, winreg.REG_DWORD, 0 if optimize else 1)
                    winreg.CloseKey(k2)
                return True, f"'{t['title']}' {'ativado' if optimize else 'revertido ao padrão'}!"
            except Exception as e:
                return False, str(e)
    return False, "Tweak não encontrado."


_battery_health_cache = {
    "ts": 0.0,
    "health_pct": None,
    "design_mwh": 0,
    "full_mwh": 0,
    "active_mode": "balanced",
    "fan_mode": "auto",
    "fan_speed": 75,
}


def get_battery_and_thermal_status() -> dict:
    """
    Returns live battery charge %, AC plug status, real battery wear/health %,
    GPU temperature, active thermal/power mode, and Acer NitroSense fan state.
    """
    bat = psutil.sensors_battery()
    percent = round(bat.percent, 1) if bat else 100.0
    plugged = bool(bat.power_plugged) if bat else True

    now = time.time()
    if (now - _battery_health_cache["ts"]) > 120.0:
        _battery_health_cache["ts"] = now
        try:
            ps_cmd = (
                "$s = Get-CimInstance -Namespace root\\wmi -ClassName BatteryStaticData -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty DesignedCapacity; "
                "$f = Get-CimInstance -Namespace root\\wmi -ClassName BatteryFullChargedCapacity -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullChargedCapacity; "
                "Write-Output \"$s,$f\""
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=2.5,
                creationflags=CREATE_NO_WINDOW,
            )
            if res.returncode == 0 and "," in res.stdout.strip():
                p1, p2 = res.stdout.strip().split(",", 1)
                if p1.strip().isdigit() and p2.strip().isdigit():
                    d_val = int(p1.strip())
                    f_val = int(p2.strip())
                    if d_val > 0 and f_val > 0:
                        _battery_health_cache["design_mwh"] = d_val
                        _battery_health_cache["full_mwh"] = f_val
                        _battery_health_cache["health_pct"] = round(min(100.0, (f_val / d_val) * 100.0), 1)
        except Exception:
            pass

    gpu = get_gpu_telemetry()
    return {
        "charge_percent": percent,
        "power_plugged": plugged,
        "health_percent": _battery_health_cache["health_pct"],
        "design_mwh": _battery_health_cache["design_mwh"],
        "full_mwh": _battery_health_cache["full_mwh"],
        "gpu_temp_c": gpu.get("temp_c"),
        "active_mode": _battery_health_cache["active_mode"],
        "fan_mode": _battery_health_cache["fan_mode"],
        "fan_speed": _battery_health_cache["fan_speed"],
    }


FAN_MODE_CODES = {"auto": 1, "max": 2, "custom": 3}
FAN_GROUP = 0x0009  # CPU fan (bit 0) + GPU fan (bit 3)


def build_fan_script(fan_mode: str, speed: int) -> str:
    """
    PowerShell that sends the command to AcerGamingFunction, then reads mode, speed and RPM back.
    The low byte of every answer is the firmware status: 0 means accepted.
    """
    code = FAN_MODE_CODES[fan_mode]
    behavior = (code << 16) | (code << 22) | FAN_GROUP
    speeds = ""
    if fan_mode == "custom":
        for fan_id in (0x01, 0x04):
            speeds += f"$out.set += [uint64](Call 'SetGamingFanSpeed' ([uint64]{(speed << 8) | fan_id})); "
    return (
        "$ErrorActionPreference = 'Stop'; "
        "$i = Get-CimInstance -Namespace root\\wmi -ClassName AcerGamingFunction | Select-Object -First 1; "
        "if (-not $i) { throw 'AcerGamingFunction ausente' }; "
        "function Call($m, $v) { (Invoke-CimMethod -InputObject $i -MethodName $m -Arguments @{gmInput = $v}).gmOutput }; "
        "function Rpm { @(0x0201, 0x0601) | ForEach-Object { try { [uint64](Call 'GetGamingSysInfo' ([uint32]$_)) } catch { $null } } }; "
        "$out = @{ set = @(); before = @(Rpm) }; "
        f"$out.set += [uint64](Call 'SetGamingFanBehavior' ([uint64]{behavior})); "
        f"{speeds}"
        "Start-Sleep -Milliseconds 2500; "
        f"$out.mode = [uint64](Call 'GetGamingFanBehavior' ([uint32]{FAN_GROUP})); "
        "$out.speed = @(0x01, 0x04 | ForEach-Object { [uint64](Call 'GetGamingFanSpeed' ([uint32]$_)) }); "
        "$out.after = @(Rpm); "
        "$out | ConvertTo-Json -Compress"
    )


def _sensor_rpm(raw) -> int | None:
    """Sensor answers carry the status in bits 0-7 and the value in bits 8-23."""
    if raw is None or int(raw) & 0xFF:
        return None
    return (int(raw) >> 8) & 0xFFFF


def evaluate_fan_result(fan_mode: str, speed: int, data: dict) -> tuple[bool, str]:
    """Decides from the firmware's own answers whether the fans really took the command."""
    if any(int(v) & 0xFF for v in data["set"]):
        return False, "⚠️ A BIOS recusou o comando da ventoinha. Nada mudou."
    raw = int(data["mode"])
    if raw & 0xFF:
        return False, "⚠️ O comando foi enviado, mas a BIOS não deixou conferir o resultado."
    modes = {(raw >> 8) & 0b11, (raw >> 14) & 0b11}
    if modes != {FAN_MODE_CODES[fan_mode]}:
        return False, "⚠️ A BIOS voltou para outro modo logo depois do comando. O NitroSense aberto pode causar isso."
    if fan_mode == "custom":
        got = [(int(v) >> 8) & 0xFF for v in data["speed"] if not int(v) & 0xFF]
        if len(got) != 2 or any(abs(g - speed) > 5 for g in got):
            return False, f"⚠️ A BIOS aceitou o modo manual, mas não a velocidade de {speed}%."

    after = [_sensor_rpm(v) for v in data.get("after", [])]
    before = [_sensor_rpm(v) for v in data.get("before", [])]
    label = {"auto": "Automático", "max": "Máximo", "custom": f"Manual {speed}%"}[fan_mode]
    if len(after) == 2 and None not in after:
        rpm = f"CPU {after[0]} RPM, GPU {after[1]} RPM"
        if len(before) == 2 and None not in before:
            rpm += f" (antes: {before[0]} e {before[1]})"
        return True, f"Modo {label} confirmado pela BIOS. {rpm}."
    return True, f"Modo {label} confirmado pela BIOS. Este notebook não informou a rotação."


def set_nitrosense_fan_mode(fan_mode: str, custom_speed: int = 75) -> tuple[bool, str, bool]:
    """
    Controls the Acer Nitro fans. Returns (ok, message, needs_admin).
    Success is reported only after the firmware confirms the new mode.
    """
    if fan_mode == "open_app":
        ps_launch = (
            "$pkg = Get-AppxPackage *NitroSense* | Select-Object -First 1; "
            "if ($pkg) { Start-Process \"shell:AppsFolder\\$($pkg.PackageFamilyName)!App\" }"
        )
        subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", ps_launch],
            creationflags=CREATE_NO_WINDOW,
        )
        return True, "Abrindo o NitroSense...", False

    if fan_mode not in FAN_MODE_CODES:
        return False, "Modo de ventoinha desconhecido.", False
    speed = max(30, min(100, int(custom_speed)))
    if not is_user_admin():
        return False, "O Windows só libera as ventoinhas com o Modo Admin. Ative uma vez e tente de novo.", True

    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", build_fan_script(fan_mode, speed)],
            capture_output=True,
            text=True,
            timeout=15.0,
            creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode != 0 or not res.stdout.strip():
            err = (res.stderr or "sem resposta").strip()
            return False, f"⚠️ O comando da ventoinha falhou: {err[:140]}", False
        ok, msg = evaluate_fan_result(fan_mode, speed, json.loads(res.stdout.strip().splitlines()[-1]))
    except subprocess.TimeoutExpired:
        return False, "⚠️ A BIOS não respondeu ao comando da ventoinha em 15 segundos.", False
    except (ValueError, KeyError, TypeError, OSError) as e:
        return False, f"⚠️ Resposta inesperada da ventoinha: {e}", False

    if ok:
        _battery_health_cache["fan_mode"] = fan_mode
        _battery_health_cache["fan_speed"] = speed
    return ok, msg, False


def set_power_thermal_mode(mode_id: str) -> tuple[bool, str]:
    """Switches Windows power & thermal plan between Cool/Quiet (85%), Balanced Ryzen-Cool (99%), and Turbo Max (100%)."""
    modes = {
        "cool": ("a1841308-3541-4fab-bc81-f71556f20b4a", "85", "❄️ Modo Frio & Silencioso ativado (CPU máx 85% — super frio e silencioso)."),
        "balanced": ("381b4222-f694-41f0-9685-ff5bb260df2e", "99", "⚖️ Modo Equilibrado Ryzen-Frio ativado (CPU máx 99% — elimina picos de 95°C)."),
        "turbo": ("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "100", "🔥 Modo Turbo Desempenho Máximo ativado (100% Boost na CPU e RTX 4050)!"),
    }
    if mode_id not in modes:
        return False, "Modo desconhecido."
    guid, max_pct, msg = modes[mode_id]
    try:
        subprocess.run(["powercfg", "/setactive", guid], capture_output=True, timeout=3, creationflags=CREATE_NO_WINDOW)
        subprocess.run(
            ["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_PROCESSOR", "PROCTHROTTLEMIN", "5"],
            capture_output=True,
            timeout=2,
            creationflags=CREATE_NO_WINDOW,
        )
        subprocess.run(
            ["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_PROCESSOR", "PROCTHROTTLEMAX", max_pct],
            capture_output=True,
            timeout=2,
            creationflags=CREATE_NO_WINDOW,
        )
        subprocess.run(["powercfg", "/setactive", "SCHEME_CURRENT"], capture_output=True, timeout=2, creationflags=CREATE_NO_WINDOW)
        _battery_health_cache["active_mode"] = mode_id
        return True, msg
    except Exception as e:
        return False, str(e)


# =============================================================================
# v3.0 KERNEL MEMORY ENGINE (STANDBY LIST PURGE), ZOMBIE HUNTER, FREEZE & FILE UNLOCKER
# =============================================================================
_frozen_process_names: set[str] = set()

BACKGROUND_APP_LABELS = {
    "widgetboard.exe": "Widget Windows 11",
    "widgets.exe": "Widget Windows 11",
    "systemsettings.exe": "App UWP Suspenso",
    "nvidia overlay.exe": "Overlay NVIDIA",
    "nitrosense.exe": "Acer NitroSense (Pesado)",
    "searchhost.exe": "Busca Bing / Indexador",
    "whatsapp.root.exe": "WhatsApp em 2º Plano",
    "microsoftedgeupdate.exe": "Updater em 2º Plano",
    "adobeipcbroker.exe": "Adobe Background",
    "ccxprocess.exe": "Adobe Creative Cloud",
    "coresync.exe": "Adobe Sync",
    "epicwebhelper.exe": "Epic Launcher Web",
    "steamwebhelper.exe": "Steam Web Helper",
    "riotclientservices.exe": "Riot Client 2º Plano",
    "riotclientux.exe": "Riot Client UI",
    "phoneexperiencehost.exe": "Vincular ao Celular",
    "xboxpcapp.exe": "Xbox App 2º Plano",
    "gamebar.exe": "Xbox Game Bar",
    "onedrive.exe": "OneDrive Sync",
    "filecoauth.exe": "OneDrive CoAuth",
}

VM_MEMORY_NAMES = {
    "vmmem",
    "vmmemwsl",
    "vmmem.exe",
    "vmwp.exe",
    "virtualboxvm.exe",
}


class _PERFORMANCE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", wintypes.DWORD),
        ("ProcessCount", wintypes.DWORD),
        ("ThreadCount", wintypes.DWORD),
    ]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]


def _enable_nt_privilege(priv_name: str) -> bool:
    """Enables a Windows NT token privilege (e.g. SeProfileSingleProcessPrivilege, SeIncreaseQuotaPrivilege)."""
    try:
        TOKEN_ADJUST_PRIVILEGES = 0x0020
        TOKEN_QUERY = 0x0008
        SE_PRIVILEGE_ENABLED = 0x00000002

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(_LUID)]
        advapi32.LookupPrivilegeValueW.restype = wintypes.BOOL
        advapi32.AdjustTokenPrivileges.argtypes = [
            wintypes.HANDLE,
            wintypes.BOOL,
            ctypes.POINTER(_TOKEN_PRIVILEGES),
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        advapi32.AdjustTokenPrivileges.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        h_token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(h_token)):
            return False
        try:
            luid = _LUID()
            if not advapi32.LookupPrivilegeValueW(None, priv_name, ctypes.byref(luid)):
                return False
            tp = _TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
            advapi32.AdjustTokenPrivileges(h_token, False, ctypes.byref(tp), ctypes.sizeof(tp), None, None)
            return ctypes.get_last_error() == 0
        finally:
            kernel32.CloseHandle(h_token)
    except Exception:
        return False


def _get_protected_self_pids() -> set[int]:
    """Returns PIDs of DarkBooster itself and its parent/child chain so we never freeze or kill ourselves."""
    protected = {0, 4, os.getpid()}
    try:
        me = psutil.Process(os.getpid())
        for anc in me.parents():
            protected.add(anc.pid)
        for ch in me.children(recursive=True):
            protected.add(ch.pid)
    except Exception:
        pass
    # Also protect any other running DarkBooster native window pythonw process
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            nl = (p.info.get("name") or "").lower()
            if nl in ("pythonw.exe", "python.exe"):
                cmd = " ".join(p.info.get("cmdline") or []).lower()
                if "limpeza\\app.py" in cmd or "darkbooster" in cmd:
                    protected.add(p.info["pid"])
                    for ch in p.children(recursive=True):
                        protected.add(ch.pid)
        except Exception:
            pass
    return protected


def get_kernel_memory_xray() -> dict:
    """
    Uses Win32 psapi.GetPerformanceInfo to expose the EXACT hidden RAM breakdown
    that Windows Task Manager hides: System Cache / Standby List, Kernel Paged/Non-Paged Pools,
    Commit Charge, Handles, and Hyper-V/WSL VM allocations (vmmem/vmwp).
    """
    pi = _PERFORMANCE_INFORMATION()
    pi.cb = ctypes.sizeof(pi)
    ps = 4096
    gb = 1024 ** 3
    try:
        ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb)
        ps = pi.PageSize or 4096
    except Exception:
        pass

    vm = psutil.virtual_memory()
    phys_total = round((pi.PhysicalTotal * ps / gb) if pi.PhysicalTotal else (vm.total / gb), 2)
    phys_avail = round((pi.PhysicalAvailable * ps / gb) if pi.PhysicalAvailable else (vm.available / gb), 2)
    phys_used = round(max(0.0, phys_total - phys_avail), 2)
    sys_cache = round((pi.SystemCache * ps / gb), 2)
    k_total = round((pi.KernelTotal * ps / gb), 2)
    k_paged = round((pi.KernelPaged * ps / gb), 2)
    k_nonpaged = round((pi.KernelNonpaged * ps / gb), 2)
    commit_used = round((pi.CommitTotal * ps / gb), 2)
    commit_limit = round((pi.CommitLimit * ps / gb), 2)
    commit_peak = round((pi.CommitPeak * ps / gb), 2)

    vm_rss = 0
    vm_pids = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            nl = (p.info.get("name") or "").lower()
            if nl in VM_MEMORY_NAMES:
                vm_pids.append(p.info["pid"])
                if p.info.get("memory_info"):
                    vm_rss += p.info["memory_info"].rss
        except Exception:
            pass

    return {
        "phys_total_gb": phys_total,
        "phys_used_gb": phys_used,
        "phys_avail_gb": phys_avail,
        "percent_used": round(vm.percent, 1),
        "system_cache_gb": sys_cache,
        "kernel_total_gb": k_total,
        "kernel_paged_gb": k_paged,
        "kernel_nonpaged_gb": k_nonpaged,
        "commit_used_gb": commit_used,
        "commit_limit_gb": commit_limit,
        "commit_peak_gb": commit_peak,
        "process_count": int(pi.ProcessCount),
        "thread_count": int(pi.ThreadCount),
        "handle_count": int(pi.HandleCount),
        "vm_ram_mb": round(vm_rss / (1024 * 1024), 1),
        "vm_pids": vm_pids,
        "is_admin": is_user_admin(),
    }


def super_kernel_ram_purge() -> dict:
    """
    True Windows Kernel-level Memory Purge (RAMMap / ISLC engine):
    1. Enables SeProfileSingleProcessPrivilege & SeIncreaseQuotaPrivilege
    2. Calls ntdll.NtSetSystemInformation(SystemMemoryListInformation=80):
       - MemoryEmptyWorkingSets (2)
       - MemoryFlushModifiedList (3)
       - MemoryPurgeStandbyList (4)  <-- Reclaims GBs of invisible Standby/Cache RAM!
       - MemoryPurgeLowPriorityStandbyList (5)
    3. Flushes System File Cache via kernel32.SetSystemFileCacheSize(-1, -1, 0)
    4. Also runs user-mode EmptyWorkingSet across top apps (<1.2s budget).
    """
    before = get_kernel_memory_xray()
    kernel_ops_ok = []

    _enable_nt_privilege("SeProfileSingleProcessPrivilege")
    _enable_nt_privilege("SeIncreaseQuotaPrivilege")
    _enable_nt_privilege("SeDebugPrivilege")

    try:
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtSetSystemInformation.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong]
        ntdll.NtSetSystemInformation.restype = ctypes.c_long

        SystemMemoryListInformation = 80
        for cmd, label in [
            (2, "WorkingSets"),
            (3, "ModifiedList"),
            (4, "StandbyList"),
            (5, "LowPriStandby"),
        ]:
            val = ctypes.c_int(cmd)
            status = ntdll.NtSetSystemInformation(SystemMemoryListInformation, ctypes.byref(val), ctypes.sizeof(val))
            if status == 0:
                kernel_ops_ok.append(label)

        # Memory Combine (deduplicate identical RAM pages across processes)
        class _MEM_COMBINE(ctypes.Structure):
            _fields_ = [("Handle", wintypes.HANDLE), ("PagesCombined", ctypes.c_size_t), ("Flags", wintypes.ULONG)]

        mc = _MEM_COMBINE()
        if ntdll.NtSetSystemInformation(130, ctypes.byref(mc), ctypes.sizeof(mc)) == 0:
            kernel_ops_ok.append("Combine")
    except Exception:
        pass

    # Flush Windows System File Cache
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetSystemFileCacheSize.argtypes = [ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
        kernel32.SetSystemFileCacheSize.restype = wintypes.BOOL
        if kernel32.SetSystemFileCacheSize(ctypes.c_size_t(-1), ctypes.c_size_t(-1), 0):
            kernel_ops_ok.append("FileCache")
    except Exception:
        pass

    # Always combine with fast user-mode working set trim on top processes
    user_res = optimize_system_ram()
    time.sleep(0.15)
    after = get_kernel_memory_xray()

    ram_freed_mb = round(max(0.0, (after["phys_avail_gb"] - before["phys_avail_gb"]) * 1024.0), 1)
    cache_freed_gb = round(max(0.0, before["system_cache_gb"] - after["system_cache_gb"]), 2)
    standby_purged = "StandbyList" in kernel_ops_ok

    if standby_purged:
        msg = (
            f"Kernel Purge concluído ({', '.join(kernel_ops_ok)})! "
            f"RAM livre agora: {after['phys_avail_gb']} GB (+{ram_freed_mb:.0f} MB) | "
            f"Cache Invisível: {before['system_cache_gb']} GB → {after['system_cache_gb']} GB."
        )
    else:
        msg = (
            f"Otimizados {user_res['trimmed_processes']} apps (~{max(ram_freed_mb, user_res['freed_mb']):.0f} MB liberados | "
            f"{after['phys_avail_gb']} GB livres). 💡 Dica: Ative o 'Modo Admin' no topo para zerar também os "
            f"{after['system_cache_gb']} GB de Standby List do Kernel!"
        )

    return {
        "title": "⚡ Super Purge de Kernel Concluído!" if standby_purged else "🧠 Boost de RAM Concluído",
        "message": msg,
        "standby_purged": standby_purged,
        "kernel_ops": kernel_ops_ok,
        "freed_mb": max(ram_freed_mb, user_res["freed_mb"]),
        "cache_before_gb": before["system_cache_gb"],
        "cache_after_gb": after["system_cache_gb"],
        "cache_freed_gb": cache_freed_gb,
        "available_gb": after["phys_avail_gb"],
    }


def scan_zombies_and_hogs(blacklist: list[str] | None = None) -> dict:
    """
    Splits running processes into:
    - zombies: workers confirmed as abandoned by OrphanTracker.
    - heavy_apps: Active user apps (Opera, Chrome, Claude, Node, Discord, etc.) that can be Frozen (0% CPU, -80% RAM) or Tree-Killed.
    """
    bl_set = {x.lower() for x in (blacklist or [])}
    protected_pids = _get_protected_self_pids()

    visible_pids = visible_window_pids()

    grouped = {}
    for p in psutil.process_iter(["pid", "name", "memory_info", "status"]):
        try:
            pid = p.info["pid"]
            if pid in protected_pids:
                continue
            name = p.info.get("name") or "Unknown"
            nl = name.lower()
            if nl in PROTECTED_SYSTEM_PROCESSES:
                continue

            rss = p.info["memory_info"].rss if p.info.get("memory_info") else 0
            status = (p.info.get("status") or "").lower()
            is_susp = status in ("stopped", "suspended")

            if nl not in grouped:
                grouped[nl] = {
                    "name": name,
                    "name_low": nl,
                    "pids": [],
                    "rss_bytes": 0,
                    "has_window": False,
                    "suspended_count": 0,
                    "is_blacklisted": nl in bl_set,
                    "is_frozen": nl in _frozen_process_names,
                }
            g = grouped[nl]
            g["pids"].append(pid)
            g["rss_bytes"] += rss
            if pid in visible_pids:
                g["has_window"] = True
            if is_susp:
                g["suspended_count"] += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    heavy_apps = []

    for nl, g in grouped.items():
        ram_mb = round(g["rss_bytes"] / (1024 * 1024), 1)
        count = len(g["pids"])
        if ram_mb < 15.0 and not g["is_blacklisted"] and g["suspended_count"] == 0:
            continue

        is_vm = nl in VM_MEMORY_NAMES
        if g["is_blacklisted"]:
            label = "🛡️ Na sua lista de encerramento"
        elif is_vm:
            label = "📦 Memória VM / WSL / Hyper-V"
        elif g["is_frozen"]:
            label = "❄️ Congelado (0% CPU)"
        elif nl in BACKGROUND_APP_LABELS:
            label = BACKGROUND_APP_LABELS[nl]
        else:
            label = "⚡ App Ativo"

        entry = {
            "name": g["name"],
            "name_low": nl,
            "pids": g["pids"],
            "count": count,
            "rss_bytes": g["rss_bytes"],
            "ram_mb": ram_mb,
            "has_window": g["has_window"],
            "is_blacklisted": g["is_blacklisted"],
            "is_frozen": g["is_frozen"] or (g["suspended_count"] == count and g["is_frozen"]),
            "is_vm": is_vm,
            "reason": label,
        }

        if g["is_blacklisted"] or ram_mb >= 40.0 or g["is_frozen"]:
            heavy_apps.append(entry)

    zombies = orphan_tracker.update()
    heavy_apps.sort(key=lambda x: x["rss_bytes"], reverse=True)

    return {
        "zombies": zombies[:20],
        "heavy_apps": heavy_apps[:16],
        "zombies_total_mb": round(sum(z["ram_mb"] for z in zombies), 1),
        "heavy_total_mb": round(sum(h["ram_mb"] for h in heavy_apps), 1),
    }


def freeze_process_group(pids: list[int], name: str = "") -> tuple[int, float]:
    """Suspends every PID in the group (0% CPU) and flushes their Working Set (-70~90% RAM) without closing tabs!"""
    protected = _get_protected_self_pids()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
    psapi.EmptyWorkingSet.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    before_rss = 0
    after_rss = 0
    frozen_cnt = 0
    for pid in pids:
        if pid in protected:
            continue
        try:
            p = psutil.Process(pid)
            if p.name().lower() in PROTECTED_SYSTEM_PROCESSES:
                continue
            before_rss += p.memory_info().rss
            p.suspend()
            h = kernel32.OpenProcess(0x1000 | 0x0100, False, pid)
            if h:
                try:
                    psapi.EmptyWorkingSet(h)
                finally:
                    kernel32.CloseHandle(h)
            after_rss += p.memory_info().rss
            frozen_cnt += 1
        except Exception:
            pass

    if frozen_cnt > 0 and name:
        _frozen_process_names.add(name.lower())
    freed_mb = round(max(0, before_rss - after_rss) / (1024 * 1024), 1)
    return frozen_cnt, freed_mb


def unfreeze_process_group(pids: list[int], name: str = "") -> int:
    """Resumes all previously frozen PIDs in the group."""
    resumed = 0
    for pid in pids:
        try:
            psutil.Process(pid).resume()
            resumed += 1
        except Exception:
            pass
    if name:
        _frozen_process_names.discard(name.lower())
    return resumed


def kill_process_tree_group(pids: list[int], name: str = "") -> tuple[int, float]:
    """Kills a group of PIDs AND all their child processes recursively so multi-process zombies die completely."""
    protected = _get_protected_self_pids()
    all_targets = {}
    for pid in pids:
        if pid in protected:
            continue
        try:
            p = psutil.Process(pid)
            if p.name().lower() in PROTECTED_SYSTEM_PROCESSES:
                continue
            all_targets[p.pid] = p
            for ch in p.children(recursive=True):
                if ch.pid not in protected:
                    all_targets[ch.pid] = ch
        except Exception:
            pass

    freed = 0
    killed = 0
    for pid, p in all_targets.items():
        try:
            freed += p.memory_info().rss
            p.terminate()
            killed += 1
        except Exception:
            pass

    # Force kill survivors after 250ms
    _, alive = psutil.wait_procs(list(all_targets.values()), timeout=0.25)
    for p in alive:
        try:
            p.kill()
        except Exception:
            pass

    if name:
        _frozen_process_names.discard(name.lower())
    return killed, round(freed / (1024 * 1024), 1)


def shutdown_wsl_vms() -> tuple[bool, str]:
    """Cleanly shuts down WSL2 / Hyper-V background VMs (vmmem / vmmemWSL) to reclaim GBs of hidden RAM."""
    try:
        subprocess.run(["wsl", "--shutdown"], capture_output=True, timeout=6, creationflags=CREATE_NO_WINDOW)
        return True, "WSL2 / vmmem encerrado com segurança — RAM da VM devolvida ao Windows!"
    except Exception as e:
        return False, str(e)


def exterminate_all_zombies(blacklist: list[str] | None = None, include_blacklist: bool = False) -> dict:
    """
    Ends the workers confirmed as abandoned. With include_blacklist, also ends the apps
    that the user listed by name. Nothing else is ever closed.
    """
    killed, freed, names = orphan_tracker.kill_confirmed()
    if include_blacklist and blacklist:
        wanted = {x.lower() for x in blacklist}
        pids = [p.info["pid"] for p in psutil.process_iter(["pid", "name"]) if (p.info["name"] or "").lower() in wanted]
        count, mb = kill_process_tree_group(pids)
        if count:
            killed += count
            freed += mb
            names.extend(sorted(wanted))
    return {
        "killed_count": killed,
        "names_killed": names,
        "freed_mb": round(freed, 1),
        "available_gb": round(psutil.virtual_memory().available / (1024**3), 2),
    }


def inspect_process_full_access(pids: list[int]) -> dict:
    """
    Full-Access Process Inspector: returns exe path, cmdline, individual RAM, status,
    AND open file handles (which files on disk this process is locking right now!).
    """
    details = []
    open_files_set = []
    seen_files = set()

    for pid in pids[:15]:
        try:
            p = psutil.Process(pid)
            exe = ""
            try:
                exe = p.exe()
            except Exception:
                pass
            cmd = ""
            try:
                cmd = " ".join(p.cmdline()[:5])
            except Exception:
                pass
            rss = p.memory_info().rss
            status = p.status()
            details.append(
                {
                    "pid": pid,
                    "name": p.name(),
                    "exe": exe or cmd or p.name(),
                    "status": status,
                    "ram_mb": round(rss / (1024 * 1024), 1),
                    "rss_bytes": rss,
                }
            )
            if len(open_files_set) < 40:
                try:
                    for of in p.open_files():
                        fp = of.path
                        if fp and fp not in seen_files:
                            seen_files.add(fp)
                            open_files_set.append({"path": fp, "pid": pid})
                            if len(open_files_set) >= 40:
                                break
                except Exception:
                    pass
        except Exception:
            pass

    details.sort(key=lambda x: x["rss_bytes"], reverse=True)
    return {"details": details, "open_files": open_files_set}


def find_file_lockers(target_path: str) -> list[dict]:
    """Scans running user processes to find which process is holding an open handle to target_path."""
    if not target_path:
        return []
    norm_target = os.path.normcase(os.path.abspath(target_path))
    protected = _get_protected_self_pids()
    lockers = []
    seen_pids = set()

    for p in psutil.process_iter(["pid", "name"]):
        try:
            pid = p.info["pid"]
            if pid in protected or pid in seen_pids:
                continue
            nl = (p.info.get("name") or "").lower()
            if nl in PROTECTED_SYSTEM_PROCESSES:
                continue
            for of in p.open_files():
                of_norm = os.path.normcase(of.path)
                if of_norm == norm_target or of_norm.startswith(norm_target + os.sep):
                    seen_pids.add(pid)
                    lockers.append({"pid": pid, "name": p.info["name"], "file": of.path})
                    break
        except Exception:
            continue
    return lockers


def force_unlock_and_delete(target_path: str) -> tuple[bool, str, int]:
    """
    Full-Access Force Deleter:
    1. Finds and terminates any non-system process locking target_path
    2. If Admin, takes ownership (takeown) & grants full ACL permission (icacls)
    3. Removes read-only/hidden attributes and deletes the file or folder completely!
    """
    if not target_path or not os.path.exists(target_path):
        return False, "Arquivo ou pasta não encontrado.", 0

    import core_scanner as _sc

    reason = _sc.protected_path_reason(target_path)
    if reason:
        return False, f"🛡️ {reason}", 0

    lockers = find_file_lockers(target_path)
    killed_lockers = []
    if lockers:
        for lk in lockers:
            try:
                psutil.Process(lk["pid"]).kill()
                killed_lockers.append(lk["name"])
            except Exception:
                pass
        time.sleep(0.25)

    # Clear read-only / system / hidden attributes
    try:
        if os.path.isdir(target_path):
            subprocess.run(["attrib", "-R", "-S", "-H", f"{target_path}\\*", "/S", "/D"], capture_output=True, timeout=6, creationflags=CREATE_NO_WINDOW)
        else:
            subprocess.run(["attrib", "-R", "-S", "-H", target_path], capture_output=True, timeout=4, creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass

    # If Admin, run takeown + icacls for full NTFS access
    if is_user_admin():
        try:
            if os.path.isdir(target_path):
                subprocess.run(["takeown", "/f", target_path, "/r", "/d", "y"], capture_output=True, timeout=8, creationflags=CREATE_NO_WINDOW)
                subprocess.run(["icacls", target_path, "/grant", "Administrators:F", "/t", "/c", "/q"], capture_output=True, timeout=8, creationflags=CREATE_NO_WINDOW)
            else:
                subprocess.run(["takeown", "/f", target_path], capture_output=True, timeout=5, creationflags=CREATE_NO_WINDOW)
                subprocess.run(["icacls", target_path, "/grant", "Administrators:F", "/c", "/q"], capture_output=True, timeout=5, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass

    freed, deleted, skipped = _sc._delete_tree_best_effort(target_path, delete_root=True)
    locker_txt = f" (Desbloqueado fechando: {', '.join(set(killed_lockers))})" if killed_lockers else ""

    if not os.path.exists(target_path):
        return True, f"🔓 Forçado e apagado com sucesso{locker_txt}! Liberados {_sc.format_size(freed)}.", freed
    if deleted > 0:
        return True, f"Apagados {deleted} arquivos ({_sc.format_size(freed)}){locker_txt}. {skipped} item(ns) ainda protegidos pelo kernel.", freed
    return False, f"⚠️ Ainda bloqueado pelo Windows ({skipped} arquivos). Ative o 'Modo Admin' no topo e tente novamente.", 0
