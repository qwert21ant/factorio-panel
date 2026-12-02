import base64
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit


ROOT = Path("/factorio")
INSTALL = Path("/opt/factorio")
BINARY = INSTALL / "bin/x64/factorio"
STATIC = Path(__file__).with_name("static")
MCP_CLI = "/companion/companion/dist/cli.js"
MCP_PORT = 8081
AGENT_MOD = Path(__file__).with_name("agentic-companion_0.39.0.zip")
RCON_PORT = 19015
SAVE_TIMEOUT = 90
START_TIMEOUT = 90
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}")
AUTOSAVE = re.compile(r"_autosave[0-9]+\.zip")
DEFAULT_STATE = {"active": None, "interval": 0, "keep": 8, "last_auto": {}}
DLC = ["base", "elevated-rails", "quality", "space-age"]
STOPPING = threading.Event()


class PanelError(Exception):
    pass


def write_json(path, data, private=False):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
            if not private:
                temp.chmod(0o644)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def copy_save(source, destination):
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".panel-", delete=False) as output:
        staged = Path(output.name)
    try:
        shutil.copy2(source, staged)
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)


def is_save(path):
    try:
        with zipfile.ZipFile(path) as archive:
            return any(name.endswith(("/level.dat", "/level.dat0")) for name in archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return False


def rcon_packet(request_id, kind, message):
    payload = struct.pack("<ii", request_id, kind) + message.encode() + b"\0\0"
    return struct.pack("<i", len(payload)) + payload


def rcon(command, password):
    def response(stream):
        header = stream.read(4)
        if len(header) != 4:
            raise PanelError("RCON закрыл соединение.")
        size, = struct.unpack("<i", header)
        if not 10 <= size <= 1_048_576:
            raise PanelError("Некорректный ответ RCON.")
        packet = stream.read(size)
        if len(packet) != size:
            raise PanelError("Получен неполный ответ RCON.")
        request_id, kind = struct.unpack("<ii", packet[:8])
        return request_id, kind, packet[8:-2].decode(errors="replace")

    with socket.create_connection(("127.0.0.1", RCON_PORT), timeout=8) as connection:
        with connection.makefile("rb") as stream:
            connection.sendall(rcon_packet(1, 3, password))
            request_id, kind, _ = response(stream)
            if request_id == 1 and kind == 0:
                request_id, kind, _ = response(stream)
            if request_id != 1 or kind != 2:
                raise PanelError("RCON отклонил пароль.")
            connection.sendall(rcon_packet(2, 2, command))
            request_id, _, output = response(stream)
            if request_id != 2:
                raise PanelError("Не удалось выполнить команду RCON.")
            return output.strip()


class Game:
    def __init__(self):
        self.lock = threading.RLock()
        self.process = None
        self.agent_profile = None
        self.mcp_process = None
        self.error = ""
        self.next_retry = 0
        self.worlds = ROOT / "worlds"
        self.config = ROOT / "config"
        self.mods = ROOT / "mods"
        self.state_path = ROOT / "panel.json"

        for directory in (self.worlds, self.config, self.mods):
            directory.mkdir(exist_ok=True)

        self.settings = self.config / "server-settings.json"
        if not self.settings.exists():
            settings = json.loads((INSTALL / "data/server-settings.example.json").read_text())
            settings.update(name="Factorio", visibility={"public": False, "lan": False},
                            game_password=secrets.token_hex(24))
            write_json(self.settings, settings, private=True)

        self.rcon_password = self.config / "rconpw"
        if not self.rcon_password.exists():
            self.rcon_password.write_text(secrets.token_hex(24))
        token = self.config / "mcp-token"
        if not token.exists():
            with os.fdopen(os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as secret:
                secret.write(secrets.token_urlsafe(32) + "\n")
        if not (self.mods / "mod-list.json").exists():
            write_json(self.mods / "mod-list.json", {
                "mods": [{"name": name, "enabled": True} for name in DLC],
            })

        self.state = DEFAULT_STATE.copy()
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text()))
        else:
            worlds = self.world_names()
            if not worlds:
                self.create("default")
            self.update(active="default" if "default" in worlds or not worlds else worlds[0])

    def update(self, **changes):
        state = self.state | changes
        write_json(self.state_path, state)
        self.state = state

    def files(self, folder):
        return sorted(
            (path for path in folder.glob("*.zip")
             if path.is_file() and not path.is_symlink()
             and not path.name.endswith(".tmp.zip") and not path.name.startswith(".panel-")),
            key=lambda path: (path.stat().st_mtime_ns, path.name),
            reverse=True,
        )

    def world(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise PanelError("Некорректное имя мира.")
        return self.worlds / name

    def world_save(self, name):
        return self.world(name) / "saves" / "world.zip"

    def world_names(self):
        return sorted(path.name for path in self.worlds.iterdir()
                      if NAME.fullmatch(path.name) and self.world_save(path.name).is_file())

    def snapshot_path(self, world, kind, name):
        if (kind not in ("checkpoint", "autosave") or not isinstance(name, str)
                or Path(name).name != name or not name.endswith(".zip")
                or name.endswith(".tmp.zip") or name.startswith(".panel-")
                or (kind == "autosave" and not AUTOSAVE.fullmatch(name))):
            raise PanelError("Некорректное имя сейва.")
        folder = self.world(world) / ("checkpoints" if kind == "checkpoint" else "saves")
        return folder / name

    def lookup(self, world, kind, name=None):
        path = self.world_save(world) if kind == "world" else self.snapshot_path(world, kind, name)
        if path.is_symlink() or not is_save(path):
            raise PanelError("Сейв отсутствует или ZIP повреждён.")
        return path

    def delete_snapshot(self, world, kind, name, revision):
        path = self.snapshot_path(world, kind, name)
        if path.is_symlink() or not path.is_file():
            raise PanelError("Сейв уже отсутствует.")
        if str(path.stat().st_mtime_ns) != revision:
            raise PanelError("Сейв изменился. Обнови список и проверь, какой файл удаляешь.")
        path.unlink()

    def active(self):
        return self.world_save(self.state["active"])

    def healthy(self):
        return self.process is not None and self.process.poll() is None

    def config_file(self, write_dir):
        return f"[path]\nread-data={INSTALL / 'data'}\nwrite-data={write_dir}\n"

    def command(self, command):
        return rcon(command, self.rcon_password.read_text().strip())

    def agent_enabled(self, world):
        return world in self.state.get("agent_worlds", [])

    def prepare_agent_profile(self):
        self.agent_profile = tempfile.TemporaryDirectory(prefix="factorio-agent-")
        profile = Path(self.agent_profile.name)
        mods = profile / "mods"
        shutil.copytree(self.mods, mods, ignore=shutil.ignore_patterns("factorio-mcp", "factorio-mcp_*", "agentic-companion", "agentic-companion_*"))
        shutil.copyfile(AGENT_MOD, mods / AGENT_MOD.name)
        modlist = json.loads((mods / "mod-list.json").read_text())
        modlist["mods"] = [mod for mod in modlist["mods"] if mod["name"] not in ("factorio-mcp", "agentic-companion")]
        modlist["mods"].append({"name": "agentic-companion", "enabled": True})
        write_json(mods / "mod-list.json", modlist)
        settings = profile / "server-settings.json"
        base = json.loads(self.settings.read_text())
        commands = "admins-only" if base.get("allow_commands") == "false" else base.get("allow_commands", "admins-only")
        write_json(settings, base | {"auto_pause": False, "allow_commands": commands}, private=True)
        write_json(profile / "companion.json", {
            "factorioUserDir": str(ROOT),
            "rcon": {"host": "127.0.0.1", "port": RCON_PORT, "password": self.rcon_password.read_text().strip()},
        }, private=True)
        return mods, settings

    def start(self, path, agent=None):
        self.stop()
        if not is_save(path):
            raise PanelError(f"Не удалось прочитать {path.name}. Выбери другой сейв.")
        config = self.config / "panel-factorio.ini"
        config.write_text(self.config_file(path.parent.parent))
        enabled = self.agent_enabled(path.parent.parent.name) if agent is None else agent
        mods, settings = self.prepare_agent_profile() if enabled else (self.mods, self.settings)
        args = [
            str(BINARY), "--config", str(config), "--start-server", str(path),
            "--mod-directory", str(mods), "--server-settings", str(settings),
            "--server-id", str(self.config / "server-id.json"),
            "--server-adminlist", str(self.config / "server-adminlist.json"),
            "--server-banlist", str(self.config / "server-banlist.json"),
            "--server-whitelist", str(self.config / "server-whitelist.json"),
            "--use-server-whitelist", "--port", "34197",
            "--rcon-bind", f"127.0.0.1:{RCON_PORT}", "--rcon-password", self.rcon_password.read_text().strip(),
        ]
        self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline and self.healthy() and not STOPPING.is_set():
            try:
                self.command("/time")
            except (OSError, PanelError):
                time.sleep(0.5)
            else:
                if enabled:
                    try:
                        self.bind_server_body(path.parent.parent)
                        self.start_mcp()
                    except (OSError, PanelError):
                        self.stop()
                        raise
                self.error = ""
                return
        self.stop()
        raise PanelError(f"Factorio не загрузил {path.name}. Подробности в журнале Docker.")

    def bind_server_body(self, world):
        migration = world / "legacy-agent.json"
        arguments = ""
        if migration.is_file():
            previous = json.loads(migration.read_text())
            if previous.get("surface") != "nauvis":
                raise PanelError("Для переноса персонажа ожидается поверхность nauvis.")
            unit, x, y = int(previous["unit"]), float(previous["x"]), float(previous["y"])
            arguments = f', {unit}, {{x={x}, y={y}}}, "nauvis"'
        cmd = f'/silent-command rcon.print(remote.call("agentic", "enable_server_body"{arguments}))'
        # First use of a Lua command may require confirmation from Factorio.
        result = self.command(cmd).strip() or self.command(cmd).strip()
        if not result.isdigit():
            raise PanelError(f"Не удалось привязать серверного персонажа: {result[:300]}")

    def start_mcp(self):
        self.mcp_process = subprocess.Popen(
            ["node", MCP_CLI, "serve-http", "--role", "pilot"], stdin=subprocess.DEVNULL,
            env=os.environ | {
                "FACTORIO_CODEX_CONFIG": str(Path(self.agent_profile.name) / "companion.json"),
                "FACTORIO_MCP_TOKEN_FILE": str(self.config / "mcp-token"),
                "FACTORIO_MCP_HOST": "0.0.0.0",
                "FACTORIO_MCP_PORT": str(MCP_PORT),
            })
        deadline = time.monotonic() + 10
        while self.mcp_process.poll() is None and time.monotonic() < deadline and not STOPPING.is_set():
            try:
                with socket.create_connection(("127.0.0.1", MCP_PORT), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.2)
        self.stop_mcp()
        raise PanelError("Не удалось запустить MCP по HTTP. Проверь журнал Docker.")

    def mcp_healthy(self):
        return self.mcp_process is not None and self.mcp_process.poll() is None

    def stop_mcp(self):
        if self.mcp_healthy():
            self.mcp_process.terminate()
            try:
                self.mcp_process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.mcp_process.kill()
                self.mcp_process.wait()
        self.mcp_process = None

    def stop(self):
        self.stop_mcp()
        if self.healthy():
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = None
        if self.agent_profile is not None:
            self.agent_profile.cleanup()
            self.agent_profile = None

    def save_to(self, destination):
        if not self.healthy():
            raise PanelError("Factorio остановлен. Сохранение недоступно.")
        name = ".panel-" + secrets.token_hex(12)
        staging = self.active().parent / f"{name}.zip"
        self.command(f"/save {name}")
        deadline = time.monotonic() + SAVE_TIMEOUT
        while time.monotonic() < deadline and self.healthy():
            if is_save(staging):
                if destination.exists() and destination.is_symlink():
                    raise PanelError("Путь сохранения занят символической ссылкой.")
                staging.replace(destination)
                return
            time.sleep(0.25)
        raise PanelError("Factorio не закончил запись сейва.")

    def checkpoint(self, world, name):
        if world != self.state["active"]:
            raise PanelError("Активный мир сменился. Обнови список и повтори сохранение.")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise PanelError("Имя должно содержать 1–48 латинских букв, цифр, дефисов или подчёркиваний.")
        folder = self.world(world) / "checkpoints"
        path = folder / f"{name}.zip"
        if path.exists():
            raise PanelError("Чекпоинт с таким именем уже существует.")
        self.save_to(path)
        return path.name

    def delete_world(self, name):
        folder = self.world(name)
        if name == self.state["active"]:
            raise PanelError("Сначала загрузи другой мир.")
        if name not in self.world_names() or folder.is_symlink():
            raise PanelError("Мир не найден.")
        with tempfile.TemporaryDirectory(prefix=".delete-", dir=self.worlds) as temp:
            hidden = Path(temp) / "world"
            folder.rename(hidden)
            try:
                self.update(agent_worlds=[w for w in self.state.get("agent_worlds", []) if w != name],
                            last_auto={w: t for w, t in self.state["last_auto"].items() if w != name})
            except Exception:
                hidden.rename(folder)
                raise

    def create(self, name, seed=None, no_enemies=False):
        if seed is not None and (type(seed) is not int or not 0 <= seed <= 4294967295):
            raise PanelError("Сид должен быть целым числом от 0 до 4294967295.")
        if type(no_enemies) is not bool:
            raise PanelError("Некорректная настройка врагов.")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise PanelError("Имя должно содержать 1–48 латинских букв, цифр, дефисов или подчёркиваний.")
        path = self.world_save(name)
        if path.exists():
            raise PanelError("Мир с таким именем уже существует.")
        with tempfile.TemporaryDirectory(prefix=".create-", dir=self.worlds) as temp:
            work = Path(temp)
            config = work / "config.ini"
            config.write_text(self.config_file(work))
            mods = work / "mods"
            shutil.copytree(self.mods, mods)
            staged = work / f"{name}.zip"
            args = [str(BINARY), "--config", str(config), "--mod-directory", str(mods),
                    "--create", str(staged)]
            for option in ("map-gen-settings", "map-settings"):
                settings = self.config / f"{option}.json"
                if option == "map-gen-settings" and no_enemies:
                    data = json.loads(settings.read_text()) if settings.exists() else {}
                    data["no_enemies_mode"] = True
                    data.setdefault("autoplace_controls", {})["enemy-base"] = {"frequency": 0, "size": 0}
                    settings = work / "generation.json"
                    write_json(settings, data)
                if settings.exists():
                    args.extend((f"--{option}", str(settings)))
            if seed is not None:
                args.extend(("--map-gen-seed", str(seed)))
            try:
                subprocess.run(args, check=True, timeout=START_TIMEOUT)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                raise PanelError("Не удалось создать мир. Подробности в журнале Docker.") from exc
            if not is_save(staged):
                raise PanelError("Factorio не записал файл нового мира.")
            path.parent.mkdir(parents=True, exist_ok=True)
            (path.parent.parent / "checkpoints").mkdir(exist_ok=True)
            staged.replace(path)
        return name

    def resume(self, world, original_error):
        if STOPPING.is_set():
            raise original_error
        try:
            self.start(self.world_save(world))
        except (OSError, PanelError) as recovery:
            self.error = str(recovery)
            raise PanelError(f"{original_error} Не удалось вернуть прежний мир: {recovery}") from original_error
        raise PanelError(f"{original_error} Прежний мир снова запущен.") from original_error

    def switch(self, world):
        target = self.lookup(world, "world")
        previous = self.state["active"]
        if world == previous and self.healthy():
            return world
        if self.healthy():
            self.save_to(self.active())
        self.stop()
        try:
            self.start(target)
            self.record_activation(world)
        except (OSError, PanelError) as exc:
            self.stop()
            self.resume(previous, exc)
        return world

    def record_activation(self, world):
        last_auto = self.state["last_auto"].copy()
        last_auto.setdefault(world, time.time())
        self.update(active=world, last_auto=last_auto)

    def restore(self, world, kind, name):
        if kind not in ("autosave", "checkpoint"):
            raise PanelError("Выбери автосейв или чекпоинт.")
        source = self.lookup(world, kind, name)
        destination = self.world_save(world)
        if destination.is_symlink() or not destination.is_file():
            raise PanelError("Мир отсутствует.")
        previous = self.state["active"]
        root = self.world(world)
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=root) as temp:
            staged = Path(temp) / "world.zip"
            # Snapshot the selected slot before saving or stopping the running game.
            copy_save(source, staged)
            if self.healthy():
                self.save_to(self.active())
            rescue = root / "checkpoints" / f"before-restore-{stamp()}.zip"
            copy_save(destination, rescue)
            self.stop()
            try:
                staged.replace(destination)
                self.start(destination)
                self.record_activation(world)
            except (OSError, PanelError) as exc:
                self.stop()
                copy_save(rescue, destination)
                self.resume(previous, exc)
        return world

    def change_agent(self, world, enabled):
        if type(enabled) is not bool:
            raise PanelError("Некорректная настройка агента.")
        path = self.lookup(world, "world")
        if self.agent_enabled(world) == enabled:
            return
        if enabled and not AGENT_MOD.is_file():
            raise PanelError("Мод Factorio MCP недоступен в образе панели.")

        active = world == self.state["active"]
        if active and self.healthy():
            self.save_to(path)
        if enabled:
            checkpoint = self.world(world) / "checkpoints" / "before-agent-mcp.zip"
            if not checkpoint.exists():
                copy_save(path, checkpoint)

        worlds = set(self.state.get("agent_worlds", []))
        if enabled:
            worlds.add(world)
        else:
            worlds.remove(world)
        if not active:
            self.update(agent_worlds=sorted(worlds))
            return

        self.stop()
        try:
            self.start(path, agent=enabled)
            self.update(agent_worlds=sorted(worlds))
        except (OSError, PanelError) as exc:
            self.stop()
            self.resume(world, exc)

    def change_password(self, password):
        if not isinstance(password, str) or len(password) > 128 or (
                password and (not password.isprintable() or not password.strip())):
            raise PanelError("Пароль должен содержать до 128 печатных символов.")
        settings = json.loads(self.settings.read_text())
        if settings.get("game_password", "") == password:
            return
        if not self.healthy():
            write_json(self.settings, settings | {"game_password": password}, private=True)
            return
        self.save_to(self.active())
        self.stop()
        try:
            write_json(self.settings, settings | {"game_password": password}, private=True)
            self.start(self.active())
        except (OSError, PanelError) as exc:
            self.stop()
            write_json(self.settings, settings, private=True)
            self.resume(self.state["active"], exc)

    def schedule(self, interval, keep):
        if type(interval) is not int or not 0 <= interval <= 10080:
            raise PanelError("Интервал должен быть от 0 до 10 080 минут.")
        if type(keep) is not int or not 1 <= keep <= 100:
            raise PanelError("Число копий должно быть от 1 до 100.")
        self.update(interval=interval, keep=keep, last_auto={world: time.time() for world in self.world_names()})

    def maintain(self):
        if not self.healthy():
            if time.monotonic() < self.next_retry:
                return
            self.next_retry = time.monotonic() + 15
            self.start(self.active())
        world = self.state["active"]
        if self.agent_enabled(world) and not self.mcp_healthy():
            self.start_mcp()
        interval = self.state["interval"]
        if not interval:
            return
        if world not in self.state["last_auto"]:
            self.record_activation(world)
            return
        if time.time() < self.state["last_auto"][world] + 60 * interval:
            return
        folder = self.world(world) / "checkpoints"
        self.save_to(folder / f".auto-{stamp()}.zip")
        self.update(last_auto=self.state["last_auto"] | {world: time.time()})
        automatic = [path for path in self.files(folder) if path.name.startswith(".auto-")]
        for path in automatic[self.state["keep"]:]:
            path.unlink()

    def overview(self):
        def info(path):
            stat = path.stat()
            return {"name": path.name, "bytes": stat.st_size, "modified": stat.st_mtime,
                    "revision": str(stat.st_mtime_ns), "automatic": path.name.startswith(".auto-")}

        worlds = []
        for name in self.world_names():
            path = self.world_save(name)
            worlds.append({
                "name": name, "save": info(path), "agentEnabled": self.agent_enabled(name),
                "autosaves": [info(p) for p in self.files(path.parent) if AUTOSAVE.fullmatch(p.name)],
                "checkpoints": [info(p) for p in self.files(path.parent.parent / "checkpoints")],
            })
        return {
            "online": self.healthy(), "error": self.error, "active": self.state["active"],
            "interval": self.state["interval"], "keep": self.state["keep"], "worlds": worlds,
            "mcpUrl": (f"http://{os.environ.get('MCP_BIND', '127.0.0.1')}:"
                       f"{os.environ.get('MCP_PORT', '8081')}/mcp") if self.mcp_healthy() else None,
            "passwordSet": bool(json.loads(self.settings.read_text()).get("game_password")),
        }


class Handler(BaseHTTPRequestHandler):
    assets = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/app.css": ("app.css", "text/css; charset=utf-8"),
        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    }

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def send_content(self, status, content_type, size, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def send_json(self, status, value, extra=None):
        payload = json.dumps(value, ensure_ascii=False).encode()
        self.send_content(status, "application/json; charset=utf-8", len(payload), extra)
        self.wfile.write(payload)

    def authorized(self):
        header = self.headers_in("Authorization")
        scheme, _, token = header.partition(" ")
        if scheme.lower() == "basic":
            try:
                credentials = base64.b64decode(token, validate=True)
                if hmac.compare_digest(credentials, self.server.credentials):
                    return True
            except ValueError:
                pass
        self.send_json(401, {"error": "Войди как admin с паролем панели."},
                       {"WWW-Authenticate": 'Basic realm="Factorio Panel", charset="UTF-8"'})
        return False

    def headers_in(self, name):
        return self.headers.get(name, "")

    def do_GET(self):
        if not self.authorized():
            return
        url = urlsplit(self.path)
        game = self.server.game
        try:
            if url.path in self.assets:
                filename, content_type = self.assets[url.path]
                payload = (STATIC / filename).read_bytes()
                self.send_content(200, content_type, len(payload))
                self.wfile.write(payload)
            elif url.path == "/agent-mod.zip" and AGENT_MOD.is_file():
                payload = AGENT_MOD.read_bytes()
                self.send_content(200, "application/zip", len(payload), {
                    "Content-Disposition": f'attachment; filename="{AGENT_MOD.name}"',
                })
                self.wfile.write(payload)
            elif url.path == "/api/state":
                with game.lock:
                    data = game.overview()
                self.send_json(200, data)
            elif url.path == "/api/download":
                query = parse_qs(url.query)
                with game.lock:
                    path = game.lookup(*(query.get(key, [None])[0] for key in ("world", "kind", "name")))
                    archive = path.open("rb")
                with archive:
                    size = os.fstat(archive.fileno()).st_size
                    filename = query["world"][0] + ".zip" if query["kind"][0] == "world" else path.name
                    self.send_content(200, "application/zip", size, {
                        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
                    })
                    shutil.copyfileobj(archive, self.wfile)
            else:
                self.send_json(404, {"error": "Страница не найдена."})
        except PanelError as exc:
            self.send_json(400, {"error": str(exc)})

    def do_POST(self):
        if not self.authorized():
            return
        if self.headers_in("X-Factorio-Panel") != "1" or self.headers.get_content_type() != "application/json":
            self.send_json(403, {"error": "Запрос должен исходить из панели."})
            return
        try:
            length = int(self.headers_in("Content-Length"))
            if not 0 < length <= 4096:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError
        except ValueError:
            self.send_json(400, {"error": "Некорректный запрос."})
            return
        game = self.server.game
        try:
            with game.lock:
                if STOPPING.is_set():
                    raise PanelError("Панель выключается.")
                name = payload.get("name")
                if self.path == "/api/checkpoint":
                    message = f"Сохранён чекпоинт {game.checkpoint(payload.get('world'), name)}."
                elif self.path == "/api/create":
                    world = game.create(name, payload.get("seed"), payload.get("noEnemies", False))
                    message = f"Создан мир {world}."
                elif self.path == "/api/delete-world":
                    game.delete_world(name)
                    message = f"Мир {name} удалён."
                elif self.path == "/api/switch":
                    message = f"Загружен мир {game.switch(payload.get('world'))}."
                elif self.path == "/api/restore":
                    world = game.restore(payload.get("world"), payload.get("kind"), name)
                    message = f"Сейв {name} восстановлен в мире {world}."
                elif self.path == "/api/delete":
                    game.delete_snapshot(payload.get("world"), payload.get("kind"), name, payload.get("revision"))
                    message = f"Сейв {name} удалён."
                elif self.path == "/api/agent":
                    enabled = payload.get("enabled")
                    game.change_agent(payload.get("world"), enabled)
                    message = "Мод MCP включён." if enabled else "Мод MCP выключен."
                elif self.path == "/api/password":
                    game.change_password(payload.get("password"))
                    message = "Игровой пароль обновлён."
                elif self.path == "/api/schedule":
                    game.schedule(payload.get("interval"), payload.get("keep"))
                    message = "Расписание сохранено."
                else:
                    self.send_json(404, {"error": "Команда не найдена."})
                    return
                data = game.overview()
            self.send_json(200, {"message": message, "state": data})
        except PanelError as exc:
            self.send_json(400, {"error": str(exc)})
        except OSError as exc:
            print(f"Operation failed: {exc}", flush=True)
            self.send_json(500, {"error": "Операция не завершилась. Проверь журнал Docker."})


def main():
    password = os.environ.get("PANEL_PASSWORD")
    if not password:
        raise SystemExit("Set PANEL_PASSWORD in .env")
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOPPING.set())
    game = Game()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    server.game = game
    server.credentials = f"admin:{password}".encode()
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()
    try:
        while not STOPPING.is_set():
            with game.lock:
                try:
                    game.maintain()
                    if game.healthy():
                        game.error = ""
                except (OSError, PanelError) as exc:
                    game.error = str(exc)
                    print(f"Maintenance failed: {exc}", flush=True)
            STOPPING.wait(5)
    finally:
        server.shutdown()
        server.server_close()
        with game.lock:
            try:
                if game.healthy():
                    game.save_to(game.active())
            except (OSError, PanelError) as exc:
                print(f"Final save failed: {exc}", flush=True)
            finally:
                game.stop()


if __name__ == "__main__":
    main()
