"""CraftDeck — Minecraft server folder detection, process control and helpers."""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import zipfile

import psutil

STOPPED = "stopped"
STARTING = "starting"
RUNNING = "running"
STOPPING = "stopping"
CRASHED = "crashed"
MISSING = "missing"

ACTIVE_STATES = (STARTING, RUNNING, STOPPING)

DONE_RE = re.compile(r"Done \([^)]+\)! For help")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LIST_RE = re.compile(r"There are (\d+) of a max(?: of (\d+))? players online:?\s*(.*)")

FTB_API = "https://api.feed-the-beast.com/v1/modpacks/modpack"
BACKUP_DIR_NAME = "craftdeck-backups"

SKIP_DIRS = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "node_modules", ".git",
    "appdata", "mods", "world", "jre", "libraries", "logs", "crash-reports",
    "backups", "ftbbackups3", BACKUP_DIR_NAME, ".cache", ".mixin.out",
    "datapacks", "resourcepacks", "shaderpacks", "kubejs", "config",
    "__pycache__", ".venv", "venv", "site-packages", "screenshots", "saves",
}

_LOADER_NAMES = {"neoforge": "NeoForge", "forge": "Forge", "fabric": "Fabric", "quilt": "Quilt"}


def _digit_key(name):
    return tuple(int(x) for x in re.findall(r"\d+", name))


def _find_args_file(folder):
    """Find a NeoForge/Forge win_args.txt under libraries/. Returns relative path or None."""
    for rel in (os.path.join("libraries", "net", "neoforged", "neoforge"),
                os.path.join("libraries", "net", "minecraftforge", "forge")):
        root = os.path.join(folder, rel)
        if not os.path.isdir(root):
            continue
        best = None
        try:
            for name in os.listdir(root):
                args = os.path.join(root, name, "win_args.txt")
                if os.path.isfile(args):
                    key = (_digit_key(name), os.path.getmtime(args))
                    if best is None or key > best[0]:
                        best = (key, os.path.join(rel, name, "win_args.txt"))
        except OSError:
            continue
        if best:
            return best[1]
    return None


def _find_jar(folder):
    try:
        names = [n for n in os.listdir(folder)
                 if n.lower().endswith(".jar") and os.path.isfile(os.path.join(folder, n))]
    except OSError:
        return None
    if not names:
        return None
    for preferred in ("server.jar", "minecraft_server.jar", "fabric-server-launch.jar",
                      "fabric-server-launcher.jar", "quilt-server-launch.jar"):
        for n in names:
            if n.lower() == preferred:
                return n
    for prefix in ("paper", "purpur", "spigot", "bukkit", "folia", "forge", "minecraft_server", "server"):
        for n in sorted(names):
            if n.lower().startswith(prefix):
                return n
    return sorted(names)[0]


def _find_java(folder, java_target=None):
    """Return path to java.exe: relative to folder if a bundled jre exists, else absolute/None."""
    jre = os.path.join(folder, "jre")
    if os.path.isdir(jre):
        try:
            subs = [d for d in os.listdir(jre) if os.path.isfile(os.path.join(jre, d, "bin", "java.exe"))]
        except OSError:
            subs = []
        if subs:
            if java_target and java_target in subs:
                return os.path.join("jre", java_target, "bin", "java.exe")
            return os.path.join("jre", sorted(subs, key=_digit_key)[-1], "bin", "java.exe")
    return shutil.which("java")


def _to_gb(num, unit):
    n = int(num)
    if unit.lower() == "m":
        return max(1, round(n / 1024))
    return n


def read_jvm_ram(folder):
    """(min_gb, max_gb) parsed from user_jvm_args.txt; either may be None."""
    mn = mx = None
    try:
        with open(os.path.join(folder, "user_jvm_args.txt"), "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                m = re.match(r"-Xms(\d+)([mMgG])\b", s)
                if m:
                    mn = _to_gb(m.group(1), m.group(2))
                m = re.match(r"-Xmx(\d+)([mMgG])\b", s)
                if m:
                    mx = _to_gb(m.group(1), m.group(2))
    except OSError:
        pass
    return mn, mx


def detect_instance(folder):
    """Inspect a folder and return launch info dict, or None if it isn't a server."""
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        return None
    info = {
        "path": folder,
        "name": os.path.basename(folder.rstrip("\\/")) or folder,
        "kind": None,
        "args_file": None,
        "jar": None,
        "bat": None,
        "java": None,
        "version": None,
        "pack_version_id": None,
        "pack_id": None,
        "mc": None,
        "loader": None,
        "loader_version": None,
        "java_target": None,
    }
    manifest = os.path.join(folder, ".manifest.json")
    if os.path.isfile(manifest):
        try:
            with open(manifest, "r", encoding="utf-8") as f:
                m = json.load(f)
            info["name"] = m.get("name") or info["name"]
            info["version"] = m.get("versionName")
            info["pack_version_id"] = m.get("versionId")
            info["pack_id"] = m.get("id")
            targets = m.get("modPackTargets") or {}
            info["mc"] = targets.get("mcVersion")
            loader = targets.get("modLoader") or {}
            lname = (loader.get("name") or "").lower()
            info["loader"] = _LOADER_NAMES.get(lname, loader.get("name"))
            info["loader_version"] = loader.get("version")
            info["java_target"] = targets.get("javaVersion")
        except (OSError, ValueError):
            pass

    args_file = _find_args_file(folder)
    if args_file:
        info["kind"] = "argfile"
        info["args_file"] = args_file
        if not info["loader"]:
            info["loader"] = "NeoForge" if "neoforged" in args_file else "Forge"
    else:
        jar = _find_jar(folder)
        if jar:
            info["kind"] = "jar"
            info["jar"] = jar
        else:
            for bat in ("run.bat", "start.bat", "server.bat", "launch.bat"):
                if os.path.isfile(os.path.join(folder, bat)):
                    info["kind"] = "bat"
                    info["bat"] = bat
                    break
    if not info["kind"]:
        return None

    looks_like_server = (
        os.path.isfile(os.path.join(folder, "server.properties"))
        or os.path.isfile(os.path.join(folder, "eula.txt"))
        or os.path.isdir(os.path.join(folder, "world"))
        or info["pack_id"] is not None
    )
    if not looks_like_server:
        return None

    info["java"] = _find_java(folder, info.get("java_target"))
    return info


def build_command(info, min_ram, max_ram):
    """Build the argv to launch the server described by detect_instance()."""
    folder = info["path"]
    java = info.get("java")
    if not java:
        raise RuntimeError("No Java runtime found for this server (no bundled jre/ and no java on PATH)")
    if not os.path.isabs(java):
        java = os.path.join(folder, java)
    ram = [f"-Xms{int(min_ram)}G", f"-Xmx{int(max_ram)}G"]
    kind = info["kind"]
    if kind == "argfile":
        # RAM flags go after user_jvm_args.txt so they win over its own -Xmx.
        cmd = [java]
        user_args = os.path.join(folder, "user_jvm_args.txt")
        if os.path.isfile(user_args):
            cmd.append("@" + user_args)
        cmd += ram
        cmd += ["@" + os.path.join(folder, info["args_file"]), "nogui"]
        return cmd
    if kind == "jar":
        return [java] + ram + ["-jar", os.path.join(folder, info["jar"]), "nogui"]
    return ["cmd", "/c", info["bat"]]


def scan_for_servers(roots=None, max_depth=2):
    """Discover server folders on Desktop and fixed drives. Returns list of detect_instance() dicts."""
    if roots is None:
        roots = []
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(desktop):
            roots.append(desktop)
        for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
            root = f"{letter}:\\"
            if os.path.isdir(root):
                roots.append(root)
    found = []
    seen = set()

    def visit(path, depth):
        try:
            entries = list(os.scandir(path))
        except OSError:
            return
        if depth >= 1 and path not in seen:
            names = {e.name.lower() for e in entries}
            if ".manifest.json" in names or "server.properties" in names:
                info = detect_instance(path)
                if info:
                    seen.add(path)
                    found.append(info)
                    return
        if depth >= max_depth:
            return
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False) and e.name.lower() not in SKIP_DIRS:
                    visit(e.path, depth + 1)
            except OSError:
                pass

    for root in roots:
        visit(root, 0)
    return found


class ServerManager:
    """Owns one server process; emits events into a shared queue."""

    def __init__(self, instance, event_queue):
        self.iid = instance["id"]
        self.instance = instance
        self.q = event_queue
        self.status = STOPPED
        self.proc = None
        self.started_at = None
        self.exit_code = None
        self._stop_requested = False
        self._restart_requested = False
        self.online_players = []
        self.max_players = 0
        self._list_poll_pending = False
        self._stat_procs = {}  # pid -> psutil.Process (cached so cpu_percent deltas work)

    def emit(self, kind, **payload):
        payload.update(iid=self.iid, kind=kind)
        self.q.put(payload)

    def set_status(self, status):
        self.status = status
        self.emit("status", status=status)

    def is_active(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        if self.is_active() or self.status in ACTIVE_STATES:
            return False
        info = detect_instance(self.instance["path"])
        if not info:
            self.emit("line", text="Server folder is missing or not a recognizable Minecraft server.", tag="error")
            self.set_status(MISSING)
            return False
        try:
            cmd = build_command(info, self.instance.get("min_ram", 2), self.instance.get("max_ram", 4))
        except RuntimeError as e:
            self.emit("line", text=str(e), tag="error")
            return False
        self.emit("line", text="$ " + subprocess.list2cmdline(cmd), tag="cmd")
        self._stop_requested = False
        self.exit_code = None
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.proc = subprocess.Popen(
                cmd, cwd=info["path"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        except OSError as e:
            self.emit("line", text=f"Failed to launch: {e}", tag="error")
            self.set_status(CRASHED)
            return False
        self.started_at = time.time()
        self.set_status(STARTING)
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        return True

    def _pump(self, proc):
        try:
            for raw in iter(proc.stdout.readline, b""):
                text = ANSI_RE.sub("", raw.decode("utf-8", "replace").rstrip("\r\n"))
                if not text:
                    continue
                m = LIST_RE.search(text)
                if m:
                    self.max_players = int(m.group(2) or 0)
                    self.online_players = [n.strip() for n in m.group(3).split(",") if n.strip()]
                    self.emit("players", online=list(self.online_players), max=self.max_players)
                    if self._list_poll_pending:
                        self._list_poll_pending = False
                        continue  # hide poll responses from the console
                if self.status == STARTING and not self._stop_requested and DONE_RE.search(text):
                    self.set_status(RUNNING)
                self.emit("line", text=text)
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            rc = proc.wait()
            self.exit_code = rc
            self.proc = None
            self.online_players = []
            self._list_poll_pending = False
            self._stat_procs.clear()
            self.emit("players", online=[], max=self.max_players)
            intentional = self._stop_requested or self.status == STOPPING
            self.emit("line", text=f"--- Server process exited (code {rc}) ---", tag="sys")
            if not intentional and rc != 0:
                self.set_status(CRASHED)
            else:
                self.set_status(STOPPED)
            if self._restart_requested and not self._stop_requested:
                self._restart_requested = False
                self.emit("line", text="--- Restarting in 2s ---", tag="sys")
                time.sleep(2)
                self.start()
            elif self.instance.get("auto_restart") and not intentional and rc != 0:
                self.emit("line", text="--- Crashed — auto-restarting in 5s ---", tag="sys")
                time.sleep(5)
                if not self._stop_requested and not self.is_active():
                    self.start()

    def stop(self):
        if not self.is_active():
            return False
        self._stop_requested = True
        self.set_status(STOPPING)
        return self._write(b"stop\n")

    def restart(self):
        if not self.is_active():
            return self.start()
        self._restart_requested = True
        self.set_status(STOPPING)
        return self._write(b"stop\n")

    def kill(self):
        if not self.proc:
            return False
        self._stop_requested = True
        self.set_status(STOPPING)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                           capture_output=True, creationflags=flags)
        except OSError:
            try:
                self.proc.kill()
            except OSError:
                pass
        return True

    def _write(self, data):
        try:
            if self.proc and self.proc.stdin:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
                return True
        except (OSError, ValueError):
            pass
        return False

    def send_command(self, text):
        text = text.strip()
        if not text or not self.is_active():
            return False
        if not self._write(text.encode("utf-8") + b"\n"):
            return False
        self.emit("line", text="> " + text, tag="cmd")
        return True

    def poll_players(self):
        """Ask the running server for its player list (response parsed in _pump, hidden from console)."""
        if self.status != RUNNING or not self.is_active():
            return False
        self._list_poll_pending = True
        return self._write(b"list\n")

    def stats(self):
        """CPU % of whole machine and RAM in MB for the running process tree.

        psutil cpu_percent(interval=None) measures the delta since the previous call on the
        SAME Process object, so objects are cached per pid between ticks.
        """
        if not self.proc:
            return None
        try:
            root = psutil.Process(self.proc.pid)
            live = {root.pid: root}
            if root.status() != psutil.STATUS_ZOMBIE:
                for c in root.children(recursive=True):
                    live[c.pid] = c
        except (psutil.Error, OSError):
            return None
        for pid in list(self._stat_procs):
            if pid not in live:
                del self._stat_procs[pid]
        cpu = 0.0
        mem = 0
        for pid, fresh in live.items():
            p = self._stat_procs.get(pid)
            if p is None:
                self._stat_procs[pid] = p = fresh
                try:
                    p.cpu_percent(interval=None)  # prime the counter; first sample is 0
                except (psutil.Error, OSError):
                    continue
            try:
                cpu += p.cpu_percent(interval=None)
                mem += p.memory_info().rss
            except (psutil.Error, OSError):
                pass
        cores = psutil.cpu_count() or 1
        return {"cpu_pct": min(100.0, cpu / cores), "mem_mb": mem // (1024 * 1024)}


def create_world_backup(folder, progress_cb=None):
    world = os.path.join(folder, "world")
    if not os.path.isdir(world):
        raise RuntimeError("No world/ folder to back up")
    bdir = os.path.join(folder, BACKUP_DIR_NAME)
    os.makedirs(bdir, exist_ok=True)
    out = os.path.join(bdir, "world-" + time.strftime("%Y-%m-%d_%H-%M-%S") + ".zip")
    tmp = out + ".part"
    files = []
    for base, _dirs, fnames in os.walk(world):
        for fn in fnames:
            files.append(os.path.join(base, fn))
    total = len(files) or 1
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for i, fp in enumerate(files):
                z.write(fp, os.path.relpath(fp, folder))
                if progress_cb and (i % 20 == 0 or i == len(files) - 1):
                    progress_cb(i + 1, total)
        os.replace(tmp, out)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return out


def list_backups(folder):
    bdir = os.path.join(folder, BACKUP_DIR_NAME)
    out = []
    try:
        for n in os.listdir(bdir):
            if n.lower().endswith(".zip") and not n.lower().endswith(".part"):
                p = os.path.join(bdir, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out.append({"name": n, "path": p, "size": st.st_size, "mtime": st.st_mtime})
    except OSError:
        pass
    out.sort(key=lambda b: b["mtime"], reverse=True)
    return out


def fetch_latest_ftb_version(pack_id):
    url = f"{FTB_API}/{int(pack_id)}"
    # The FTB API rejects the default "Python-urllib" User-Agent with 401/403.
    req = urllib.request.Request(url, headers={
        "User-Agent": "CraftDeck/1.0 (+https://github.com/Railgun1337/craftdeck)",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.load(r)
    versions = data.get("versions") or []
    releases = [v for v in versions if v.get("type") == "release"] or versions
    if not releases:
        raise RuntimeError("FTB API returned no versions for this pack")
    best = max(releases, key=lambda v: int(v["id"]))
    return {"id": int(best["id"]), "name": best.get("name"), "type": best.get("type")}


def find_ftb_installer(folder):
    try:
        for n in sorted(os.listdir(folder), reverse=True):
            if n.lower().startswith("serverinstall") and n.lower().endswith(".exe"):
                return os.path.join(folder, n)
    except OSError:
        pass
    return None


def strip_appended_xmx(folder):
    """Remove an installer-appended '-Xmx<NNN>M' trailing line if another -Xmx exists earlier.

    The FTB server installer appends '-Xmx<recommended>M' to user_jvm_args.txt on every
    install, which would override the user's own '-Xmx...G' setting when launched via
    run.bat. Only touches the exact trailing pattern, never edits anything else.
    """
    path = os.path.join(folder, "user_jvm_args.txt")
    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
            lines = f.read().splitlines(keepends=True)
    except OSError:
        return False
    idx = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip():
            idx = i
            break
    if idx is None or not re.match(r"^-Xmx\d+M\s*$", lines[idx].strip()):
        return False
    has_earlier = any(re.match(r"^\s*-Xmx\d+[mMgG]\s*$", l) for l in lines[:idx])
    if not has_earlier:
        return False
    del lines[idx]
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("".join(lines))
    except OSError:
        return False
    return True
