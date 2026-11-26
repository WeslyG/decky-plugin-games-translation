import asyncio
import errno
import json
import re
import shutil
import sys
from pathlib import Path
from threading import Lock

import decky

PLUGIN_ROOT = Path(__file__).resolve().parent
# Decky loads main.py by path, outside the usual package import.
sys.path.insert(0, str(PLUGIN_ROOT))
from src.backend.catalog_store import load_library  # noqa: E402
from src.backend.downloads import TERMINAL, Cancelled, DownloadJob  # noqa: E402
from src.backend.voiceovers import (  # noqa: E402
    Installer,
    archive_spec,
    get_archive,
    safe_path,
    steam_games,
)

OPERATION = Lock()
APP_ID = re.compile(r"[1-9][0-9]{0,11}")
VENDOR_NAMES = {"gamesvoice": "GamesVoice", "rgmvo": "Mechanics VoiceOver", "cool-games": "Cool-Games"}


def context():
    settings = Path(decky.DECKY_PLUGIN_SETTINGS_DIR)
    config_file = settings / "config.json"
    config = json.loads(config_file.read_text(encoding="utf-8")) if config_file.is_file() else {}
    runtime = Path(decky.DECKY_PLUGIN_RUNTIME_DIR)
    catalog, shared = load_library(PLUGIN_ROOT, runtime, config, getattr(decky, "logger", None))
    installer = Installer(runtime / "installs", Path(config.get("archives", settings / "archives")))
    home = Path(decky.DECKY_USER_HOME)
    editions_file = PLUGIN_ROOT / "steam-editions.json"
    if not shared and editions_file.is_file():
        editions = json.loads(editions_file.read_text(encoding="utf-8"))
        for appid, edition in editions.items():
            record = catalog.setdefault(appid, {"title": edition["title"]})
            record.setdefault("editionNotice", {"label": edition["label"], "note": edition["note"]})
    return catalog, installer, steam_games(home)


def release_id(release):
    return f"{release['vendor']}/{release['version']}"


def menu_option(release, build):
    label = release.get("label") or release["version"]
    vendor = VENDOR_NAMES.get(release["vendor"], release["vendor"])
    return {"id": release_id(release), "label": f"{label} · {vendor}",
            "vendor": vendor, "version": release.get("sourceVersion") or release["version"], "bytes": release["bytes"],
            "compatible": build is not None and (not release.get("builds") or build in release["builds"])}


def install_space(game, runtime):
    try:
        game_free = shutil.disk_usage(game).free
        runtime_free = shutil.disk_usage(runtime).free
        same_disk = game.stat().st_dev == runtime.stat().st_dev
    except OSError:
        return None
    return {"gameFree": game_free, "downloadFree": runtime_free, "sameDisk": same_disk}


def menu_entries(include_uninstalled=False):
    catalog, installer, games = context()
    if OPERATION.acquire(blocking=False):
        try:
            clean_storage(installer)
        finally:
            OPERATION.release()
    result = []
    appids = games.keys() | installer.tracked_appids()
    if include_uninstalled:
        appids |= catalog.keys()
    for appid in appids:
        if not APP_ID.fullmatch(appid):
            continue
        build = games[appid][1] if appid in games else None
        record = catalog.get(appid, {})
        state = installer.read(appid)
        pending = installer.pending_switch(appid)
        leftovers = installer.leftover_storage(appid, state) if state and appid not in games and not pending else None
        if leftovers is not None and not leftovers["hasFiles"] and OPERATION.acquire(blocking=False):
            try:
                if installer.read(appid) == state:
                    installer.remove_leftovers(appid, state, empty_only=True)
                    decky.logger.info("Steam уже удалил данные озвучки %s. Запись очищена.", appid)
                    state = leftovers = None
            except (OSError, ValueError) as error:
                decky.logger.info("Отложена очистка записи озвучки %s: %s", appid, error)
            finally:
                OPERATION.release()
        if not pending and not state and not any(record.get(field) for field in
                                                 ("releases", "unavailableOptions", "editionNotice", "catalogStatus")):
            continue
        releases = record.get("releases", [])
        options = [menu_option(release, build) for release in releases]
        installed = release_id(state) if state else None
        installed_option = next((item for item in options if item["id"] == installed), None)
        preferred = record.get("preferredVersion")
        default = next((item["id"] for release, item in zip(releases, options)
                        if item["compatible"] and release["version"] == preferred), None)
        if default is None:
            default = next((item["id"] for item in options if item["compatible"]), None)
        build_changed = state is not None and build is not None and build != state["build"]
        build_unsupported = installed_option is not None and build is not None and not installed_option["compatible"]
        result.append({
            "appid": appid, "title": record.get("title", f"Steam {appid}"),
            "gameInstalled": build is not None,
            "installSpace": install_space(games[appid][0], installer.root.parent) if appid in games and releases else None,
            "options": options, "defaultOption": default,
            "unavailableOptions": record.get("unavailableOptions", []),
            "editionNotice": record.get("editionNotice"),
            "catalogStatus": record.get("catalogStatus"),
            "installed": installed,
            "installedVersion": state.get("label", state["version"]) if state else None,
            "installedRelease": installed_option["version"] if installed_option else state["version"] if state else None,
            "installedVendor": VENDOR_NAMES.get(state["vendor"], state["vendor"]) if state else None,
            "installedStorage": installer.storage(appid, games[appid][0], state) if state and appid in games else None,
            "leftoverBytes": leftovers["bytes"] if leftovers is not None and leftovers["hasFiles"] else None,
            "interrupted": pending or bool(state and state["phase"] != "installed"),
            "outdated": build_changed or build_unsupported,
        })
    return sorted(result, key=lambda game: game["title"].casefold())


def clean_storage(installer):
    for message in installer.cleanup():
        decky.logger.info("%s", message)


def storage_installer():
    runtime = Path(decky.DECKY_PLUGIN_RUNTIME_DIR)
    settings = Path(decky.DECKY_PLUGIN_SETTINGS_DIR)
    return Installer(runtime / "installs", settings / "archives")


def storage_context():
    try:
        games = steam_games(Path(decky.DECKY_USER_HOME))
    except (OSError, ValueError):
        decky.logger.warning("Steam library unavailable during storage scan", exc_info=True)
        games = {}
    return storage_installer(), games


def list_storage_entries(*, clean=False):
    installer, games = storage_context()
    if clean:
        try:
            maintain_storage_files(installer)
        except (OSError, ValueError):
            decky.logger.warning("Voiceover cleanup deferred", exc_info=True)
    return installer.storage_report(games)


def maintain_storage_files(installer=None):
    if OPERATION.acquire(blocking=False):
        try:
            clean_storage(installer if installer is not None else storage_installer())
        finally:
            OPERATION.release()


def clear_storage_entry(item_id):
    if not OPERATION.acquire(blocking=False):
        raise ValueError("Дождитесь завершения текущей операции.")
    try:
        installer, games = storage_context()
        installer.clear_storage_item(item_id, games)
    finally:
        OPERATION.release()


def resumed_release(item_id):
    catalog, installer, games = context()
    entry = next((item for item in installer.storage_report(games) if item["id"] == item_id), {})
    appid, target = entry.get("appid"), entry.get("target")
    if entry.get("kind") != "download" or appid not in games or not target:
        raise ValueError("Установите игру или выберите актуальную озвучку на её странице.")
    if installer.pending_switch(appid):
        raise ValueError("Сначала восстановите файлы игры.")
    release = next((r for r in catalog.get(appid, {}).get("releases", []) if release_id(r) == target), None)
    if not release or item_id != f"downloads/{release['sha256']}.part":
        raise ValueError("В каталоге уже другой ZIP. Остаток старой загрузки можно удалить.")
    state = installer.read(appid)
    return appid, release_id(state) if state else None, target, release["sha256"]


def game_is_running(appid):
    value = appid.encode()
    for process in Path("/proc").iterdir() if sys.platform == "linux" else ():
        if not process.name.isdecimal():
            continue
        try:
            environment = (process / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"SteamAppId=" + value in environment or b"SteamGameId=" + value in environment:
            return True
    return False


def toggle(appid, expected, target, job=None, *, resume_digest=None):
    if not isinstance(appid, str) or not APP_ID.fullmatch(appid):
        raise ValueError("Неверный Steam AppID")
    if target is not None and target == expected:
        raise ValueError("Этот вариант уже установлен.")
    if not OPERATION.acquire(blocking=False):
        raise ValueError("Дождитесь завершения текущей операции")
    archive = partial = None
    discard_archive = False
    try:
        catalog, installer, games = context()
        clean_storage(installer)
        if game_is_running(appid):
            raise ValueError("Закройте игру перед изменением озвучки.")
        if appid not in games:
            state = installer.read(appid)
            if target is not None or not state:
                raise ValueError("Сначала установите игру в Steam.")
            if release_id(state) != expected:
                raise ValueError("Состояние изменилось. Откройте список снова.")
            if job:
                job.check(phase="applying")
                job.event("Удаление остатков озвучки")
            if installer.remove_leftovers(appid, state):
                return "Остатки озвучки удалены"
            return "Временные файлы ещё на диске. Подробности в меню озвучек."
        game, build = games[appid]
        if installer.pending_switch(appid):
            if job:
                job.check(phase="applying")
            installer.recover_switch(appid, game, build)
            return
        state = installer.read(appid)
        if (release_id(state) if state else None) != expected:
            raise ValueError("Состояние изменилось. Откройте список снова.")
        package = next((release for release in catalog.get(appid, {}).get("releases", [])
                        if release_id(release) == target), None)
        if target is not None and package is None:
            raise ValueError("В каталоге нет выбранного варианта")
        expected_version = state["version"] if state else None

        if job and package is not None and target != expected:
            installer.validate_package(game, build, package)
            total, digest = archive_spec(package)
            if resume_digest is not None and digest != resume_digest:
                raise ValueError("Версия ZIP изменилась. Откройте список остатков снова.")
            spool = safe_path(installer.root.parent, "downloads")
            spool.mkdir(parents=True, exist_ok=True)
            partial = safe_path(spool, f"{digest}.part")
            installer.record_download(digest, appid, target, total)
            archive = get_archive(package, installer.local_root, partial, job)
            current = steam_games(Path(decky.DECKY_USER_HOME)).get(appid)
            if current != (game, build):
                raise ValueError("Сборка или папка игры изменилась во время загрузки. Повторите установку.")
            if game_is_running(appid):
                raise ValueError("Игра запущена. Закройте её и повторите установку.")
        if job:
            job.check(phase="applying", message="")
            job.event("Применение изменений к файлам игры")
        discard_archive = True
        keep_archive = archive is not None and archive != partial
        if state and target is not None and target != expected:
            installer.switch(appid, game, build, package, expected_version,
                             prepared_archive=archive, keep_archive=keep_archive)
        else:
            installer.toggle(appid, game, build, package, expected_version,
                             prepared_archive=archive, keep_archive=keep_archive)
    except Cancelled:
        discard_archive = True
        raise
    except Exception:
        if job and job.status()["phase"] == "cancelling":
            discard_archive = True
            raise Cancelled() from None
        raise
    finally:
        try:
            if partial is not None and discard_archive:
                partial.unlink(missing_ok=True)
                partial.with_suffix(".json").unlink(missing_ok=True)
        finally:
            OPERATION.release()


class Plugin:
    def __init__(self):
        self.job = None
        self.task = None
        self.cooldowns = {}
        self.storage_task = None

    async def _main(self):
        self.storage_task = asyncio.create_task(self.maintain_storage())

    async def maintain_storage(self):
        while True:
            try:
                await asyncio.to_thread(maintain_storage_files)
            except Exception:
                decky.logger.exception("Voiceover storage maintenance failed")
            await asyncio.sleep(60)

    async def list_storage(self):
        try:
            return {"items": await asyncio.to_thread(list_storage_entries, clean=True)}
        except Exception as error:
            decky.logger.exception("Voiceover storage inventory failed")
            return {"error": str(error)}

    async def clean_storage_item(self, item_id: str):
        error = None
        try:
            await asyncio.to_thread(clear_storage_entry, item_id)
        except Exception as exc:
            error = str(exc)
        try:
            items = await asyncio.to_thread(list_storage_entries)
        except Exception as exc:
            return {"error": error or str(exc)}
        return {"items": items, **({"error": error} if error else {})}

    async def resume_storage_download(self, item_id: str):
        try:
            appid, expected, target, digest = await asyncio.to_thread(resumed_release, item_id)
        except (OSError, ValueError, KeyError) as error:
            return {"error": str(error)}
        return await self.start_operation(appid, expected, target, digest)

    async def list_games(self, include_uninstalled: bool = False):
        try:
            return {"games": await asyncio.to_thread(menu_entries, include_uninstalled)}
        except Exception as error:
            decky.logger.exception("Failed to load voiceover catalog")
            return {"error": str(error)}

    async def run_voiceover(self, job, appid, expected, target, digest):
        try:
            result = await asyncio.to_thread(toggle, appid, expected, target, job, resume_digest=digest)
        except Cancelled:
            message = "Загрузка отменена."
            job.event(message)
            job.update(phase="cancelled", message=message, received=0, speed=0, retryAt=None)
        except Exception as error:
            decky.logger.exception("Voiceover operation failed")
            message = "На диске недостаточно места." if isinstance(error, OSError) and error.errno == errno.ENOSPC else str(error)
            job.event(message)
            job.update(phase="failed", message=message, speed=0, retryAt=None)
        else:
            message = result or ("Готово" if target is not None else "Исходные файлы восстановлены")
            job.event(message)
            job.update(phase="done", message=message, speed=0, retryAt=None)

    async def start_voiceover(self, appid: str, expected: str | None, target: str | None):
        return await self.start_operation(appid, expected, target)

    async def start_operation(self, appid, expected, target, digest=None):
        if not isinstance(appid, str) or not APP_ID.fullmatch(appid):
            return {"error": "Неверный Steam AppID"}
        if self.task is not None and not self.task.done():
            return {"error": "Дождитесь завершения текущей операции."}
        self.job = DownloadJob(appid, target, decky.logger, self.cooldowns)
        self.task = asyncio.create_task(self.run_voiceover(self.job, appid, expected, target, digest))
        return {"job": self.job.status()}

    async def voiceover_status(self):
        return {"job": self.job.status() if self.job else None}

    async def control_voiceover(self, job_id: str, action: str):
        if not self.job or self.job.status()["id"] != job_id:
            return {"error": "Загрузка уже завершилась. Откройте список снова."}
        try:
            self.job.command(action)
        except ValueError as error:
            return {"error": str(error)}
        return {"job": self.job.status()}

    async def _unload(self):
        if self.storage_task:
            self.storage_task.cancel()
            await asyncio.gather(self.storage_task, return_exceptions=True)
        if self.job and self.job.status()["phase"] not in TERMINAL:
            try:
                self.job.command("cancel")
            except ValueError:
                pass
        if self.task:
            await self.task
