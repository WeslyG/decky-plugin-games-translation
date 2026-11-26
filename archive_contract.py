"""Shared archive format and atomic I/O for the publisher and installer."""
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

MAX_BYTES = 80 * 1024**3
UNSUPPORTED_PAYLOAD_SUFFIXES = {".exe", ".dll", ".msi", ".com", ".scr", ".bat", ".cmd", ".ps1", ".sh", ".so", ".gvdiff"}
BLOCK = 1024 * 1024
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe_path(root, relative):
    if "\\" in relative or ":" in relative or any(
        part in {"", ".", ".."} for part in relative.split("/")
    ):
        raise ValueError(f"Недопустимый путь: {relative}")
    path = root
    for part in PurePosixPath(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Символьная ссылка: {relative}")
    return path


def sync_parent(path):
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def atomic_file(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".voice-", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
        with temporary.open("rb" if os.name == "posix" else "r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_parent(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_state(path, state):
    with atomic_file(path) as temporary:
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def archive_spec(package):
    size = package["bytes"]
    expected = package["sha256"]
    if type(size) is not int or not 0 < size <= MAX_BYTES or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Неверный размер или SHA-256 пакета")
    return size, expected


def validate_payload_name(relative):
    if PurePosixPath(relative).suffix.casefold() in UNSUPPORTED_PAYLOAD_SUFFIXES:
        raise ValueError(f"ZIP должен содержать только готовые игровые данные: {relative}")


def numbered_patch_spec(rule):
    if not isinstance(rule, dict):
        raise ValueError("Некорректное правило нумерации файлов")
    prefix = rule.get("prefix")
    members = rule.get("members")
    if (not isinstance(prefix, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", prefix)
            or not isinstance(members, list) or not 1 <= len(members) <= 10
            or any(not isinstance(name, str) or not name.endswith(".pak")
                   or re.search(r'[\\/:<>"|?*\x00-\x1f]', name) for name in members)
            or len({name.casefold() for name in members}) != len(members)):
        raise ValueError("Некорректное правило нумерации файлов")
    return prefix, members

def append_sizes_spec(rule):
    if not isinstance(rule, dict) or not rule or not all(
        type(member) is str and member.endswith(".rmdp.gvraw")
        and type(size) is int and 0 < size <= MAX_BYTES
        for member, size in rule.items()
    ):
        raise ValueError("Неверное правило дописывания RMDP")
    return rule


def validate_https_url(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Для пакета требуется публичный HTTPS URL.")
    return url
