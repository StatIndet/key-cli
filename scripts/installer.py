#!/usr/bin/env python3
"""Explicit source deployment and optional configuration; no daemon or package manager."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
import venv

BASE = Path(__file__).resolve().parent.parent
RULE = "71-clavis-keyboard-leds.rules"
UNIT = "clavis-clipboard.service"


def run(argv):
    subprocess.run([str(x) for x in argv], check=True)


def fingerprint(path):
    if path.is_symlink():
        return {"link": os.readlink(path)}
    if path.is_file():
        return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return None


def safe_path(path):
    for parent in (path.parent, *path.parents):
        if parent.is_symlink():
            raise ValueError(f"Symlink parent is not allowed: {parent}")
    if path.exists() and path.is_dir():
        raise ValueError(f"Expected a file: {path}")


def atomic(path, data, mode=0o644):
    safe_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".key-cli-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class OwnedFiles:
    def __init__(self, manifest, allowed, root, mode):
        if root == Path("/") and os.geteuid() == 0:
            for parent in (manifest, *manifest.parents):
                if parent.exists():
                    info = parent.stat()
                    if parent.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
                        raise ValueError(
                            f"Untrusted installation metadata directory/file: {parent}"
                        )
        self.path, self.allowed, self.root, self.mode = manifest, set(allowed), root, mode
        safe_path(manifest)
        if manifest.is_symlink():
            raise ValueError(f"Manifest must not be a symlink: {manifest}")
        self.data = {"mode": mode, "root": str(root), "files": {}}
        if manifest.exists():
            self.data = json.loads(manifest.read_text())
            if mode == "development" and self.data.get("mode") == mode:
                # Only development configuration moves with a user's config root.
                # Decode legacy absolute names before applying the same allowlist
                # and fingerprint checks as a normal update.
                stored_root = Path(self.data["root"])
                relative = self.data.get("formatVersion") == 2
                if relative and stored_root != Path("."):
                    raise ValueError("Invalid development manifest root")
                if not relative and not stored_root.is_absolute():
                    raise ValueError("Invalid legacy development manifest root")
                files = {}
                for name, fingerprint_value in self.data["files"].items():
                    part = Path(name) if relative else Path(name).relative_to(stored_root)
                    if part.is_absolute() or ".." in part.parts:
                        raise ValueError("Invalid development manifest path")
                    files[str(root / part)] = fingerprint_value
                self.data = {**self.data, "root": str(root), "files": files}
            if self.data.get("mode") != mode or self.data.get("root") != str(root):
                raise ValueError("Installation manifest root/mode mismatch")
            if not set(self.data["files"]) <= {str(p) for p in self.allowed}:
                raise ValueError("Manifest contains unapproved paths")

    def check(self, path):
        if path not in self.allowed:
            raise ValueError(f"Unapproved path: {path}")
        safe_path(path)
        actual = fingerprint(path)
        old = self.data["files"].get(str(path))
        if (path.exists() or path.is_symlink()) and (not old or actual != old):
            raise ValueError(f"Unknown or modified file; preserved: {path}")

    def save(self):
        data = self.data
        if self.mode == "development":
            data = {
                **data,
                "formatVersion": 2,
                "root": ".",
                "files": {
                    str(Path(name).relative_to(self.root)): value
                    for name, value in data["files"].items()
                },
            }
        atomic(self.path, (json.dumps(data, indent=2) + "\n").encode())

    def write(self, path, data=None, link=None, mode=0o644):
        self.check(path)
        if link is None:
            atomic(path, data, mode)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink(missing_ok=True)
            path.symlink_to(link)
        self.data["files"][str(path)] = fingerprint(path)
        self.save()

    def remove(self):
        # Keep the saved uninstaller usable if any resource needs manual review.
        valid = True
        for name in self.data["files"]:
            try:
                self.check(Path(name))
            except ValueError as exc:
                print(exc, file=sys.stderr)
                valid = False
        if not valid:
            return False
        for name in list(self.data["files"]):
            Path(name).unlink(missing_ok=True)
            del self.data["files"][name]
            self.save()
        self.path.unlink(missing_ok=True)
        return True


def layout(root):
    prefix = root / "usr/local"
    share = prefix / "share/key-cli"
    resources = {
        prefix / "lib/systemd/user" / UNIT: BASE / "systemd/user" / UNIT,
        prefix / "share/fish/vendor_completions.d/key.fish": BASE / "completions/key.fish",
        share / "installer.py": Path(__file__).resolve(),
        share / "systemd/user" / UNIT: BASE / "systemd/user" / UNIT,
        share / "packaging/udev" / RULE: BASE / "packaging/udev" / RULE,
        share / "completions/key.fish": BASE / "completions/key.fish",
        prefix / "bin/key-sysmon": BASE / "native/build/bin/key-sysmon",
        prefix / "libexec/key-cli/key-cpu-power": BASE / "native/build/bin/key-cpu-power",
    }
    # Installed copy is standalone; its resources live alongside it.
    if (Path(__file__).parent / "systemd").exists():
        resources = {
            p: Path(__file__).parent / s.relative_to(BASE) if s != Path(__file__).resolve() else s
            for p, s in resources.items()
        }
    return prefix, share, resources


def unit_override(key, arguments, *, home=None):
    # systemd command quoting (not shell quoting): escape specifiers and env expansion.
    prefix = ""
    if home is not None and Path(key).is_relative_to(home):
        key = Path(key).relative_to(home)
        prefix = "%h/"
    value = str(key).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    if any(c in value for c in "\n\r\0"):
        raise ValueError("Invalid unit executable path")
    return f'[Service]\nExecStart=\nExecStart="{prefix}{value}" {arguments}\n'.encode()


def dev_services(args):
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config.is_absolute():
        raise ValueError("XDG_CONFIG_HOME must be absolute")
    user = config / "systemd/user"
    paths = [
        user / UNIT,
        user / f"{UNIT}.d/80-key-cli-development.conf",
        user / "clavis-shell.service.d/80-key-cli-development.conf",
    ]
    owned = OwnedFiles(user / "key-cli-development.json", paths, config, "development")
    if args.dev_services == "disable":
        if not owned.remove():
            raise ValueError("Modified development configuration was preserved")
    else:
        key = BASE / ".venv/bin/key"
        if not key.is_file():
            raise ValueError("Create .venv and pip install -e '.[dev]' first")
        # Refresh only our own unchanged development copy. External units stay intact.
        probe = subprocess.run(
            ["systemctl", "--user", "show", UNIT, "--property=LoadState", "--value"],
            capture_output=True,
            text=True,
            check=False,
        )
        base_exists = probe.returncode == 0 and probe.stdout.strip() == "loaded"
        if str(paths[0]) in owned.data["files"] or (not base_exists and not paths[0].exists()):
            owned.write(paths[0], (BASE / "systemd/user" / UNIT).read_bytes())
        owned.write(paths[1], unit_override(key, "clipboard watch", home=Path.home()))
        if args.clavis_unit:
            source = Path(args.clavis_unit).resolve()
            if source.name != "clavis-shell.service" or not source.is_file():
                raise ValueError("--clavis-unit must name Clavis's existing clavis-shell.service")
            # Keep ownership of Shell's base unit in the Clavis repository.
            print(
                f"If the base unit is not installed, run: systemctl --user link {shlex.quote(str(source))}"
            )
            owned.write(
                paths[2], unit_override(key, "shell --foreground --no-duplicate", home=Path.home())
            )
    print(
        "Configuration saved. Run systemctl --user daemon-reload; restart only the services you intend to switch."
    )
    escaped = str(BASE / ".venv/bin").replace("\\", "\\\\").replace("'", "\\'")
    print(f"Optional fish PATH: fish_add_path --universal --move '{escaped}'")


def keyboard(args):
    prefix, share, resources = layout(args.root)
    target = args.root / "etc/udev/rules.d" / RULE
    owned = OwnedFiles(share / "keyboard-manifest.json", [target], args.root, "keyboard")
    if args.keyboard == "disable":
        if not owned.remove():
            raise ValueError("Modified rule preserved")
        print(
            "Persistent installer rule removed. Existing ACLs and open fds are NOT revoked. Check other rules/input group; reconnect devices and log in again (or reboot), then verify ACLs and key keyboard status."
        )
        return
    if not args.acknowledge_keyboard_access:
        raise ValueError(
            "Keyboard authorization grants whole event-device access, including raw keys, to the active user, not LED-only or Clavis-only. Repeat with --acknowledge-keyboard-access to opt in."
        )
    source = resources[share / "packaging/udev" / RULE].read_bytes()
    # Never adopt someone else's rule. Respect /etc masking and package-provided rules.
    if str(target) not in owned.data["files"]:
        for directory in ("etc", "run", "usr/local/lib", "usr/lib"):
            path = args.root / directory / "udev/rules.d" / RULE
            if path.exists() or path.is_symlink():
                if not path.is_symlink() and path.read_bytes() == source:
                    print(f"Existing equivalent rule retained, not owned: {path}")
                    return
                raise ValueError(f"Existing rule requires manual review: {path}")
    changed = fingerprint(target) != {"sha256": hashlib.sha256(source).hexdigest()}
    owned.write(target, source)
    if changed and args.apply:
        if args.root != Path("/"):
            raise ValueError("--apply cannot target a test root")
        run(["udevadm", "control", "--reload-rules"])
        run(["udevadm", "trigger", "--action=change", "--subsystem-match=input"])
        run(["udevadm", "settle"])
    elif changed:
        print(
            "Rule saved; reconnect/relogin or explicitly reload/trigger udev to apply. No device changes were made."
        )


def deploy(args):
    prefix, share, resources = layout(args.root)
    entry = prefix / "bin/key"
    uninstaller = share / "uninstall.sh"
    environment = prefix / "lib/key-cli/venv"
    owned = OwnedFiles(
        share / "install-manifest.json", [*resources, entry, uninstaller], args.root, "source"
    )
    if args.root == Path("/"):
        for path in (share, environment.parent, entry.parent):
            for parent in (path, *path.parents):
                if parent.exists():
                    info = parent.stat()
                    if parent.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
                        raise ValueError(f"Untrusted installation directory: {parent}")
        if owned.path.exists() and (
            owned.path.stat().st_uid != 0 or owned.path.stat().st_mode & 0o022
        ):
            raise ValueError("Untrusted installation manifest")
    if args.uninstall:
        # Validate the program directory independently of manifest-supplied paths.
        if owned.data.get("venv") != str(environment):
            raise ValueError("No owned source installation at this root")
        safe_path(environment / "ownership-check")
        if not owned.remove():
            raise ValueError("Modified resources preserved; installation retained for review")
        if environment.exists():
            shutil.rmtree(environment)
        print(
            "Source installation removed; user data and optional keyboard authorization retained."
        )
        return
    for path in [*resources, entry, uninstaller]:
        owned.check(path)
    safe_path(environment / "ownership-check")
    if environment.exists() and owned.data.get("venv") != str(environment):
        raise ValueError(f"Unknown environment preserved: {environment}")
    if not args.wheelhouse:
        raise ValueError("Missing prepared wheels")
    # Build only as caller; deployment uses wheels without network or build hooks.
    wheels = sorted(Path(args.wheelhouse).glob("*.whl"))
    if not wheels:
        raise ValueError("No prepared wheels")
    native_targets = {
        prefix / "bin/key-sysmon": "key-sysmon",
        prefix / "libexec/key-cli/key-cpu-power": "key-cpu-power",
    }
    if not args.native_dir:
        raise ValueError("Missing prepared native binaries")
    native_dir = Path(args.native_dir)
    contents = {
        target: (native_dir / name).read_bytes()
        if (name := native_targets.get(target))
        else source.read_bytes()
        for target, source in resources.items()
    }
    print("Deploying prepared wheels into final environment...", flush=True)
    if environment.exists():
        shutil.rmtree(environment)
    owned.data["venv"] = str(environment)
    owned.save()
    venv.EnvBuilder(with_pip=True).create(environment)
    run(
        [
            environment / "bin/python",
            "-m",
            "pip",
            "--isolated",
            "install",
            "--no-index",
            "--no-deps",
            "--force-reinstall",
            *wheels,
        ]
    )
    version = subprocess.check_output(
        [
            environment / "bin/python",
            "-c",
            'from importlib.metadata import version; print(version("key-cli"))',
        ],
        text=True,
    ).strip()
    owned.data["version"] = version
    for target, data in contents.items():
        if target == prefix / "lib/systemd/user" / UNIT:
            data = data.replace(
                b"ExecStart=key clipboard watch",
                unit_override(entry, "clipboard watch").split(b"ExecStart=\n", 1)[1].strip(),
            )
        owned.write(target, data, mode=0o755 if target in native_targets else 0o644)
    owned.write(entry, link=str(environment / "bin/key"))
    owned.write(
        uninstaller, b'#!/bin/sh\nexec python3 "$(dirname -- "$0")/installer.py" --uninstall "$@"\n'
    )
    os.chmod(uninstaller, 0o755)
    print(
        "Source installation complete. No services started or permissions changed. Check development PATH and unit overrides before switching versions."
    )


def clipboard_service(action):
    systemctl = ["systemctl", "--user"]
    run([*systemctl, "daemon-reload"])
    if action == "disable":
        run([*systemctl, "disable", "--now", UNIT])
        return

    # The source installer also runs without the key-cli Python package.
    # Import only the selected compositor's environment, never the entire shell.
    signature = os.getenv("HYPRLAND_INSTANCE_SIGNATURE")
    desktop = os.getenv("XDG_CURRENT_DESKTOP", "").lower().split(":")
    if "hyprland" in desktop or (signature and "niri" not in desktop):
        runtime = os.getenv("XDG_RUNTIME_DIR")
        display = os.getenv("WAYLAND_DISPLAY")
        if not (
            runtime
            and display
            and signature
            and Path(signature).name == signature
            and (Path(runtime) / display).is_socket()
            and (Path(runtime) / "hypr" / signature / ".socket.sock").is_socket()
        ):
            raise ValueError("No active Hyprland session for clipboard capture")
        names = ["WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"]
        if os.getenv("XDG_CURRENT_DESKTOP"):
            names.append("XDG_CURRENT_DESKTOP")
        run([*systemctl, "import-environment", *names])
    else:
        run([*systemctl, "is-active", "niri.service"])
    run([*systemctl, "enable", "--now", UNIT])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--uninstall", action="store_true")
    action.add_argument("--dev-services", choices=["enable", "disable"])
    action.add_argument("--keyboard", choices=["enable", "disable"])
    action.add_argument("--clipboard", choices=["enable", "disable"])
    parser.add_argument(
        "--clavis-unit", help="Clavis-owned base unit for optional development override"
    )
    parser.add_argument("--acknowledge-keyboard-access", action="store_true")
    parser.add_argument(
        "--apply", action="store_true", help="Apply a newly added/changed keyboard rule now"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("/"),
        help="Test installation root; never apply services/udev here",
    )
    parser.add_argument("--deploy", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--wheelhouse", help=argparse.SUPPRESS)
    parser.add_argument("--native-dir", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.keyboard == "enable" and not args.acknowledge_keyboard_access:
            raise ValueError(
                "Whole keyboard event-device access includes raw keys and is not LED-only or Clavis-only. Opt in with --acknowledge-keyboard-access."
            )
        if args.apply and (args.keyboard != "enable" or args.root != Path("/")):
            raise ValueError("--apply requires --keyboard enable at the real system root")
        if args.clavis_unit and args.dev_services != "enable":
            raise ValueError("--clavis-unit requires --dev-services enable")
        if not args.root.is_absolute() or args.root != args.root.resolve():
            raise ValueError("Root must be an absolute, canonical directory")
        if os.geteuid() == 0 and not args.deploy:
            raise ValueError(
                "Start this tool as your desktop user, without sudo. It elevates only deployment; root cannot configure user services."
            )
        if args.deploy:
            os.umask(0o022)
        if args.deploy and (args.dev_services or args.clipboard):
            raise ValueError("User configuration cannot use privileged deployment")
        if args.dev_services:
            dev_services(args)
        elif args.clipboard:
            if args.root != Path("/"):
                raise ValueError("Services cannot target a test root")
            clipboard_service(args.clipboard)
        elif args.deploy or args.root != Path("/") and (args.uninstall or args.keyboard):
            keyboard(args) if args.keyboard else deploy(args)
        else:
            with tempfile.TemporaryDirectory(prefix="key-cli-install-") as temporary:
                if not args.uninstall and not args.keyboard:
                    missing = [
                        name
                        for name in (
                            "qs",
                            "cliphist",
                            "wl-paste",
                            "wl-copy",
                            "ffmpeg",
                            "ffprobe",
                            "pactl",
                            "gpu-screen-recorder",
                        )
                        if not shutil.which(name)
                    ]
                    if missing:
                        print(
                            "Optional features need external tools (install separately): "
                            + ", ".join(missing)
                        )
                    print(
                        "Building current source and dependencies as the calling user...",
                        flush=True,
                    )
                    # A fresh build frontend does not require modifying the checkout venv.
                    source = Path(temporary) / "source"
                    shutil.copytree(
                        BASE,
                        source,
                        ignore=shutil.ignore_patterns(
                            ".git",
                            ".venv",
                            "build",
                            "dist",
                            "*.egg-info",
                            "__pycache__",
                            ".pytest_cache",
                            ".ruff_cache",
                            ".packaging",
                        ),
                    )
                    builder = Path(temporary) / "builder"
                    venv.EnvBuilder(with_pip=True).create(builder)
                    run(
                        [
                            builder / "bin/python",
                            "-m",
                            "pip",
                            "wheel",
                            "--no-cache-dir",
                            "--wheel-dir",
                            temporary,
                            source,
                        ]
                    )
                    args.wheelhouse = temporary
                    native_build = Path(temporary) / "native-build"
                    run(
                        [
                            "cmake",
                            "-S",
                            source / "native",
                            "-B",
                            native_build,
                            "-G",
                            "Ninja",
                            "-DCMAKE_BUILD_TYPE=Release",
                            "-DBUILD_TESTING=OFF",
                            "-DCMAKE_INSTALL_PREFIX=/usr/local",
                        ]
                    )
                    run(["cmake", "--build", native_build])
                    args.native_dir = str(native_build / "bin")
                command = [
                    sys.executable,
                    Path(__file__).resolve(),
                    "--deploy",
                    "--root",
                    args.root,
                ]
                if args.uninstall:
                    command += ["--uninstall"]
                if args.keyboard:
                    command += ["--keyboard", args.keyboard]
                    if args.acknowledge_keyboard_access:
                        command += ["--acknowledge-keyboard-access"]
                    if args.apply:
                        command += ["--apply"]
                if args.wheelhouse:
                    command += ["--wheelhouse", args.wheelhouse]
                if args.native_dir:
                    command += ["--native-dir", args.native_dir]
                if args.root == Path("/"):
                    # Use system Python, not a writable development interpreter under sudo.
                    command[0] = "/usr/bin/python3"
                    command = ["sudo", *([] if sys.stdin.isatty() else ["-n"]), *command]
                run(command)
        return 0
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(
            f"Installation/configuration failed: {exc}. Earlier completed steps may remain; inspect the manifest before retrying.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
