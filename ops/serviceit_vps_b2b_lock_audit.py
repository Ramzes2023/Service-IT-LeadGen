"""Read-only observation of the existing VPS activation lock (Linux only)."""
import os
from pathlib import Path
import stat

LOCK_NAME = ".serviceit-five-minute-activate.lock"


def trusted_lock(config):
    """Check identity and metadata without creating, changing or acquiring a lock."""
    directory = descriptor = None
    try:
        directory = os.open(config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        descriptor = os.open(
            LOCK_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=directory,
        )
        info = os.fstat(descriptor)
        current = os.stat(LOCK_NAME, dir_fd=directory, follow_symlinks=False)
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_mode & 0o077 == 0
            and info.st_mode & 0o600 == 0o600
            and info.st_nlink == current.st_nlink == 1
            and (info.st_dev, info.st_ino) == (current.st_dev, current.st_ino)
            and os.access(
                LOCK_NAME, os.R_OK | os.W_OK, dir_fd=directory,
                effective_ids=True, follow_symlinks=False,
            )
        )
    except (OSError, NotImplementedError):
        return False
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if directory is not None:
            os.close(directory)


if __name__ == "__main__":
    result = trusted_lock(Path.home() / "serviceit" / "config")
    print("B2B_CLASSIFIER_ACTIVATION_LOCK_METADATA=" + ("YES" if result else "NO"))
