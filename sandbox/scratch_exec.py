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
PR_SET_DUMPABLE = 4
PR_SET_NO_NEW_PRIVS = 38
WRITE_FILE = 1 << 1
TRUNCATE = 1 << 14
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
        # Allow redirecting output/errors to /dev/null without relaxing any real filesystem path.
        try:
            dev_null = os.open("/dev/null", os.O_PATH)
        except OSError:
            dev_null = -1
        if dev_null >= 0:
            try:
                null_rule = struct.pack("=Qi", WRITE_FILE | TRUNCATE, dev_null)
                checked(syscall(LANDLOCK_ADD_RULE, ruleset_fd, LANDLOCK_RULE_PATH_BENEATH, null_rule, 0))
            finally:
                os.close(dev_null)
        checked(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
        checked(syscall(LANDLOCK_RESTRICT_SELF, ruleset_fd, 0))
    finally:
        os.close(ruleset_fd)


def _consume_exec_token_fd() -> str:
    raw_fd = os.environ.pop("JINGHONG_EXEC_TOKEN_FD", "").strip()
    if not raw_fd:
        return ""
    try:
        fd = int(raw_fd)
    except ValueError:
        return ""
    if fd <= 2:
        return ""
    chunks: list[bytes] = []
    try:
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        return ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def _run_python_nondumpable(script_path: str, script_args: list[str]) -> None:
    """Disable /proc/<pid>/mem & environ inspection, load one-shot exec token privately, and run script."""
    import runpy

    if sys.platform == "linux":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            checked(libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0))
        except OSError as error:
            sys.exit(f"无法禁用沙盒进程内存转储保护，已取消执行：{error}")

    # Consume and close the one-shot token pipe AFTER PR_SET_DUMPABLE=0 and BEFORE user code runs,
    # binding it privately inside jinghong_runtime (never exposed in os.environ or child processes).
    exec_token = _consume_exec_token_fd()
    os.environ.pop("JINGHONG_EXEC_TOKEN", None)
    if exec_token:
        try:
            import jinghong_runtime  # type: ignore[import-not-found]

            setter = getattr(jinghong_runtime, "_set_exec_token", None)
            if callable(setter):
                setter(exec_token)
        except Exception:
            pass

    sys.argv = [script_path, *script_args]
    launcher_dir = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != launcher_dir]
    script_dir = os.path.dirname(os.path.abspath(script_path))
    if script_dir and (not sys.path or sys.path[0] != script_dir):
        sys.path.insert(0, script_dir)
    runpy.run_path(script_path, run_name="__main__")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--run-py-nondumpable":
        _run_python_nondumpable(sys.argv[2], sys.argv[3:])
        sys.exit(0)
    try:
        restrict_writes()
    except (OSError, RuntimeError) as error:
        sys.exit(f"无法启用沙箱临时目录写入限制，已取消执行：{error}")
    if len(sys.argv) >= 3 and sys.argv[1] == "--exec-bash":
        os.execv("/bin/bash", ["/bin/bash", *sys.argv[2:]])
    os.execv(sys.executable, [sys.executable, __file__, "--run-py-nondumpable", *sys.argv[1:]])
