"""Distinguish a live directory from a later checkout at the same path."""

import ctypes
import os
import sys
from hashlib import sha256
from typing import NamedTuple


class DirectoryIdentity(NamedTuple):
    # Compare st_dev directly only within a run. A filesystem ID may
    # itself change on remount, in which case restore needs confirmation.
    device: int
    inode: int
    persistent: str | None


class _FileHandle(ctypes.Structure):
    # Linux struct file_handle with space for MAX_HANDLE_SZ bytes.
    _fields_ = [("size", ctypes.c_uint), ("kind", ctypes.c_int), ("data", ctypes.c_ubyte * 128)]


def _linux_identity(path: str | os.PathLike[str]) -> str | None:
    """Use the filesystem's object ID, which can distinguish reused inodes."""
    try:
        identify = ctypes.CDLL(None).name_to_handle_at
        filesystem = os.statvfs(path).f_fsid
    except AttributeError, OSError:
        return None
    if not filesystem:
        return None
    # Follow a symlinked cwd just like stat(). Try the identity-only
    # request first, then the original API on kernels without AT_HANDLE_FID.
    at_fdcwd, at_handle_fid, at_symlink_follow = -100, 0x200, 0x400
    mount_id = ctypes.c_int()
    for flags in (at_handle_fid | at_symlink_follow, at_symlink_follow):
        handle = _FileHandle()
        handle.size = len(handle.data)
        if identify(at_fdcwd, os.fsencode(path), ctypes.byref(handle), ctypes.byref(mount_id), flags) == 0 and handle.size:
            # Neither a raw handle nor the transient mount ID belongs in the store.
            return sha256(f"{filesystem}:{handle.kind}:".encode() + bytes(handle.data[: handle.size])).hexdigest()
    return None


def _persistent_id(path: str | os.PathLike[str], info: os.stat_result) -> str | None:
    if sys.platform == "linux":
        return _linux_identity(path)
    if not info.st_ino:
        return None
    # Windows supplies integer nanoseconds. On macOS retain the fractional
    # seconds and include the file generation when the filesystem provides it.
    birth_ns = getattr(info, "st_birthtime_ns", None)
    if birth_ns:
        return f"birth:{info.st_ino}:{birth_ns}"
    birth = getattr(info, "st_birthtime", None)
    return f"birth-seconds:{info.st_ino}:{birth}:{getattr(info, 'st_gen', 0)}" if birth else None


def directory_id(path: str | os.PathLike[str]) -> DirectoryIdentity:
    info = os.stat(path)
    return DirectoryIdentity(info.st_dev, info.st_ino, _persistent_id(path, info))
