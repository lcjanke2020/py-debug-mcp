"""Distinguish a live directory from a later checkout at the same path."""

import ctypes
import os
import sys
from hashlib import sha256
from typing import NamedTuple


class DirectoryIdentity(NamedTuple):
    # Device numbers can change on remount. Only compare them within a run.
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
    # AT_HANDLE_FID asks only for identity. Follow a symlinked cwd, just
    # like stat(). Older kernels and some mounts cannot supply a handle.
    at_fdcwd, at_handle_fid, at_symlink_follow = -100, 0x200, 0x400
    handle = _FileHandle()
    handle.size = len(handle.data)
    mount_id = ctypes.c_int()
    result = identify(at_fdcwd, os.fsencode(path), ctypes.byref(handle), ctypes.byref(mount_id), at_handle_fid | at_symlink_follow)
    if result != 0 or not handle.size or not filesystem:
        return None
    # Neither a raw handle nor the transient mount ID belongs in the store.
    return sha256(f"{filesystem}:{handle.kind}:".encode() + bytes(handle.data[: handle.size])).hexdigest()


def _persistent_id(path: str | os.PathLike[str], info: os.stat_result) -> str | None:
    if sys.platform == "linux":
        return _linux_identity(path)
    # macOS and Windows expose creation time. st_ctime on Unix can
    # change every time a file is added or removed.
    birth = getattr(info, "st_birthtime_ns", None)
    return f"birth:{info.st_ino}:{birth}" if birth and info.st_ino else None


def directory_id(path: str | os.PathLike[str]) -> DirectoryIdentity:
    info = os.stat(path)
    return DirectoryIdentity(info.st_dev, info.st_ino, _persistent_id(path, info))
