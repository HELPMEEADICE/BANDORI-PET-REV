"""Install the pet's window rule before KWin maps its first surface."""
import os
import re
import subprocess
from pathlib import Path

RULE_ID = "bandoripet-passive-overlays"
RULE_FILE = "bandoripet-overlays.kwinrule"


def _config_path(env):
    return Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "kwinrulesrc"


def _section(text, name):
    pattern = rf"^\[{re.escape(name)}\][ \t]*(?:\r?\n|\Z).*?(?=^\[|\Z)"
    return re.search(pattern, text, re.MULTILINE | re.DOTALL)


def window_rule_installed(env):
    try:
        text = _config_path(env).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return bool(_section(text, RULE_ID))


def _replace_section(text, name, body, newline):
    existing = _section(text, name)
    if existing:
        return text[:existing.start()] + body + text[existing.end():]
    if text and not text.endswith("\n"):
        text += newline
    return text + body


def _update(text, rule, *, legacy_ids):
    newline = "\r\n" if "\r\n" in text else "\n"
    body = "".join(line + newline for line in rule.splitlines())
    old = _section(text, RULE_ID)
    if old:
        # Keep whitespace and comments separating our group from the next one.
        lines = old.group().splitlines(keepends=True)
        end = len(lines)
        while end and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1
        body += "".join(lines[end:])
    text = _replace_section(text, RULE_ID, body, newline)
    if legacy_ids is None:
        return text

    ids = list(legacy_ids)
    if rule and RULE_ID not in ids:
        ids.append(RULE_ID)
    elif not rule:
        ids = [key for key in ids if key != RULE_ID]
    general = _section(text, "General")
    section = general.group() if general else "[General]" + newline
    # kreadconfig6 returns the list with its entry-level escapes decoded.
    rules = ",".join(ids).replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    for key, value in (("rules", rules), ("count", str(len(ids)))):
        line = f"{key}={value}{newline}"
        pattern = re.compile(rf"^{key}=.*(?:\n|\Z)", re.MULTILINE)
        if pattern.search(section):
            section = pattern.sub(lambda _: line, section)
        else:
            if not section.endswith("\n"):
                section += newline
            section += line
    return _replace_section(text, "General", section, newline)


def _read_index(key):
    # KConfig also reads inherited defaults from XDG_CONFIG_DIRS.
    result = subprocess.run(
        ["kreadconfig6", "--file", "kwinrulesrc", "--group", "General", "--key", key],
        capture_output=True, text=True, check=True, timeout=5,
    )
    return result.stdout.rstrip("\n")


def _legacy_index():
    ids = _read_index("rules")
    if ids:
        # An existing list is authoritative even during a Plasma 6.8 migration.
        return re.findall(r"(?:\\.|[^\\,])+", ids, re.DOTALL)
    version = subprocess.run(
        ["kwin_wayland", "--version"], capture_output=True, text=True, check=True, timeout=5,
    ).stdout
    match = re.search(r"\b(\d+)\.(\d+)", version)
    if not match:
        raise ValueError(f"Unknown KWin version: {version.strip()}")
    if tuple(map(int, match.groups())) >= (6, 8):
        # KWin discovers groups and maintains Order itself. Creating a legacy
        # list here could cause KWin to purge the user's other rule groups.
        return None
    count = int(_read_index("count") or 0)
    return [str(n) for n in range(1, count + 1)]


def configure_window_rule(source: Path | None):
    from PySide6.QtCore import QFileDevice, QIODevice, QLockFile, QSaveFile

    path = _config_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Use KConfig's write lock and publish the group and its index together.
    lock = QLockFile(str(path) + ".lock")
    if not lock.tryLock(5000):
        raise OSError(f"KWin configuration is busy: {path}")
    try:
        exists = path.exists()
        before = path.read_bytes().decode("utf-8") if exists else ""
        if source is None and not _section(before, RULE_ID):
            return
        rule = source.read_text(encoding="utf-8") if source else ""
        after = _update(before, rule, legacy_ids=_legacy_index())
        if before == after:
            return
        output = QSaveFile(str(path))
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError(output.errorString())
        if not exists:
            perms = QFileDevice.Permission
            if not output.setPermissions(perms.ReadOwner | perms.WriteOwner):
                raise OSError(output.errorString())
        data = after.encode("utf-8")
        if output.write(data) != len(data) or not output.commit():
            raise OSError(output.errorString())
    finally:
        lock.unlock()
