"""Server plugin bridge for single-player games without VScript.

Stock Half-Life 2, Episode One/Two, Lost Coast and Portal have no scripting
hook, so SourceBox ships a small native server plugin (plugin/sourcebox_plugin.cpp,
built to bridge_scripts/server_plugin/sourcebox_plugin.dll). It listens on
127.0.0.1 and runs the console commands SourceBox sends.

How the game loads it (found by reading Portal's engine.dll):
* The `plugin_load` console command is a no-op in these Steam builds, so it cannot
  be used. The engine instead scans `<game>/addons/*.vdf` when the game server
  initialises (a map loaded from the main menu) and loads the DLL each file names.
* The engine's module signature check can refuse an unsigned plugin silently, but
  Half-Life 2, its episodes and Portal all loaded it without `-insecure`. Treat
  `-insecure` only as a fallback if some game never loads the plugin.

The plugin only accepts a connection that starts with `AUTH <token>`. The token
is generated here and written next to the DLL, so other programs (or web pages
talking to localhost) cannot make the game run commands.

Everything written into the game goes through install_manifest, so it is undone
when SourceBox closes.
"""

import os
import secrets
import socket

from sourcebox import install_manifest
from sourcebox.resources import find_resource

DEFAULT_PORT = 28455
DLL_NAME = "sourcebox_plugin.dll"
KEY_NAME = "sourcebox_plugin.key"
LOG_NAME = "sourcebox_plugin.log"
TOKEN_NAME = "plugin_token"
VDF_NAME = "sourcebox_plugin.vdf"
VDF_TEXT = '"Plugin"\n{\n\t"file"\t"addons/sourcebox_plugin"\n}\n'
BUNDLED_DLL = os.path.join("bridge_scripts", "server_plugin", DLL_NAME)
MANAGED_MARKER = "sourcebox-managed"

# folder under steamapps/common, game directory (the -game argument)
STOCK_GAMES = {
    "Half-Life 2": {"folder": "Half-Life 2", "game_dir": "hl2"},
    "Half-Life 2: Episode One": {"folder": "Half-Life 2", "game_dir": "episodic"},
    "Half-Life 2: Episode Two": {"folder": "Half-Life 2", "game_dir": "ep2"},
    "Half-Life 2: Lost Coast": {"folder": "Half-Life 2", "game_dir": "lostcoast"},
    "Portal": {"folder": "Portal", "game_dir": "portal"},
}

_GAME_BY_DIR = {info["game_dir"]: name for name, info in STOCK_GAMES.items()}


def game_from_arguments(cmdline):
    """The stock game named by a process's `-game` argument, or None."""
    args = list(cmdline or ())
    for index, arg in enumerate(args[:-1]):
        if arg.lower() == "-game":
            value = args[index + 1].strip('"').replace("\\", "/").rstrip("/")
            return _GAME_BY_DIR.get(value.rsplit("/", 1)[-1].lower())
    return None


def started_insecure(cmdline):
    """True if the game was launched with -insecure (the fallback if a plugin is ignored)."""
    return any(str(arg).lower() == "-insecure" for arg in (cmdline or ()))


def is_windows_install(game_dir):
    """True if this game folder belongs to the Windows build of the game.

    The plugin is a Windows DLL. The Windows depot has hl2.exe in the folder that
    holds the game directory; a Linux-native install has hl2_linux instead, which
    could never load the plugin, so it must not be offered one.
    """
    return os.path.isfile(os.path.join(os.path.dirname(game_dir), "hl2.exe"))


def find_game_directory(game_name, search_roots):
    """The `<root>/<game_dir>` folder holding gameinfo.txt, or None.

    search_roots are candidate folders: a running process's working directory,
    its exe folder, or `<library>/steamapps/common`.
    """
    info = STOCK_GAMES[game_name]
    for root in search_roots:
        if not root:
            continue
        for base in (root, os.path.join(root, info["folder"])):
            game_dir = os.path.join(base, info["game_dir"])
            if os.path.isfile(os.path.join(game_dir, "gameinfo.txt")):
                return game_dir
    return None


def installed_stock_games(libraries):
    """{game name: game dir} for every stock game found in the Steam libraries."""
    found = {}
    for name in STOCK_GAMES:
        roots = [os.path.join(library, "steamapps", "common") for library in libraries]
        game_dir = find_game_directory(name, roots)
        if game_dir and is_windows_install(game_dir):
            found[name] = game_dir
    return found


def terminated(command):
    """The command as the engine's ServerCommand wants it.

    ServerCommand rejects any text that does not end in a newline or semicolon
    ("Error, bad server command"), so every command is sent ending with ";".
    """
    command = command.strip()
    return command if command.endswith(";") else command + ";"


def spawn_commands(model_path):
    """Console commands that put a prop in front of the player.

    prop_physics_create is a cheat command, so the cheat flag is switched on
    first. It places the prop at the crosshair, so no distance is needed.
    """
    model = model_path.replace("\\", "/").strip()
    if not model or any(ch in model for ch in ';"\n\r'):
        return None
    if model.lower().startswith("models/"):
        model = model[len("models/"):]
    return ["sv_cheats 1", f"prop_physics_create {model}"]


def _steam_libraries():
    from sourcebox import steam

    install = steam.find_steam_install()
    return steam.parse_library_folders(install) if install else []


def prepare_installed_games(manifest=None, libraries=None):
    """Install the plugin into every stock game found, running or not.

    The engine only loads plugins while the game starts, so installing after the
    game is already running means restarting it. Installing ahead of time lets the
    user start SourceBox first and launch the game whenever; the manifest removes
    everything again when SourceBox closes. Returns the bridges that installed.
    """
    if libraries is None:
        libraries = _steam_libraries()
    prepared = []
    for name, game_dir in installed_stock_games(libraries).items():
        bridge = ServerPluginBridge(name, game_dir, manifest=manifest)
        if bridge.install():
            prepared.append(bridge)
    return prepared


def detect_running_game(manifest=None, libraries=None):
    """A ServerPluginBridge for the stock game that is running now, or None.

    libraries are the Steam libraries to search; by default they come from the
    Steam install (or CrossOver bottle) SourceBox already knows how to find.
    """
    import psutil

    if libraries is None:
        libraries = _steam_libraries()
    library_roots = [os.path.join(lib, "steamapps", "common") for lib in libraries]

    for proc in psutil.process_iter(["name", "cmdline", "exe", "cwd"]):
        try:
            game_name = game_from_arguments(proc.info.get("cmdline"))
            if not game_name:
                continue
            exe = proc.info.get("exe") or ""
            roots = [proc.info.get("cwd"), os.path.dirname(exe) if exe else None] + library_roots
            game_dir = find_game_directory(game_name, roots)
            if game_dir and is_windows_install(game_dir):
                print(f"  [found] {game_name} (server plugin)")
                bridge = ServerPluginBridge(game_name, game_dir, manifest=manifest)
                bridge.insecure = started_insecure(proc.info.get("cmdline"))
                return bridge
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return None


class ServerPluginBridge:
    def __init__(self, game_name, game_dir, *, port=DEFAULT_PORT, manifest=None, dll_path=None):
        if game_name not in STOCK_GAMES:
            raise ValueError(f"unsupported game: {game_name}")
        self.active_game = game_name
        self.game_dir = game_dir
        self.port = port
        self.manifest = manifest
        self.dll_path = dll_path or find_resource(BUNDLED_DLL)
        self.token = self._load_or_create_token()
        self.addons_dir = os.path.join(game_dir, "addons")
        self.installed = False
        self.insecure = None  # None = unknown, otherwise whether -insecure was passed
        self._socket = None
        self.command_count = 0

    def _load_or_create_token(self):
        """The secret shared with the plugin, kept across SourceBox restarts.

        The plugin reads it once when the game loads it. A fresh token on every
        SourceBox start would lock out a plugin that is already loaded, forcing a
        game restart each time.
        """
        directory = self._manifest().directory
        path = os.path.join(directory, TOKEN_NAME)
        try:
            with open(path, "r", encoding="ascii") as handle:
                token = handle.read().strip()
            if len(token) == 32 and all(ch in "0123456789abcdef" for ch in token):
                return token
        except (OSError, UnicodeDecodeError):
            pass
        token = secrets.token_hex(16)
        try:
            os.makedirs(directory, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                handle.write(token + "\n")
        except OSError:
            pass  # still works for this run, the game just needs a restart next time
        return token

    load_hint = (
        "the game loads the plugin only while it starts, so launch (or restart) it "
        "after SourceBox is running, then load a map. If it still never loads, add "
        "-insecure to the game's launch options"
    )

    def _manifest(self):
        return self.manifest or install_manifest.current()

    def install(self):
        """Copy the plugin and its key into the game; False if that is not possible."""
        if not self.dll_path or not os.path.isfile(self.dll_path):
            print(f"  [error] plugin DLL missing ({BUNDLED_DLL}); build it with plugin/build.sh")
            return False
        manifest = self._manifest()
        try:
            with open(self.dll_path, "rb") as handle:
                dll = handle.read()
            dll_target = os.path.join(self.addons_dir, DLL_NAME)
            if not manifest.write_new_bytes(dll_target, dll):
                # Something is already there. If it is exactly our DLL, an earlier run
                # could not delete it (Windows locks a DLL the game has loaded), so take
                # it over. Anything else is the user's file: leave it alone.
                if not manifest.adopt_identical(dll_target, dll):
                    print(f"  [error] {dll_target} already exists and is not SourceBox's")
                    return False
            manifest.write_text(
                os.path.join(self.addons_dir, KEY_NAME),
                f"{self.token}\n{self.port}\n",
                encoding="ascii",
                newline="\n",
            )
            # the engine reads this file to find the DLL
            manifest.write_text(
                os.path.join(self.addons_dir, VDF_NAME), VDF_TEXT, encoding="ascii", newline="\n"
            )
            # the plugin writes this itself; remember it so it is removed on exit
            manifest.track(os.path.join(self.addons_dir, LOG_NAME))
        except OSError as error:
            print(f"  [error] could not install the server plugin: {error}")
            return False
        self.installed = True
        return True

    # ------------------------------------------------------------ connection

    def is_connected(self):
        return self._socket is not None

    def connect(self, timeout=2.0):
        """Connect and authenticate; False until the game has loaded the plugin."""
        self.close()
        try:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        except OSError:
            return False
        try:
            sock.settimeout(timeout)
            sock.sendall(f"AUTH {self.token}\n".encode("ascii"))
            reply = sock.recv(64).decode("ascii", errors="replace")
        except OSError:
            sock.close()
            return False
        if not reply.startswith("READY"):
            sock.close()
            return False
        self._socket = sock
        return True

    def close(self):
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None

    def send_command(self, command):
        """Run one console command in the game; True once the plugin queued it.

        A connection left over from an earlier game session is dead, so a failed send
        is retried once on a fresh connection before giving up.
        """
        if not command or "\n" in command or "\r" in command:
            return False
        for attempt in range(2):
            if not self.is_connected() and not self.connect():
                break
            try:
                self._socket.sendall(terminated(command).encode("utf-8") + b"\n")
                return self._socket.recv(16).startswith(b"OK")
            except OSError:
                self.close()
        print(f"  [error] plugin not reachable; {self.load_hint}")
        return False

    def spawn(self, model_path, distance=200):
        commands = spawn_commands(model_path)
        if not commands:
            print("[error] invalid model path")
            return False
        self.command_count += 1
        print(f"\n[command #{self.command_count}] {model_path}")
        return all(self.send_command(command) for command in commands)

    def stop(self):
        self.close()
