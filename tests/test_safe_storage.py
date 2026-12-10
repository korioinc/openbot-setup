from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openbot_setup.constants import (
    LINUX_CONTAINER_STATE_DIRNAME,
    LINUX_HOSTED_STATE_DIRNAME,
    LINUX_KEYRING_FILENAME,
    LINUX_KEYRING_PASSWORD_FILENAME,
    SAFE_STORAGE_IV,
    SAFE_STORAGE_LINUX_BASIC_PASSWORD,
    SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
    SECRET_STORAGE_KEY_FILENAME,
)
from openbot_setup.context import (
    default_agents_root,
    default_openbot_data_dir,
    linux_service_user,
    linux_service_user_home,
)
from openbot_setup.errors import VaultError
from openbot_setup.safe_storage import (
    LinuxKeyringSource,
    SafeStorageResolver,
    _KEYRING_ERROR_FILE_ENV,
    _KEYRING_OUTPUT_FILE_ENV,
    _KEYRING_PASSWORD_FILE_ENV,
    _read_isolated_linux_keyring,
    _run_isolated_keyring_session,
    decrypt_obk1_base64,
    decrypt_obk1_bytes,
    decrypt_v10_base64,
    decrypt_v10_bytes,
    decrypt_v11_base64,
    decrypt_v11_bytes,
    derive_cbc_key,
    derive_v10_key,
    encrypt_obk1_base64,
    encrypt_obk1_bytes,
    encrypt_v10_base64,
    encrypt_v10_bytes,
    encrypt_v11_base64,
    encrypt_v11_bytes,
    find_linux_keyring_source,
    read_linux_keyring_password,
    read_macos_keychain_password,
    read_secret_storage_key_file,
)


class SafeStorageTests(unittest.TestCase):
    def test_v10_round_trip_property_across_lengths_and_unicode(self) -> None:
        samples = [
            "",
            "a",
            "0123456789abcdef",
            "0123456789abcdef0",
            "unicode-secret-café-αβγ-🔐",
            json.dumps({"apiKeys": [{"name": "TEST_KEY", "key": "val-" + ("x" * 200)}]}),
        ]
        for length in (0, 1, 15, 16, 17, 31, 32, 33, 64, 127, 128, 256):
            samples.append("k" * length)

        password = "unit-test-safe-storage-password"
        for sample in samples:
            with self.subTest(sample_len=len(sample)):
                ct = encrypt_v10_bytes(sample, password)
                self.assertTrue(ct.startswith(b"v10"))
                self.assertEqual((len(ct) - 3) % 16, 0)
                self.assertEqual(decrypt_v10_bytes(ct, password), sample)

                encoded = encrypt_v10_base64(sample, password)
                self.assertEqual(decrypt_v10_base64(encoded, password), sample)

    def test_obk1_round_trip_property_and_node_cross_verification(self) -> None:
        samples = [
            "",
            "a",
            "0123456789abcdef",
            "unicode-linux-secret-café-🔐",
            json.dumps({"apiKeys": [{"name": "LINUX_KEY", "key": "val-" + ("x" * 200)}]}),
        ]
        for length in (0, 1, 15, 16, 17, 31, 32, 64, 128, 256):
            samples.append("m" * length)

        key = os.urandom(32)
        for sample in samples:
            with self.subTest(sample_len=len(sample)):
                ct = encrypt_obk1_bytes(sample, key)
                self.assertTrue(ct.startswith(b"obk1"))
                self.assertGreaterEqual(len(ct), 32)
                self.assertEqual(decrypt_obk1_bytes(ct, key), sample)

                encoded = encrypt_obk1_base64(sample, key)
                self.assertEqual(decrypt_obk1_base64(encoded, key), sample)

        node = shutil.which("node")
        if node is not None:
            payload = '{"apiKeys":[{"name":"NODE_X","key":"unicode-val-café"}]}'
            ct = encrypt_obk1_bytes(payload, key)
            node_script = (
                'const { createDecipheriv } = require("node:crypto");'
                'const key = Buffer.from(process.argv[1], "hex");'
                'const val = Buffer.from(process.argv[2], "hex");'
                'const body = val.subarray(4);'
                'const d = createDecipheriv("aes-256-gcm", key, body.subarray(0, 12));'
                'd.setAuthTag(body.subarray(12, 28));'
                'process.stdout.write(Buffer.concat([d.update(body.subarray(28)), d.final()]).toString("utf8"));'
            )
            proc = subprocess.run(
                [node, "-e", node_script, key.hex(), ct.hex()],
                capture_output=True,
                check=True,
            )
            self.assertEqual(proc.stdout.decode("utf-8"), payload)

    def test_obk1_tamper_wrong_key_and_key_file_errors(self) -> None:
        key = os.urandom(32)
        wrong_key = os.urandom(32)
        ct = bytearray(encrypt_obk1_bytes("linux-secret-payload", key))

        with self.assertRaises(VaultError):
            decrypt_obk1_bytes(bytes(ct), wrong_key)

        tampered_tag = bytearray(ct)
        tampered_tag[4 + 12] ^= 0xFF
        with self.assertRaises(VaultError):
            decrypt_obk1_bytes(bytes(tampered_tag), key)

        tampered_ct = bytearray(ct)
        tampered_ct[-1] ^= 0xFF
        with self.assertRaises(VaultError):
            decrypt_obk1_bytes(bytes(tampered_ct), key)

        with self.assertRaises(VaultError):
            decrypt_obk1_bytes(b"obk1" + b"\x00" * 27, key)
        with self.assertRaises(VaultError):
            decrypt_obk1_bytes(b"v10" + b"\x00" * 32, key)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / SECRET_STORAGE_KEY_FILENAME
            with self.assertRaises(VaultError):
                read_secret_storage_key_file(missing)

            bad_len = root / "bad_len.key"
            bad_len.write_text(base64.b64encode(b"short").decode("ascii"), encoding="utf-8")
            with self.assertRaises(VaultError):
                read_secret_storage_key_file(bad_len)

            bad_b64 = root / "bad_b64.key"
            bad_b64.write_text("not!valid!b64", encoding="utf-8")
            with self.assertRaises(VaultError):
                read_secret_storage_key_file(bad_b64)

            valid = root / SECRET_STORAGE_KEY_FILENAME
            valid.write_text(base64.b64encode(key).decode("ascii") + "\n", encoding="utf-8")
            self.assertEqual(read_secret_storage_key_file(valid), key)

    def test_v11_round_trip_and_openssl_cross_verification(self) -> None:
        password = "gnome-libsecret-password"
        plaintext = '{"apiKey":"linux-v11-café"}'
        with patch("openbot_setup.safe_storage.sys.platform", "linux"):
            ct = encrypt_v11_bytes(plaintext, password)
            self.assertTrue(ct.startswith(b"v11"))
            self.assertEqual(decrypt_v11_bytes(ct, password), plaintext)
            self.assertEqual(
                decrypt_v11_base64(encrypt_v11_base64(plaintext, password), password),
                plaintext,
            )

        key = derive_cbc_key(password, SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS)
        proc = subprocess.run(
            [
                "openssl",
                "enc",
                "-aes-128-cbc",
                "-d",
                "-K",
                key.hex(),
                "-iv",
                SAFE_STORAGE_IV.hex(),
            ],
            input=ct[3:],
            capture_output=True,
            check=True,
        )
        self.assertEqual(proc.stdout.decode("utf-8"), plaintext)

    def test_openssl_cross_verification(self) -> None:
        password = "cross-verify-password"
        plaintext = '{"apiKey":"synthetic-token-café"}'
        ct = encrypt_v10_bytes(plaintext, password)
        key = derive_v10_key(password)
        proc = subprocess.run(
            [
                "openssl",
                "enc",
                "-aes-128-cbc",
                "-d",
                "-K",
                key.hex(),
                "-iv",
                SAFE_STORAGE_IV.hex(),
            ],
            input=ct[3:],
            capture_output=True,
            check=True,
        )
        self.assertEqual(proc.stdout.decode("utf-8"), plaintext)

    def test_invalid_inputs_and_wrong_password_raise_vault_error(self) -> None:
        ct = encrypt_v10_base64("hello-secret-payload", "correct-password")
        with self.assertRaises(VaultError):
            decrypt_v10_base64(ct, "wrong-password")
        with self.assertRaises(VaultError):
            decrypt_v10_bytes(b"v11" + b"\x00" * 16, "correct-password")
        with self.assertRaises(VaultError):
            decrypt_v10_bytes(b"v10" + b"\x00" * 15, "correct-password")
        with self.assertRaises(VaultError):
            decrypt_v10_base64("not!valid!base64", "correct-password")

    def test_linux_hosted_and_container_keyring_discovery_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            owner_home = root / "var" / "lib" / "openbot"
            data_dir = owner_home / ".config" / "OpenBot"
            data_dir.mkdir(parents=True)
            hosted_kr = root / "srv" / "openbot-hosted" / "keyrings" / LINUX_KEYRING_FILENAME

            self.assertIsNone(
                find_linux_keyring_source(data_dir, hosted_keyring_path=hosted_kr)
            )

            hosted_pw = (
                owner_home
                / ".config"
                / LINUX_HOSTED_STATE_DIRNAME
                / LINUX_KEYRING_PASSWORD_FILENAME
            )
            hosted_pw.parent.mkdir(parents=True)
            hosted_pw.write_text("unlock-secret", encoding="utf-8")
            with self.assertRaises(VaultError):
                find_linux_keyring_source(data_dir, hosted_keyring_path=hosted_kr)

            hosted_kr.parent.mkdir(parents=True)
            hosted_kr.write_bytes(b"GnomeKeyring\n\r\0\n")
            hosted = find_linux_keyring_source(data_dir, hosted_keyring_path=hosted_kr)
            self.assertEqual(
                hosted,
                LinuxKeyringSource(
                    kind="hosted",
                    keyring_path=hosted_kr,
                    password_path=hosted_pw,
                ),
            )

            hosted_pw.unlink()
            with patch(
                "openbot_setup.safe_storage.linux_service_user_home",
                return_value=owner_home,
            ):
                with self.assertRaises(VaultError):
                    find_linux_keyring_source(data_dir, hosted_keyring_path=hosted_kr)

            other_home = root / "docker-data"
            other_data_dir = other_home / ".config" / "OpenBot"
            other_data_dir.mkdir(parents=True)
            with patch(
                "openbot_setup.safe_storage.linux_service_user_home",
                return_value=owner_home,
            ):
                self.assertIsNone(
                    find_linux_keyring_source(other_data_dir, hosted_keyring_path=hosted_kr)
                )

            container_pw = (
                other_home
                / ".config"
                / LINUX_CONTAINER_STATE_DIRNAME
                / LINUX_KEYRING_PASSWORD_FILENAME
            )
            container_kr = (
                other_home / ".local" / "share" / "keyrings" / LINUX_KEYRING_FILENAME
            )
            container_pw.parent.mkdir(parents=True)
            container_pw.write_text("container-unlock", encoding="utf-8")
            with self.assertRaises(VaultError):
                find_linux_keyring_source(other_data_dir, hosted_keyring_path=hosted_kr)

            container_kr.parent.mkdir(parents=True)
            container_kr.write_bytes(b"GnomeKeyring\n\r\0\n")
            container = find_linux_keyring_source(
                other_data_dir, hosted_keyring_path=hosted_kr
            )
            self.assertEqual(
                container,
                LinuxKeyringSource(
                    kind="container",
                    keyring_path=container_kr,
                    password_path=container_pw,
                ),
            )

            container_pw.unlink()
            with self.assertRaises(VaultError):
                find_linux_keyring_source(other_data_dir, hosted_keyring_path=hosted_kr)

            self.assertIsNone(
                find_linux_keyring_source(root / "arbitrary-dir", hosted_keyring_path=hosted_kr)
            )

    def test_linux_isolated_keyring_unlock_session_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner_home = root / "var" / "lib" / "openbot"
            data_dir = owner_home / ".config" / "OpenBot"
            data_dir.mkdir(parents=True)
            hosted_pw = (
                owner_home
                / ".config"
                / LINUX_HOSTED_STATE_DIRNAME
                / LINUX_KEYRING_PASSWORD_FILENAME
            )
            hosted_pw.parent.mkdir(parents=True)
            hosted_pw.write_bytes(b"keyring-unlock-pass")
            hosted_kr = root / "srv" / "openbot-hosted" / "keyrings" / LINUX_KEYRING_FILENAME
            hosted_kr.parent.mkdir(parents=True)
            hosted_kr.write_bytes(b"fake-keyring-bytes")
            source = LinuxKeyringSource("hosted", hosted_kr, hosted_pw)

            observed_temp_dirs: list[Path] = []

            def fake_dbus_run(cmd, **kwargs):
                env = kwargs["env"]
                temp_root = Path(env["HOME"])
                observed_temp_dirs.append(temp_root)
                self.assertEqual(cmd[0], "/usr/bin/dbus-run-session")
                self.assertEqual(
                    (Path(env["XDG_DATA_HOME"]) / "keyrings" / LINUX_KEYRING_FILENAME).read_bytes(),
                    b"fake-keyring-bytes",
                )
                self.assertEqual(
                    (Path(env["XDG_DATA_HOME"]) / "keyrings" / "default").read_bytes(),
                    b"login",
                )
                self.assertEqual(
                    Path(env[_KEYRING_PASSWORD_FILE_ENV]).read_bytes(),
                    b"keyring-unlock-pass",
                )
                Path(env[_KEYRING_OUTPUT_FILE_ENV]).write_text("hosted-v11-key", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout=None, stderr=None)

            def fake_which(name: str) -> str | None:
                if name in {"dbus-run-session", "gnome-keyring-daemon"}:
                    return f"/usr/bin/{name}"
                return None

            with (
                patch("openbot_setup.safe_storage.shutil.which", side_effect=fake_which),
                patch("openbot_setup.safe_storage.subprocess.run", side_effect=fake_dbus_run),
            ):
                self.assertEqual(_read_isolated_linux_keyring(source), "hosted-v11-key")
                self.assertEqual(len(observed_temp_dirs), 1)
                self.assertFalse(observed_temp_dirs[0].exists())

            def fake_dbus_fail(cmd, **kwargs):
                Path(kwargs["env"][_KEYRING_ERROR_FILE_ENV]).write_text(
                    "unlock rejected", encoding="utf-8"
                )
                return subprocess.CompletedProcess(cmd, 1, stdout=None, stderr=None)

            with (
                patch("openbot_setup.safe_storage.shutil.which", side_effect=fake_which),
                patch("openbot_setup.safe_storage.subprocess.run", side_effect=fake_dbus_fail),
            ):
                with self.assertRaises(VaultError) as err_ctx:
                    _read_isolated_linux_keyring(source)
                self.assertIn("unlock rejected", str(err_ctx.exception))

            pw_copy = root / "pw"
            out_copy = root / "out"
            err_copy = root / "err"
            pw_copy.write_bytes(b"pw-bytes")
            calls: list[list[str]] = []

            def fake_daemon_run(cmd, **kwargs):
                calls.append(cmd)
                if "--unlock" in cmd:
                    self.assertEqual(kwargs["input"], b"pw-bytes")
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=b"GNOME_KEYRING_CONTROL=/tmp/kr\nGNOME_KEYRING_PID=4242\n",
                        stderr=None,
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=b"GNOME_KEYRING_CONTROL=/tmp/kr\n",
                    stderr=None,
                )

            with (
                patch.dict(
                    os.environ,
                    {
                        _KEYRING_PASSWORD_FILE_ENV: str(pw_copy),
                        _KEYRING_OUTPUT_FILE_ENV: str(out_copy),
                        _KEYRING_ERROR_FILE_ENV: str(err_copy),
                    },
                    clear=False,
                ),
                patch(
                    "openbot_setup.safe_storage.shutil.which",
                    side_effect=lambda name: "/usr/bin/gnome-keyring-daemon"
                    if name == "gnome-keyring-daemon"
                    else None,
                ),
                patch("openbot_setup.safe_storage.subprocess.run", side_effect=fake_daemon_run),
                patch(
                    "openbot_setup.safe_storage._lookup_libsecret_password",
                    return_value="libsecret-v11-key",
                ),
                patch("openbot_setup.safe_storage.os.kill") as kill_mock,
            ):
                self.assertEqual(_run_isolated_keyring_session(), 0)
                self.assertEqual(out_copy.read_text(encoding="utf-8"), "libsecret-v11-key")
                self.assertEqual(len(calls), 2)
                kill_mock.assert_called_once()

            with (
                patch("openbot_setup.safe_storage.find_linux_keyring_source", return_value=None),
                patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/bus"}, clear=False),
                patch("openbot_setup.safe_storage._lookup_libsecret_password", return_value=None),
                patch(
                    "openbot_setup.safe_storage.shutil.which",
                    side_effect=lambda name: "/usr/bin/secret-tool" if name == "secret-tool" else None,
                ),
                patch(
                    "openbot_setup.safe_storage.subprocess.run",
                    side_effect=lambda cmd, **_kwargs: subprocess.CompletedProcess(
                        cmd, 0, stdout="session-secret\n", stderr=""
                    )
                    if "openbot" in cmd
                    else subprocess.CompletedProcess(cmd, 1, stdout="", stderr=""),
                ),
            ):
                self.assertEqual(read_linux_keyring_password(data_dir), "session-secret")

            with (
                patch("openbot_setup.safe_storage.find_linux_keyring_source", return_value=None),
                patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": ""}, clear=False),
            ):
                with self.assertRaises(VaultError):
                    read_linux_keyring_password(data_dir)

            resolver = SafeStorageResolver(data_dir=data_dir, platform="linux")
            with (
                patch("openbot_setup.safe_storage.find_linux_keyring_source", return_value=source),
                patch(
                    "openbot_setup.safe_storage._read_isolated_linux_keyring",
                    side_effect=VaultError("hosted keyring failed"),
                ),
            ):
                with self.assertRaises(VaultError):
                    resolver.encrypt_base64("secret", "vault")
                self.assertFalse((data_dir / SECRET_STORAGE_KEY_FILENAME).exists())

    def test_linux_v10_basic_text_and_mixed_resolver(self) -> None:
        key = os.urandom(32)
        v10_peanuts = encrypt_v10_base64(
            "peanuts-secret",
            SAFE_STORAGE_LINUX_BASIC_PASSWORD,
            iterations=SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
        )
        v10_custom = encrypt_v10_base64(
            "custom-v10-secret",
            "explicit-pw",
            iterations=SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
        )
        v11_keyring = encrypt_v11_base64("keyring-v11-secret", "gnome-pw")
        obk1_payload = encrypt_obk1_base64("obk1-secret", key)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / SECRET_STORAGE_KEY_FILENAME).write_text(
                base64.b64encode(key).decode("ascii") + "\n",
                encoding="utf-8",
            )
            with (
                patch("openbot_setup.safe_storage.read_linux_keyring_password", return_value="gnome-pw") as keyring_mock,
                patch("openbot_setup.safe_storage.read_macos_keychain_password") as mac_mock,
            ):
                resolver = SafeStorageResolver(data_dir=data_dir, platform="linux")
                self.assertEqual(resolver.decrypt_base64(v10_peanuts, "v10"), "peanuts-secret")
                keyring_mock.assert_not_called()
                mac_mock.assert_not_called()

                self.assertEqual(resolver.decrypt_base64(v11_keyring, "v11"), "keyring-v11-secret")
                self.assertEqual(resolver.decrypt_base64(obk1_payload, "obk1"), "obk1-secret")
                self.assertEqual(resolver.decrypt_base64(v10_peanuts, "v10-again"), "peanuts-secret")
                self.assertEqual(keyring_mock.call_count, 1)

            explicit_resolver = SafeStorageResolver("explicit-pw", data_dir=data_dir, platform="linux")
            self.assertEqual(explicit_resolver.decrypt_base64(v10_custom, "v10"), "custom-v10-secret")

    def test_resolver_caches_and_falls_back_on_keychain_retry(self) -> None:
        with patch("openbot_setup.safe_storage.sys.platform", "darwin"):
            calls: list[list[str]] = []

            def fake_run(cmd, **_kwargs):
                calls.append(cmd)
                if "-a" in cmd:
                    return subprocess.CompletedProcess(cmd, 44, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="mock-key\n", stderr="")

            with patch("openbot_setup.safe_storage.subprocess.run", side_effect=fake_run):
                resolver = SafeStorageResolver()
                encoded = encrypt_v10_base64("secret-1", "mock-key")
                self.assertEqual(resolver.decrypt_base64(encoded, "vault"), "secret-1")
                self.assertEqual(resolver.decrypt_base64(encoded, "vault"), "secret-1")
                self.assertEqual(len(calls), 2)

    def test_keychain_failure_raises_vault_error(self) -> None:
        if sys.platform != "darwin":
            return
        failed = subprocess.CompletedProcess(["security"], 128, stdout="", stderr="denied")
        with patch("openbot_setup.safe_storage.subprocess.run", return_value=failed):
            with self.assertRaises(VaultError):
                read_macos_keychain_password()

    def test_corrupted_utf8_raises_vault_error(self) -> None:
        raw = b"v10" + b"\x00" * 16
        encoded = base64.b64encode(raw).decode("ascii")
        with self.assertRaises(VaultError):
            decrypt_v10_base64(encoded, "any-key")

    def test_default_openbot_data_dir_mac_linux_self_hosted_and_override(self) -> None:
        fake_home = Path("/tmp/fake-home")
        with patch.dict(os.environ, {"OPENBOT_DATA_DIR": "/tmp/custom-ob-dir"}, clear=False):
            self.assertEqual(default_openbot_data_dir(), Path("/tmp/custom-ob-dir"))

        with (
            patch("openbot_setup.context.sys.platform", "darwin"),
            patch("openbot_setup.context.Path.home", return_value=fake_home),
            patch.dict(os.environ, {"OPENBOT_DATA_DIR": ""}, clear=False),
        ):
            self.assertEqual(
                default_openbot_data_dir(),
                fake_home / "Library" / "Application Support" / "OpenBot",
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_file = root / "service-user"
            with (
                patch("openbot_setup.context.sys.platform", "linux"),
                patch("openbot_setup.context.Path.home", return_value=fake_home),
                patch(
                    "openbot_setup.context.linux_service_user_home",
                    return_value=Path("/var/lib/openbot"),
                ),
                patch.dict(
                    os.environ,
                    {"OPENBOT_DATA_DIR": "", "XDG_CONFIG_HOME": "/tmp/ignored-desktop-xdg"},
                    clear=False,
                ),
            ):
                self.assertEqual(
                    default_openbot_data_dir(),
                    Path("/var/lib/openbot/.config/OpenBot"),
                )

            self.assertEqual(linux_service_user(missing_file), "openbot")

            svc_file = root / "hosted-service-user"
            svc_file.write_text("my_openbot-2\n", encoding="utf-8")
            self.assertEqual(linux_service_user(svc_file), "my_openbot-2")
            with patch("openbot_setup.context.pwd") as mock_pwd:
                mock_pwd.getpwnam.return_value = SimpleNamespace(pw_dir="/srv/custom-home")
                self.assertEqual(linux_service_user_home(svc_file), Path("/srv/custom-home"))
                mock_pwd.getpwnam.side_effect = KeyError("missing")
                self.assertEqual(linux_service_user_home(svc_file), Path("/var/lib/my_openbot-2"))

            for bad_name in ("", "root", "root\n", "../etc", "a/b", "1invalid", "a b", "bad;cmd"):
                with self.subTest(bad_name=bad_name):
                    svc_file.write_text(bad_name, encoding="utf-8")
                    self.assertEqual(linux_service_user(svc_file), "openbot")

            symlink_svc = root / "symlink-service-user"
            symlink_svc.symlink_to(svc_file)
            svc_file.write_text("validuser\n", encoding="utf-8")
            self.assertEqual(linux_service_user(symlink_svc), "openbot")

            linux_data = root / "var" / "lib" / "openbot" / ".config" / "OpenBot"
            self.assertEqual(
                default_agents_root(linux_data),
                linux_data.resolve().parent.parent / "OpenBot" / "Agents",
            )
            docker_data = root / "data" / ".config" / "OpenBot"
            self.assertEqual(
                default_agents_root(docker_data),
                docker_data.resolve().parent.parent / "OpenBot" / "Agents",
            )
            mac_data = root / "Users" / "alice" / "Library" / "Application Support" / "OpenBot"
            self.assertEqual(
                default_agents_root(mac_data),
                mac_data.resolve().parent.parent.parent / "OpenBot" / "Agents",
            )
