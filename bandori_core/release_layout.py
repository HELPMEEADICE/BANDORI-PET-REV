"""Executable names shared by the builders and the offline upgrade helpers.

Keys are Cargo binary targets, values are (package, installed basename).
Only the settings/wizard and plugin adapter are Python executables.
"""
from bandori_core.app_info import APP_NAME

BACKEND_BINARIES = {
    APP_NAME: ("bandori-host", APP_NAME),
    "bandori-pet-native": ("bandori-pet-native", "bandori-pet-native"),
    "bandori-wasm-worker": ("bandori-wasm-worker", "bandori-wasm-worker"),
    "bandori-lua-worker": ("bandori-lua-worker", "bandori-lua-worker"),
}
CHAT_BINARIES = {
    "bandori-chat": ("bandori-chat", "chat_process"),
    "bandori-radial": ("bandori-radial", "bandori-radial"),
    "bandori-ai-event": ("pet-agent-cli", "bandori-ai-event"),
    "bandori-codex-runner": ("pet-agent-cli", "bandori-codex-runner"),
    "bandori-mcp-server": ("pet-agent-cli", "bandori-mcp-server"),
    "filesystem-mcp-server": ("pet-agent-cli", "filesystem-mcp-server"),
}
FROZEN_PROGRAMS = ("settings_process", "plugin_worker")
NATIVE_PROGRAMS = tuple(name for _, name in (*BACKEND_BINARIES.values(), *CHAT_BINARIES.values()))
EXECUTABLES = (*NATIVE_PROGRAMS, *FROZEN_PROGRAMS)
RETIRED_PROGRAMS = ("pet_process", "radial_menu_process")
PRIVATE_ENTRIES = (
    "config.json", "data.db", "data.db-shm", "data.db-wal", "data.db-journal",
    "chat_attachments", "plugins", "plugin_data", "revue_starlight_models", ".runtime",
)
