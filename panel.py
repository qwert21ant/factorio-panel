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
RCON_PORT = 27015
SAVE_TIMEOUT = 90
START_TIMEOUT = 90
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}")
DEFAULT_STATE = {"active": None, "interval": 0, "keep": 8, "last_auto": None}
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
        self.error = ""
        self.next_retry = 0
        self.saves = ROOT / "saves"
        self.backups = ROOT / "backups"
        self.config = ROOT / "config"
        self.mods = ROOT / "mods"
        self.state_path = ROOT / "panel.json"

        for directory in (self.saves, self.backups, self.config, self.mods):
            directory.mkdir(exist_ok=True)

        self.settings = self.config / "server-settings.json"
        if not self.settings.exists():
            password = os.environ.get("GAME_PASSWORD", "")
            if not password:
                raise PanelError("Задай GAME_PASSWORD для нового сервера.")
            settings = json.loads((INSTALL / "data/server-settings.example.json").read_text())
            settings.update(name="Factorio", visibility={"public": False, "lan": False},
                            game_password=password)
            write_json(self.settings, settings, private=True)

        self.rcon_password = self.config / "rconpw"
        if not self.rcon_password.exists():
            self.rcon_password.write_text(secrets.token_hex(24))
        if not (self.mods / "mod-list.json").exists():
            write_json(self.mods / "mod-list.json", {
                "mods": [{"name": name, "enabled": True} for name in DLC],
            })

        self.state = DEFAULT_STATE.copy()
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text()))
        else:
            requested = os.environ.get("INITIAL_SAVE", "")
            if requested:
                world = self.lookup("world", requested)
            else:
                world = next((path for path in self.files(self.saves) if is_save(path)), None)
                if world is None:
                    world = self.create("default")
            if world.name.startswith("_autosave"):
                world = self.clone_to_world(world)
            self.update(active=world.name)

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

    def lookup(self, kind, name):
        if kind not in ("world", "backup") or not isinstance(name, str) or Path(name).name != name:
            raise PanelError("Некорректное имя сейва.")
        folder = self.saves if kind == "world" else self.backups
        path = folder / name
        if path not in self.files(folder) or not is_save(path):
            raise PanelError("Сейв отсутствует или ZIP повреждён.")
        return path

    def active(self):
        return self.saves / self.state["active"]

    def healthy(self):
        return self.process is not None and self.process.poll() is None

    def config_file(self, write_dir):
        return f"[path]\nread-data={INSTALL / 'data'}\nwrite-data={write_dir}\n"

    def command(self, command):
        return rcon(command, self.rcon_password.read_text().strip())

    def start(self, path):
        if not is_save(path):
            raise PanelError(f"Не удалось прочитать {path.name}. Выбери другой сейв.")
        config = self.config / "panel-factorio.ini"
        config.write_text(self.config_file(ROOT))
        args = [
            str(BINARY), "--config", str(config), "--start-server", str(path),
            "--mod-directory", str(self.mods), "--server-settings", str(self.settings),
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
                self.error = ""
                return
            except (OSError, PanelError):
                time.sleep(0.5)
        self.stop()
        raise PanelError(f"Factorio не загрузил {path.name}. Подробности в журнале Docker.")

    def stop(self):
        if self.healthy():
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = None

    def save_to(self, destination):
        if not self.healthy():
            raise PanelError("Factorio остановлен. Сохранение недоступно.")
        name = ".panel-" + secrets.token_hex(12)
        staging = self.saves / f"{name}.zip"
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

    def checkpoint(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise PanelError("Имя должно содержать 1–48 латинских букв, цифр, дефисов или подчёркиваний.")
        path = self.backups / f"{name}.zip"
        if path.exists():
            raise PanelError("Чекпоинт с таким именем уже существует.")
        self.save_to(path)
        return path.name

    def create(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise PanelError("Имя должно содержать 1–48 латинских букв, цифр, дефисов или подчёркиваний.")
        path = self.saves / f"{name}.zip"
        if path.exists():
            raise PanelError("Мир с таким именем уже существует.")
        with tempfile.TemporaryDirectory(prefix=".create-", dir=self.saves) as temp:
            work = Path(temp)
            config = work / "config.ini"
            config.write_text(self.config_file(work))
            mods = work / "mods"
            shutil.copytree(self.mods, mods)
            staged = work / path.name
            args = [str(BINARY), "--config", str(config), "--mod-directory", str(mods),
                    "--create", str(staged)]
            for option in ("map-gen-settings", "map-settings"):
                settings = self.config / f"{option}.json"
                if settings.exists():
                    args.extend((f"--{option}", str(settings)))
            try:
                subprocess.run(args, check=True, timeout=START_TIMEOUT)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                raise PanelError("Не удалось создать мир. Подробности в журнале Docker.") from exc
            if not is_save(staged):
                raise PanelError("Factorio не записал файл нового мира.")
            staged.replace(path)
        return path

    def clone_to_world(self, source):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        target = self.saves / f"restored-{stamp}-{secrets.token_hex(3)}.zip"
        with tempfile.NamedTemporaryFile(dir=self.saves, prefix=".panel-") as temp:
            shutil.copyfile(source, temp.name)
            os.link(temp.name, target)
        return target

    def switch(self, kind, name):
        source = self.lookup(kind, name)
        previous = self.active()
        if source == previous and self.healthy():
            return previous.name
        if self.healthy():
            self.save_to(previous)
        target = self.clone_to_world(source) if kind == "backup" or name.startswith("_autosave") else source
        self.stop()
        try:
            self.start(target)
            self.update(active=target.name)
        except (OSError, PanelError) as exc:
            self.stop()
            if STOPPING.is_set():
                raise
            try:
                self.start(previous)
            except (OSError, PanelError) as recovery:
                self.error = str(recovery)
                raise PanelError(f"{exc} Не удалось вернуть прежний мир: {recovery}") from exc
            raise PanelError(f"{exc} Прежний мир снова запущен.") from exc
        return target.name

    def schedule(self, interval, keep):
        if type(interval) is not int or not 0 <= interval <= 10080:
            raise PanelError("Интервал должен быть от 0 до 10 080 минут.")
        if type(keep) is not int or not 1 <= keep <= 100:
            raise PanelError("Число копий должно быть от 1 до 100.")
        self.update(interval=interval, keep=keep, last_auto=time.time())

    def maintain(self):
        if not self.healthy():
            if time.monotonic() < self.next_retry:
                return
            self.next_retry = time.monotonic() + 15
            self.start(self.active())
        interval = self.state["interval"]
        if not interval or time.time() < (self.state["last_auto"] or 0) + 60 * interval:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        self.save_to(self.backups / f".auto-{stamp}-{secrets.token_hex(3)}.zip")
        self.update(last_auto=time.time())
        automatic = [path for path in self.files(self.backups) if path.name.startswith(".auto-")]
        for path in automatic[self.state["keep"]:]:
            path.unlink()

    def overview(self):
        def info(path):
            stat = path.stat()
            return {"name": path.name, "bytes": stat.st_size, "modified": stat.st_mtime,
                    "automatic": path.name.startswith(".auto-")}

        return {
            "online": self.healthy(), "error": self.error,
            **self.state, "worlds": [info(path) for path in self.files(self.saves)],
            "backups": [info(path) for path in self.files(self.backups)],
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
            elif url.path == "/api/state":
                with game.lock:
                    data = game.overview()
                self.send_json(200, data)
            elif url.path == "/api/download":
                query = parse_qs(url.query)
                with game.lock:
                    path = game.lookup(query.get("kind", [None])[0], query.get("name", [None])[0])
                    archive = path.open("rb")
                with archive:
                    size = os.fstat(archive.fileno()).st_size
                    self.send_content(200, "application/zip", size, {
                        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name)}",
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
                    message = f"Сохранён чекпоинт {game.checkpoint(name)}."
                elif self.path == "/api/create":
                    message = f"Создан мир {game.create(name).name}."
                elif self.path == "/api/switch":
                    message = f"Загружен мир {game.switch(payload.get('kind'), name)}."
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
