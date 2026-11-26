import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import Mock, patch

with patch.dict(sys.modules, {"decky": ModuleType("decky")}):
    import main
    from src.backend import catalog_store


class LibraryMenuTests(unittest.TestCase):
    def setUp(self):
        release = {"vendor": "rgmvo", "version": "1.21", "bytes": 1024, "builds": ["123"]}
        self.catalog = {
            "100": {"title": "Installed game", "releases": [release]},
            "200": {"title": "Library game", "releases": [release]},
            "300": {"title": "Announced game", "unavailableOptions": ["В работе"]},
        }
        self.installer = Mock()
        self.installer.read.return_value = None
        self.installer.pending_switch.return_value = False
        self.installer.storage.return_value = None
        self.installer.cleanup.return_value = []
        self.installer.tracked_appids.return_value = set()
        context = patch.object(main, "context", return_value=(
            self.catalog, self.installer, {"100": (Path("game"), "123"), "400": (Path("other"), "123")},
        ))
        context.start()
        self.addCleanup(context.stop)

    def test_library_includes_uninstalled_games_without_allowing_install(self):
        games = {game["appid"]: game for game in main.menu_entries(include_uninstalled=True)}
        self.assertEqual(set(games), {"100", "200", "300"})
        self.assertFalse(games["200"]["gameInstalled"])
        self.assertFalse(games["200"]["options"][0]["compatible"])
        self.assertEqual(games["200"]["options"][0]["vendor"], "Mechanics VoiceOver")
        self.assertIsNone(games["200"]["defaultOption"])
        self.assertEqual(games["300"]["unavailableOptions"], ["В работе"])

    def test_existing_menu_shows_only_installed_games_with_packs(self):
        game, = main.menu_entries()
        self.assertEqual(game["appid"], "100")
        self.assertTrue(game["gameInstalled"])
        self.assertEqual(game["defaultOption"], "rgmvo/1.21")

    def test_removed_game_stays_in_manager_when_voiceover_files_remain(self):
        state = {"version": "1.21", "vendor": "rgmvo", "phase": "installed", "build": "123"}
        self.installer.tracked_appids.return_value = {"777"}
        self.installer.read.side_effect = lambda appid: state if appid == "777" else None
        self.installer.leftover_storage.return_value = {"hasFiles": True, "bytes": 8192}
        entry = next(game for game in main.menu_entries() if game["appid"] == "777")
        self.assertFalse(entry["gameInstalled"])
        self.assertEqual(entry["leftoverBytes"], 8192)
        self.assertEqual(entry["installed"], "rgmvo/1.21")

    def test_installed_variant_keeps_label_version_and_vendor(self):
        self.installer.read.return_value = {
            "version": "1.21", "label": "Эпизоды 1–2", "vendor": "rgmvo", "phase": "installed", "build": "123",
        }
        self.installer.storage.return_value = {
            "installedBytes": 8192, "gameDelta": 4096, "backupBytes": 4096, "sameDisk": True,
        }
        game = next(entry for entry in main.menu_entries() if entry["appid"] == "100")
        self.assertEqual(game["installedVersion"], "Эпизоды 1–2")
        self.assertEqual(game["installedRelease"], "1.21")
        self.assertEqual(game["installedVendor"], "Mechanics VoiceOver")
        self.assertEqual(game["installedStorage"]["installedBytes"], 8192)

    def test_steam_update_keeps_installed_voiceover_with_compatibility_flag(self):
        self.catalog["100"]["releases"][0]["builds"] = ["122"]
        installed_state = {
            "version": "1.21", "label": "Эпизоды 1–2", "vendor": "rgmvo", "phase": "installed", "build": "122",
        }
        self.installer.read.side_effect = lambda appid: installed_state if appid == "100" else None
        game, = main.menu_entries()
        self.assertEqual(game["installed"], "rgmvo/1.21")
        self.assertTrue(game["outdated"])
        self.assertFalse(game["options"][0]["compatible"])
        self.assertIsNone(game["defaultOption"])

    def test_edition_notice_does_not_reuse_another_appids_release(self):
        self.catalog["400"] = {
            "title": "Regional edition",
            "editionNotice": {"label": "Озвучка · проверяем издание", "note": "Отдельная сборка Steam."},
        }
        games = {game["appid"]: game for game in main.menu_entries()}
        regional = games["400"]
        self.assertTrue(regional["gameInstalled"])
        self.assertEqual(regional["editionNotice"], self.catalog["400"]["editionNotice"])
        self.assertEqual(regional["options"], [])
        self.assertIsNone(regional["defaultOption"])
        self.assertEqual(games["100"]["defaultOption"], "rgmvo/1.21")

    def test_waiting_entry_is_visible_without_an_installable_option(self):
        status = {"state": "waiting", "label": "Ждёт исходник", "note": "Ищем архив."}
        self.catalog["400"] = {"title": "Waiting", "catalogStatus": status}
        entry = next(game for game in main.menu_entries(include_uninstalled=True) if game["appid"] == "400")
        self.assertTrue(entry["gameInstalled"])
        self.assertEqual(entry["catalogStatus"], status)
        self.assertEqual(entry["options"], [])
        self.assertIsNone(entry["defaultOption"])


class EditionCatalogTests(unittest.TestCase):
    def test_remote_updates_and_cached_entries_outlive_a_failed_refresh(self):
        def snapshot(label):
            return {"schemaVersion": 2, "games": [{
                "appid": "200", "title": "Voiceover", "state": "waiting",
                "catalogStatus": {"state": "waiting", "label": label, "note": "Ищем архив."},
            }]}

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "catalog.json").write_text(json.dumps(snapshot("В комплекте")), encoding="utf-8")
            (root / "config.json").write_text(
                json.dumps({"catalogUrl": "https://catalog.example.test/catalog.json"}), encoding="utf-8")
            with patch.object(main, "PLUGIN_ROOT", root), patch.object(main, "steam_games", return_value={}), \
                    patch.multiple(main.decky, create=True, DECKY_PLUGIN_SETTINGS_DIR=root,
                                   DECKY_PLUGIN_RUNTIME_DIR=root, DECKY_USER_HOME=root, logger=Mock()), \
                    patch.object(catalog_store.CatalogRefresh, "from_config", return_value=catalog_store.CatalogRefresh(
                        interval=0, jitter=0, startup_jitter=0,
                    )), \
                    patch.object(catalog_store, "fetch_catalog", side_effect=[
                        (snapshot("Первый ответ"), {}), (snapshot("Обновлено"), {}), OSError("offline"),
                    ]):
                labels = [main.context()[0]["200"]["catalogStatus"]["label"] for _ in range(3)]
        self.assertEqual(labels, ["Первый ответ", "Обновлено", "Обновлено"])

    def test_shared_snapshot_exposes_statuses_and_filters_unready_releases(self):
        ready = {"vendor": "rgmvo", "version": "1.2", "bytes": 1024, "available": True}
        unavailable = {**ready, "version": "1.3", "available": False}
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "catalog.json").write_text(json.dumps({
                "schemaVersion": 2,
                "games": [
                    {"appid": "100", "title": "Ready", "state": "ready",
                     "catalogStatus": {"state": "ready", "label": "ZIP собран", "note": ""},
                     "releases": [ready, unavailable]},
                    {"appid": "200", "title": "Waiting", "state": "waiting",
                     "catalogStatus": {"state": "waiting", "label": "Ждёт исходник", "note": "Ищем архив."}},
                    {"appid": None, "title": "Outside Steam", "state": "nonsteam"},
                    {"appid": "400", "title": "Standalone mod", "state": "nonsteam",
                     "catalogStatus": {"state": "nonsteam", "label": "Вне Steam", "note": ""}},
                    {"appid": "300", "title": "VR", "state": "excluded",
                     "catalogStatus": {"state": "excluded", "label": "Только VR", "note": ""},
                     "releases": [ready]},
                ],
            }), encoding="utf-8")
            with patch.object(main, "PLUGIN_ROOT", root), patch.object(main, "steam_games", return_value={}), \
                    patch.multiple(main.decky, create=True, DECKY_PLUGIN_SETTINGS_DIR=root,
                                   DECKY_PLUGIN_RUNTIME_DIR=root, DECKY_USER_HOME=root):
                catalog, _, _ = main.context()
        self.assertEqual(set(catalog), {"100", "200", "300"})
        self.assertEqual(catalog["100"]["releases"], [ready])
        self.assertEqual(catalog["200"]["catalogStatus"]["label"], "Ждёт исходник")
        self.assertFalse(catalog["300"]["releases"])

    def test_bundled_editions_extend_custom_catalog_without_replacing_releases(self):
        release = {"vendor": "cool-games", "version": "1.0", "bytes": 1024}
        editions = {
            "100": {"title": "Base", "label": "Озвучка · готовим ZIP", "note": "Базовая игра."},
            "200": {"title": "Regional", "label": "Озвучка · проверяем издание", "note": "Региональное издание."},
        }
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "steam-editions.json").write_text(json.dumps(editions), encoding="utf-8")
            custom = root / "custom.json"
            custom.write_text(json.dumps({
                "schemaVersion": 1,
                "games": {"100": {"title": "Custom title", "releases": [release]}},
            }), encoding="utf-8")
            (root / "config.json").write_text(json.dumps({"catalog": str(custom)}), encoding="utf-8")
            with patch.object(main, "PLUGIN_ROOT", root), patch.object(main, "steam_games", return_value={}), \
                    patch.multiple(main.decky, create=True, DECKY_PLUGIN_SETTINGS_DIR=root,
                                   DECKY_PLUGIN_RUNTIME_DIR=root, DECKY_USER_HOME=root):
                catalog, _, _ = main.context()
        self.assertEqual(catalog["100"]["title"], "Custom title")
        self.assertEqual(catalog["100"]["releases"], [release])
        self.assertEqual(catalog["200"]["editionNotice"]["note"], "Региональное издание.")
        self.assertNotIn("releases", catalog["200"])
