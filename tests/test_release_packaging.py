import hashlib
import struct
import zipfile
from types import SimpleNamespace

import pytest

from installer import package_release as release
from installer.native_release import qt_runtime_wheel


@pytest.mark.parametrize("providers", [
    ["PySide6_Addons", "PySide6", "PySide6_Essentials"],
    ["PySide6_Essentials", "PySide6_Addons", "PySide6"],
    ["PySide6_Essentials"],
])
def test_cx_freeze_qt_wheel_selection_is_order_independent_and_scoped(providers):
    mapping = {"PySide6": providers, "another": ["foo", "bar"]}
    finder = SimpleNamespace(packages_distributions=lambda: mapping)
    original = finder.packages_distributions
    with pytest.raises(RuntimeError, match="freeze error"), qt_runtime_wheel(finder):
        result = finder.packages_distributions()
        assert result["PySide6"] == (["PySide6"] if "PySide6" in providers else providers)
        assert result["another"] == mapping["another"]
        assert mapping["PySide6"] is providers
        raise RuntimeError("freeze error")
    assert finder.packages_distributions is original


@pytest.mark.parametrize("name", ["plugins/designer/qwebengineview.dll", "Qt6Designer.dll", "Qt6WebEngineCore.dll"])
def test_windows_packages_exclude_qt_development_plugins(tmp_path, name):
    build = frozen_windows_tree(tmp_path)
    unwanted = build / "lib/PySide6" / name
    unwanted.parent.mkdir(parents=True, exist_ok=True)
    unwanted.write_bytes(b"developer dependency")
    with pytest.raises(ValueError, match="Unexpected Qt development dependency"):
        release.validate_build(build, "windows", "x86_64")


def frozen_windows_tree(tmp_path, machine=0x8664, arch="AMD64"):
    build = tmp_path / "BUILD" / f"BANDORI-PET-REV-RELEASE-WIN-{arch}"
    build.mkdir(parents=True)
    for name in release.RESOURCES:
        if name == "pixels":
            (build / name).mkdir()
            for asset in ("frames.json", "arisa.webp", "rana.webp"):
                (build / name / asset).write_bytes(b"sprite")
        else:
            (build / name).write_text("resource", encoding="utf-8")
    (build / "models").mkdir()
    (build / "lib").mkdir()
    (build / "lib" / "library.zip").write_bytes(b"frozen python")
    (build / "pet_assets.dll").write_bytes(b"archive library")
    header = bytearray(160)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 64)
    struct.pack_into("<4sH", header, 64, b"PE\0\0", machine)
    struct.pack_into("<H", header, 64 + 24 + 68, 2)  # IMAGE_SUBSYSTEM_WINDOWS_GUI
    for name in release.EXECUTABLES:
        struct.pack_into("<H", header, 64 + 24 + 68, 3 if name in ("settings_process", "plugin_worker") else 2)
        (build / f"{name}.exe").write_bytes(header)
    (build / "lib" / "bandori_core").mkdir()
    (build / "lib" / "bandori_core" / "_pet_ipc.pyd").write_bytes(header)
    (build / "lib" / "bandori_core" / "_pet_db.pyd").write_bytes(header)
    arm = machine == 0xAA64
    sndfile = "libsndfile_arm64.dll" if arm else "libsndfile_x64.dll"
    portaudio = "libportaudioarm64.dll" if arm else "libportaudio64bit.dll"
    for path in (build / "lib/_soundfile_data" / sndfile,
                 build / "lib/_sounddevice_data/portaudio-binaries" / portaudio):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(header)
    (build / "lib" / "bandori_core" / "_pet_config.pyd").write_bytes(header)
    for service in ("scheduler", "process", "update", "plugin", "llm", "mcp"):
        (build / "lib" / "bandori_core" / f"_pet_{service}.pyd").write_bytes(header)
    return build


@pytest.mark.parametrize("asset", ["frames.json", "arisa.webp", "rana.webp"])
def test_frozen_build_requires_pixel_assets(tmp_path, asset):
    build = frozen_windows_tree(tmp_path)
    (build / "pixels" / asset).write_bytes(b"")
    with pytest.raises(ValueError, match="Missing pixel pet asset"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("tag", ["3.2.1", "v3.2.1"])
def test_release_version_accepts_existing_tag_convention(tag):
    assert release.validate_version("3.2.1", tag) == "3.2.1"


@pytest.mark.parametrize("version,tag", [
    ("3.2.1", "v3.2.0"), ("3.2.1\nextra", None),
    ("256.0.0", None), ("3.256.0", None), ("3.2.65536", None),
])
def test_invalid_version_or_mismatched_release_fails(version, tag):
    with pytest.raises(ValueError):
        release.validate_version(version, tag)


@pytest.mark.parametrize("arch,machine,pe_machine,msi_arch,inno_arch,suffix", [
    ("x86_64", "AMD64", 0x8664, "win64", "winamd64", "win-x86_64"),
    ("aarch64", "ARM64", 0xAA64, "win-arm64", "winarm64", "win-arm64"),
])
def test_windows_zip_unpacks_at_executable_root_and_preserves_resources(
    tmp_path, monkeypatch, arch, machine, pe_machine, msi_arch, inno_arch, suffix,
):
    build = frozen_windows_tree(tmp_path, machine=pe_machine, arch=machine)
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release.platform, "machine", lambda: machine)
    version = release.APP_VERSION
    (tmp_path / "BUILD" / f"BandoriPet-{version}-{msi_arch}.msi").write_bytes(b"msi")
    (tmp_path / "BUILD" / f"BandoriPet-{version}-{inno_arch}-setup.exe").write_bytes(b"inno")
    output = tmp_path / "installers"
    release.package_windows(arch, output)
    assert (output / f"BandoriPet-{version}-{suffix}.msi").read_bytes() == b"msi"
    assert (output / f"BandoriPet-{version}-{suffix}-setup.exe").read_bytes() == b"inno"
    with zipfile.ZipFile(output / f"BandoriPet-{version}-{suffix}.zip") as archive:
        assert archive.read("BandoriPet.exe") == (build / "BandoriPet.exe").read_bytes()
        assert archive.read("bandori-radial.exe") == (build / "bandori-radial.exe").read_bytes()
        assert archive.read("bandori-wasm-worker.exe") == (build / "bandori-wasm-worker.exe").read_bytes()
        assert "radial_menu_process.exe" not in archive.namelist()
        assert archive.read("lib/library.zip") == b"frozen python"
        assert not any("_pet_audio" in name for name in archive.namelist())
        assert any(name.startswith("lib/_soundfile_data/libsndfile") for name in archive.namelist())
        assert any(name.startswith("lib/_sounddevice_data/portaudio-binaries/libportaudio")
                   for name in archive.namelist())
        assert not any("_pet_screen" in name for name in archive.namelist())
        mcp = "lib/bandori_core/_pet_mcp.pyd"
        assert archive.read(mcp) == (build / mcp).read_bytes()
        assert "models/" in archive.namelist()
        assert ".bandoripet-managed-files" in archive.namelist()
        assert all(name not in archive.namelist() for name in release.USER_DATA)


def test_packaging_requires_a_gui_menu_of_the_correct_architecture(tmp_path):
    build = frozen_windows_tree(tmp_path)
    menu = build / "bandori-radial.exe"
    header = bytearray(menu.read_bytes())
    struct.pack_into("<H", header, 68, 0xAA64)
    menu.write_bytes(header)
    with pytest.raises(ValueError, match="architecture.*bandori-radial"):
        release.validate_build(build, "windows", "x86_64")
    struct.pack_into("<H", header, 68, 0x8664)
    struct.pack_into("<H", header, 64 + 24 + 68, 3)  # IMAGE_SUBSYSTEM_WINDOWS_CUI
    menu.write_bytes(header)
    with pytest.raises(ValueError, match="Windows GUI.*bandori-radial"):
        release.validate_build(build, "windows", "x86_64")
    menu.unlink()
    with pytest.raises(FileNotFoundError, match="bandori-radial"):
        release.validate_build(build, "windows", "x86_64")


def test_packaging_rejects_leftover_qt_menu(tmp_path):
    build = frozen_windows_tree(tmp_path)
    (build / "radial_menu_process.exe").touch()
    with pytest.raises(ValueError, match="Retired Qt menu"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("name", [
    ".runtime/asr/sensevoice-small/tokens.txt", ".runtime/asr-server/server.py",
    "lib/model.safetensors", "lib/model.fp16.safetensors.part",
])
def test_packaging_rejects_downloaded_asr_payload(tmp_path, name):
    build = frozen_windows_tree(tmp_path)
    path = build / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"private")
    with pytest.raises(ValueError, match="ASR"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("name", release.USER_DATA)
def test_packaging_rejects_private_user_data(tmp_path, name):
    build = frozen_windows_tree(tmp_path)
    (build / name).touch()
    with pytest.raises(ValueError, match="User data"):
        release.validate_build(build, "windows", "x86_64")


def test_packaging_rejects_wrong_architecture_and_bundled_models(tmp_path):
    build = frozen_windows_tree(tmp_path, machine=0xAA64)
    with pytest.raises(ValueError, match="architecture"):
        release.validate_build(build, "windows", "x86_64")
    release.validate_build(build, "windows", "aarch64")
    (build / "models" / "private.model").write_bytes(b"model")
    with pytest.raises(ValueError, match="models directory must be empty"):
        release.validate_build(build, "windows", "aarch64")


def test_packaging_rejects_retired_renderer_but_keeps_plugin_runtime(tmp_path):
    build = frozen_windows_tree(tmp_path)
    assert (build / "bandori-lua-worker.exe").is_file()
    assert (build / "bandori-wasm-worker.exe").is_file()
    release.validate_build(build, "windows", "x86_64")
    (build / "custom_hit_area_state.ljbc").write_bytes(b"obsolete renderer")
    with pytest.raises(ValueError, match="Retired renderer"):
        release.validate_build(build, "windows", "x86_64")


def test_packaging_requires_native_archive_library(tmp_path):
    build = frozen_windows_tree(tmp_path)
    (build / "pet_assets.dll").unlink()
    with pytest.raises(ValueError, match="pet-assets library"):
        release.validate_build(build, "windows", "x86_64")


def test_packaging_requires_matching_rust_ipc_extension(tmp_path):
    build = frozen_windows_tree(tmp_path)
    extension = build / "lib" / "bandori_core" / "_pet_ipc.pyd"
    with pytest.raises(ValueError, match="IPC extension architecture"):
        release.validate_ipc_extension(build, "windows", "aarch64")
    extension.unlink()
    with pytest.raises(ValueError, match="Rust IPC extension"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("wrapper", ["..", ".", "/absolute", "a/../b", r"outside\folder", "E:temp"])
def test_portable_wrapper_is_one_plain_directory(tmp_path, wrapper):
    source = tmp_path / "app"
    source.mkdir()
    destination = tmp_path / "portable.zip"
    with pytest.raises(ValueError, match="single directory name"):
        release.portable_zip(source, destination, wrapper=wrapper)
    assert not destination.exists()


def test_interrupted_zip_preserves_previous_release_and_cleans_private_files(tmp_path, monkeypatch):
    source = tmp_path / "应用 目录"
    source.mkdir()
    (source / "payload").write_bytes(b"content")
    destination = tmp_path / "portable.zip"
    destination.write_bytes(b"previous")

    def fail(archive, path, arcname):
        archive.writestr(arcname, b"incomplete")
        raise OSError("interrupted")

    monkeypatch.setattr(zipfile.ZipFile, "write", fail)
    with pytest.raises(OSError, match="interrupted"):
        release.portable_zip(source, destination, wrapper="便携 包")
    assert destination.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {source, destination}


def test_missing_or_interrupted_inno_copy_preserves_all_prior_formats(tmp_path, monkeypatch):
    frozen_windows_tree(tmp_path)
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release.platform, "machine", lambda: "AMD64")
    output = tmp_path / "发布 文件"
    output.mkdir()
    names = release.installer_names("windows", "x86_64")
    for name in names:
        (output / name).write_bytes(b"previous")
    (tmp_path / "BUILD" / f"BandoriPet-{release.APP_VERSION}-win64.msi").write_bytes(b"msi")
    with pytest.raises(ValueError, match="Missing or empty installer"):
        release.package_windows("x86_64", output)
    (tmp_path / "BUILD" / f"BandoriPet-{release.APP_VERSION}-winamd64-setup.exe").write_bytes(b"inno")
    copy = release.shutil.copy2

    def fail(src, dst):
        if src.suffix == ".exe":
            raise OSError("copy failed")
        return copy(src, dst)

    monkeypatch.setattr(release.shutil, "copy2", fail)
    with pytest.raises(OSError, match="copy failed"):
        release.package_windows("x86_64", output)
    assert sorted(p.name for p in output.iterdir()) == sorted(names)
    assert all((output / name).read_bytes() == b"previous" for name in names)


def test_checksums_cover_installer_bytes_and_require_every_format(tmp_path):
    names = ["application.zip", "application.msi", "application-setup.exe"]
    for name in names:
        (tmp_path / name).write_bytes(name.encode("ascii"))
    release.write_checksums(tmp_path, names, "SHA256SUMS.txt")
    for line in (tmp_path / "SHA256SUMS.txt").read_text().splitlines():
        digest, name = line.split("  ")
        assert digest == hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
    (tmp_path / names[-1]).unlink()
    with pytest.raises(ValueError, match="Missing or empty installer"):
        release.write_checksums(tmp_path, names, "SHA256SUMS.txt")
    (tmp_path / names[-1]).touch()
    with pytest.raises(ValueError, match="Missing or empty installer"):
        release.write_checksums(tmp_path, names, "SHA256SUMS.txt")


def test_packaging_requires_matching_rust_database(tmp_path):
    build = frozen_windows_tree(tmp_path)
    with pytest.raises(ValueError, match="database extension architecture"):
        release.validate_db_extension(build, "windows", "aarch64")
    (build / "lib" / "bandori_core" / "_pet_db.pyd").unlink()
    with pytest.raises(ValueError, match="Rust database extension"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("relative", ["lib/_soundfile_data/libsndfile_x64.dll",
                                      "lib/_sounddevice_data/portaudio-binaries/libportaudio64bit.dll"])
def test_packaging_requires_matching_rust_tts_audio(tmp_path, relative):
    build = frozen_windows_tree(tmp_path)
    dll = build / relative
    dll.write_bytes(binary_header("windows", "aarch64"))
    with pytest.raises(ValueError, match="Wrong chat audio DLL architecture"):
        release.validate_build(build, "windows", "x86_64")
    dll.unlink()
    with pytest.raises(ValueError, match="Missing bundled chat audio DLL"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("name", ["audio", "screen"])
def test_packaging_rejects_development_bindings(tmp_path, name):
    build = frozen_windows_tree(tmp_path)
    (build / f"lib/bandori_core/_pet_{name}.pyd").write_bytes(binary_header("windows", "x86_64"))
    with pytest.raises(ValueError, match=f"Developer-only {name} binding"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("service", ["scheduler", "process", "update", "plugin", "llm", "mcp"])
def test_packaging_requires_service_extension(tmp_path, service):
    build = frozen_windows_tree(tmp_path)
    extension = build / "lib" / "bandori_core" / f"_pet_{service}.pyd"
    extension.write_bytes(binary_header("windows", "aarch64"))
    with pytest.raises(ValueError, match=f"{service} extension architecture"):
        release.validate_build(build, "windows", "x86_64")
    extension.unlink()
    with pytest.raises(ValueError, match=f"Rust {service} extension"):
        release.validate_build(build, "windows", "x86_64")


def test_packaging_requires_matching_rust_config(tmp_path):
    build = frozen_windows_tree(tmp_path)
    with pytest.raises(ValueError, match="config extension architecture"):
        release.validate_config_extension(build, "windows", "aarch64")
    (build / "lib" / "bandori_core" / "_pet_config.pyd").unlink()
    with pytest.raises(ValueError, match="Rust config extension"):
        release.validate_build(build, "windows", "x86_64")


def binary_header(target, arch):
    header = bytearray(70)
    if target == "windows":
        header[:2] = b"MZ"
        struct.pack_into("<I", header, 60, 64)
        struct.pack_into("<4sH", header, 64, b"PE\0\0", 0x8664 if arch == "x86_64" else 0xAA64)
    elif target == "linux":
        header[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", header, 18, 62 if arch == "x86_64" else 183)
    else:
        header[:4] = b"\xcf\xfa\xed\xfe"
        struct.pack_into("<I", header, 4, 0x01000007 if arch == "x86_64" else 0x0100000C)
    return header


@pytest.mark.parametrize("target,arch", [
    ("windows", "x86_64"), ("windows", "aarch64"),
    ("linux", "x86_64"), ("linux", "aarch64"),
    ("macos", "x86_64"), ("macos", "aarch64"),
])
def test_database_extension_header_validation_for_all_release_targets(tmp_path, target, arch):
    header = binary_header(target, arch)
    suffix = ".pyd" if target == "windows" else ".abi3.so"
    path = tmp_path / ("_pet_db" + suffix)
    path.write_bytes(header)
    assert release.validate_db_extension(tmp_path, target, arch) == path
    with pytest.raises(ValueError, match="architecture"):
        release.validate_db_extension(tmp_path, target, "aarch64" if arch == "x86_64" else "x86_64")


@pytest.mark.parametrize("target", ["linux", "macos"])
@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_unix_packaging_requires_matching_native_binaries(tmp_path, target, arch):
    build = frozen_windows_tree(tmp_path)
    header = binary_header(target, arch)
    (build / "pet_assets.dll").rename(build / release.ASSET_LIBRARIES[target])
    for path in build.rglob("*.pyd"):
        path.rename(path.with_suffix(".abi3.so")).write_bytes(header)
    for path in build.glob("*.exe"):
        program = path.rename(path.with_suffix(""))
        program.write_bytes(header)
        program.chmod(0o755)
    if target == "linux":
        with pytest.raises(ValueError, match="Missing Wayland companion"):
            release.validate_build(build, target, arch)
        for name in release.WAYLAND_RESOURCES:
            path = build / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((release.ROOT / name).read_bytes())
    release.validate_build(build, target, arch)
    if target == "linux":
        portable = tmp_path / "portable.zip"
        release.portable_zip(build, portable, wrapper="Bandori 测试")
        with zipfile.ZipFile(portable) as archive:
            assert "Bandori 测试/models/" in archive.namelist()
            assert "Bandori 测试/.bandoripet-managed-files" in archive.namelist()
            for name in release.EXECUTABLES:
                assert archive.read("Bandori 测试/" + name) == header
    other = "aarch64" if arch == "x86_64" else "x86_64"
    screen = build / "lib" / "bandori_core" / "_pet_screen.abi3.so"
    for platform in (arch, other):
        screen.write_bytes(binary_header(target, platform))
        with pytest.raises(ValueError, match="Developer-only screen binding"):
            release.validate_build(build, target, arch)
    screen.unlink()
    mcp = build / "lib" / "bandori_core" / "_pet_mcp.abi3.so"
    mcp.write_bytes(binary_header(target, other))
    with pytest.raises(ValueError, match="mcp extension architecture"):
        release.validate_build(build, target, arch)
    mcp.write_bytes(header)
    for name in ("bandori-radial", "bandori-wasm-worker"):
        (build / name).write_bytes(binary_header(target, other))
        with pytest.raises(ValueError, match=f"architecture.*{name}"):
            release.validate_build(build, target, arch)
        (build / name).write_bytes(header)


@pytest.mark.parametrize("target,wrong,expected", [
    ("BandoriPet", 3, "Windows GUI"), ("settings_process", 2, "inherited IPC"), ("plugin_worker", 2, "inherited IPC"),
])
def test_windows_subsystem_preserves_gui_host_and_console_pipes(tmp_path, target, wrong, expected):
    build = frozen_windows_tree(tmp_path)
    path = build / f"{target}.exe"
    header = bytearray(path.read_bytes())
    struct.pack_into("<H", header, 64 + 24 + 68, wrong)
    path.write_bytes(header)
    with pytest.raises(ValueError, match=expected):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("name", ["pet_process.exe", "lib/lupa"])
def test_no_retired_python_desktop_runtime(tmp_path, name):
    build = frozen_windows_tree(tmp_path)
    (build / name).touch()
    with pytest.raises(ValueError, match="Retired Python runtime"):
        release.validate_build(build, "windows", "x86_64")


@pytest.mark.parametrize("name", ["BandoriPet", "bandori-lua-worker", "bandori-mcp-server", "filesystem-mcp-server"])
def test_native_host_and_workers_are_required(tmp_path, name):
    build = frozen_windows_tree(tmp_path)
    (build / f"{name}.exe").unlink()
    with pytest.raises(FileNotFoundError, match=name):
        release.validate_build(build, "windows", "x86_64")
