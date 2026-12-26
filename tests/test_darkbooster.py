"""Run with: python -m unittest discover tests   (needs psutil, pillow and pystray; works on Windows and Linux)."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if sys.platform != "win32":
    sys.modules.setdefault("winreg", mock.MagicMock())
    sys.modules.setdefault("pystray", mock.MagicMock())

import psutil  # noqa: E402

import app  # noqa: E402
import core_optimizer as opt  # noqa: E402
import core_scanner as scanner  # noqa: E402
import core_updater as updater  # noqa: E402

DAY = 24 * 3600


def write(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)


class TempCleanup(TempDirTest):
    def clean(self, hours_ahead):
        cat = {"paths": [self.dir], "container_paths": [self.dir], "only_old": True, "action_type": "delete_paths"}
        now = time.time() + hours_ahead * 3600
        with mock.patch.object(scanner.time, "time", return_value=now):
            return scanner.clean_safe_category_detailed(cat)

    def test_recent_files_are_kept(self):
        f = write(os.path.join(self.dir, "render", "frame.tmp"))
        self.clean(hours_ahead=1)
        self.assertTrue(os.path.exists(f))

    def test_old_files_go_and_container_stays(self):
        f = write(os.path.join(self.dir, "render", "frame.tmp"), b"12345")
        freed, deleted, _ = self.clean(hours_ahead=25)
        self.assertEqual((freed, deleted), (5, 1))
        self.assertFalse(os.path.exists(os.path.dirname(f)))
        self.assertTrue(os.path.isdir(self.dir))


class Duplicates(TempDirTest):
    def find(self):
        with mock.patch.object(scanner, "USERPROFILE", self.dir):
            return scanner.scan_duplicate_files([self.dir], min_size_mb=1)

    def test_same_ends_but_different_middle_is_not_duplicate(self):
        for name, mid in (("a.mp4", b"1"), ("b.mp4", b"2")):
            write(os.path.join(self.dir, name), b"h" * 65536 + mid * 2_000_000 + b"t" * 65536)
        self.assertEqual(self.find(), [])

    def test_real_copies_are_found(self):
        for name in ("a.mp4", "copy.mp4"):
            write(os.path.join(self.dir, name), b"z" * 2_000_000)
        groups = self.find()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["copies_count"], 2)

    def test_hard_link_is_not_a_copy(self):
        a = write(os.path.join(self.dir, "a.mp4"), b"z" * 2_000_000)
        os.link(a, os.path.join(self.dir, "b.mp4"))
        self.assertEqual(self.find(), [])


class ProtectedPaths(TempDirTest):
    def setUp(self):
        super().setUp()
        self.user = os.path.join(self.dir, "Users", "rapha")
        self.local = os.path.join(self.user, "AppData", "Local")
        self.windows = os.path.join(self.dir, "Windows")
        self.data = os.path.join(self.dir, "ProgramData")
        for d in (self.local, self.windows, self.data, os.path.join(self.user, "shorts", "canal")):
            os.makedirs(d)
        for p in (
            mock.patch.multiple(scanner, USERPROFILE=self.user, LOCALAPPDATA=self.local,
                                APPDATA=os.path.join(self.user, "AppData", "Roaming")),
            mock.patch.dict(os.environ, {"SystemRoot": self.windows, "ProgramData": self.data}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_main_folders_are_refused(self):
        app_dir = os.path.dirname(os.path.abspath(scanner.__file__))
        for p in (self.user, self.local, self.windows, self.data, os.path.join(self.windows, "System32", "x"),
                  os.path.dirname(self.user), os.path.join(self.user, "Documents"), app_dir,
                  os.path.join(app_dir, "app.py"), os.path.abspath(os.sep), "relativo", ""):
            self.assertIsNotNone(scanner.protected_path_reason(p), p)

    def test_projects_are_allowed(self):
        self.assertIsNone(scanner.protected_path_reason(os.path.join(self.user, "shorts", "canal")))
        self.assertIsNone(scanner.protected_path_reason(os.path.join(self.user, "Downloads", "video.mp4")))

    def test_force_delete_uses_the_same_guard(self):
        ok, _, freed = opt.force_unlock_and_delete(self.data)
        self.assertFalse(ok)
        self.assertEqual(freed, 0)
        self.assertTrue(os.path.isdir(self.data))


class LocalServer(TempDirTest):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), app.DarkStudioAPIHandler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        hosts = mock.patch.object(app, "ALLOWED_HOSTS", {f"127.0.0.1:{self.port}"})
        hosts.start()
        self.addCleanup(hosts.stop)

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, json.dumps(body) if body is not None else None, headers or {})
        res = conn.getresponse()
        data = res.read().decode()
        conn.close()
        return res.status, data

    def test_order_without_key_is_refused(self):
        victim = write(os.path.join(self.dir, "projeto", "a.txt"))
        for headers in ({}, {"X-DarkBooster-Token": "errada"}):
            status, _ = self.call("POST", "/api/delete-permission", {"paths": [os.path.dirname(victim)]}, headers)
            self.assertEqual(status, 403)
        self.assertTrue(os.path.exists(victim))
        self.assertEqual(self.call("GET", "/api/telemetry")[0], 403)

    def test_foreign_host_never_gets_the_key(self):
        status, body = self.call("GET", "/", headers={"Host": "site-ruim.com"})
        self.assertEqual(status, 403)
        self.assertNotIn(app.API_TOKEN, body)

    def test_only_listed_paths_can_be_deleted(self):
        victim = os.path.dirname(write(os.path.join(self.dir, "projeto", "a.txt")))
        key = {"X-DarkBooster-Token": app.API_TOKEN}
        status, body = self.call("POST", "/api/delete-permission", {"paths": [victim]}, key)
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["refused"]), 1)
        self.assertTrue(os.path.exists(victim))

        self.call("POST", "/api/inspect-paths", {"paths": [self.dir]}, key)
        _, body = self.call("POST", "/api/delete-permission", {"paths": [victim]}, key)
        self.assertEqual(json.loads(body)["deleted_files"], 1)
        self.assertFalse(os.path.exists(victim))

    def test_page_carries_the_key(self):
        self.assertIn(app.API_TOKEN, self.call("GET", "/")[1])


class Orphans(unittest.TestCase):
    """Uses real processes. The worker list is swapped for this Python so nothing else can match."""

    def setUp(self):
        self.name = psutil.Process().name().lower()
        p = mock.patch.object(opt, "ORPHAN_WORKER_NAMES", {self.name})
        p.start()
        self.addCleanup(p.stop)
        self.pids = []
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for pid in self.pids:
            try:
                psutil.Process(pid).kill()
            except psutil.Error:
                pass

    def spawn(self, code, orphan):
        if not orphan:
            child = subprocess.Popen([sys.executable, "-c", code])
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            self.pids.append(child.pid)
            return child.pid
        launcher = (
            "import subprocess, sys; "
            "print(subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)"
        )
        out = subprocess.run([sys.executable, "-c", launcher, code], capture_output=True, text=True, check=True)
        self.pids.append(int(out.stdout))
        return int(out.stdout)

    def confirmed(self):
        # Linux gives orphans a new parent (Windows does not), so compare with the test's own family
        def gone(proc):
            return proc.pid in self.pids and proc.ppid() != os.getpid()

        with mock.patch.object(opt.OrphanTracker, "_parent_is_gone", staticmethod(gone)):
            tracker = opt.OrphanTracker(idle_seconds=1.0)
            time.sleep(0.5)
            first = tracker.update()
            time.sleep(1.2)
            found = {z["pid"] for z in tracker.update()}
            time.sleep(0.3)
            tracker.kill_confirmed()
            return first, found

    def test_only_idle_orphans_are_confirmed(self):
        idle = self.spawn("import time; time.sleep(60)", orphan=True)
        busy = self.spawn("while True: pass", orphan=True)
        server = self.spawn(
            "import socket, time; s = socket.create_server(('127.0.0.1', 0)); time.sleep(60)", orphan=True)
        owned = self.spawn("import time; time.sleep(60)", orphan=False)
        first, found = self.confirmed()
        self.assertEqual(first, [], "a first look must never condemn a process")
        self.assertEqual(found, {idle})
        self.assertFalse(psutil.pid_exists(idle) and psutil.Process(idle).status() != psutil.STATUS_ZOMBIE)
        for pid in (busy, server, owned):
            self.assertTrue(psutil.Process(pid).is_running())

    def test_live_parent_is_not_gone(self):
        child = self.spawn("import time; time.sleep(60)", orphan=False)
        self.assertFalse(opt.OrphanTracker._parent_is_gone(psutil.Process(child)))


class RenderDetection(unittest.TestCase):
    def check(self, cpu_per_second):
        proc = mock.Mock(pid=7, info={"name": "chrome-headless-shell.exe"})
        proc.create_time.return_value = 1.0
        opt._render_seen.clear()
        opt._render_cache["ts"] = 0.0
        results = []
        with mock.patch.object(opt.psutil, "process_iter", return_value=[proc]), \
                mock.patch.object(opt.time, "time") as clock:
            for t in (1000, 1030, 1070):
                clock.return_value = t
                proc.cpu_times.return_value = (t * cpu_per_second, 0)
                results.append(opt.is_rendering_active()[0])
        opt._render_cache["ts"] = 0.0
        return results

    def test_idle_browser_stops_counting_as_render(self):
        self.assertEqual(self.check(0), [True, True, False])

    def test_working_render_keeps_counting(self):
        self.assertEqual(self.check(0.8), [True, True, True])


class Fans(unittest.TestCase):
    OK_CUSTOM = {"set": [0, 0, 0], "mode": 0xC300, "speed": [60 << 8, 60 << 8],
                 "before": [2100 << 8, 2000 << 8], "after": [4200 << 8, 4000 << 8]}

    def test_accepted_command_shows_rpm(self):
        ok, msg = opt.evaluate_fan_result("custom", 60, self.OK_CUSTOM)
        self.assertTrue(ok)
        self.assertIn("4200", msg)

    def test_failures_are_reported(self):
        for change in ({"set": [2, 0, 0]}, {"mode": 0x4100}, {"mode": 1}, {"speed": [30 << 8, 60 << 8]}):
            ok, _ = opt.evaluate_fan_result("custom", 60, {**self.OK_CUSTOM, **change})
            self.assertFalse(ok, change)

    def test_mode_bits(self):
        for mode, value in (("auto", 0x00410009), ("max", 0x00820009), ("custom", 0x00C30009)):
            self.assertIn(f"[uint64]{value})", opt.build_fan_script(mode, 50))

    def test_without_admin_nothing_is_claimed(self):
        before = dict(opt._battery_health_cache)
        with mock.patch.object(opt, "is_user_admin", return_value=False):
            ok, _, needs_admin = opt.set_nitrosense_fan_mode("max")
        self.assertEqual((ok, needs_admin), (False, True))
        self.assertEqual(opt._battery_health_cache, before)


class Misc(TempDirTest):
    def test_temperature_conversion(self):
        self.assertEqual(opt.kelvin_tenths_to_celsius(3332), 60)
        self.assertIsNone(opt.kelvin_tenths_to_celsius(0))

    def test_update_refuses_to_overwrite_local_work(self):
        os.mkdir(os.path.join(self.dir, ".git"))
        with mock.patch.object(updater, "APP_DIR", self.dir), mock.patch.object(updater, "_has_local_work", return_value=True):
            ok, _ = updater.download_and_apply_update()
        self.assertFalse(ok)

    def test_automatic_actions_start_off(self):
        self.assertFalse(scanner.DEFAULT_CONFIG["auto_ram_purge_enabled"])
        self.assertFalse(scanner.DEFAULT_CONFIG["auto_zombie_guard"])


if __name__ == "__main__":
    unittest.main()
