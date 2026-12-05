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
from unittest.mock import patch

from openbot_setup.constants import (
    SAFE_STORAGE_IV,
    SAFE_STORAGE_LINUX_BASIC_PASSWORD,
    SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
    SECRET_STORAGE_KEY_FILENAME,
)
from openbot_setup.context import default_openbot_data_dir
from openbot_setup.errors import VaultError
from openbot_setup.safe_storage import (
    SafeStorageResolver,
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

    def test_linux_keyring_secret_tool_and_kwallet_fallback(self) -> None:
        def fake_which_secret_tool(name: str) -> str | None:
            return "/usr/bin/secret-tool" if name == "secret-tool" else None

        def fake_secret_tool_run(cmd, **_kwargs):
            if "openbot" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="libsecret-key\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        with (
            patch("openbot_setup.safe_storage.shutil.which", side_effect=fake_which_secret_tool),
            patch("openbot_setup.safe_storage.subprocess.run", side_effect=fake_secret_tool_run),
        ):
            self.assertEqual(read_linux_keyring_password(), "libsecret-key")

        def fake_which_kwallet(name: str) -> str | None:
            return "/usr/bin/kwallet-query" if name == "kwallet-query" else None

        def fake_kwallet_run(cmd, **_kwargs):
            if "Chromium Keys" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="kde-key\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        with (
            patch("openbot_setup.safe_storage.shutil.which", side_effect=fake_which_kwallet),
            patch("openbot_setup.safe_storage.subprocess.run", side_effect=fake_kwallet_run),
        ):
            self.assertEqual(read_linux_keyring_password(), "kde-key")

        with patch("openbot_setup.safe_storage.shutil.which", return_value=None):
            with self.assertRaises(VaultError):
                read_linux_keyring_password()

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

    def test_default_openbot_data_dir_mac_linux_and_override(self) -> None:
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

        with (
            patch("openbot_setup.context.sys.platform", "linux"),
            patch("openbot_setup.context.Path.home", return_value=fake_home),
            patch.dict(os.environ, {"OPENBOT_DATA_DIR": "", "XDG_CONFIG_HOME": ""}, clear=False),
        ):
            self.assertEqual(default_openbot_data_dir(), fake_home / ".config" / "OpenBot")

        with (
            patch("openbot_setup.context.sys.platform", "linux"),
            patch("openbot_setup.context.Path.home", return_value=fake_home),
            patch.dict(
                os.environ,
                {"OPENBOT_DATA_DIR": "", "XDG_CONFIG_HOME": "/tmp/xdg-cfg"},
                clear=False,
            ),
        ):
            self.assertEqual(default_openbot_data_dir(), Path("/tmp/xdg-cfg/OpenBot"))
