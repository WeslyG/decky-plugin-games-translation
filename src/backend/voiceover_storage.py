"""Inventory of plugin-owned files, independent of the remote catalog."""

import json
import re
import stat
from pathlib import Path
from time import time

from src.backend.archive_contract import safe_path, write_state

APP_ID = re.compile(r"[1-9][0-9]{0,11}")
DOWNLOAD = re.compile(r"([0-9a-f]{64})\.(part|json)")
DISCARDED = re.compile(r"\.discard-[0-9a-f]{32}")
SCRATCH = re.compile(r"([0-9a-f]{32})\.json")
STATE_TEMP = re.compile(r"\.voice-[a-z0-9_]{8}")
PARTIAL_TTL = 24 * 60 * 60


def allocated_size(info):
    blocks = getattr(info, "st_blocks", None)
    return info.st_size if blocks is None else blocks * 512


def entries(path):
    try:
        if path.is_symlink():
            raise ValueError(f"Символьная ссылка: {path}")
        return sorted(path.iterdir())
    except FileNotFoundError:
        return []


def metadata(path):
    try:
        if not path.is_symlink():
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                return value
    except (OSError, ValueError):
        pass
    return {}


def location(path):
    for parent in (path, *path.parents):
        if parent.is_mount():
            return str(parent)
    return str(path.anchor)


def file_stats(path):
    info = path.lstat()
    if stat.S_ISREG(info.st_mode):
        yield info
    elif stat.S_ISDIR(info.st_mode) and not path.is_mount():
        for child in entries(path):
            yield from file_stats(child)
    else:
        raise ValueError(f"Недоступен безопасный размер: {path}")


def disk_bytes(path):
    return sum(allocated_size(info) for info in file_stats(path) if info.st_nlink == 1)


def item(runtime, path, kind, title, reason, action="review", **fields):
    try:
        size = disk_bytes(path)
        disk = location(path)
    except (OSError, ValueError):
        size = None
        disk = str(path.anchor)
        reason += " Полный размер сейчас недоступен."
    return {"id": path.relative_to(runtime).as_posix(), "kind": kind,
            "title": title, "reason": reason, "action": action, "bytes": size,
            "disk": disk, "path": str(path), **fields}


def download_owner(path):
    owner = metadata(path.with_suffix(".json"))
    appid, target, total = (owner.get(key) for key in ("appid", "target", "total"))
    if not (isinstance(appid, str) and APP_ID.fullmatch(appid) and isinstance(target, str)
            and type(total) is int and total > 0):
        return {}
    return {"appid": appid, "target": target, "total": total}


def download_items(runtime):
    for path in entries(runtime / "downloads"):
        match = DOWNLOAD.fullmatch(path.name)
        if match and match[2] == "json" and path.with_suffix(".part").is_file():
            continue
        if match and not path.is_symlink() and path.is_file():
            if match[2] == "part":
                owner = download_owner(path)
                try:
                    info = path.stat()
                except FileNotFoundError:
                    continue
                reason = ("Можно продолжить загрузку с этого места." if owner else
                          "Старая загрузка без записи о варианте. Можно удалить её или повторить со страницы игры.")
                if info.st_mtime + PARTIAL_TTL < time():
                    reason = "Срок хранения истёк. Временный файл ещё на диске."
                yield item(runtime, path, "download", "Незавершённая загрузка", reason, "delete",
                           received=info.st_size, expiresAt=info.st_mtime + PARTIAL_TTL, **owner)
            else:
                yield item(runtime, path, "temporary", "Запись о загрузке",
                           "Временный ZIP уже отсутствует.", "retry")
            continue
        if STATE_TEMP.fullmatch(path.name) and not path.is_symlink() and path.is_file():
            yield item(runtime, path, "temporary", "Временная запись загрузки",
                       "Запись прервана до сохранения журнала.", "retry")
            continue
        yield item(runtime, path, "protected", "Файл загрузки без журнала",
                   "Проверьте содержимое папки загрузок Decky.")


def recovery_item(runtime, path, games, *, switched):
    state = metadata(path / "state.json")
    game = games.get(path.name)
    recorded = state.get("game")
    available = bool(game and isinstance(recorded, str) and game[0] == Path(recorded))
    if state:
        reason = ("Предыдущая операция прервана. Восстановите файлы игры." if available else
                  "Предыдущая операция прервана. Подключите библиотеку с исходной папкой игры.")
        return item(runtime, path, "recovery", "Данные восстановления", reason,
                    "recover" if available else "review", appid=path.name)
    protected = path / ("previous" if switched else "backup")
    marker = path / "state.json"
    if protected.exists() or protected.is_symlink() or marker.exists() or marker.is_symlink():
        return item(runtime, path, "protected", "Данные без читаемого журнала",
                    "В папке могут быть оригиналы игры. Проверьте файлы перед очисткой.", appid=path.name)
    return item(runtime, path, "temporary", "Незавершённая подготовка",
                "Временные файлы предыдущей операции.", "retry", appid=path.name)


def transaction_items(runtime, root, games, *, switched=False):
    for path in entries(root):
        if not switched and path.name == ".switches" and not path.is_symlink() and path.is_dir():
            yield from transaction_items(runtime, path, games, switched=True)
        elif not path.is_symlink() and path.is_dir():
            if DISCARDED.fullmatch(path.name):
                yield item(runtime, path, "temporary", "Отложенная очистка",
                           "Операция закончилась, но временная папка ещё существует.", "retry")
            elif APP_ID.fullmatch(path.name):
                state = metadata(path / "state.json")
                if switched or state.get("phase") != "installed":
                    yield recovery_item(runtime, path, games, switched=switched)
                else:
                    recorded = state.get("game")
                    target = Path(recorded) if isinstance(recorded, str) and recorded else None
                    if target is None or not target.parent.is_dir():
                        row = item(runtime, path / "state.json", "protected", "Папка игры недоступна",
                                   "Объём файлов озвучки пока неизвестен. Подключите библиотеку Steam.",
                                   appid=path.name)
                        yield {**row, "bytes": None, "disk": str(target.anchor) if target else "—",
                               "recordedPath": recorded}
                    for child in entries(path):
                        if child.name == "state.json":
                            continue
                        if child.name == "backup":
                            yield item(runtime, child, "backup", "Резервная копия",
                                       "Хранится для возврата исходных файлов игры.", appid=path.name)
                        elif (child.name in {"staged", "package.zip"} or DISCARDED.fullmatch(child.name)
                              or STATE_TEMP.fullmatch(child.name)):
                            yield item(runtime, child, "temporary", "Остатки установки",
                                       "Установка завершилась. Временные файлы можно очистить.",
                                       "retry", appid=path.name)
                        else:
                            yield item(runtime, child, "protected", "Неизвестные данные установки",
                                       "Тип файла не подтверждён.", appid=path.name)
            else:
                yield item(runtime, path, "protected", "Неизвестная папка", "Проверьте её содержимое.")
        else:
            yield item(runtime, path, "protected", "Неизвестный файл", "Проверьте его содержимое.")


def record_download(runtime, digest, appid, target, total):
    path = safe_path(runtime, f"downloads/{digest}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_state(path, {"appid": appid, "target": target, "total": total})


def scratch_target(ticket):
    saved = metadata(ticket)
    value = saved.get("path")
    if not isinstance(value, str) or not SCRATCH.fullmatch(ticket.name):
        raise ValueError("Повреждена запись о временной копии.")
    path = Path(value)
    if not path.is_absolute() or path.name != f".decky-voiceover-{ticket.stem}.tmp" or path.is_symlink():
        raise ValueError("Путь временной копии не подтверждён.")
    device = saved.get("device")
    if device is not None and path.parent.stat().st_dev != device:
        raise FileNotFoundError(path.parent)
    return path


def scratch_items(runtime):
    for ticket in entries(runtime / "scratch"):
        if STATE_TEMP.fullmatch(ticket.name) and not ticket.is_symlink() and ticket.is_file():
            yield item(runtime, ticket, "temporary", "Временная запись копирования",
                       "Запись прервана до создания временной копии.", "retry")
            continue
        try:
            target = scratch_target(ticket)
            if not target.parent.is_dir():
                raise FileNotFoundError(target.parent)
            size = disk_bytes(target) if target.exists() else 0
        except (FileNotFoundError, PermissionError):
            yield item(runtime, ticket, "protected", "Временная копия на недоступном диске",
                       "Подключите прежний диск или проверьте указанный путь.", recordedPath=metadata(ticket).get("path"))
        except (OSError, ValueError):
            yield item(runtime, ticket, "protected", "Запись о временной копии",
                       "Путь или состояние файла не удалось подтвердить.")
        else:
            row = item(runtime, ticket, "temporary", "Временная копия",
                       "Копирование между дисками было прервано.", "retry")
            yield {**row, "bytes": size, "disk": location(target.parent), "path": str(target)}


def storage_report(root, games):
    runtime = root.parent
    stale_cache = (item(runtime, path, "protected", "Временная запись каталога",
                        "Прерванное обновление каталога Decky.")
                   for folder in (runtime, runtime / "catalog-cache") if not folder.is_symlink()
                   for path in entries(folder) if STATE_TEMP.fullmatch(path.name))
    result = []
    for path, area in ((runtime / "downloads", download_items(runtime)), (root, transaction_items(runtime, root, games)),
                       (runtime / "scratch", scratch_items(runtime)), (runtime / "catalog-cache", stale_cache)):
        try:
            result.extend(area)
        except (OSError, ValueError) as error:
            row = item(runtime, path, "protected", "Не удалось проверить папку", str(error))
            result.append({**row, "bytes": None})
    return result
