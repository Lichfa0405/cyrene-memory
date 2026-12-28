"""Explicit application composition. No CLI/network switch or fallback."""
import stat
from dataclasses import dataclass
from pathlib import Path

if "." in __package__:
    from .. import thinker
else:
    import thinker

from .contracts import AccessDenied, MemoryUnavailable
from .sqlite_port import SqliteMemoryPort


def _identity(path):
    try:
        info = path.lstat()
        if path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode):
            return ("sqlite-v1", str(path), info.st_dev, info.st_ino)
    except (OSError, RuntimeError):
        pass
    raise MemoryUnavailable()


@dataclass(frozen=True, repr=False)
class _Binding:
    path: Path
    file_identity: tuple
    owner: str

    @property
    def identity(self):
        # Thinker hashes this tuple. Identical grants on a shared database
        # must not make a prepared payload transferable between subjects.
        return (*self.file_identity, self.owner)

    def open(self, owner, scope):
        # Recheck before each operation. The directory remains host-trusted.
        if type(owner) is not str or owner != self.owner:
            raise AccessDenied()
        if _identity(self.path) != self.file_identity:
            raise MemoryUnavailable()
        return SqliteMemoryPort(self.path, owner, scope)


def build_reader(directory, owner, settings, models, *, database):
    """Host-only. Bind a separate existing read source before starting workers."""
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return None
    # Validate before opening the job archive. In particular, SQLite can
    # coerce integer owners to the same TEXT values as string subjects.
    if type(owner) is not str or not owner.strip():
        raise AccessDenied()
    try:
        owner.encode("utf-8")
    except UnicodeError:
        raise AccessDenied() from None
    if settings.get("reflection"):
        raise ValueError("reflection authority unavailable")
    try:
        path = Path(database).resolve(strict=True)
    except (TypeError, OSError, RuntimeError, ValueError):
        raise MemoryUnavailable() from None
    archive = Path(directory).resolve() / "thinker.db"
    if path.parent == archive.parent and (path == archive or path.name.startswith("thinker.db-")):
        raise MemoryUnavailable()
    if archive.exists() and archive.samefile(path):
        raise MemoryUnavailable()
    binding = _Binding(path, _identity(path), owner)
    app = thinker.build(directory, owner, settings, models)
    if app is not None:
        app._memory = binding
    return app
