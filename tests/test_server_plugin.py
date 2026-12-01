import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from sourcebox.bridges import server_plugin
from sourcebox.bridges.server_plugin import (
    ServerPluginBridge,
    find_game_directory,
    game_from_arguments,
    installed_stock_games,
    spawn_commands,
)
from sourcebox.install_manifest import InstallManifest


class FakePlugin:
    """Speaks the plugin's protocol so the Python client can be tested on any OS."""

    def __init__(self, token):
        self.token = token
        self.commands = []
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        try:
            conn, _ = self.server.accept()
        except OSError:
            return
        with conn:
            buffer = b""
            authed = False
            while True:
                try:
                    data = conn.recv(512)
                except OSError:
                    return
                if not data:
                    return
                buffer += data
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    text = line.decode()
                    if not authed:
                        if text != f"AUTH {self.token}":
                            conn.sendall(b"DENIED\n")
                            return
                        authed = True
                        conn.sendall(b"READY 1.0.0\n")
                    else:
                        self.commands.append(text)
                        conn.sendall(b"OK\n")

    def close(self):
        self.server.close()


class GameDetectionTests(unittest.TestCase):
    def test_game_argument_maps_to_stock_game(self):
        cases = {
            ("hl2.exe", "-game", "episodic"): "Half-Life 2: Episode One",
            ("hl2.exe", "-game", "ep2", "-novid"): "Half-Life 2: Episode Two",
            ("hl2.exe", "-game", "portal"): "Portal",
            ("hl2.exe", "-game", "C:\\Games\\Half-Life 2\\hl2"): "Half-Life 2",
            ("hl2.exe", "-game", '"lostcoast"'): "Half-Life 2: Lost Coast",
        }
        for cmdline, expected in cases.items():
            self.assertEqual(game_from_arguments(cmdline), expected)

    def test_other_games_are_not_claimed(self):
        self.assertIsNone(game_from_arguments(("hl2.exe", "-game", "tf")))
        self.assertIsNone(game_from_arguments(("hl2.exe", "-game", "garrysmod")))
        self.assertIsNone(game_from_arguments(("hl2.exe", "-game")))
        self.assertIsNone(game_from_arguments(None))

    def test_finds_game_directory_beside_or_under_root(self):
        with tempfile.TemporaryDirectory() as temp:
            common = Path(temp, "steamapps", "common")
            (common / "Half-Life 2" / "episodic").mkdir(parents=True)
            (common / "Half-Life 2" / "episodic" / "gameinfo.txt").write_text("x")
            (common / "Half-Life 2" / "hl2.exe").write_text("x")
            (common / "Portal" / "portal").mkdir(parents=True)
            (common / "Portal" / "portal" / "gameinfo.txt").write_text("x")
            (common / "Portal" / "hl2.exe").write_text("x")

            found = installed_stock_games([temp])
            self.assertEqual(
                set(found), {"Half-Life 2: Episode One", "Portal"}
            )
            direct = find_game_directory("Portal", [str(common / "Portal")])
            self.assertEqual(direct, str(common / "Portal" / "portal"))


class InsecureFlagTests(unittest.TestCase):
    def test_detects_the_insecure_launch_option(self):
        self.assertTrue(server_plugin.started_insecure(("hl2.exe", "-game", "portal", "-insecure")))
        self.assertTrue(server_plugin.started_insecure(("hl2.exe", "-INSECURE")))
        self.assertFalse(server_plugin.started_insecure(("hl2.exe", "-game", "portal", "-steam")))
        self.assertFalse(server_plugin.started_insecure(None))


class TerminatedTests(unittest.TestCase):
    def test_commands_end_with_a_semicolon_exactly_once(self):
        self.assertEqual(server_plugin.terminated("echo hi"), "echo hi;")
        self.assertEqual(server_plugin.terminated("echo hi;"), "echo hi;")
        self.assertEqual(server_plugin.terminated("  sv_cheats 1  "), "sv_cheats 1;")


class SpawnCommandTests(unittest.TestCase):
    def test_spawn_enables_cheats_then_creates_prop(self):
        self.assertEqual(
            spawn_commands("props/srcbox/srcbox.mdl"),
            ["sv_cheats 1", "prop_physics_create props/srcbox/srcbox.mdl"],
        )
        self.assertEqual(
            spawn_commands("models\\props\\srcbox.mdl")[1],
            "prop_physics_create props/srcbox.mdl",
        )

    def test_unsafe_model_paths_are_refused(self):
        for bad in ("", "a;quit", 'a"b', "a\nquit"):
            self.assertIsNone(spawn_commands(bad))


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.game = self.root / "game" / "hl2"
        self.game.mkdir(parents=True)
        self.dll = self.root / "plugin.dll"
        self.dll.write_bytes(b"MZ-test")
        self.manifest = InstallManifest(self.root / "state")

    def tearDown(self):
        self.temp.cleanup()

    def bridge(self, **kwargs):
        return ServerPluginBridge(
            "Half-Life 2", str(self.game), manifest=self.manifest, dll_path=str(self.dll), **kwargs
        )

    def test_install_writes_dll_and_key_then_undo_removes_them(self):
        bridge = self.bridge()
        self.assertTrue(bridge.install())
        dll = self.game / "addons" / "sourcebox_plugin.dll"
        key = self.game / "addons" / "sourcebox_plugin.key"
        vdf = self.game / "addons" / "sourcebox_plugin.vdf"
        self.assertIn('"file"\t"addons/sourcebox_plugin"', vdf.read_text())
        self.assertEqual(dll.read_bytes(), b"MZ-test")
        token, port = key.read_text().split()
        self.assertEqual(token, bridge.token)
        self.assertGreaterEqual(len(token), 16)
        self.assertEqual(int(port), bridge.port)

        self.manifest.undo()
        self.assertFalse(dll.exists())
        self.assertFalse(key.exists())
        self.assertFalse(vdf.exists())
        self.assertFalse((self.game / "addons").exists())

    def test_install_never_overwrites_a_users_dll(self):
        existing = self.game / "addons" / "sourcebox_plugin.dll"
        existing.parent.mkdir()
        existing.write_bytes(b"theirs")
        self.assertFalse(self.bridge().install())
        self.assertEqual(existing.read_bytes(), b"theirs")

    def test_install_fails_cleanly_without_the_dll(self):
        bridge = self.bridge()
        bridge.dll_path = str(self.root / "missing.dll")
        self.assertFalse(bridge.install())

    def test_token_is_kept_across_restarts_but_differs_per_machine(self):
        first = self.bridge().token
        self.assertEqual(self.bridge().token, first, "a restart must not lock out a loaded plugin")
        other = ServerPluginBridge(
            "Half-Life 2", str(self.game),
            manifest=InstallManifest(self.root / "other-state"), dll_path=str(self.dll),
        )
        self.assertNotEqual(other.token, first)
        self.assertEqual(len(first), 32)

    def test_commands_reach_the_plugin_after_auth(self):
        bridge = self.bridge()
        plugin = FakePlugin(bridge.token)
        self.addCleanup(plugin.close)
        bridge.port = plugin.port
        self.assertTrue(bridge.spawn("props/srcbox/srcbox.mdl"))
        # the engine rejects ServerCommand text that does not end in ; or newline
        self.assertEqual(
            plugin.commands,
            ["sv_cheats 1;", "prop_physics_create props/srcbox/srcbox.mdl;"],
        )
        bridge.stop()

    def test_wrong_token_is_rejected(self):
        bridge = self.bridge()
        plugin = FakePlugin("not-the-token")
        self.addCleanup(plugin.close)
        bridge.port = plugin.port
        self.assertFalse(bridge.connect())
        self.assertFalse(bridge.send_command("quit"))
        self.assertEqual(plugin.commands, [])

    def test_unreachable_plugin_reports_failure_not_exception(self):
        bridge = self.bridge()
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        bridge.port = probe.getsockname()[1]
        probe.close()
        self.assertFalse(bridge.send_command("echo hi"))

    def test_multiline_commands_are_refused(self):
        bridge = self.bridge()
        self.assertFalse(bridge.send_command("echo a\nquit"))


class PrepareTests(unittest.TestCase):
    def make_library(self, root, games):
        common = Path(root, "steamapps", "common")
        for folder, game_dir in games:
            (common / folder / game_dir).mkdir(parents=True)
            (common / folder / game_dir / "gameinfo.txt").write_text("x")
            (common / folder / "hl2.exe").write_text("x")  # the Windows build of the game

    def test_installs_into_every_stock_game_and_undo_removes_it_all(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_library(root / "lib", [("Half-Life 2", "hl2"), ("Portal", "portal")])
            dll = root / "p.dll"
            dll.write_bytes(b"MZ")
            manifest = InstallManifest(root / "state")
            real = server_plugin.find_resource
            server_plugin.find_resource = lambda _: str(dll)
            try:
                prepared = server_plugin.prepare_installed_games(
                    manifest=manifest, libraries=[str(root / "lib")]
                )
            finally:
                server_plugin.find_resource = real
            names = {bridge.active_game for bridge in prepared}
            self.assertEqual(names, {"Half-Life 2", "Portal"})
            tokens = {bridge.token for bridge in prepared}
            self.assertEqual(len(tokens), 1, "one token, so any bridge reaches whichever game runs")
            for bridge in prepared:
                self.assertTrue(Path(bridge.addons_dir, "sourcebox_plugin.vdf").exists())

            manifest.undo()
            for bridge in prepared:
                self.assertFalse(Path(bridge.addons_dir).exists())

    def test_linux_native_installs_are_skipped(self):
        # a Linux depot has hl2_linux, not hl2.exe: it could never load a Windows DLL
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_library(root / "lib", [("Half-Life 2", "hl2")])
            (root / "lib" / "steamapps" / "common" / "Half-Life 2" / "hl2.exe").unlink()
            (root / "lib" / "steamapps" / "common" / "Half-Life 2" / "hl2_linux").write_text("x")
            self.assertEqual(server_plugin.installed_stock_games([str(root / "lib")]), {})

    def test_no_stock_games_means_nothing_installed(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(
                server_plugin.prepare_installed_games(
                    manifest=InstallManifest(Path(temp, "state")), libraries=[temp]
                ),
                [],
            )


class LockedDllTests(unittest.TestCase):
    """Windows cannot delete a DLL a running game has loaded."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.game = self.root / "game" / "hl2"
        self.game.mkdir(parents=True)
        self.dll = self.root / "plugin.dll"
        self.dll.write_bytes(b"MZ-test")
        self.target = self.game / "addons" / "sourcebox_plugin.dll"

    def bridge(self, manifest):
        return ServerPluginBridge("Half-Life 2", str(self.game), manifest=manifest,
                                  dll_path=str(self.dll))

    def lock_the_dll(self):
        from unittest import mock

        real = os.remove

        def remove(path, *args, **kwargs):
            if str(path) == str(self.target):
                raise PermissionError(32, "being used by another process")
            return real(path, *args, **kwargs)

        return mock.patch("sourcebox.install_manifest.os.remove", remove)

    def test_a_locked_dll_stays_recorded_and_is_removed_by_the_next_start(self):
        first = InstallManifest(self.root / "state")
        self.assertTrue(self.bridge(first).install())
        with self.lock_the_dll():
            done = first.undo()
        self.assertTrue(any(str(label).startswith("failed") for label, _ in done))
        self.assertTrue(self.target.exists(), "the game still holds it")
        self.assertTrue(Path(first.path).exists(), "the failure is remembered")
        self.assertFalse((self.game / "addons" / "sourcebox_plugin.key").exists())

        second = InstallManifest(self.root / "state")  # the next SourceBox start
        second.undo_leftovers()
        self.assertFalse(self.target.exists())
        self.assertFalse((self.game / "addons").exists())
        self.assertFalse(Path(second.path).exists())

    def test_installing_again_while_still_locked_adopts_the_old_dll(self):
        first = InstallManifest(self.root / "state")
        self.assertTrue(self.bridge(first).install())
        with self.lock_the_dll():
            first.undo()
            second = InstallManifest(self.root / "state")
            second.undo_leftovers()  # still locked: fails again, stays recorded
            again = self.bridge(second)
            self.assertTrue(again.install(), "our own leftover DLL must not block a reinstall")
        self.assertTrue((self.game / "addons" / "sourcebox_plugin.vdf").exists())

        second.undo()  # the game has quit by now
        self.assertFalse((self.game / "addons").exists())

    def test_a_different_file_at_the_same_path_is_still_refused(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"someone elses plugin")
        manifest = InstallManifest(self.root / "state")
        self.assertFalse(self.bridge(manifest).install())
        self.assertEqual(self.target.read_bytes(), b"someone elses plugin")


class ManagerWiringTests(unittest.TestCase):
    def test_manager_uses_plugin_when_no_other_bridge_connects(self):
        from sourcebox.bridges import BridgeManager

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "hl2"
            game.mkdir()
            dll = root / "p.dll"
            dll.write_bytes(b"MZ")
            manifest = InstallManifest(root / "state")
            bridge = ServerPluginBridge(
                "Portal", str(game), manifest=manifest, dll_path=str(dll), port=1
            )
            sent = []
            bridge.spawn = lambda model, distance=200: sent.append(model) or True
            manager = BridgeManager(plugin_detector=lambda: bridge, manifest=manifest)
            manager.initialize()

            self.assertEqual(manager.status, "connected")
            manager.spawn_default_cube()
            self.assertEqual(sent, ["props/srcbox/srcbox.mdl"])

            manager.cleanup()
            self.assertFalse((game / "addons").exists())

    def test_running_stock_game_beats_the_vscript_fallback(self):
        from sourcebox.bridges import BridgeManager

        class FallbackSource:  # the VScript bridge "succeeds" with a game that is not running
            active_game = "Team Fortress 2"

            def __init__(self):
                raise AssertionError("must not be created when a stock game is running")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "portal").mkdir()
            dll = root / "p.dll"
            dll.write_bytes(b"MZ")
            manifest = InstallManifest(root / "state")
            bridge = ServerPluginBridge(
                "Portal", str(root / "portal"), manifest=manifest, dll_path=str(dll), port=1
            )
            manager = BridgeManager(
                FallbackSource, plugin_detector=lambda: bridge, manifest=manifest
            ).initialize()
            self.assertIs(manager.plugin, bridge)
            self.assertIsNone(manager.source)
            manager.cleanup()

    def test_prepared_plugin_takes_over_once_the_game_is_reachable(self):
        from sourcebox.bridges import BridgeManager

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "hl2").mkdir()
            dll = root / "p.dll"
            dll.write_bytes(b"MZ")
            manifest = InstallManifest(root / "state")
            bridge = ServerPluginBridge("Half-Life 2", str(root / "hl2"), manifest=manifest,
                                        dll_path=str(dll))
            self.assertTrue(bridge.install())
            manager = BridgeManager(plugin_preparer=lambda: [bridge], manifest=manifest)
            manager.initialize()
            self.assertIs(manager.plugin, bridge)

            plugin = FakePlugin(bridge.token)
            self.addCleanup(plugin.close)
            bridge.port = plugin.port  # the game has now started and loaded the plugin
            manager.spawn_default_cube()
            self.assertEqual(plugin.commands[-1], "prop_physics_create props/srcbox/srcbox.mdl;")
            manager.cleanup()

    def test_click_reconnects_after_the_game_restarts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "hl2").mkdir()
            dll = root / "p.dll"
            dll.write_bytes(b"MZ")
            bridge = ServerPluginBridge("Half-Life 2", str(root / "hl2"),
                                        manifest=InstallManifest(root / "state"), dll_path=str(dll))
            first = FakePlugin(bridge.token)
            bridge.port = first.port
            self.assertTrue(bridge.send_command("echo one"))
            first.close()
            bridge._socket.close()  # the game quit: the old connection is dead
            second = FakePlugin(bridge.token)
            self.addCleanup(second.close)
            bridge.port = second.port  # relaunched on the same token
            self.assertTrue(bridge.send_command("echo two"))
            self.assertEqual(second.commands, ["echo two;"])

    def test_no_detector_keeps_old_behaviour(self):
        from sourcebox.bridges import BridgeManager

        with tempfile.TemporaryDirectory() as temp:
            manager = BridgeManager(manifest=InstallManifest(temp)).initialize()
            self.assertEqual(manager.status, "no_game")
            self.assertIsNone(manager.plugin)


class DllTests(unittest.TestCase):
    def test_bundled_dll_is_a_32_bit_pe_exporting_createinterface(self):
        path = server_plugin.find_resource(server_plugin.BUNDLED_DLL)
        if not path:
            self.skipTest("plugin DLL not built (run plugin/build.sh)")
        data = Path(path).read_bytes()
        self.assertEqual(data[:2], b"MZ")
        pe = int.from_bytes(data[0x3C:0x40], "little")
        self.assertEqual(data[pe : pe + 4], b"PE\0\0")
        machine = int.from_bytes(data[pe + 4 : pe + 6], "little")
        self.assertEqual(machine, 0x14C, "the game is 32-bit, so the plugin must be too")
        self.assertIn(b"CreateInterface", data)


if __name__ == "__main__":
    unittest.main()


class GameDirMatchTests(unittest.TestCase):
    def test_tf_inside_another_word_is_not_team_fortress(self):
        from sourcebox.bridges.source_discovery import mentions_game_dir

        launcher = (
            "/bin/sh .../notproton/run waitforexitandrun "
            "/Volumes/Games/SteamLibrary/steamapps/common/Portal/hl2.exe -game portal -steam"
        )
        self.assertFalse(mentions_game_dir(launcher, "tf"))

    def test_real_tf_launches_still_match(self):
        from sourcebox.bridges.source_discovery import mentions_game_dir

        for line in (
            "hl2.exe -game tf -steam",
            'hl2.exe -game "C:\\steam\\common\\Team Fortress 2\\tf" -novid',
            "tf_win64.exe -steam",
            "hl2.exe -game cstrike",
        ):
            self.assertTrue(mentions_game_dir(line, "cstrike" if "cstrike" in line else "tf"), line)
