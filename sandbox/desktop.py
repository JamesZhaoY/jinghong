from pathlib import Path

from .log_utils import log_exception


_LEGACY_BROWSER_RULE = """[app] (name=Navigator) (class=[Cc]amoufox)
  [Deco]       {NONE}
  [Maximized]  {yes}
  [Fullscreen] {yes}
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
        if _BROWSER_RULE in cleaned and cleaned == current:
            return
        next_text = cleaned if _BROWSER_RULE in cleaned else (_BROWSER_RULE + cleaned)
        updated = apps.with_name("apps.tmp")
        updated.write_text(next_text, encoding="utf-8")
        updated.replace(apps)
    except OSError as exc:
        log_exception("configure_browser_desktop", exc)
