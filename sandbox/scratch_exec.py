"""Linux launcher: restrict filesystem mutations to the inherited working directory."""

import ctypes
import os
import platform
import struct
import sys


LANDLOCK_CREATE_RULESET = 444
LANDLOCK_ADD_RULE = 445
LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38
WRITE_FILE = 1 << 1
REMOVE_DIR_THROUGH_TRUNCATE = sum(1 << bit for bit in range(4, 15))


def checked(result: int) -> int:
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def restrict_writes() -> None:
    if sys.platform != "linux" or platform.machine() not in {"aarch64", "x86_64"}:
        raise RuntimeError("需要支持 Landlock 的 Linux amd64/arm64 沙箱")
    libc = ctypes.CDLL(None, use_errno=True)
    syscall = libc.syscall
    syscall.restype = ctypes.c_long
    version = checked(syscall(LANDLOCK_CREATE_RULESET, None, 0, LANDLOCK_CREATE_RULESET_VERSION))
    if version < 3:
        raise RuntimeError("沙箱需要 Landlock ABI 3 或更高版本，无法安全执行")
    access = WRITE_FILE | REMOVE_DIR_THROUGH_TRUNCATE
    ruleset = struct.pack("=Q", access)
    ruleset_fd = checked(syscall(LANDLOCK_CREATE_RULESET, ruleset, len(ruleset), 0))
    try:
        directory = os.open(".", os.O_PATH | os.O_DIRECTORY)
        try:
            rule = struct.pack("=Qi", access, directory)
            checked(syscall(LANDLOCK_ADD_RULE, ruleset_fd, LANDLOCK_RULE_PATH_BENEATH, rule, 0))
        finally:
            os.close(directory)
        checked(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
        checked(syscall(LANDLOCK_RESTRICT_SELF, ruleset_fd, 0))
    finally:
        os.close(ruleset_fd)


if __name__ == "__main__":
    try:
        restrict_writes()
    except (OSError, RuntimeError) as error:
        sys.exit(f"无法启用沙箱临时目录写入限制，已取消执行：{error}")
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
