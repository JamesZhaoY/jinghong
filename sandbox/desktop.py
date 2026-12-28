from pathlib import Path

from .log_utils import log_exception


_LEGACY_BROWSER_RULE = """[app] (name=Navigator) (class=[Cc]amoufox)
  [Deco]       {NONE}
  [Maximized]  {yes}
  [Fullscreen] {yes}
[end]
"""

_STRUT_RULE = """[app] (name=jh-taskbar-strut)
  [Deco]        {NONE}
  [Layer]       {12}
  [Maximized]   {no}
  [FocusHidden] {yes}
[end]
"""

_BROWSER_RULE = """[app] (name=Navigator) (class=[Cc]amou(cat|fox))
  [Deco]        {NONE}
  [Position]    (UPPERLEFT) {0 0}
  [Dimensions]  {100% 100%}
  [Maximized]   {yes}
[end]
"""


def configure_browser_desktop(apps: Path = Path("/home/sandbox/.fluxbox/apps")) -> None:
    if not apps.is_file():
        return
    try:
        current = apps.read_text(encoding="utf-8")
        cleaned = current.replace(_LEGACY_BROWSER_RULE, "")
        prefix = ""
        if _STRUT_RULE not in cleaned:
            prefix += _STRUT_RULE
        if _BROWSER_RULE not in cleaned:
            prefix += _BROWSER_RULE
        next_text = prefix + cleaned
        if next_text == current:
            return
        updated = apps.with_name("apps.tmp")
        updated.write_text(next_text, encoding="utf-8")
        updated.replace(apps)
    except OSError as exc:
        log_exception("configure_browser_desktop", exc)
