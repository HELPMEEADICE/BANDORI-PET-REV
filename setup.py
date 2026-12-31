import importlib
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import bandori_ui.fluent_bootstrap as fluent_bootstrap
from setuptools import Command

fluent_bootstrap.prefer_local_pyside6_fluent_widgets()

from cx_Freeze import Executable, setup
from cx_Freeze.command.bdist_mac import bdist_mac
from cx_Freeze.command.bdist_msi import bdist_msi
from cx_Freeze.command.build_exe import build_exe



BASE_DIR = Path(__file__).resolve().parent
# Windows Installer database strings are not reliably installable when authored
# as UTF-8 (65001). The bundled resources contain Chinese filenames, so use the
# Simplified Chinese ANSI code page by default and allow CI to override it.
DEFAULT_WINDOWS_INSTALLER_CODEPAGE = 936
WINDOWS_INSTALLER_CODEPAGE_ENV = "BANDORIPET_MSI_CODEPAGE"
INNO_RESOURCE_DIRS = (
    "audio_reference",
    "revue_starlight_audio_reference",
    "revue_starlight_characters",
    "characters",
    "events",
    "pixels",
    "lang",
    "band_logo",
)
MANAGED_FILES_MANIFEST = ".bandoripet-managed-files"

for module_name in (
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
):
    importlib.import_module(module_name)

from bandori_core.app_info import APP_NAME, APP_REPO_URL, APP_VERSION  # noqa: E402
from bandori_core.release_layout import FROZEN_PROGRAMS, NATIVE_PROGRAMS, PRIVATE_ENTRIES  # noqa: E402


class BuildExeWithEmptyModels(build_exe):
    def run(self):
        from tempfile import TemporaryDirectory
        from installer.native_release import (
            build_release, check_frozen_extensions, check_output, frozen_core_path, qt_runtime_wheel,
        )
        from tools.build_extensions import RUNTIME_NAMES
        from tools.build_ipc import Extension, build_many

        # cx_Freeze empties this directory recursively. Reject a checkout or
        # an installation that may already contain personal data before that.
        check_output(Path(self.build_exe), BASE_DIR)
        manifest = BASE_DIR / "native" / "pet_backend" / "Cargo.toml"
        rust_target = None
        if sys.platform == "darwin":
            rust_arch = "aarch64" if release_arch_name() == "ARM64" else "x86_64"
            rust_target = rust_arch + "-apple-darwin"
            if shutil.which("rustup"):
                subprocess.run(["rustup", "target", "add", rust_target], check=True)
        artifacts = build_release(BASE_DIR, target=rust_target)
        extensions = [Extension(f"pet-{name}-python", f"_pet_{name}", f"rust-pet-{name}") for name in RUNTIME_NAMES]
        build_dir = Path(self.build_exe)
        with TemporaryDirectory(prefix="BandoriPet-bindings-") as work:
            package = Path(work).resolve() / "bandori_core"
            bindings = build_many(extensions, target=rust_target, staging=package)
            check_output(build_dir, BASE_DIR)
            with frozen_core_path(self, package, BASE_DIR):
                if sys.platform == "win32":
                    from cx_Freeze import finder
                    with qt_runtime_wheel(finder):
                        super().run()
                else:
                    super().run()
            check_frozen_extensions(build_dir / "lib" / "bandori_core", bindings)
        from installer.package_release import validate_build, WAYLAND_RESOURCES
        # Load the frozen copy without source/site paths or any desktop access.
        subprocess.run([sys.executable, "-IS", "-c", (
            "import json, sys; sys.path.insert(0, 'lib'); "
            "from bandori_core import _pet_plugin, _pet_llm, _pet_mcp, _pet_update; "
            "assert _pet_update.asset_action('BandoriPet.msi', 'msi') == 'install_msi'; "
            "assert _pet_llm.BACKEND == 'rust-pet-llm'; "
            "assert _pet_llm.PromptStore('.').default_persona('kasumi'); "
            "probe = _pet_llm.ProfileProbe({}, False); probe.close(); assert probe.wait() is None; "
            "assert _pet_mcp.BACKEND == 'rust-pet-mcp'; "
            "assert _pet_mcp.bundled_server('python', 'bandori_mcp_server.py', '.', '.') == 'bandori-mcp-server'; "
            "assert _pet_mcp.tool_scope('read, write') == ['read', 'write']; "
            "assert _pet_mcp.tool_scope([None]) is None; "
            "assert _pet_mcp.valid_endpoint('https://example.invalid/mcp'); "
            "reply = {'jsonrpc': '2.0', 'id': 7, 'result': {}}; "
            "wire = json.dumps(reply); "
            "assert _pet_mcp.extract_stdio(wire.encode() + b'\\n') == (reply, b''); "
            "assert _pet_mcp.parse_http(wire, 7) == reply; "
            "assert _pet_plugin.BACKEND == 'rust-pet-plugin'; "
            "assert _pet_plugin.permission_allowed({'test': True}, 'test')"
        )], cwd=build_dir, check=True)
        # The entry point and every always-on process come from Cargo.
        for installed_name, source in artifacts.items():
            shutil.copy2(source, build_dir / installed_name)
        library, = artifacts.keys() & {"pet_assets.dll", "libpet_assets.so", "libpet_assets.dylib"}
        # Run through the packaged binding, including its ABI check, buffer
        # decoding and release. Do not allow fallback to a developer's DLL.
        subprocess.run([sys.executable, "-IS", "-c", (
            "import os, sys; sys.path[:0] = ['lib', 'lib/library.zip']; "
            "os.environ['BANDORI_PET_ASSETS'] = os.path.abspath(sys.argv[1]); "
            "from bandori_models.native_assets import request; "
            "presets = request('presets'); assert isinstance(presets, list) and presets"
        ), library], cwd=build_dir, check=True)
        if sys.platform.startswith("linux"):
            # Required for radial positioning when the user installs the
            # GNOME or KWin companion from Settings in a frozen build.
            for resource in WAYLAND_RESOURCES:
                destination = build_dir / resource
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(BASE_DIR / resource, destination)
        subprocess.run([sys.executable, str(BASE_DIR / "tools" / "smoke_frozen_ipc.py"),
                        str(build_dir.resolve())], cwd=BASE_DIR, check=True)
        subprocess.run([sys.executable, str(BASE_DIR / "tools" / "smoke_frozen_db.py"),
                        str(build_dir.resolve())], cwd=BASE_DIR, check=True)
        native_licenses = build_dir / "licenses" / "neocari"
        native_licenses.mkdir(parents=True, exist_ok=True)
        upstream = manifest.parent / "vendor" / "neocari"
        shutil.copy2(upstream / "LICENSE", native_licenses / "LICENSE")
        shutil.copytree(upstream / "LICENSES", native_licenses / "LICENSES", dirs_exist_ok=True)
        shutil.copy2(manifest.parent / "NOTICE.md", native_licenses / "NOTICE.md")
        asr_licenses = build_dir / "licenses" / "sensevkoice"
        asr_licenses.mkdir(parents=True, exist_ok=True)
        shutil.copy2(BASE_DIR / "LICENSE", asr_licenses / "LICENSE")
        shutil.copy2(BASE_DIR / "native" / "chat" / "NOTICE.md", asr_licenses / "NOTICE.md")
        vrm_licenses = build_dir / "licenses" / "vrm"
        vrm_licenses.mkdir(parents=True, exist_ok=True)
        for name in ("third-party-notices.md", "three-vrm-LICENSE.txt", "UniVRM-LICENSE.txt", "ChatVRM-LICENSE.txt", "vrm-viewer-LICENSE.txt"):
            shutil.copy2(manifest.parent / "crates" / "pet-vrm" / "assets" / name, vrm_licenses / name)
        pyside_source = Path(importlib.import_module("PySide6").__file__).resolve().parent
        pyside_icu_names = {
            path.name.casefold()
            for path in pyside_source.rglob("icu*.dll")
        }
        bundled_pyside_dir = build_dir / "lib" / "PySide6"
        if bundled_pyside_dir.is_dir():
            for path in bundled_pyside_dir.glob("icu*.dll"):
                if path.name.casefold() not in pyside_icu_names:
                    # cx_Freeze can resolve ICU from unrelated packages on PATH
                    # (such as Poppler), which is incompatible with Qt6Core.
                    path.unlink()
        models_dir = Path(self.build_exe) / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        managed_names = sorted(
            entry.name
            for entry in build_dir.iterdir()
            if entry.name not in PRIVATE_ENTRIES
            and entry.name not in {"models", "chat_attachments", MANAGED_FILES_MANIFEST}
        )
        managed_names.append(MANAGED_FILES_MANIFEST)
        (build_dir / MANAGED_FILES_MANIFEST).write_text(
            "\n".join(managed_names) + "\n",
            encoding="utf-8",
        )
        validate_build(
            build_dir, {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux"),
            "aarch64" if release_arch_name() == "ARM64" else "x86_64",
        )


def _force_msi_database_codepage(db, installer_name: str, codepage: int) -> None:
    import ctypes
    import tempfile
    from ctypes import wintypes

    # Python 3.13+ uses python-msilib, including native Windows ARM64 builds.
    _msi = _windows_msi_module()

    if codepage <= 0:
        raise ValueError(f"MSI codepage must be a positive integer: {codepage}")
    if not ctypes.windll.kernel32.IsValidCodePage(codepage):
        raise ValueError(f"Windows does not recognize MSI codepage: {codepage}")

    db.Commit()
    db.Close()

    msi = ctypes.WinDLL("msi")
    msi_handle = wintypes.UINT
    msi.MsiOpenDatabaseW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.POINTER(msi_handle),
    ]
    msi.MsiOpenDatabaseW.restype = wintypes.UINT
    msi.MsiDatabaseImportW.argtypes = [
        msi_handle,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
    ]
    msi.MsiDatabaseImportW.restype = wintypes.UINT
    msi.MsiDatabaseCommit.argtypes = [msi_handle]
    msi.MsiDatabaseCommit.restype = wintypes.UINT
    msi.MsiCloseHandle.argtypes = [msi_handle]
    msi.MsiCloseHandle.restype = wintypes.UINT

    with tempfile.TemporaryDirectory() as temp_dir:
        force_codepage = Path(temp_dir) / "_ForceCodepage.idt"
        force_codepage.write_text(
            f"\r\n\r\n{codepage}\t_ForceCodepage\r\n",
            encoding="ascii",
        )

        handle = msi_handle(0)
        result = msi.MsiOpenDatabaseW(
            installer_name,
            ctypes.c_wchar_p(_msi.MSIDBOPEN_TRANSACT),
            ctypes.byref(handle),
        )
        if result != 0:
            raise RuntimeError(
                f"Failed to open MSI database for codepage update: {result}"
            )
        try:
            result = msi.MsiDatabaseImportW(
                handle.value,
                temp_dir,
                force_codepage.name,
            )
            if result != 0:
                raise RuntimeError(
                    f"Failed to import MSI codepage table: {result}"
                )
            result = msi.MsiDatabaseCommit(handle.value)
            if result != 0:
                raise RuntimeError(
                    f"Failed to commit MSI codepage update: {result}"
                )
        finally:
            msi.MsiCloseHandle(handle.value)


def _windows_installer_codepage() -> int:
    raw_codepage = os.environ.get(WINDOWS_INSTALLER_CODEPAGE_ENV)
    if not raw_codepage:
        return DEFAULT_WINDOWS_INSTALLER_CODEPAGE
    try:
        return int(raw_codepage)
    except ValueError as exc:
        raise ValueError(
            f"{WINDOWS_INSTALLER_CODEPAGE_ENV} must be an integer codepage, "
            f"got {raw_codepage!r}"
        ) from exc


def _windows_msi_module():
    if sys.version_info >= (3, 13):
        return importlib.import_module("msilib._msi")
    return importlib.import_module("_msi")


def _init_msi_database_with_codepage(original_init_database):
    def init_database_with_codepage(installer_name, *args, **kwargs):
        db = original_init_database(installer_name, *args, **kwargs)
        codepage = _windows_installer_codepage()
        _force_msi_database_codepage(
            db,
            installer_name,
            codepage,
        )

        _msi = _windows_msi_module()

        db = _msi.OpenDatabase(installer_name, _msi.MSIDBOPEN_TRANSACT)
        summary_info = db.GetSummaryInformation(20)
        summary_info.SetProperty(
            _msi.PID_CODEPAGE,
            codepage,
        )
        summary_info.Persist()
        summary_info = None
        db.Commit()
        return db

    return init_database_with_codepage


class BuildMsiAlias(bdist_msi):
    """Expose cx_Freeze's MSI builder as `python setup.py build_msi`."""

    def run(self):
        if sys.platform != "win32":
            super().run()
            return

        bdist_msi_module = importlib.import_module("cx_Freeze.command.bdist_msi")
        original_init_database = bdist_msi_module.init_database
        bdist_msi_module.init_database = _init_msi_database_with_codepage(
            original_init_database
        )
        try:
            super().run()
        finally:
            bdist_msi_module.init_database = original_init_database
        from installer.native_release import validate_msi
        validate_msi(Path(self.dist_dir) / self.output_name, _windows_msi_module())


class BuildMacWithResourceLinks(bdist_mac):
    """Keep cx_Freeze's macOS app layout compatible with app_base_dir()."""

    def run(self):
        from installer.native_release import check_mac_bundle

        check_mac_bundle(Path(self.bundle_dir))
        self.run_command("build_exe")
        check_mac_bundle(Path(self.bundle_dir))
        super().run()
        for name in NATIVE_PROGRAMS:
            source = Path(self.resources_dir) / name
            if source.is_file():
                self.execute(shutil.move, (str(source), str(Path(self.bin_dir) / name)), msg=f"placing {name} in Contents/MacOS")
        assets_source = Path(self.resources_dir) / "libpet_assets.dylib"
        if assets_source.is_file():
            self.execute(shutil.move, (str(assets_source), str(Path(self.bin_dir) / "libpet_assets.dylib")), msg="placing pet-assets in Contents/MacOS")
        self._link_root_resource_files()
        if self.codesign_identity:
            self._codesign(self.bundle_dir)
        else:
            # cx_Freeze 在加入资源符号链接之前就给 bundle 签了名，导致封印
            # 与磁盘内容不一致（codesign --verify 报 "code has no resources
            # but signature indicates they must be present"）。本机直接双击能开
            # （无 quarantine，Gatekeeper 不介入），但经 dmg 分发后即便清掉
            # quarantine，arm64 也会因签名损坏而静默秒杀（双击/右键无反应、无弹窗）。
            # 没有 Developer ID 时，在所有文件就位后补一次 ad-hoc 重签，重建一致封印。
            self._adhoc_resign()

    def _adhoc_resign(self):
        bundle = str(self.bundle_dir)
        self.execute(
            lambda: subprocess.run(
                ["codesign", "--force", "--deep", "--sign", "-", bundle],
                check=True,
            ),
            (),
            msg=f"ad-hoc re-signing {bundle}",
        )

    def _link_root_resource_files(self):
        for filename in (
            "logo.ico",
            "chat.ico",
            "band.json",
            "outfit.json",
            "revue_starlight_outfit.json",
            "revue_starlight_band.json",
        ):
            source = Path(self.resources_dir) / filename
            origin = Path(self.bin_dir) / filename
            if not source.exists() or origin.exists():
                continue
            relative_reference = os.path.relpath(source, self.bin_dir)
            self.execute(
                os.symlink,
                (relative_reference, origin, True),
                msg=f"linking {origin} -> {relative_reference}",
            )


def _find_iscc() -> str:
    """Locate Inno Setup Compiler (ISCC.exe)."""
    candidates = [
        os.environ.get("ISCC_PATH", ""),
        r"C:\Program Files (x86)\Inno Setup 7\ISCC.exe",
        r"C:\Program Files\Inno Setup 7\ISCC.exe",
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
        r"C:\Program Files (x86)\Inno Setup 5\ISCC.exe",
        r"C:\Program Files\Inno Setup 5\ISCC.exe",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    iscc = shutil.which("ISCC.exe") or shutil.which("iscc")
    if iscc:
        return iscc
    raise RuntimeError(
        "Inno Setup Compiler (ISCC.exe) not found. "
        "Install Inno Setup 6+ or set ISCC_PATH environment variable."
    )


def _inno_language_entries(iscc: str) -> str:
    entries = ['Name: "english"; MessagesFile: "compiler:Default.isl"']
    chinese_simplified = Path(iscc).resolve().parent / "Languages" / "ChineseSimplified.isl"
    if chinese_simplified.exists():
        entries.append(
            'Name: "chinesesimplified"; MessagesFile: "compiler:Languages\\ChineseSimplified.isl"'
        )
    return "\n".join(entries)


class BuildInnoAlias(Command):
    """Build Inno Setup installer via `python setup.py build_inno`."""

    description = "build Inno Setup installer"
    user_options = [
        ("iss-template=", None, "Path to .iss template file"),
    ]

    def initialize_options(self):
        self.iss_template = None

    def finalize_options(self):
        if self.iss_template is None:
            self.iss_template = str(BASE_DIR / "installer" / "bandoripet.iss.tpl")

    def run(self):
        self.run_command("build")

        template_path = Path(self.iss_template)
        if not template_path.exists():
            raise FileNotFoundError(f"IS template not found: {template_path}")

        template = template_path.read_text(encoding="utf-8")

        iscc = _find_iscc()
        app_guid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "bandoripet.rev")).upper()
        build_exe_cmd = self.get_finalized_command("build_exe")
        build_dir = Path(build_exe_cmd.build_exe).resolve()
        output_dir = BASE_DIR / "BUILD"
        output_dir.mkdir(parents=True, exist_ok=True)

        output_filename = f"BandoriPet-{APP_VERSION}-{release_platform_name().lower()}{release_arch_name().lower()}-setup"

        license_file = BASE_DIR / "LICENSE"
        icon_file = BASE_DIR / "logo.ico"

        replacements = {
            "{APP_NAME}": APP_NAME,
            "{APP_VERSION}": APP_VERSION,
            "{APP_REPO_URL}": APP_REPO_URL,
            "{APP_ID}": f"{{{{{app_guid}}}",
            "{BUILD_DIR}": str(build_dir),
            "{OUTPUT_DIR}": str(output_dir),
            "{OUTPUT_FILENAME}": output_filename,
            "{LICENSE_FILE}": str(license_file) if license_file.exists() else "",
            "{ICON_FILE}": str(icon_file) if icon_file.exists() else "",
            "{LANGUAGE_ENTRIES}": _inno_language_entries(iscc),
            "{INSTALL_ARCH}": "arm64" if release_arch_name() == "ARM64" else "x64compatible",
        }

        iss_content = template
        for placeholder, value in replacements.items():
            iss_content = iss_content.replace(placeholder, value)

        iss_path = output_dir / "BandoriPet.iss"
        iss_path.write_text(iss_content, encoding="utf-8")
        print(f"Generated Inno Setup script: {iss_path}")

        print(f"Compiling with: {iscc}")
        subprocess.run([iscc, "/Q", str(iss_path)], check=True)

        installer_path = output_dir / f"{output_filename}.exe"
        if not installer_path.is_file() or installer_path.stat().st_size <= 0:
            raise RuntimeError(
                f"Inno Setup completed without creating a valid installer: {installer_path}"
            )
        print(f"Inno Setup installer created: {installer_path}")


def include_if_exists(path: str) -> tuple[str, str] | None:
    src = BASE_DIR / path
    if not src.exists():
        return None
    return str(src), path


def include_package_subdir(package_name: str, subdir: str, dest_path: str | None = None) -> tuple[str, str] | None:
    spec = importlib.util.find_spec(package_name)
    if spec is None or spec.origin is None:
        return None
    package_subdir = Path(spec.origin).resolve().parent / subdir
    if not package_subdir.exists():
        return None
    return str(package_subdir), dest_path or f"lib/{package_name}/{subdir}"


def include_package_dir(package_name: str, dest_path: str | None = None) -> tuple[str, str] | None:
    spec = importlib.util.find_spec(package_name)
    if spec is None or spec.origin is None:
        return None
    package_dir = Path(spec.origin).resolve().parent
    if not package_dir.exists():
        return None
    return str(package_dir), dest_path or f"lib/{package_name}"


def release_platform_name() -> str:
    if sys.platform == "win32":
        return "WIN"
    if sys.platform == "darwin":
        return "MACOS"
    if sys.platform.startswith("linux"):
        return "LINUX"
    return sys.platform.upper().replace("-", "_")


def release_arch_name() -> str:
    machine = platform.machine().lower()
    if machine in {"amd64", "x86_64"}:
        return "AMD64"
    if machine in {"arm64", "aarch64"}:
        return "ARM64"
    if machine in {"x86", "i386", "i686"}:
        return "X86"
    return machine.upper().replace("-", "_")


def _mac_iconfile() -> str | None:
    if sys.platform != "darwin":
        return None
    source = BASE_DIR / "logo.ico"
    if not source.exists():
        return None

    try:
        from PIL import Image
    except ImportError:
        return None

    iconfile = BASE_DIR / "BUILD" / "BandoriPet.icns"
    if iconfile.exists() and iconfile.stat().st_mtime_ns >= source.stat().st_mtime_ns:
        return str(iconfile)

    iconfile.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as image:
        image.convert("RGBA").save(
            iconfile,
            format="ICNS",
            sizes=[(16, 16), (32, 32), (128, 128), (256, 256), (512, 512), (1024, 1024)],
        )
    return str(iconfile) if iconfile.exists() else None


include_files = [
    include_if_exists("logo.ico"),
    include_if_exists("chat.ico"),
    include_if_exists("band.json"),
    include_if_exists("outfit.json"),
    include_if_exists("revue_starlight_band.json"),
    include_if_exists("revue_starlight_outfit.json"),
    *(include_if_exists(dirname) for dirname in INNO_RESOURCE_DIRS),
    include_package_subdir("_sounddevice_data", "portaudio-binaries"),
    include_package_dir("_soundfile_data"),
]

include_files = [item for item in include_files if item is not None]

build_exe_options = {
    "build_exe": str(BASE_DIR / "BUILD" / f"BANDORI-PET-REV-RELEASE-{release_platform_name()}-{release_arch_name()}"),
    "include_files": include_files,
    "includes": [
        "bandori_audio.preview", "bandori_audio.asr_manager", "bandori_core._pet_ipc",
        "bandori_core._pet_db", "bandori_core._pet_config",
        "bandori_core._pet_scheduler", "bandori_core._pet_process", "bandori_core._pet_update",
        "bandori_core._pet_plugin", "bandori_core._pet_llm", "bandori_core._pet_mcp",
    ],
    "packages": [
        "PIL",
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtNetwork",
        "PySide6.QtWidgets",
        "certifi",
        "cryptography",
        "darkdetect",
        "numpy",
        "packaging",
        "platformdirs",
        "py7zr",
        "plugin_system",
        "psutil",
        "qrcode",
        "qfluentwidgets",
        "requests",
        "sqlite3",
        "zstandard",
    ],
    "excludes": [
        "bandori_core._pet_audio",
        "bandori_core._pet_screen",
        "OpenGL",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "tkinter",
        "lupa",
    ],
    "include_msvcr": sys.platform == "win32",
    
    "zip_include_packages": ["*"], 
    "zip_exclude_packages": ["_sounddevice_data", "_soundfile_data", "qfluentwidgets", "PIL", "bandori_core"],
}

icon = str(BASE_DIR / "logo.ico") if (BASE_DIR / "logo.ico").exists() else None

build_msi_options = {
    "dist_dir": str(BASE_DIR / "BUILD"),
    "product_name": APP_NAME,
    "product_version": APP_VERSION,
    "upgrade_code": "{A8D4D0D2-3D5F-4F1E-9B26-1BDCBFC6D4A1}",
    "install_icon": icon,
    # cx_Freeze would otherwise point its launch action at the settings
    # component, which is the first frozen executable.
    "launch_on_finish": False,
    "directories": [("ProgramMenuFolder", "TARGETDIR", ".")],
    "data": {"Shortcut": [
        ("BandoriPetStart", "ProgramMenuFolder", APP_NAME, "TARGETDIR",
         "[TARGETDIR]BandoriPet.exe", None, None, None, None, None, None, "TARGETDIR"),
    ]},
    "initial_target_dir": r"[ProgramFiles64Folder]\BandoriPet",
    "summary_data": {
        "author": "BandoriPet",
        "comments": "Bandori desktop pet",
        "keywords": "BandoriPet,Live2D,Desktop Pet",
    }
} if sys.platform == "win32" else {}

build_mac_options = {
    "bundle_name": APP_NAME,
    "iconfile": _mac_iconfile(),
    "plist_items": [
        ("CFBundleExecutable", APP_NAME),
        ("CFBundleDisplayName", APP_NAME),
        ("CFBundleName", APP_NAME),
        ("CFBundleIdentifier", "com.bandori.pet.rev"),
        ("CFBundleShortVersionString", APP_VERSION),
        ("CFBundleVersion", APP_VERSION),
        ("NSMicrophoneUsageDescription", "BandoriPet uses the microphone for voice input when you start dictation."),
        ("LSUIElement", True),
    ],
} if sys.platform == "darwin" else {}

_exec_suffix = ".exe" if sys.platform == "win32" else ""

# Both optional Python subprocesses speak over inherited stdin/stdout.
# The Rust parent uses CREATE_NO_WINDOW on Windows.
executables = [
    Executable(f"{name}.py", base=None, target_name=f"{name}{_exec_suffix}")
    for name in FROZEN_PROGRAMS
]

setup(
    name=APP_NAME,
    version=APP_VERSION,
    description="Bandori desktop pet",
    options={
        "build": {"build_base": str(BASE_DIR / "BUILD")},
        "build_exe": build_exe_options,
        "build_msi": build_msi_options,
        "bdist_msi": build_msi_options,
        "bdist_mac": build_mac_options,
    },
    executables=executables,
    cmdclass={
        "build_exe": BuildExeWithEmptyModels,
        "build_msi": BuildMsiAlias,
        "build_inno": BuildInnoAlias,
        "bdist_mac": BuildMacWithResourceLinks,
    },
)
