"""Versioned overlay installer for Steam game files."""
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from uuid import uuid4
from zipfile import ZipFile

from src.backend.archive_contract import (
    BLOCK,
    MAX_BYTES,
    append_sizes_spec,
    archive_spec,
    atomic_file,
    numbered_patch_spec,
    safe_path,
    sha256,
    sync_parent,
    validate_payload_name,
    write_state,
)
from src.backend.downloads import DownloadJob, fetch_archive
from src.backend.voiceover_storage import (
    DOWNLOAD,
    PARTIAL_TTL,
    STATE_TEMP,
    allocated_size,
    entries,
    file_stats,
    record_download,
    scratch_target,
    storage_report,
)

COPY_SCRATCH = ContextVar("voiceover_copy_scratch", default=None)
TOKEN = re.compile(r'//[^\n]*|"((?:\\.|[^"\\])*)"|([{}])')
def vdf(path):
    # Empty string values need to be preserved as tokens.
    tokens = iter(
        match[2] or re.sub(r'\\(["\\])', r'\1', match[1])
        for match in TOKEN.finditer(path.read_text(encoding="utf-8-sig"))
        if match[2] or match[1] is not None
    )

    def object_at(depth=0):
        if depth > 30:
            raise ValueError("Слишком глубокий Steam VDF")
        result = {}
        for key in tokens:
            if key == "}":
                break
            value = next(tokens, None)
            if value is None:
                raise ValueError("Повреждённый Steam VDF")
            result[key.lower()] = object_at(depth + 1) if value == "{" else value
        return result

    return object_at()


def steam_games(home):
    steam = home / ".local/share/Steam"
    if not (steam / "steamapps").is_dir():
        steam = home / ".steam/steam"
    libraries = {steam.resolve()}
    library_file = steam / "steamapps/libraryfolders.vdf"
    if library_file.is_file():
        for key, folder in vdf(library_file).get("libraryfolders", {}).items():
            if key.isdecimal():
                path = folder.get("path") if isinstance(folder, dict) else folder
                if path and Path(path).is_absolute():
                    libraries.add(Path(path).resolve())

    games = {}
    for library in sorted(libraries):
        for manifest in (library / "steamapps").glob("appmanifest_*.acf"):
            try:
                app = vdf(manifest)["appstate"]
                appid = app["appid"]
                if manifest.name != f"appmanifest_{appid}.acf" or not appid.isdecimal():
                    continue
                name = app["installdir"]
                game = safe_path(library / "steamapps/common", name)
                if game.is_dir():
                    games[appid] = (game.resolve(), app.get("buildid", ""))
            except (OSError, KeyError, ValueError, StopIteration):
                continue
    return games


def copy_atomic(source, destination, mode):
    destination.parent.mkdir(parents=True, exist_ok=True)
    scratch = COPY_SCRATCH.get()
    if scratch is None:
        with atomic_file(destination) as temporary:
            shutil.copyfile(source, temporary)
            temporary.chmod(mode)
        return
    identity = uuid4().hex
    temporary = destination.parent / f".decky-voiceover-{identity}.tmp"
    ticket = scratch / f"{identity}.json"
    scratch.mkdir(parents=True, exist_ok=True)
    write_state(ticket, {"path": str(temporary), "device": destination.parent.stat().st_dev})
    try:
        with temporary.open("xb") as output, source.open("rb") as stream:
            shutil.copyfileobj(stream, output, BLOCK)
            output.flush()
            os.fsync(output.fileno())
        temporary.chmod(mode)
        os.replace(temporary, destination)
        sync_parent(destination)
    finally:
        temporary.unlink(missing_ok=True)
        ticket.unlink(missing_ok=True)


def move_atomic(source, destination, mode):
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.chmod(mode)
    try:
        os.replace(source, destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        copy_atomic(source, destination, mode)
        source.unlink()
    else:
        sync_parent(destination)
    if source.parent != destination.parent:
        sync_parent(source)


def discard(directory):
    """An atomic rename records that this directory no longer holds live recovery data."""
    trash = directory.with_name(f".discard-{uuid4().hex}")
    os.replace(directory, trash)
    sync_parent(trash)
    try:
        shutil.rmtree(trash)
    except OSError:
        logging.getLogger(__name__).warning("Voiceover cleanup deferred: %s", trash)
        return False
    return True


def bounded_copy(source, destination, limit):
    size = 0
    while chunk := source.read(BLOCK):
        size += len(chunk)
        if size > limit:
            raise ValueError("Пакет превышает заявленный размер")
        destination.write(chunk)
    return size


def get_archive(package, local_root, destination, job=None):
    size, expected = archive_spec(package)
    job = job or DownloadJob("", None, logging.getLogger(__name__))
    job.check(total=size)
    local = safe_path(local_root, package["file"])
    if local.is_file():
        job.check(phase="verifying", speed=0)
        job.event("Проверка локального ZIP")
        if local.stat().st_size != size or sha256(local) != expected:
            raise ValueError("Локальный ZIP не совпадает с каталогом")
        job.check(received=size)
        return local

    urls = package.get("urls", [])
    if destination.is_file() and destination.stat().st_size > size:
        destination.unlink()
    if not urls:
        raise ValueError(f"Локальный ZIP отсутствует: {package['file']}")
    fetch_archive(urls, destination, size, expected, sha256, job)
    return destination


def numbered_destinations(game, rule):
    prefix, members = numbered_patch_spec(rule)
    pattern = re.compile(rf"{re.escape(prefix)}([0-9]+)\.pak", re.IGNORECASE)
    maximum = 0
    for path in game.iterdir():
        if (match := pattern.fullmatch(path.name)) and not path.is_dir():
            maximum = max(maximum, int(match[1]))
    return {member: f"{prefix}{maximum + index:03d}.pak" for index, member in enumerate(members, 1)}


def extract(archive, game, transaction, optional_paths=(), numbered_patches=None, append_sizes=None):
    entries = []
    names = set()
    total = 0
    destinations = numbered_destinations(game, numbered_patches) if numbered_patches is not None else {}
    append_sizes = {} if append_sizes is None else append_sizes_spec(append_sizes)
    if append_sizes.keys() & (destinations.keys() | set(optional_paths)):
        raise ValueError("Файлы дописывания не могут участвовать в других правилах установки")
    with ZipFile(archive) as zip_file:
        if (destinations.keys() | append_sizes.keys()) - {item.filename for item in zip_file.infolist() if not item.is_dir()}:
            raise ValueError("В ZIP не хватает файлов для правил установки")
        for info in zip_file.infolist():
            member = info.filename.removesuffix("/")
            safe_path(game, member)
            relative = destinations.get(member, member)
            if member.casefold().endswith(".gvraw"):
                if member not in append_sizes:
                    raise ValueError(f"Для GVRAW отсутствует правило установки: {member}")
                relative = member.removesuffix(".gvraw")
            target = safe_path(game, relative)
            mode = info.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if kind not in {0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG}:
                raise ValueError(f"Неподдерживаемый тип файла: {relative}")
            if info.is_dir():
                continue
            validate_payload_name(member)
            validate_payload_name(relative)
            if member in optional_paths and not target.is_file():
                continue
            key = relative.casefold()
            if key in names:
                raise ValueError(f"Повтор пути в ZIP: {relative}")
            names.add(key)
            total += info.file_size
            if total > MAX_BYTES:
                raise ValueError("Распакованный ZIP слишком велик")
            if target.exists() and not target.is_file():
                raise ValueError(f"Ожидался обычный файл: {relative}")
            if member in destinations and target.exists():
                raise ValueError(f"Номер PAK уже занят: {relative}")
            if member in append_sizes and (
                not target.is_file() or target.stat().st_size != append_sizes[member]
                or target.stat().st_nlink != 1 or not info.file_size
            ):
                raise ValueError(f"Неподходящий оригинал для дописывания: {relative}")

            stage = safe_path(transaction / "staged", relative)
            stage.parent.mkdir(parents=True, exist_ok=True)
            with zip_file.open(info) as source, stage.open("wb") as output:
                if bounded_copy(source, output, info.file_size) != info.file_size:
                    raise ValueError(f"Неполный файл в ZIP: {relative}")
                output.flush()
                os.fsync(output.fileno())
            entry = {"path": relative, "installed": sha256(stage), "original": None, "mode": 0o644}
            if target.is_file():
                entry["mode"] = stat.S_IMODE(target.stat().st_mode)
                entry["original"] = sha256(target)
            if member in append_sizes:
                entry["appendOffset"] = append_sizes[member]
                entry["appendBytes"] = info.file_size
            entries.append(entry)
    if not entries:
        raise ValueError("ZIP не содержит файлов")
    return entries


def current_hash(path):
    if path.exists() and not path.is_file():
        raise ValueError(f"Путь больше не является файлом: {path.name}")
    return sha256(path) if path.is_file() else None


def appended_bytes(path, entry, stage=None):
    """Validate the untouched prefix and either the full or interrupted tail."""
    offset = entry["appendOffset"]
    size = path.stat().st_size
    tail = size - offset
    if path.stat().st_nlink != 1 or not 0 <= tail <= entry["appendBytes"]:
        raise ValueError(f"Файл изменился после установки: {entry['path']}")
    with path.open("rb") as stream:
        prefix = hashlib.sha256()
        remaining = offset
        while remaining:
            block = stream.read(min(BLOCK, remaining))
            if not block:
                raise ValueError(f"Неполный оригинал: {entry['path']}")
            prefix.update(block)
            remaining -= len(block)
        if prefix.hexdigest() != entry["original"]:
            raise ValueError(f"Оригинал изменился после установки: {entry['path']}")
        if tail == entry["appendBytes"]:
            valid = hashlib.file_digest(stream, "sha256").hexdigest() == entry["installed"]
        elif tail and stage is not None:
            with stage.open("rb") as source:
                valid = all(block == source.read(len(block)) for block in iter(lambda: stream.read(BLOCK), b""))
        else:
            valid = not tail
        if not valid:
            raise ValueError(f"Дописанные данные изменились: {entry['path']}")
    return tail


def restore(game, transaction, state, snapshot=None, *, move):
    targets = []
    for entry in state["files"]:
        path = safe_path(game, entry["path"])
        if "appendOffset" in entry:
            stage = safe_path(transaction / "staged", entry["path"]) if state["phase"] == "installing" else None
            if appended_bytes(path, entry, stage):
                targets.append((entry, path, None))
            continue
        current = current_hash(path)
        if current == entry["original"] and snapshot is None:
            continue
        installing_gap = current is None and entry["original"] is not None and state["phase"] == "installing"
        if current != entry["installed"] and not installing_gap:
            raise ValueError(f"Файл изменился после установки: {entry['path']}. Резервная копия сохранена.")
        backup = safe_path(transaction / "backup", entry["path"])
        if entry["original"] is not None and current_hash(backup) != entry["original"]:
            raise ValueError(f"Резервная копия повреждена: {entry['path']}")
        targets.append((entry, path, backup))

    for entry, destination, backup in targets:
        if "appendOffset" in entry:
            with destination.open("r+b") as stream:
                stream.truncate(entry["appendOffset"])
                stream.flush()
                os.fsync(stream.fileno())
            continue
        if snapshot is not None:
            saved = safe_path(snapshot, entry["path"])
            move(destination, saved, entry["mode"])
        if entry["original"] is not None:
            move(backup, destination, entry["mode"])
        elif snapshot is None:
            destination.unlink()
            sync_parent(destination)
    for relative in reversed(state["directories"]):
        path = safe_path(game, relative)
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
            sync_parent(path)


class Installer:
    def __init__(self, root, local_root):
        self.root = root
        self.local_root = local_root

    def read(self, appid):
        marker = self.root / appid / "state.json"
        try:
            return json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def move(self, source, destination, mode):
        token = COPY_SCRATCH.set(self.root.parent / "scratch")
        try:
            move_atomic(source, destination, mode)
        finally:
            COPY_SCRATCH.reset(token)

    def storage_report(self, games):
        return storage_report(self.root, games)

    def record_download(self, digest, appid, target, total):
        record_download(self.root.parent, digest, appid, target, total)

    def clear_storage_item(self, item_id, games):
        item = next((entry for entry in self.storage_report(games) if entry["id"] == item_id), None)
        if item is not None and item["action"] == "delete":
            partial = safe_path(self.root.parent, item_id)
            partial.unlink(missing_ok=True)
            partial.with_suffix(".json").unlink(missing_ok=True)
            return
        if item is not None and item["action"] == "retry":
            self.cleanup()
            if all(entry["id"] != item_id for entry in self.storage_report(games)):
                return
            raise ValueError("Файлы ещё на диске. Проверьте права доступа и повторите очистку.")
        if item is not None:
            raise ValueError("Файлы защищены для восстановления.")

    def tracked_appids(self):
        if not self.root.is_dir():
            return set()
        return {path.name for path in self.root.iterdir()
                if path.is_dir() and not path.is_symlink() and (path / "state.json").is_file()}

    def removed_game(self, appid, state):
        game = Path(state["game"])
        common = game.parent
        steamapps = common.parent
        if (not game.is_absolute() or common.name != "common" or steamapps.name != "steamapps"
                or game.is_symlink() or not common.is_dir()
                or (steamapps / f"appmanifest_{appid}.acf").exists()):
            raise ValueError("Проверьте, что библиотека Steam подключена и игра удалена.")
        return game

    def leftover_storage(self, appid, state):
        if state.get("phase") != "installed" or self.pending_switch(appid):
            return None
        try:
            game = self.removed_game(appid, state)
            payload = {safe_path(game, entry["path"]): entry for entry in state["files"]}
            backup = safe_path(self.root, f"{appid}/backup")
            try:
                backup.lstat()
            except FileNotFoundError:
                remaining = []
            else:
                remaining = [allocated_size(info) if info.st_nlink == 1 else 0 for info in file_stats(backup)]
            for path, entry in payload.items():
                if path.is_symlink():
                    return None
                try:
                    info = path.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    size = allocated_size(info) if info.st_nlink == 1 else 0
                    if "appendOffset" in entry:
                        size = min(size, entry["appendBytes"], max(0, info.st_size - entry["appendOffset"]))
                    remaining.append(size)
                else:
                    return None
            return {
                "hasFiles": bool(remaining),
                "bytes": sum(remaining),
            }
        except (OSError, ValueError, KeyError):
            return None

    def remove_leftovers(self, appid, state, *, empty_only=False):
        storage = self.leftover_storage(appid, state)
        if storage is None or (empty_only and storage["hasFiles"]):
            raise ValueError("Не удалось подтвердить состояние остатков озвучки.")
        game = self.removed_game(appid, state)
        targets = []
        for entry in state["files"]:
            target = safe_path(game, entry["path"])
            if not target.is_file():
                continue
            if "appendOffset" in entry:
                if appended_bytes(target, entry):
                    targets.append((target, entry["appendOffset"]))
                continue
            digest = sha256(target)
            if digest == entry["installed"]:
                targets.append((target, None))
            elif digest != entry["original"]:
                raise ValueError(f"Остаточный файл изменился: {entry['path']}. Файлы сохранены.")

        if empty_only and targets:
            raise ValueError("Остатки озвучки появились снова.")
        self.removed_game(appid, state)
        for target, offset in targets:
            if offset is None:
                target.unlink()
                sync_parent(target)
            else:
                with target.open("r+b") as stream:
                    stream.truncate(offset)
                    stream.flush()
                    os.fsync(stream.fileno())
        if not empty_only:
            for relative in reversed(state["directories"]):
                path = safe_path(game, relative)
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
                    sync_parent(path)
        return discard(safe_path(self.root, appid))

    def cleanup(self):
        notes = []
        for base, protected in ((self.root, "backup"), (self.root / ".switches", "previous")):
            if not base.is_dir() or base.is_symlink():
                continue
            for directory in base.iterdir():
                if not directory.is_dir() or directory.is_symlink():
                    continue
                try:
                    if re.fullmatch(r"\.discard-[0-9a-f]{32}", directory.name):
                        shutil.rmtree(directory)
                        notes.append(f"Удалены остатки завершённой операции: {directory}")
                    elif re.fullmatch(r"[1-9][0-9]{0,11}", directory.name):
                        marker = directory / "state.json"
                        if marker.is_symlink():
                            continue
                        if not marker.exists():
                            if (directory / protected).exists():
                                notes.append(f"Сохранены файлы без журнала: {directory}")
                                continue
                            discard(directory)
                            notes.append(f"Удалена незавершённая подготовка: {directory}")
                        elif base == self.root and self.read(directory.name)["phase"] == "installed":
                            stage = directory / "staged"
                            if stage.is_dir() and not stage.is_symlink():
                                discard(stage)
                                notes.append(f"Удалены подготовленные файлы после установки: {stage}")
                            (directory / "package.zip").unlink(missing_ok=True)
                            for temporary in directory.iterdir():
                                if STATE_TEMP.fullmatch(temporary.name) and temporary.is_file():
                                    temporary.unlink(missing_ok=True)
                            for trash in directory.glob(".discard-*"):
                                if re.fullmatch(r"\.discard-[0-9a-f]{32}", trash.name) and not trash.is_symlink():
                                    shutil.rmtree(trash)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    notes.append(f"Отложена очистка {directory}: {error}")

        spool = self.root.parent / "downloads"
        if spool.is_dir() and not spool.is_symlink():
            for partial in spool.iterdir():
                match = DOWNLOAD.fullmatch(partial.name)
                if partial.is_symlink():
                    continue
                try:
                    if STATE_TEMP.fullmatch(partial.name) and partial.is_file():
                        partial.unlink(missing_ok=True)
                    if not match:
                        continue
                    if match[2] == "json":
                        payload = partial.with_suffix(".part")
                        if not payload.exists() and not payload.is_symlink():
                            partial.unlink(missing_ok=True)
                    elif partial.is_file() and partial.stat().st_mtime < time.time() - PARTIAL_TTL:
                        partial.unlink()
                        partial.with_suffix(".json").unlink(missing_ok=True)
                        notes.append(f"Удалена просроченная частичная загрузка: {partial}")
                except OSError as error:
                    notes.append(f"Отложена очистка {partial}: {error}")
        for ticket in entries(self.root.parent / "scratch"):
            try:
                if STATE_TEMP.fullmatch(ticket.name) and ticket.is_file() and not ticket.is_symlink():
                    ticket.unlink(missing_ok=True)
                    continue
                target = scratch_target(ticket)
                if target.parent.is_dir():
                    target.unlink(missing_ok=True)
                    ticket.unlink()
                    notes.append(f"Очищена временная копия: {target}")
            except (OSError, ValueError) as error:
                notes.append(f"Отложена очистка {ticket}: {error}")
        return notes

    def storage(self, appid, game, state):
        if state.get("phase") != "installed" or not state.get("game") or (
            Path(state["game"]).resolve() != game.resolve()
        ) or not state.get("files"):
            return None
        transaction = self.root / appid
        installed_bytes = backup_bytes = 0
        try:
            game_device = game.stat().st_dev
            backup_device = transaction.stat().st_dev
            for entry in state["files"]:
                target = safe_path(game, entry["path"])
                if "appendOffset" in entry:
                    if not target.is_file() or target.stat().st_size != entry["appendOffset"] + entry["appendBytes"]:
                        return None
                    installed_bytes += entry["appendBytes"]
                    continue
                if target.is_file():
                    current = target.stat()
                    if current.st_dev != game_device or current.st_nlink != 1:
                        return None
                    installed_bytes += allocated_size(current)
                elif target.exists() or entry["original"] is not None:
                    return None
                if entry["original"] is not None:
                    original = safe_path(transaction / "backup", entry["path"]).stat()
                    if not stat.S_ISREG(original.st_mode) or original.st_dev != backup_device or original.st_nlink != 1:
                        return None
                    backup_bytes += allocated_size(original)
        except (OSError, ValueError):
            return None
        return {
            "installedBytes": installed_bytes,
            "gameDelta": installed_bytes - backup_bytes,
            "backupBytes": backup_bytes,
            "sameDisk": game_device == backup_device,
        }

    def pending_switch(self, appid):
        return (self.root / ".switches" / appid / "state.json").is_file()

    def recover_switch(self, appid, game, build):
        workspace = self.root / ".switches" / appid
        marker = workspace / "state.json"
        previous = json.loads(marker.read_text(encoding="utf-8"))
        if Path(previous["game"]).resolve() != game.resolve():
            raise ValueError("Папка игры перемещена. Резервная копия сохранена.")
        transaction = self.root / appid
        stored = workspace / "previous"
        if stored.is_dir():
            active = self.read(appid)
            if active:
                self.toggle(appid, game, build, None, active["version"])
            # An interrupted install can leave staging files before its journal was saved.
            if transaction.exists():
                discard(transaction)
            os.replace(stored, transaction)
            sync_parent(transaction)
            sync_parent(stored)
        for entry in previous["files"]:
            destination = safe_path(game, entry["path"])
            current = current_hash(destination)
            if current == entry["installed"]:
                continue
            snapshot = safe_path(workspace / "active", entry["path"])
            moved = previous.get("switchMoves", False)
            if (current != entry["original"] and not (moved and current is None)) or (
                current_hash(snapshot) != entry["installed"]
            ):
                raise ValueError(f"Не удалось вернуть прежний вариант: {entry['path']}")
            if entry["original"] is not None:
                backup = safe_path(transaction / "backup", entry["path"])
                original = current_hash(backup)
                if original is None and moved and current == entry["original"]:
                    self.move(destination, backup, entry["mode"])
                elif original != entry["original"]:
                    raise ValueError(f"Не удалось вернуть оригинал в резерв: {entry['path']}")
            self.move(snapshot, destination, entry["mode"])
        discard(workspace)

    def switch(self, appid, game, build, package, expected_version, prepared_archive=None, *, keep_archive=False):
        previous = self.read(appid)
        if not previous or previous["version"] != expected_version or previous["phase"] != "installed":
            raise ValueError("Состояние изменилось. Откройте список снова.")
        if Path(previous["game"]).resolve() != game.resolve():
            raise ValueError("Папка игры перемещена. Резервная копия сохранена.")
        self.validate_package(game, build, package)
        if package.get("appendSizes") or any("appendOffset" in entry for entry in previous["files"]):
            raise ValueError("Сначала удалите текущую озвучку, затем установите другой вариант.")
        workspace = self.root / ".switches" / appid
        marker = workspace / "state.json"
        if marker.is_file():
            raise ValueError("Сначала восстановите предыдущий вариант.")
        if workspace.exists():
            if (workspace / "previous").exists():
                raise ValueError("Временные данные содержат прежнюю озвучку без журнала. Они сохранены.")
            discard(workspace)
        workspace.mkdir(parents=True)
        sync_parent(workspace)
        archive = prepared_archive or workspace / "package.zip"
        transaction = self.root / appid
        try:
            if prepared_archive is None:
                temporary = archive
                archive = get_archive(package, self.local_root, temporary)
                keep_archive = archive != temporary
            with ZipFile(archive) as contents:
                if bad := contents.testzip():
                    raise ValueError(f"Повреждённый файл в ZIP: {bad}")
            for entry in previous["files"]:
                if current_hash(safe_path(game, entry["path"])) != entry["installed"]:
                    raise ValueError(f"Файл изменился после установки: {entry['path']}")
            write_state(marker, {**previous, "switchMoves": True})
            restore(game, transaction, previous, snapshot=workspace / "active", move=self.move)
            os.replace(transaction, workspace / "previous")
            sync_parent(transaction)
            sync_parent(workspace / "previous")
            self.toggle(appid, game, build, package, None, prepared_archive=archive, keep_archive=keep_archive)
        except Exception:
            if marker.is_file():
                self.recover_switch(appid, game, build)
            else:
                discard(workspace)
            raise
        discard(workspace)

    @staticmethod
    def validate_package(game, build, package):
        if package is None:
            raise ValueError("В каталоге нет подготовленного пакета")
        if package.get("builds") and build not in package["builds"]:
            raise ValueError("Пакет не проверен для установленной сборки Steam")
        for relative in package.get("requiredPaths", []):
            if not safe_path(game, relative).exists():
                raise ValueError(f"В установленной игре отсутствует ожидаемый путь: {relative}")

    def toggle(self, appid, game, build, package, expected_version, prepared_archive=None, *, keep_archive=False):
        transaction = self.root / appid
        marker = transaction / "state.json"
        state = self.read(appid)
        if (state["version"] if state else None) != expected_version:
            raise ValueError("Состояние изменилось. Откройте список снова.")
        if state:
            if Path(state["game"]).resolve() != game.resolve() or not game.is_dir():
                raise ValueError("Папка игры перемещена. Резервная копия сохранена.")
            if state["phase"] == "installed":
                state["phase"] = "removing"
                write_state(marker, state)
            restore(game, transaction, state, move=self.move)
            discard(transaction)
            return
        self.validate_package(game, build, package)

        if transaction.exists():
            if (transaction / "backup").exists():
                raise ValueError("Временные данные содержат оригиналы без журнала. Они сохранены.")
            discard(transaction)
        transaction.mkdir(parents=True)
        sync_parent(transaction)
        archive = prepared_archive or transaction / "package.zip"
        try:
            if prepared_archive is None:
                temporary = archive
                archive = get_archive(package, self.local_root, temporary)
                keep_archive = archive != temporary
            optional_paths = set(package.get("optionalPaths", []))
            numbered_patches = package.get("numberedPatches")
            append_sizes = package.get("appendSizes")
            if keep_archive:
                with archive.open("rb") as source:
                    entries = extract(source, game, transaction, optional_paths, numbered_patches, append_sizes)
                    source.seek(0)
                    if hashlib.file_digest(source, "sha256").hexdigest() != package["sha256"]:
                        raise ValueError("Локальный ZIP изменился при чтении.")
            else:
                entries = extract(archive, game, transaction, optional_paths, numbered_patches, append_sizes)
                archive.unlink()
            directories = set()
            for entry in entries:
                for parent in PurePosixPath(entry["path"]).parents:
                    if parent != PurePosixPath(".") and not (game / parent).exists():
                        directories.add(parent.as_posix())
            state = {"game": str(game.resolve()), "version": package["version"], "vendor": package["vendor"],
                     "build": build, "files": entries, "phase": "installing",
                     "directories": sorted(directories, key=lambda path: (path.count("/"), path))}
            if "label" in package:
                state["label"] = package["label"]
            for entry in entries:
                if current_hash(safe_path(game, entry["path"])) != entry["original"]:
                    raise ValueError(f"Игра изменилась при подготовке: {entry['path']}")
            write_state(marker, state)
            for entry in entries:
                relative = entry["path"]
                destination = safe_path(game, relative)
                if current_hash(destination) != entry["original"]:
                    raise ValueError(f"Игра изменилась при установке: {relative}")
                stage = safe_path(transaction / "staged", relative)
                if "appendOffset" in entry:
                    with stage.open("rb") as source, destination.open("r+b") as output:
                        if output.seek(0, os.SEEK_END) != entry["appendOffset"]:
                            raise ValueError(f"Размер оригинала изменился: {relative}")
                        if bounded_copy(source, output, entry["appendBytes"]) != entry["appendBytes"]:
                            raise ValueError(f"Неполные данные для дописывания: {relative}")
                        output.flush()
                        os.fsync(output.fileno())
                    continue
                if entry["original"] is not None:
                    backup = safe_path(transaction / "backup", relative)
                    self.move(destination, backup, entry["mode"])
                    saved = current_hash(backup)
                    if saved != entry["original"]:
                        if saved is not None:
                            entry["original"] = saved
                            write_state(marker, state)
                        raise ValueError(f"Игра изменилась при сохранении оригинала: {relative}")
                self.move(stage, destination, entry["mode"])
            state["phase"] = "installed"
            write_state(marker, state)
        except Exception:
            if marker.exists():
                restore(game, transaction, state, move=self.move)
            discard(transaction)
            raise
        discard(transaction / "staged")
