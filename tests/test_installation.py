"""Ownership and configuration contracts using only temporary roots and fake systemctl."""

import importlib.util
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "installer", Path(__file__).parents[1] / "scripts/installer.py"
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def test_unknown_modified_and_unapproved_files_are_preserved(tmp_path):
    target = tmp_path / "entry"
    manifest = tmp_path / "manifest.json"
    owned = installer.OwnedFiles(manifest, [target], tmp_path, "test")
    target.write_text("someone else")
    with pytest.raises(ValueError):
        owned.write(target, b"ours")
    assert target.read_text() == "someone else"
    target.unlink()
    owned.write(target, b"ours")
    owned.write(target, b"updated")
    target.write_text("user edit")
    assert not owned.remove()
    assert target.read_text() == "user edit"
    data = json.loads(manifest.read_text())
    data["files"]["/etc/passwd"] = {"sha256": "fake"}
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        installer.OwnedFiles(manifest, [target], tmp_path, "test")


def test_symlink_parent_cannot_redirect_write(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    link = tmp_path / "link"
    link.symlink_to(other, target_is_directory=True)
    owned = installer.OwnedFiles(tmp_path / "manifest", [link / "file"], tmp_path, "test")
    with pytest.raises(ValueError):
        owned.write(link / "file", b"no")
    assert not (other / "file").exists()


def test_development_configuration_without_base_and_retraction(tmp_path, monkeypatch):
    repo = tmp_path / "source with spaces $d %n"
    key = repo / ".venv/bin/key"
    key.parent.mkdir(parents=True)
    key.touch()
    source = repo / "systemd/user" / installer.UNIT
    source.parent.mkdir(parents=True)
    source.write_bytes((installer.BASE / "systemd/user" / installer.UNIT).read_bytes())
    config = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setattr(installer, "BASE", repo)
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="not-found\n"),
    )
    args = SimpleNamespace(dev_services="enable", clavis_unit=None)
    installer.dev_services(args)
    user = config / "systemd/user"
    override = user / f"{installer.UNIT}.d/80-key-cli-development.conf"
    # Verify the generated systemd artifact, not Python/QML source structure.
    assert str(key).replace("$", "$$").replace("%", "%%") in override.read_text()
    assert (user / installer.UNIT).is_file()
    custom = override.parent / "90-user.conf"
    custom.write_text("[Service]\nRestartSec=10\n")
    # Repeated development setup must upgrade a previously supplied base unit.
    source.write_bytes(source.read_bytes() + b"\n# new release\n")
    installer.dev_services(args)
    assert (user / installer.UNIT).read_bytes() == source.read_bytes()
    installer.dev_services(SimpleNamespace(dev_services="disable", clavis_unit=None))
    assert custom.exists()
    assert not override.exists()
    assert not (user / installer.UNIT).exists()


def test_existing_base_is_not_adopted(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="loaded\n"),
    )
    # Actual development venv is not a test dependency.
    repo = tmp_path / "repo"
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / ".venv/bin/key").touch()
    monkeypatch.setattr(installer, "BASE", repo)
    installer.dev_services(SimpleNamespace(dev_services="enable", clavis_unit=None))
    assert not (tmp_path / "systemd/user" / installer.UNIT).exists()


def test_keyboard_is_independent_idempotent_and_does_not_adopt_package_rule(tmp_path):
    args = SimpleNamespace(
        root=tmp_path, keyboard="enable", acknowledge_keyboard_access=False, apply=False
    )
    with pytest.raises(ValueError):
        installer.keyboard(args)
    args.acknowledge_keyboard_access = True
    rule = tmp_path / "usr/lib/udev/rules.d" / installer.RULE
    rule.parent.mkdir(parents=True)
    rule.write_bytes((installer.BASE / "packaging/udev" / installer.RULE).read_bytes())
    installer.keyboard(args)
    assert not (tmp_path / "etc/udev/rules.d" / installer.RULE).exists()
    args.keyboard = "disable"
    installer.keyboard(args)
    assert rule.exists()
    rule.unlink()
    args.keyboard = "enable"
    installer.keyboard(args)
    installer.keyboard(args)
    target = tmp_path / "etc/udev/rules.d" / installer.RULE
    assert target.exists()
    args.keyboard = "disable"
    installer.keyboard(args)
    assert not target.exists()


def test_install_build_failure_does_not_touch_old_install(tmp_path, monkeypatch, capsys):
    marker = tmp_path / "usr/local/bin/key"
    marker.parent.mkdir(parents=True)
    marker.write_text("old")
    monkeypatch.setattr(installer.sys, "argv", ["install", "--root", str(tmp_path)])
    monkeypatch.setattr(installer.os, "geteuid", lambda: 1000)

    def fail(_self, _path):
        raise OSError("venv unavailable")

    monkeypatch.setattr(installer.venv.EnvBuilder, "create", fail)
    assert installer.main() == 1
    assert marker.read_text() == "old"
    assert "installation complete" not in capsys.readouterr().out


def test_doctor_distinguishes_invocation_and_path_default(tmp_path, monkeypatch):
    from key_cli.commands import doctor

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("CLAVIS_KEY", "/selected/shell/key")
    monkeypatch.setattr(doctor.sys, "argv", ["/development/.venv/bin/key"])
    monkeypatch.setattr(doctor, "current_key_executable", lambda **kw: "/development/.venv/bin/key")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/key")
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stdout="FragmentPath=/usr/local/lib/systemd/user/clavis-clipboard.service\nDropInPaths=/user/dev.conf\nExecStart=development-key\n",
        ),
    )
    result = doctor.installation_details()
    assert result["keyPath"] == "/usr/bin/key"
    assert result["currentKey"] == result["invocation"] == "/development/.venv/bin/key"
    assert result["clavisKey"] == "/selected/shell/key"
    assert result["pythonExecutable"]
    assert result["modulePath"].endswith("key_cli")
    assert result["userUnits"]["clavis-clipboard.service"]["DropInPaths"] == "/user/dev.conf"


@pytest.mark.parametrize("legacy", [False, True])
def test_development_manifest_survives_config_move(tmp_path, legacy):
    original = tmp_path / "old-config"
    target = original / "systemd/user/example.conf"
    manifest = original / "systemd/user/manifest.json"
    owned = installer.OwnedFiles(manifest, [target], original, "development")
    owned.write(target, b"original")
    if legacy:
        manifest.write_text(json.dumps(owned.data))
    moved = tmp_path / "new-config"
    original.rename(moved)
    target = moved / target.relative_to(original)
    manifest = moved / manifest.relative_to(original)
    owned = installer.OwnedFiles(manifest, [target], moved, "development")
    owned.write(target, b"updated")
    saved = json.loads(manifest.read_text())
    assert saved["root"] == "."
    assert set(saved["files"]) == {"systemd/user/example.conf"}
    target.write_bytes(b"user edit")
    with pytest.raises(ValueError):
        owned.write(target, b"replacement")
    assert not owned.remove()
    assert target.read_bytes() == b"user edit"
    target.write_bytes(b"updated")
    assert owned.remove()
    assert not target.exists()


@pytest.mark.parametrize("name", ["../outside", "/outside"])
def test_relative_development_manifest_rejects_escape(tmp_path, name):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "mode": "development",
                "formatVersion": 2,
                "root": ".",
                "files": {name: {"sha256": "fake"}},
            }
        )
    )
    with pytest.raises(ValueError):
        installer.OwnedFiles(manifest, [tmp_path / "entry"], tmp_path, "development")


def test_development_unit_uses_home_specifier_and_escapes_literal_names(tmp_path):
    key = tmp_path / 'source with spaces $d %n "quote"' / ".venv/bin/key"
    unit = installer.unit_override(key, "clipboard watch", home=tmp_path).decode()
    assert (
        'ExecStart="%h/source with spaces $$d %%n \\"quote\\"/.venv/bin/key" clipboard watch'
        in unit
    )
    assert str(tmp_path) not in unit


def test_clipboard_enable_imports_only_live_hyprland_session(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(installer, "run", calls.append)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "Hyprland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-2")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fixture")
    instance = tmp_path / "hypr" / "fixture"
    instance.mkdir(parents=True)
    with socket.socket(socket.AF_UNIX) as display, socket.socket(socket.AF_UNIX) as control:
        display.bind(str(tmp_path / "wayland-2"))
        with pytest.raises(ValueError):
            installer.clipboard_service("enable")
        assert not any("enable" in call for call in calls)
        control.bind(str(instance / ".socket.sock"))
        installer.clipboard_service("enable")
    assert calls[-2:] == [
        [
            "systemctl",
            "--user",
            "import-environment",
            "WAYLAND_DISPLAY",
            "HYPRLAND_INSTANCE_SIGNATURE",
            "XDG_CURRENT_DESKTOP",
        ],
        ["systemctl", "--user", "enable", "--now", installer.UNIT],
    ]
    installer.clipboard_service("disable")
    assert calls[-1] == ["systemctl", "--user", "disable", "--now", installer.UNIT]


def test_clipboard_enable_preserves_niri_precondition(monkeypatch):
    calls = []
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "niri")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "stale")
    monkeypatch.setattr(installer, "run", calls.append)
    installer.clipboard_service("enable")
    assert calls[-2:] == [
        ["systemctl", "--user", "is-active", "niri.service"],
        ["systemctl", "--user", "enable", "--now", installer.UNIT],
    ]
