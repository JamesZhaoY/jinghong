"""Static parameter discovery, CLI/env invocation builder, and sandbox runtime helper for Source Code Management.

Zero-execution static inspection using Python's stdlib ``ast`` module plus
universal ``# @param`` comment annotations so untrusted scripts are never
executed merely to discover their parameters.
"""

from __future__ import annotations

import ast
import math
import re
import shlex
from pathlib import Path
from typing import Any

MAX_SOURCE_CODE_BYTES = 512 * 1024  # 512 KB
MAX_SOURCE_TITLE_CHARS = 200
MAX_SOURCE_DESC_CHARS = 1000
MAX_SOURCE_TAGS = 20
MAX_SOURCE_TAG_CHARS = 40
MAX_SOURCE_FILENAME_CHARS = 120

SUPPORTED_SOURCE_LANGUAGES = ("python", "bash", "javascript", "typescript", "other")
EXECUTABLE_SOURCE_LANGUAGES = ("python", "bash")

_FILENAME_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")

# Env vars managed automatically by the sandbox / jinghong runtime; excluded from user param forms.
_INTERNAL_ENV_VARS = frozenset(
    {
        "PATH",
        "HOME",
        "PWD",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TMPDIR",
        "TMP",
        "TEMP",
        "XDG_CACHE_HOME",
        "DISPLAY",
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONSTARTUP",
        "SANDBOX_ROOT",
        "SANDBOX_RPC_TOKEN",
        "SANDBOX_IN_DOCKER",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "WORKBENCH_INTERNAL_TOKEN",
    }
)

# Protected env vars that user-provided extra_env may NEVER override.
_PROTECTED_ENV_PREFIXES = ("JINGHONG_", "WORKBENCH_", "SANDBOX_", "PYTHON", "LD_", "DYLD_")
_PROTECTED_ENV_EXACT = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "XDG_CACHE_HOME",
        "DISPLAY",
        "SANDBOX_ROOT",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SHELL",
        "BASH_ENV",
        "ENV",
    }
)

_SECRET_NAME_RE = re.compile(
    r"(?:^|_)(?:password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|cookie|auth|bearer|client_?key|cvv|pin)(?:$|_)",
    re.IGNORECASE,
)
_PROXY_HINT_RE = re.compile(r"(?:^|_|-)(?:proxy|proxy_url|socks|http_proxy|https_proxy)(?:$|_|-)", re.IGNORECASE)
_MAIL_HINT_RE = re.compile(r"(?:^|_|-)(?:mail|email|mailbox|mail_provider|mail_domain|imap)(?:$|_|-)", re.IGNORECASE)

# Universal comment annotation:
#   # @param <name> [type|choice(a,b,c)] [required|optional] [flag=--foo|env=FOO|positional] [default=...] ["help text"]
_PARAM_ANNOTATION_RE = re.compile(r"^\s*(?:#|//)\s*@param\s+(.+?)\s*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def infer_language_from_filename(filename: str, explicit: str = "") -> str:
    """Normalize explicit language aliases or infer language from filename extension.

    Preserves unrecognized non-empty explicit languages so `validate_source_fields()`
    can reject them instead of silently coercing them to `python`.
    """
    lang = (explicit or "").strip().lower()
    if lang:
        alias = {
            "py": "python",
            "python3": "python",
            "sh": "bash",
            "shell": "bash",
            "zsh": "bash",
            "js": "javascript",
            "mjs": "javascript",
            "cjs": "javascript",
            "node": "javascript",
            "ts": "typescript",
            "tsx": "typescript",
        }.get(lang, lang)
        return alias
    raw_name = (filename or "").strip()
    if not raw_name:
        return "python"
    ext = Path(raw_name).suffix.lower()
    if ext in (".py", ".pyw"):
        return "python"
    if ext in (".sh", ".bash"):
        return "bash"
    if ext in (".js", ".mjs", ".cjs"):
        return "javascript"
    if ext in (".ts", ".tsx"):
        return "typescript"
    return "other" if ext else "python"


def normalize_source_filename(raw_filename: str, *, language: str = "python", title: str = "") -> str:
    """Return a safe single-segment filename without directory traversal or `..` sequences."""
    clean = (raw_filename or "").strip().replace("\\", "/")
    if "/" in clean:
        clean = clean.rsplit("/", 1)[-1].strip()
    if not clean:
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", (title or "script").strip()).strip("_-")[:40] or "script"
        ext_map = {
            "python": ".py",
            "bash": ".sh",
            "javascript": ".js",
            "typescript": ".ts",
            "other": ".txt",
        }
        clean = f"{slug}{ext_map.get(language, '.py')}"
    if ".." in clean or clean.startswith(".") or not _FILENAME_SAFE_RE.match(clean):
        sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", clean)
        sanitized = re.sub(r"\.{2,}", ".", sanitized).lstrip("._-")[:MAX_SOURCE_FILENAME_CHARS]
        if not sanitized or ".." in sanitized or not _FILENAME_SAFE_RE.match(sanitized):
            raise ValueError("源码文件名格式无效，仅允许字母、数字、点、下划线和连字符（不含路径分隔符或 ..）")
        clean = sanitized
    if len(clean) > MAX_SOURCE_FILENAME_CHARS:
        raise ValueError(f"源码文件名超出长度限制（最多 {MAX_SOURCE_FILENAME_CHARS} 个字符）")
    return clean


def validate_source_fields(
    *,
    title: str,
    filename: str = "",
    language: str = "python",
    description: str = "",
    code: str = "",
    tags: list[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not (title or "").strip():
        errors.append("源码标题不能为空")
    elif len(title) > MAX_SOURCE_TITLE_CHARS:
        errors.append(f"源码标题超出长度限制（最多 {MAX_SOURCE_TITLE_CHARS} 个字符）")
    if len(description or "") > MAX_SOURCE_DESC_CHARS:
        errors.append(f"源码说明超出长度限制（最多 {MAX_SOURCE_DESC_CHARS} 个字符）")
    if not (code or "").strip():
        errors.append("源码内容不能为空")
    elif "\x00" in (code or ""):
        errors.append("源码内容包含空字节（疑似二进制文件），仅允许纯文本源代码")
    elif len((code or "").encode("utf-8")) > MAX_SOURCE_CODE_BYTES:
        errors.append(f"源码体积超出上限（最大 {MAX_SOURCE_CODE_BYTES // 1024} KB）")
    if language and language not in SUPPORTED_SOURCE_LANGUAGES:
        errors.append(f"不支持的源码语言：{language}（仅支持 {', '.join(SUPPORTED_SOURCE_LANGUAGES)}）")
    if filename:
        try:
            normalize_source_filename(filename, language=language or "python", title=title)
        except ValueError as exc:
            errors.append(str(exc))
    clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
    if len(clean_tags) > MAX_SOURCE_TAGS:
        errors.append(f"标签数量超出限制（最多 {MAX_SOURCE_TAGS} 个）")
    for t in clean_tags:
        if len(t) > MAX_SOURCE_TAG_CHARS:
            errors.append(f"单个标签超出长度限制（最多 {MAX_SOURCE_TAG_CHARS} 个字符：{t[:20]}…）")
            break
    return errors


def _literal_value(node: ast.AST | None) -> tuple[bool, Any]:
    """Safely evaluate constant AST literals (str/int/float/bool/None/list/tuple)."""
    if node is None:
        return False, None
    try:
        val = ast.literal_eval(node)
        if isinstance(val, (str, int, float, bool)) or val is None:
            return True, val
        if isinstance(val, (list, tuple)) and all(isinstance(x, (str, int, float, bool)) for x in val):
            return True, list(val)
    except Exception:
        pass
    return False, None


def _env_call_info(node: ast.AST) -> tuple[str, Any, bool] | None:
    """Detect `os.getenv('K', default)` / `os.environ.get('K', default)` / `os.environ['K']`.

    Returns `(env_var_name, default_value, is_required_subscript)` or `None`.
    """
    if isinstance(node, ast.Subscript):
        val = node.value
        if (
            isinstance(val, ast.Attribute)
            and val.attr == "environ"
            and isinstance(val.value, ast.Name)
            and val.value.id == "os"
        ):
            ok, key = _literal_value(node.slice)
            if ok and isinstance(key, str) and _ENV_NAME_RE.match(key):
                return key, None, True
        return None

    if not isinstance(node, ast.Call):
        return None
    fn = node.func
    is_os_getenv = (
        isinstance(fn, ast.Attribute)
        and fn.attr == "getenv"
        and isinstance(fn.value, ast.Name)
        and fn.value.id == "os"
    )
    is_environ_get = (
        isinstance(fn, ast.Attribute)
        and fn.attr == "get"
        and isinstance(fn.value, ast.Attribute)
        and fn.value.attr == "environ"
        and isinstance(fn.value.value, ast.Name)
        and fn.value.value.id == "os"
    )
    if not (is_os_getenv or is_environ_get):
        return None
    if not node.args:
        return None
    ok, key = _literal_value(node.args[0])
    if not (ok and isinstance(key, str) and _ENV_NAME_RE.match(key)):
        return None
    default: Any = None
    if len(node.args) >= 2:
        dok, dval = _literal_value(node.args[1])
        if dok:
            default = dval
    else:
        for kw in node.keywords:
            if kw.arg == "default":
                dok, dval = _literal_value(kw.value)
                if dok:
                    default = dval
    return key, default, False


def _infer_param_type(
    name: str,
    *,
    explicit_type: str = "",
    default: Any = None,
    choices: list[str] | None = None,
    action: str = "",
) -> str:
    if choices:
        return "choice"
    if action in ("store_true", "store_false", "boolean_optional"):
        return "bool"
    if action == "count":
        return "int"
    et = (explicit_type or "").strip().lower()
    if et in ("int", "integer"):
        return "int"
    if et in ("float", "number"):
        return "float"
    if et in ("bool", "boolean"):
        return "bool"
    if et == "secret":
        return "secret"
    if et in ("str", "string", "path"):
        if _SECRET_NAME_RE.search(name):
            return "secret"
        return "string"
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if _SECRET_NAME_RE.search(name):
        return "secret"
    return "string"


def _detect_system_hint(name: str, cli_flag: str = "", env_var: str = "") -> str:
    candidates = [x.strip() for x in (name, cli_flag.lstrip("-"), env_var) if x and x.strip()]
    for cand in candidates:
        if _PROXY_HINT_RE.search(cand):
            return "proxy"
    for cand in candidates:
        if _MAIL_HINT_RE.search(cand):
            return "mail"
    return ""


def _parse_annotation_params(code: str) -> list[dict[str, Any]]:
    params: list[dict[str, Any]] = []
    for line in (code or "").splitlines()[:200]:
        m = _PARAM_ANNOTATION_RE.match(line)
        if not m:
            continue
        raw = m.group(1)
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = raw.split()
        if not tokens:
            continue
        name = tokens[0].strip()
        if not name:
            continue
        ptype = "string"
        required = False
        raw_default: str | None = None
        choices: list[str] = []
        kind = "flag"
        cli_flag = f"--{name.replace('_', '-')}"
        env_var = ""
        help_parts: list[str] = []
        for tok in tokens[1:]:
            low = tok.lower()
            if low in ("int", "integer", "float", "bool", "boolean", "string", "str", "secret"):
                ptype = _infer_param_type(name, explicit_type=low)
            elif low.startswith("choice(") and low.endswith(")"):
                choices = [c.strip() for c in tok[7:-1].split(",") if c.strip()]
                ptype = "choice"
            elif low == "required":
                required = True
            elif low == "optional":
                required = False
            elif low == "positional":
                kind = "positional"
                cli_flag = ""
            elif low == "env":
                kind = "env"
                cli_flag = ""
                env_var = name.upper()
            elif low.startswith("env="):
                kind = "env"
                cli_flag = ""
                env_var = tok.split("=", 1)[1].strip()
            elif low.startswith("flag="):
                kind = "flag"
                cli_flag = tok.split("=", 1)[1].strip()
            elif low.startswith("default="):
                raw_default = tok.split("=", 1)[1]
            else:
                help_parts.append(tok)

        # Coerce default AFTER parsing all tokens so `# @param n default=3 int` works regardless of token order.
        default: Any = None
        if raw_default is not None:
            if ptype == "bool":
                default = raw_default.lower() in ("1", "true", "yes", "on")
            elif ptype == "int":
                try:
                    default = int(raw_default)
                except ValueError:
                    default = raw_default
            elif ptype == "float":
                try:
                    default = float(raw_default)
                except ValueError:
                    default = raw_default
            else:
                default = raw_default

        if kind == "flag" and name.startswith("-"):
            cli_flag = name
            name = name.lstrip("-").replace("-", "_")
        if ptype == "string" and _SECRET_NAME_RE.search(name):
            ptype = "secret"
        action = "store_true" if (ptype == "bool" and kind == "flag") else ""
        params.append(
            {
                "name": name,
                "label": name,
                "source": "annotation",
                "kind": kind,
                "cli_flag": cli_flag,
                "false_flag": "",
                "env_var": env_var,
                "type": ptype,
                "action": action,
                "nargs": "",
                "required": required,
                "default": default,
                "choices": choices,
                "help": " ".join(help_parts).strip(),
                "multiple": False,
                "system_hint": _detect_system_hint(name, cli_flag, env_var),
            }
        )
    return params


def _extract_argparse_param(call: ast.Call) -> tuple[dict[str, Any] | None, str]:
    """Extract parameter schema from `parser.add_argument(...)`. Returns `(param, linked_env_var)`."""
    raw_names: list[str] = []
    for arg in call.args:
        ok, val = _literal_value(arg)
        if ok and isinstance(val, str) and val.strip():
            raw_names.append(val.strip())
    if not raw_names:
        return None, ""

    kw_map = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    flags = [n for n in raw_names if n.startswith("-")]
    is_flag = bool(flags)
    if is_flag:
        long_flags = [f for f in flags if f.startswith("--")]
        cli_flag = max(long_flags, key=len) if long_flags else flags[0]
        base_name = cli_flag.lstrip("-").replace("-", "_")
    else:
        cli_flag = ""
        base_name = raw_names[0].replace("-", "_")

    dest_ok, dest_val = _literal_value(kw_map.get("dest"))
    name = str(dest_val).strip() if (dest_ok and isinstance(dest_val, str) and dest_val.strip()) else base_name

    action_node = kw_map.get("action")
    action_ok, action_val = _literal_value(action_node)
    action = str(action_val).strip() if (action_ok and isinstance(action_val, str)) else ""
    false_flag = ""
    if not action and action_node is not None:
        if (isinstance(action_node, ast.Name) and action_node.id == "BooleanOptionalAction") or (
            isinstance(action_node, ast.Attribute) and action_node.attr == "BooleanOptionalAction"
        ):
            action = "boolean_optional"
            if cli_flag.startswith("--"):
                false_flag = f"--no-{cli_flag[2:]}"
    if action in ("help", "version"):
        return None, ""

    # Detect linked os.getenv(...) inside `default=...` so we don't emit a duplicate env field.
    # IMPORTANT: do NOT suppress required `os.environ["KEY"]` subscripts because argparse evaluates them eagerly!
    linked_env = ""
    default_node = kw_map.get("default")
    default: Any = None
    has_default = False
    if default_node is not None:
        env_info = _env_call_info(default_node)
        if env_info is not None:
            if not env_info[2]:
                linked_env = env_info[0]
            default = env_info[1]
            has_default = default is not None
        else:
            dok, dval = _literal_value(default_node)
            if dok:
                default = dval
                has_default = dval is not None
            elif (
                isinstance(default_node, ast.Call)
                and isinstance(default_node.func, ast.Name)
                and default_node.func.id in ("int", "float", "str", "bool")
                and default_node.args
            ):
                inner_env = _env_call_info(default_node.args[0])
                if inner_env is not None:
                    if not inner_env[2]:
                        linked_env = inner_env[0]
                    raw_def = inner_env[1]
                    if raw_def is not None:
                        try:
                            conv = {"int": int, "float": float, "str": str, "bool": bool}[default_node.func.id]
                            default = conv(raw_def)
                            has_default = True
                        except Exception:
                            default = raw_def
                            has_default = True

    if action == "store_true" and not has_default:
        default = False
    elif action == "store_false" and not has_default:
        default = True

    type_node = kw_map.get("type")
    explicit_type = ""
    if isinstance(type_node, ast.Name):
        explicit_type = type_node.id
    elif isinstance(type_node, ast.Attribute):
        explicit_type = type_node.attr

    choices: list[str] = []
    choices_ok, choices_val = _literal_value(kw_map.get("choices"))
    if choices_ok and isinstance(choices_val, list):
        choices = [str(c) for c in choices_val]

    nargs_ok, nargs_val = _literal_value(kw_map.get("nargs"))
    nargs_str = str(nargs_val) if (nargs_ok and nargs_val is not None) else ""
    multiple = action in ("append", "extend") or (nargs_ok and nargs_val in ("+", "*"))

    req_ok, req_val = _literal_value(kw_map.get("required"))
    if req_ok and isinstance(req_val, bool):
        required = req_val
    elif not is_flag:
        required = not (nargs_ok and nargs_val in ("?", "*")) and not has_default
    else:
        required = False

    help_ok, help_val = _literal_value(kw_map.get("help"))
    help_text = str(help_val).strip() if (help_ok and isinstance(help_val, str)) else ""

    ptype = _infer_param_type(
        name,
        explicit_type=explicit_type,
        default=default,
        choices=choices,
        action=action,
    )
    return (
        {
            "name": name,
            "label": name,
            "source": "argparse",
            "kind": "flag" if is_flag else "positional",
            "cli_flag": cli_flag,
            "false_flag": false_flag,
            "env_var": linked_env if not is_flag else "",
            "type": ptype,
            "action": action,
            "nargs": nargs_str,
            "required": required,
            "default": default,
            "choices": choices,
            "help": help_text,
            "multiple": multiple,
            "system_hint": _detect_system_hint(name, cli_flag, linked_env),
        },
        linked_env,
    )


def _extract_click_param(call: ast.Call, is_option: bool) -> dict[str, Any] | None:
    raw_names: list[str] = []
    for arg in call.args:
        ok, val = _literal_value(arg)
        if ok and isinstance(val, str) and val.strip():
            raw_names.append(val.strip())
    if not raw_names:
        return None
    kw_map = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    flags = [n for n in raw_names if n.startswith("-")]
    false_flag = ""
    if is_option and flags:
        first_long = next((f for f in flags if f.startswith("--")), flags[0])
        is_bool_slash = "/" in first_long
        if is_bool_slash:
            parts = first_long.split("/", 1)
            cli_flag = parts[0].strip()
            false_flag = parts[1].strip()
        else:
            cli_flag = first_long
        name = cli_flag.lstrip("-").replace("-", "_")
    else:
        is_bool_slash = False
        cli_flag = ""
        name = raw_names[0].lstrip("-").replace("-", "_")

    dok, default = _literal_value(kw_map.get("default"))
    if not dok:
        default = None
    flag_ok, is_flag_bool = _literal_value(kw_map.get("is_flag"))
    if is_bool_slash and false_flag:
        action = "boolean_optional"
    elif flag_ok and is_flag_bool is True:
        action = "store_true"
    else:
        action = ""
    mult_ok, is_mult = _literal_value(kw_map.get("multiple"))
    multiple = bool(mult_ok and is_mult is True)
    if multiple and not action:
        action = "append"
    req_ok, req_val = _literal_value(kw_map.get("required"))
    required = bool(req_val) if req_ok else (not is_option and default is None)
    help_ok, help_val = _literal_value(kw_map.get("help"))
    help_text = str(help_val).strip() if (help_ok and isinstance(help_val, str)) else ""
    type_node = kw_map.get("type")
    explicit_type = ""
    choices: list[str] = []
    if isinstance(type_node, ast.Name):
        explicit_type = type_node.id
    elif isinstance(type_node, ast.Call) and isinstance(type_node.func, ast.Attribute) and type_node.func.attr == "Choice":
        if type_node.args:
            cok, cval = _literal_value(type_node.args[0])
            if cok and isinstance(cval, list):
                choices = [str(c) for c in cval]
    ptype = _infer_param_type(name, explicit_type=explicit_type, default=default, choices=choices, action=action)
    if ptype == "bool" and default is None:
        default = False
    return {
        "name": name,
        "label": name,
        "source": "click",
        "kind": "flag" if (is_option and cli_flag) else "positional",
        "cli_flag": cli_flag,
        "false_flag": false_flag,
        "env_var": "",
        "type": ptype,
        "action": action,
        "nargs": "",
        "required": required,
        "default": default,
        "choices": choices,
        "help": help_text,
        "multiple": multiple,
        "system_hint": _detect_system_hint(name, cli_flag),
    }


def inspect_source_parameters(code: str, language: str = "python") -> dict[str, Any]:
    """Statically inspect source code and return detected parameters + runtime hints.

    Never executes user code. Always returns a structured JSON-safe dict even on syntax errors.
    """
    lang = infer_language_from_filename("", explicit=language)
    src = code or ""
    params: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    linked_env_vars: set[str] = set()
    syntax_error = ""

    def _add(item: dict[str, Any]) -> None:
        key = str(item.get("name") or "").strip()
        if not key or key in seen_names:
            return
        seen_names.add(key)
        params.append(item)

    # 1. Always inspect explicit `# @param` annotations first (takes precedence for custom metadata).
    for item in _parse_annotation_params(src):
        if item.get("env_var"):
            linked_env_vars.add(str(item["env_var"]))
        _add(item)

    uses_jinghong_runtime = "jinghong_runtime" in src
    uses_proxy = bool(
        re.search(
            r"(?:\b(?:HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|JINGHONG_PROXY_URL|get_proxy|rotate_proxy|proxies\s*=)\b|(?<![A-Za-z0-9_-])--proxy\b)",
            src,
        )
    )
    uses_mail = bool(
        re.search(
            r"(?:\b(?:lease_email|wait_verification|JINGHONG_MAIL_PROVIDER|JINGHONG_USE_MAIL)\b|(?<![A-Za-z0-9_-])--(?:mail|email)\b)",
            src,
        )
    )
    uses_vault_read = bool(re.search(r"\bget_vault_secret\b", src))
    uses_vault_save = bool(re.search(r"\bsave_credential\b", src))
    uses_output_emit = bool(re.search(r"\bemit_output\b", src))

    if lang == "python":
        try:
            tree = ast.parse(src)
        except SyntaxError as exc:
            syntax_error = f"第 {exc.lineno or 1} 行语法错误：{exc.msg}"
            tree = None

        if tree is not None:
            # Sort AST nodes in strict source-location order so positional arguments never reverse.
            ordered_nodes = sorted(
                ast.walk(tree),
                key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)),
            )
            env_candidates: list[tuple[str, Any, bool]] = []
            for node in ordered_nodes:
                if isinstance(node, ast.Call):
                    fn = node.func
                    if isinstance(fn, ast.Attribute) and fn.attr == "add_argument":
                        extracted, linked_env = _extract_argparse_param(node)
                        if linked_env:
                            linked_env_vars.add(linked_env)
                        if extracted:
                            _add(extracted)
                    elif (
                        isinstance(fn, ast.Attribute)
                        and fn.attr in ("option", "argument")
                        and isinstance(fn.value, ast.Name)
                        and fn.value.id == "click"
                    ):
                        extracted = _extract_click_param(node, is_option=(fn.attr == "option"))
                        if extracted:
                            _add(extracted)
                    else:
                        env_info = _env_call_info(node)
                        if env_info is not None:
                            env_candidates.append(env_info)
                elif isinstance(node, ast.Subscript):
                    env_info = _env_call_info(node)
                    if env_info is not None:
                        env_candidates.append(env_info)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "jinghong_runtime":
                            uses_jinghong_runtime = True
                elif isinstance(node, ast.ImportFrom) and node.module == "jinghong_runtime":
                    uses_jinghong_runtime = True

            # Append discovered env vars that are NOT internal and NOT already linked to an argparse flag.
            seen_envs: set[str] = set(linked_env_vars)
            for env_key, env_default, env_req in env_candidates:
                if (
                    env_key in seen_envs
                    or env_key in _INTERNAL_ENV_VARS
                    or env_key in _PROTECTED_ENV_EXACT
                    or env_key.startswith(_PROTECTED_ENV_PREFIXES)
                ):
                    continue
                seen_envs.add(env_key)
                if not env_req and env_key.lower() in seen_names:
                    continue
                ptype = _infer_param_type(env_key, default=env_default)
                _add(
                    {
                        "name": env_key,
                        "label": env_key,
                        "source": "env",
                        "kind": "env",
                        "cli_flag": "",
                        "false_flag": "",
                        "env_var": env_key,
                        "type": ptype,
                        "action": "",
                        "nargs": "",
                        "required": env_req and env_default is None,
                        "default": env_default,
                        "choices": [],
                        "help": f"环境变量 {env_key}",
                        "multiple": False,
                        "system_hint": _detect_system_hint(env_key, env_var=env_key),
                    }
                )
    elif lang == "bash":
        seen_envs = set(linked_env_vars)
        for m in re.finditer(r"\$\{([A-Z][A-Z0-9_]{1,40})(?::?-([^}]*))?\}", src):
            env_key = m.group(1)
            env_def = m.group(2) if m.group(2) is not None else None
            if (
                env_key in seen_envs
                or env_key in _INTERNAL_ENV_VARS
                or env_key in _PROTECTED_ENV_EXACT
                or env_key.startswith(_PROTECTED_ENV_PREFIXES)
            ):
                continue
            seen_envs.add(env_key)
            _add(
                {
                    "name": env_key,
                    "label": env_key,
                    "source": "env",
                    "kind": "env",
                    "cli_flag": "",
                    "false_flag": "",
                    "env_var": env_key,
                    "type": _infer_param_type(env_key, default=env_def),
                    "action": "",
                    "nargs": "",
                    "required": False,
                    "default": env_def,
                    "choices": [],
                    "help": f"环境变量 {env_key}",
                    "multiple": False,
                    "system_hint": _detect_system_hint(env_key, env_var=env_key),
                }
            )

    return {
        "language": lang,
        "executable": lang in EXECUTABLE_SOURCE_LANGUAGES,
        "params": params,
        "runtime_hints": {
            "uses_jinghong_runtime": uses_jinghong_runtime,
            "uses_proxy": uses_proxy,
            "uses_mail": uses_mail,
            "uses_vault_read": uses_vault_read,
            "uses_vault_save": uses_vault_save,
            "uses_output_emit": uses_output_emit,
        },
        "syntax_error": syntax_error,
    }


def _coerce_param_value(spec: dict[str, Any], raw_val: Any) -> Any:
    ptype = str(spec.get("type") or "string")
    name = str(spec.get("name") or "")
    if ptype == "bool":
        if isinstance(raw_val, bool):
            return raw_val
        low = str(raw_val).strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
        raise ValueError(f"参数 {name} 需要布尔值")
    if ptype == "int":
        try:
            if isinstance(raw_val, bool):
                raise ValueError()
            return int(str(raw_val).strip())
        except Exception as exc:
            raise ValueError(f"参数 {name} 需要整数，收到：{raw_val!r}") from exc
    if ptype == "float":
        try:
            if isinstance(raw_val, bool):
                raise ValueError()
            num = float(str(raw_val).strip())
            if not math.isfinite(num):
                raise ValueError()
            return num
        except Exception as exc:
            raise ValueError(f"参数 {name} 需要有限数值，收到：{raw_val!r}") from exc
    val_str = str(raw_val)
    choices = spec.get("choices") or []
    if ptype == "choice" and choices and val_str not in choices:
        raise ValueError(f"参数 {name} 取值必须在 {choices} 之中")
    return val_str


def _append_flag_value(
    argv: list[str],
    redacted_argv: list[str],
    cli_flag: str,
    val_str: str,
    *,
    is_secret: bool,
) -> None:
    """Emit a CLI flag+value safely, using `--flag=value` when values start with `-`."""
    masked = "***" if is_secret else val_str
    if cli_flag.startswith("--") and val_str.startswith("-"):
        argv.append(f"{cli_flag}={val_str}")
        redacted_argv.append(f"{cli_flag}={masked}")
    else:
        argv.extend([cli_flag, val_str])
        redacted_argv.extend([cli_flag, masked])


def build_execution_invocation(
    schema: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[list[str], list[str], dict[str, str], dict[str, Any], list[str]]:
    """Build safe `(argv, redacted_argv, user_env, redacted_params, secret_values)`.

    Never passes through a shell; validates required params, numeric types, choices,
    handles boolean-optional / count / nargs / leading-hyphen values accurately,
    and rejects protected runtime environment variables.
    """
    provided = dict(params or {})
    argv: list[str] = []
    redacted_argv: list[str] = []
    positional_args: list[str] = []
    redacted_positional: list[str] = []
    user_env: dict[str, str] = {}
    redacted_params: dict[str, Any] = {}
    secret_values: list[str] = []
    missing_required: list[str] = []
    has_var_nargs_flag = False

    def _track_secret(val: str) -> None:
        s = (val or "").strip()
        if len(s) >= 4 and s not in secret_values:
            secret_values.append(s)

    for spec in schema.get("params") or []:
        name = str(spec.get("name") or "")
        kind = str(spec.get("kind") or "flag")
        ptype = str(spec.get("type") or "string")
        action = str(spec.get("action") or "")
        cli_flag = str(spec.get("cli_flag") or "")
        false_flag = str(spec.get("false_flag") or "")
        env_var = str(spec.get("env_var") or "")
        required = bool(spec.get("required"))
        multiple = bool(spec.get("multiple"))
        default = spec.get("default")
        is_secret = ptype == "secret"

        has_value = name in provided and provided[name] is not None and provided[name] != ""
        if ptype == "bool" and name in provided and provided[name] is not None:
            has_value = True

        if not has_value:
            if required and default is None:
                missing_required.append(name)
            continue

        raw_val = provided[name]
        if multiple and isinstance(raw_val, list):
            coerced_list = [_coerce_param_value(spec, item) for item in raw_val if str(item).strip() != ""]
            if not coerced_list:
                if required and default is None:
                    missing_required.append(name)
                continue
            if is_secret:
                for item in coerced_list:
                    _track_secret(str(item))
            redacted_params[name] = ["***" for _ in coerced_list] if is_secret else coerced_list
            if kind == "flag" and cli_flag:
                if str(spec.get("nargs") or "") in ("+", "*", "?"):
                    has_var_nargs_flag = True
                if action in ("append", "extend"):
                    for item in coerced_list:
                        _append_flag_value(argv, redacted_argv, cli_flag, str(item), is_secret=is_secret)
                else:
                    # argparse nargs='+' / '*' with store action expects `--flag v1 v2 v3`
                    argv.append(cli_flag)
                    redacted_argv.append(cli_flag)
                    for item in coerced_list:
                        argv.append(str(item))
                        redacted_argv.append("***" if is_secret else str(item))
            elif kind == "positional":
                for item in coerced_list:
                    positional_args.append(str(item))
                    redacted_positional.append("***" if is_secret else str(item))
            continue

        coerced = _coerce_param_value(spec, raw_val)
        if is_secret:
            _track_secret(str(coerced))
        redacted_params[name] = "***" if is_secret else coerced

        if kind == "env":
            target_env = env_var or name
            if not _ENV_NAME_RE.match(target_env):
                raise ValueError(f"非法环境变量名：{target_env}")
            if target_env in _PROTECTED_ENV_EXACT or target_env.startswith(_PROTECTED_ENV_PREFIXES):
                raise ValueError(f"不允许覆盖受保护的系统环境变量：{target_env}")
            user_env[target_env] = str(coerced)
        elif kind == "positional":
            positional_args.append(str(coerced))
            redacted_positional.append("***" if is_secret else str(coerced))
        else:
            if not cli_flag:
                continue
            if str(spec.get("nargs") or "") in ("+", "*", "?"):
                has_var_nargs_flag = True
            if action == "count":
                cnt = max(0, min(int(coerced), 10))
                for _ in range(cnt):
                    argv.append(cli_flag)
                    redacted_argv.append(cli_flag)
            elif ptype == "bool":
                if action == "boolean_optional" and false_flag:
                    if coerced is True and default is not True:
                        argv.append(cli_flag)
                        redacted_argv.append(cli_flag)
                    elif coerced is False and default is not False:
                        argv.append(false_flag)
                        redacted_argv.append(false_flag)
                elif action == "store_false":
                    if coerced is False:
                        argv.append(cli_flag)
                        redacted_argv.append(cli_flag)
                elif action == "store_true":
                    if coerced is True:
                        argv.append(cli_flag)
                        redacted_argv.append(cli_flag)
                else:
                    # Explicit `type=bool` option expects a value argument.
                    _append_flag_value(
                        argv, redacted_argv, cli_flag, "true" if coerced else "false", is_secret=False
                    )
            else:
                _append_flag_value(argv, redacted_argv, cli_flag, str(coerced), is_secret=is_secret)

    if missing_required:
        raise ValueError(f"缺少必填参数：{', '.join(missing_required)}")

    # Append extra CLI flags BEFORE `--` + positional args so argparse/click parses them as flags!
    if isinstance(extra_args, str) and extra_args.strip():
        try:
            extra_tokens = shlex.split(extra_args.strip())
        except ValueError as exc:
            raise ValueError(f"附加参数格式有误（引号未闭合）：{exc}") from exc
        argv.extend(extra_tokens)
        redacted_argv.extend(extra_tokens)
    elif isinstance(extra_args, list):
        extra_tokens = [str(item) for item in extra_args if str(item) != ""]
        argv.extend(extra_tokens)
        redacted_argv.extend(extra_tokens)

    if positional_args:
        needs_sep = any(a.startswith("-") for a in positional_args) or has_var_nargs_flag
        if needs_sep and "--" not in argv:
            argv.append("--")
            redacted_argv.append("--")
        argv.extend(positional_args)
        redacted_argv.extend(redacted_positional)

    for k, v in (extra_env or {}).items():
        key = str(k).strip()
        if not key:
            continue
        if not _ENV_NAME_RE.match(key):
            raise ValueError(f"非法自定义环境变量名：{key}")
        if key in _PROTECTED_ENV_EXACT or key.startswith(_PROTECTED_ENV_PREFIXES):
            raise ValueError(f"不允许覆盖受保护的系统环境变量：{key}")
        val_str = str(v)
        user_env[key] = val_str
        if _SECRET_NAME_RE.search(key):
            _track_secret(val_str)

    return argv, redacted_argv, user_env, redacted_params, secret_values


# Zero-dependency runtime helper auto-injected into every sandbox source execution directory.
# Scripts can simply `import jinghong_runtime as jh` to use system proxy rotation,
# built-in system mailboxes, and exit-IP-aligned identity generation with zero hardcoded secrets.
JINGHONG_RUNTIME_MODULE_SOURCE = '''"""jinghong built-in sandbox runtime helper (auto-injected, zero external deps).

Usage inside Source Code Management scripts:
    import jinghong_runtime as jh

    proxy_url = jh.get_proxy()
    geo = jh.get_proxy_geo()
    rotated = jh.rotate_proxy(region="us")
    mail = jh.lease_email(target_scope="example.com")
    ver = jh.wait_verification(mail["email"], timeout_sec=90)
    ident = jh.generate_identity()
"""

from __future__ import annotations

import http.client
import json
import os
import threading
import urllib.parse
from typing import Any


_EXEC_TOKEN = ""
_BRIDGE_LOCAL = threading.local()
_IDEMPOTENT_BRIDGE_ACTIONS = frozenset({"proxy/info", "proxy/get", "identity/generate", "password/generate"})


def _set_exec_token(token: str) -> None:
    global _EXEC_TOKEN
    tok = (token or "").strip()
    if tok and not _EXEC_TOKEN:
        _EXEC_TOKEN = tok


def _close_bridge_conn() -> None:
    conn = getattr(_BRIDGE_LOCAL, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    _BRIDGE_LOCAL.conn = None
    _BRIDGE_LOCAL.conn_key = None


def _get_bridge_conn(scheme: str, host: str, port: int, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
    key = (scheme, host, port)
    conn = getattr(_BRIDGE_LOCAL, "conn", None)
    conn_key = getattr(_BRIDGE_LOCAL, "conn_key", None)
    if conn is not None and conn_key == key and conn.sock is not None:
        conn.timeout = timeout
        try:
            conn.sock.settimeout(timeout)
        except OSError:
            pass
        return conn, True
    _close_bridge_conn()
    conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    _BRIDGE_LOCAL.conn = conn
    _BRIDGE_LOCAL.conn_key = key
    return conn, False


def _bridge_call(action: str, payload: dict[str, Any] | None = None, timeout: float = 120.0) -> dict[str, Any]:
    base = (os.environ.get("JINGHONG_BRIDGE_URL") or "").strip().rstrip("/")
    token = _EXEC_TOKEN or (os.environ.get("JINGHONG_EXEC_TOKEN") or "").strip()
    if not base or not token:
        raise RuntimeError("当前运行环境未启用 jinghong 系统运行时桥接（请通过源码管理「一键执行」启动）")
    parsed = urllib.parse.urlsplit(base)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or ""
    if scheme not in ("http", "https") or not host:
        raise RuntimeError(f"非法的 jinghong 运行时桥接地址：{base}")
    port = parsed.port or (443 if scheme == "https" else 80)
    base_path = (parsed.path or "").rstrip("/")
    clean_action = action.strip().lstrip("/")
    req_path = f"{base_path}/{clean_action}"
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Exec-Token": token,
        "Connection": "keep-alive",
    }
    is_idempotent = clean_action in _IDEMPOTENT_BRIDGE_ACTIONS

    # Thread-local persistent HTTP/1.1 connection directly to proxy-gateway (bypasses HTTP(S)_PROXY).
    # Never retry TimeoutError; only auto-reconnect on reused connections when the failure occurred
    # before request bytes were sent or the action is strictly read-only/idempotent.
    for attempt in range(2):
        conn, reused = _get_bridge_conn(scheme, host, port, timeout)
        try:
            try:
                conn.request("POST", req_path, body=data, headers=headers)
            except TimeoutError:
                _close_bridge_conn()
                raise
            except (http.client.CannotSendRequest, BrokenPipeError):
                _close_bridge_conn()
                if reused and attempt == 0:
                    continue
                raise
            resp = conn.getresponse()
            raw_bytes = resp.read()
            status = resp.status
            will_close = bool(getattr(resp, "will_close", False))
        except TimeoutError:
            _close_bridge_conn()
            raise
        except (
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            http.client.CannotSendRequest,
            http.client.ResponseNotReady,
            ConnectionResetError,
            BrokenPipeError,
            EOFError,
            OSError,
        ):
            _close_bridge_conn()
            if reused and attempt == 0 and is_idempotent:
                continue
            raise
        except Exception:
            _close_bridge_conn()
            raise

        if will_close:
            _close_bridge_conn()

        body = raw_bytes.decode("utf-8", errors="replace")
        if status >= 400:
            try:
                detail = json.loads(body).get("detail", body)
            except Exception:
                detail = body
            raise RuntimeError(f"jinghong runtime bridge error ({status}): {detail}")
        return json.loads(body) if body else {}
    return {}


def get_proxy() -> str:
    """Return the active system proxy URL (empty string if system proxy is disabled)."""
    return (
        os.environ.get("JINGHONG_PROXY_URL")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or ""
    ).strip()


def get_proxy_geo() -> dict[str, Any]:
    """Return the active exit GeoIP profile dict (ip, country_code, city, timezone, locale)."""
    raw = os.environ.get("JINGHONG_PROXY_GEO_JSON") or ""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def get_mail_config() -> dict[str, Any]:
    """Return the active system mailbox configuration chosen by the operator."""
    return {
        "enabled": os.environ.get("JINGHONG_USE_MAIL", "1") == "1",
        "provider": os.environ.get("JINGHONG_MAIL_PROVIDER", "any"),
        "domain": os.environ.get("JINGHONG_MAIL_DOMAIN", ""),
    }


def rotate_proxy(*, region: str = "") -> dict[str, Any]:
    """Rotate the current execution's system proxy exit IP and refresh process env vars."""
    res = _bridge_call("proxy/rotate", {"region": region or os.environ.get("JINGHONG_PROXY_REGION", "")})
    proxy_url = str(res.get("proxy_url") or "").strip()
    geo = res.get("geo_profile") if isinstance(res.get("geo_profile"), dict) else {}
    if proxy_url:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "JINGHONG_PROXY_URL"):
            os.environ[k] = proxy_url
    if geo:
        os.environ["JINGHONG_PROXY_GEO_JSON"] = json.dumps(geo, ensure_ascii=False)
    return res


def lease_email(
    *,
    target_scope: str = "",
    site_key: str = "",
    purpose: str = "register",
    provider: str = "",
    domain: str = "",
    strategy: str = "least_used",
    include_tag_ids: list[str] | None = None,
    exclude_tag_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Lease a fresh email address from jinghong's built-in system mailbox pool."""
    payload: dict[str, Any] = {
        "target_scope": target_scope,
        "provider": provider or os.environ.get("JINGHONG_MAIL_PROVIDER", "any"),
        "domain": domain or os.environ.get("JINGHONG_MAIL_DOMAIN", ""),
        "strategy": strategy,
        "purpose": purpose or "register",
    }
    if site_key:
        payload["site_key"] = site_key
    if include_tag_ids:
        payload["include_tag_ids"] = list(include_tag_ids)
    if exclude_tag_ids:
        payload["exclude_tag_ids"] = list(exclude_tag_ids)
    return _bridge_call("mail/lease", payload, timeout=45.0)


def report_mail_usage(
    usage_id: str,
    status: str,
    *,
    evidence: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Report a task's mailbox site-usage outcome (`registered`, `unknown`, or `failed` with evidence)."""
    return _bridge_call(
        "mail/report-usage",
        {
            "usage_id": str(usage_id or "").strip(),
            "status": str(status or "").strip().lower(),
            "evidence": str(evidence or "").strip(),
            "note": str(note or "").strip(),
        },
        timeout=20.0,
    )


def wait_verification(
    email: str,
    *,
    subject_keyword: str = "",
    sender_keyword: str = "",
    since_epoch: float = 0.0,
    timeout_sec: int = 90,
    poll_interval: float = 4.0,
) -> dict[str, Any]:
    """Poll jinghong's built-in mailbox for OTP codes and verification links (only for emails leased in this run)."""
    capped_timeout = max(5, min(int(timeout_sec), 180))
    return _bridge_call(
        "mail/wait-verification",
        {
            "email": email,
            "subject_keyword": subject_keyword,
            "sender_keyword": sender_keyword,
            "since_epoch": float(since_epoch or 0.0),
            "timeout_sec": capped_timeout,
            "poll_interval": max(2.0, min(float(poll_interval), 15.0)),
        },
        timeout=float(capped_timeout) + 25.0,
    )


def generate_identity(*, country_code: str = "", count: int = 1, min_age: int = 18, max_age: int = 30) -> dict[str, Any]:
    """Generate region-matched username, full name, birth date (18-30), and local address."""
    return _bridge_call(
        "identity/generate",
        {
            "country_code": country_code,
            "count": max(1, min(int(count), 10)),
            "min_age": int(min_age),
            "max_age": int(max_age),
        },
        timeout=20.0,
    )


def save_credential(
    *,
    site: str = "",
    kind: str = "account",
    label: str = "",
    account: str = "",
    secret: str,
    note: str = "",
) -> dict[str, Any]:
    """Submit a newly produced account/API-key/token to Jinghong (auto-vault if authorized, else pending review)."""
    return _bridge_call(
        "vault/save",
        {
            "site": site,
            "kind": kind,
            "label": label,
            "account": account,
            "secret": secret,
            "note": note,
        },
        timeout=20.0,
    )


def get_vault_secret(target: str = "") -> dict[str, Any]:
    """Read a vault credential explicitly authorized by the operator for this execution."""
    return _bridge_call("vault/get", {"target": target}, timeout=15.0)


def emit_output(record: dict[str, Any]) -> dict[str, Any]:
    """Append a structured output row to this execution's exportable result set (JSON/CSV)."""
    if not isinstance(record, dict):
        raise ValueError("emit_output(record) 参数必须为 dict")
    return _bridge_call("output/emit", {"record": record}, timeout=15.0)
'''
