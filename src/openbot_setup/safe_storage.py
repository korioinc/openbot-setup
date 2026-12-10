from __future__ import annotations

import base64
import binascii
import ctypes
import ctypes.util
import functools
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .constants import (
    LINUX_CONTAINER_STATE_DIRNAME,
    LINUX_HOSTED_KEYRING_PATH,
    LINUX_HOSTED_STATE_DIRNAME,
    LINUX_KEYRING_FILENAME,
    LINUX_KEYRING_PASSWORD_FILENAME,
    SAFE_STORAGE_ACCOUNT,
    SAFE_STORAGE_IV,
    SAFE_STORAGE_KEY_LENGTH,
    SAFE_STORAGE_LINUX_BASIC_PASSWORD,
    SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
    SAFE_STORAGE_OBK1_IV_BYTES,
    SAFE_STORAGE_OBK1_KEY_BYTES,
    SAFE_STORAGE_OBK1_PREFIX,
    SAFE_STORAGE_OBK1_TAG_BYTES,
    SAFE_STORAGE_PBKDF2_ITERATIONS,
    SAFE_STORAGE_PBKDF2_SALT,
    SAFE_STORAGE_SERVICE,
    SAFE_STORAGE_V10_PREFIX,
    SAFE_STORAGE_V11_PREFIX,
    SECRET_STORAGE_KEY_FILENAME,
)
from .context import infer_openbot_owner_home, linux_service_user_home
from .errors import VaultError
from .filesystem import is_regular_file, write_bytes_atomic

_CC_ENCRYPT = 0
_CC_DECRYPT = 1
_CC_ALGORITHM_AES = 0
_CC_OPTION_PKCS7_PADDING = 1

_EVP_CTRL_GCM_SET_IVLEN = 0x9
_EVP_CTRL_GCM_GET_TAG = 0x10
_EVP_CTRL_GCM_SET_TAG = 0x11

_SECRET_SCHEMA_NONE = 0
_SECRET_SCHEMA_ATTRIBUTE_STRING = 0

_LIBSECRET_QUERIES: tuple[tuple[str, dict[str, str]], ...] = (
    ("chrome_libsecret_os_crypt_password_v2", {"application": "OpenBot"}),
    ("chrome_libsecret_os_crypt_password_v2", {"application": "openbot"}),
    ("chrome_libsecret_os_crypt_password_v2", {"application": "chromium"}),
    ("chrome_libsecret_os_crypt_password_v2", {}),
)

_LINUX_SECRET_TOOL_QUERIES = (
    ("lookup", "xdg:schema", "chrome_libsecret_os_crypt_password_v2", "application", "OpenBot"),
    ("lookup", "application", "OpenBot"),
    ("lookup", "xdg:schema", "chrome_libsecret_os_crypt_password_v2", "application", "openbot"),
    ("lookup", "application", "openbot"),
    ("lookup", "xdg:schema", "chrome_libsecret_os_crypt_password_v2", "application", "chromium"),
)

_KEYRING_PASSWORD_FILE_ENV = "OPENBOT_SETUP_KEYRING_PASSWORD_FILE"
_KEYRING_OUTPUT_FILE_ENV = "OPENBOT_SETUP_KEYRING_OUTPUT_FILE"
_KEYRING_ERROR_FILE_ENV = "OPENBOT_SETUP_KEYRING_ERROR_FILE"


@dataclass(frozen=True)
class LinuxKeyringSource:
    kind: str
    keyring_path: Path
    password_path: Path


class _SecretSchemaAttribute(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("type", ctypes.c_int),
    ]


class _SecretSchema(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("flags", ctypes.c_int),
        ("attributes", _SecretSchemaAttribute * 32),
        ("reserved", ctypes.c_int),
        ("reserved1", ctypes.c_void_p),
        ("reserved2", ctypes.c_void_p),
        ("reserved3", ctypes.c_void_p),
        ("reserved4", ctypes.c_void_p),
        ("reserved5", ctypes.c_void_p),
        ("reserved6", ctypes.c_void_p),
        ("reserved7", ctypes.c_void_p),
    ]


@functools.lru_cache(maxsize=1)
def _load_libcrypto() -> ctypes.CDLL | None:
    raw_candidates = [
        ctypes.util.find_library("crypto"),
        "libcrypto.so.3",
        "libcrypto.so.1.1",
        "libcrypto.so",
        "/opt/homebrew/lib/libcrypto.dylib",
        "/usr/local/lib/libcrypto.dylib",
        "libcrypto.dylib",
    ]
    seen: set[str] = set()
    for candidate in raw_candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            lib = ctypes.CDLL(candidate)
        except OSError:
            continue
        if not (hasattr(lib, "EVP_aes_256_gcm") and hasattr(lib, "EVP_aes_128_cbc")):
            continue
        lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        lib.EVP_CIPHER_CTX_free.restype = None
        lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
        lib.EVP_aes_128_cbc.restype = ctypes.c_void_p
        lib.EVP_EncryptInit_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.EVP_EncryptInit_ex.restype = ctypes.c_int
        lib.EVP_EncryptUpdate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.EVP_EncryptUpdate.restype = ctypes.c_int
        lib.EVP_EncryptFinal_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.EVP_EncryptFinal_ex.restype = ctypes.c_int
        lib.EVP_DecryptInit_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.EVP_DecryptInit_ex.restype = ctypes.c_int
        lib.EVP_DecryptUpdate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.EVP_DecryptUpdate.restype = ctypes.c_int
        lib.EVP_DecryptFinal_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.EVP_DecryptFinal_ex.restype = ctypes.c_int
        lib.EVP_CIPHER_CTX_ctrl.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
        return lib
    return None


def _require_libcrypto() -> ctypes.CDLL:
    lib = _load_libcrypto()
    if lib is None:
        raise VaultError("OpenSSL libcrypto is unavailable for safeStorage decryption")
    return lib


def derive_cbc_key(password: str, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha1",
        password.encode("utf-8"),
        SAFE_STORAGE_PBKDF2_SALT,
        iterations,
        dklen=SAFE_STORAGE_KEY_LENGTH,
    )


def derive_v10_key(
    password: str,
    iterations: int = SAFE_STORAGE_PBKDF2_ITERATIONS,
) -> bytes:
    return derive_cbc_key(password, iterations)


@functools.lru_cache(maxsize=1)
def _load_commoncrypto() -> ctypes.CDLL | None:
    try:
        return ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    except OSError:
        return None


def _cccrypt(operation: int, data: bytes, key: bytes) -> bytes:
    lib = _load_commoncrypto()
    if lib is None:
        raise VaultError("macOS CommonCrypto is unavailable")
    cc_crypt = lib.CCCrypt
    cc_crypt.argtypes = [
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    cc_crypt.restype = ctypes.c_int32
    out_buf = ctypes.create_string_buffer(len(data) + 16)
    out_len = ctypes.c_size_t(0)
    status = cc_crypt(
        operation,
        _CC_ALGORITHM_AES,
        _CC_OPTION_PKCS7_PADDING,
        key,
        len(key),
        SAFE_STORAGE_IV,
        data,
        len(data),
        out_buf,
        len(out_buf),
        ctypes.byref(out_len),
    )
    if status != 0:
        raise VaultError(f"CommonCrypto AES-128-CBC operation failed with status {status}")
    return out_buf.raw[: out_len.value]


def _evp_aes128_cbc(encrypt: bool, data: bytes, key: bytes) -> bytes:
    lib = _require_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise VaultError("failed to allocate OpenSSL cipher context")
    try:
        cipher = lib.EVP_aes_128_cbc()
        init_fn = lib.EVP_EncryptInit_ex if encrypt else lib.EVP_DecryptInit_ex
        update_fn = lib.EVP_EncryptUpdate if encrypt else lib.EVP_DecryptUpdate
        final_fn = lib.EVP_EncryptFinal_ex if encrypt else lib.EVP_DecryptFinal_ex
        if init_fn(ctx, cipher, None, key, SAFE_STORAGE_IV) != 1:
            raise VaultError("OpenSSL AES-128-CBC initialization failed")
        chunks: list[bytes] = []
        if data:
            out_buf = ctypes.create_string_buffer(len(data) + 16)
            out_len = ctypes.c_int(0)
            if update_fn(ctx, out_buf, ctypes.byref(out_len), data, len(data)) != 1:
                raise VaultError("OpenSSL AES-128-CBC update failed")
            chunks.append(out_buf.raw[: out_len.value])
        fin_buf = ctypes.create_string_buffer(16)
        fin_len = ctypes.c_int(0)
        if final_fn(ctx, fin_buf, ctypes.byref(fin_len)) != 1:
            raise VaultError("OpenSSL AES-128-CBC finalization failed")
        chunks.append(fin_buf.raw[: fin_len.value])
        return b"".join(chunks)
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _openssl_aes128_cbc(encrypt: bool, data: bytes, key: bytes) -> bytes:
    openssl = shutil.which("openssl")
    if openssl is None:
        raise VaultError("OpenSSL libcrypto and openssl CLI are unavailable for decryption")
    cmd = [
        openssl,
        "enc",
        "-aes-128-cbc",
        "-e" if encrypt else "-d",
        "-K",
        key.hex(),
        "-iv",
        SAFE_STORAGE_IV.hex(),
    ]
    proc = subprocess.run(cmd, input=data, capture_output=True, check=False)
    if proc.returncode != 0:
        raise VaultError("openssl AES-128-CBC operation failed")
    return proc.stdout


def _aes128_cbc(encrypt: bool, data: bytes, key: bytes) -> bytes:
    if sys.platform == "darwin" and _load_commoncrypto() is not None:
        return _cccrypt(_CC_ENCRYPT if encrypt else _CC_DECRYPT, data, key)
    if _load_libcrypto() is not None:
        return _evp_aes128_cbc(encrypt, data, key)
    return _openssl_aes128_cbc(encrypt, data, key)


def _evp_aes256_gcm_encrypt(plaintext: bytes, key: bytes, iv: bytes) -> tuple[bytes, bytes]:
    lib = _require_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise VaultError("failed to allocate OpenSSL GCM cipher context")
    try:
        if lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1:
            raise VaultError("OpenSSL AES-256-GCM cipher initialization failed")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_IVLEN, len(iv), None) != 1:
            raise VaultError("OpenSSL AES-256-GCM IV length configuration failed")
        if lib.EVP_EncryptInit_ex(ctx, None, None, key, iv) != 1:
            raise VaultError("OpenSSL AES-256-GCM key/IV initialization failed")
        chunks: list[bytes] = []
        if plaintext:
            out_buf = ctypes.create_string_buffer(len(plaintext) + 16)
            out_len = ctypes.c_int(0)
            if lib.EVP_EncryptUpdate(ctx, out_buf, ctypes.byref(out_len), plaintext, len(plaintext)) != 1:
                raise VaultError("OpenSSL AES-256-GCM encryption failed")
            chunks.append(out_buf.raw[: out_len.value])
        fin_buf = ctypes.create_string_buffer(16)
        fin_len = ctypes.c_int(0)
        if lib.EVP_EncryptFinal_ex(ctx, fin_buf, ctypes.byref(fin_len)) != 1:
            raise VaultError("OpenSSL AES-256-GCM encryption finalization failed")
        chunks.append(fin_buf.raw[: fin_len.value])
        tag_buf = ctypes.create_string_buffer(SAFE_STORAGE_OBK1_TAG_BYTES)
        if (
            lib.EVP_CIPHER_CTX_ctrl(
                ctx,
                _EVP_CTRL_GCM_GET_TAG,
                SAFE_STORAGE_OBK1_TAG_BYTES,
                tag_buf,
            )
            != 1
        ):
            raise VaultError("OpenSSL AES-256-GCM failed retrieving auth tag")
        return b"".join(chunks), tag_buf.raw[:SAFE_STORAGE_OBK1_TAG_BYTES]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _evp_aes256_gcm_decrypt(
    ciphertext: bytes,
    key: bytes,
    iv: bytes,
    tag: bytes,
) -> bytes:
    lib = _require_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise VaultError("failed to allocate OpenSSL GCM cipher context")
    try:
        if lib.EVP_DecryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None) != 1:
            raise VaultError("OpenSSL AES-256-GCM cipher initialization failed")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_IVLEN, len(iv), None) != 1:
            raise VaultError("OpenSSL AES-256-GCM IV length configuration failed")
        if lib.EVP_DecryptInit_ex(ctx, None, None, key, iv) != 1:
            raise VaultError("OpenSSL AES-256-GCM key/IV initialization failed")
        chunks: list[bytes] = []
        if ciphertext:
            out_buf = ctypes.create_string_buffer(len(ciphertext) + 16)
            out_len = ctypes.c_int(0)
            if (
                lib.EVP_DecryptUpdate(
                    ctx,
                    out_buf,
                    ctypes.byref(out_len),
                    ciphertext,
                    len(ciphertext),
                )
                != 1
            ):
                raise VaultError("OpenSSL AES-256-GCM decryption failed")
            chunks.append(out_buf.raw[: out_len.value])
        tag_buf = ctypes.create_string_buffer(tag, len(tag))
        if lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_TAG, len(tag), tag_buf) != 1:
            raise VaultError("OpenSSL AES-256-GCM failed setting auth tag")
        fin_buf = ctypes.create_string_buffer(16)
        fin_len = ctypes.c_int(0)
        if lib.EVP_DecryptFinal_ex(ctx, fin_buf, ctypes.byref(fin_len)) != 1:
            raise VaultError("OpenSSL AES-256-GCM authentication failed; check secret-storage.key")
        chunks.append(fin_buf.raw[: fin_len.value])
        return b"".join(chunks)
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _decode_base64_payload(encoded: str) -> bytes:
    try:
        return base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise VaultError("encrypted payload is not valid base64") from exc


def _decode_utf8_plaintext(plaintext_bytes: bytes) -> str:
    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VaultError("decrypted payload is not valid UTF-8; check vault key") from exc


def read_secret_storage_key_file(path: Path) -> bytes:
    if not is_regular_file(path):
        raise VaultError(f"secret storage key file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise VaultError(f"failed reading secret storage key file at {path}: {exc}") from exc
    try:
        raw = base64.b64decode(text.strip().encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise VaultError(f"secret storage key file is not valid base64: {path}") from exc
    if len(raw) != SAFE_STORAGE_OBK1_KEY_BYTES:
        raise VaultError(
            f"secret storage key file must decode to {SAFE_STORAGE_OBK1_KEY_BYTES} bytes: {path}"
        )
    return raw


def ensure_secret_storage_key_file(
    path: Path,
    *,
    owner: tuple[int, int] | None = None,
) -> bytes:
    if path.exists() or path.is_symlink():
        return read_secret_storage_key_file(path)
    key = os.urandom(SAFE_STORAGE_OBK1_KEY_BYTES)
    payload = (base64.b64encode(key).decode("ascii") + "\n").encode("ascii")
    write_bytes_atomic(path, payload, mode=0o600, owner=owner)
    return key


def encrypt_obk1_bytes(plaintext: str, key: bytes, iv: bytes | None = None) -> bytes:
    if len(key) != SAFE_STORAGE_OBK1_KEY_BYTES:
        raise VaultError(f"obk1 key must be {SAFE_STORAGE_OBK1_KEY_BYTES} bytes")
    nonce = os.urandom(SAFE_STORAGE_OBK1_IV_BYTES) if iv is None else iv
    if len(nonce) != SAFE_STORAGE_OBK1_IV_BYTES:
        raise VaultError(f"obk1 IV must be {SAFE_STORAGE_OBK1_IV_BYTES} bytes")
    ciphertext, tag = _evp_aes256_gcm_encrypt(plaintext.encode("utf-8"), key, nonce)
    return SAFE_STORAGE_OBK1_PREFIX + nonce + tag + ciphertext


def decrypt_obk1_bytes(ciphertext: bytes, key: bytes) -> str:
    if len(key) != SAFE_STORAGE_OBK1_KEY_BYTES:
        raise VaultError(f"obk1 key must be {SAFE_STORAGE_OBK1_KEY_BYTES} bytes")
    prefix_len = len(SAFE_STORAGE_OBK1_PREFIX)
    header_len = SAFE_STORAGE_OBK1_IV_BYTES + SAFE_STORAGE_OBK1_TAG_BYTES
    if not ciphertext.startswith(SAFE_STORAGE_OBK1_PREFIX):
        raise VaultError("unsupported encrypted payload format: expected obk1 prefix")
    if len(ciphertext) < prefix_len + header_len:
        raise VaultError("invalid obk1 encrypted payload length")
    body = ciphertext[prefix_len:]
    iv = body[:SAFE_STORAGE_OBK1_IV_BYTES]
    tag = body[SAFE_STORAGE_OBK1_IV_BYTES:header_len]
    encrypted = body[header_len:]
    return _decode_utf8_plaintext(_evp_aes256_gcm_decrypt(encrypted, key, iv, tag))


def encrypt_obk1_base64(plaintext: str, key: bytes, iv: bytes | None = None) -> str:
    return base64.b64encode(encrypt_obk1_bytes(plaintext, key, iv=iv)).decode("ascii")


def decrypt_obk1_base64(encoded: str, key: bytes) -> str:
    return decrypt_obk1_bytes(_decode_base64_payload(encoded), key)


def _encrypt_prefixed_cbc_bytes(
    prefix: bytes,
    plaintext: str,
    password: str,
    iterations: int,
) -> bytes:
    key = derive_cbc_key(password, iterations)
    ciphertext = _aes128_cbc(True, plaintext.encode("utf-8"), key)
    return prefix + ciphertext


def _decrypt_prefixed_cbc_bytes(
    prefix: bytes,
    ciphertext: bytes,
    password: str,
    iterations: int,
) -> str:
    prefix_len = len(prefix)
    if not ciphertext.startswith(prefix):
        expected = prefix.decode("ascii", errors="replace")
        raise VaultError(f"unsupported encrypted payload format: expected {expected} prefix")
    body = ciphertext[prefix_len:]
    if len(body) < 16 or len(body) % 16 != 0:
        raise VaultError("invalid encrypted payload length")
    key = derive_cbc_key(password, iterations)
    return _decode_utf8_plaintext(_aes128_cbc(False, body, key))


def encrypt_v10_bytes(
    plaintext: str,
    password: str,
    *,
    iterations: int = SAFE_STORAGE_PBKDF2_ITERATIONS,
) -> bytes:
    return _encrypt_prefixed_cbc_bytes(
        SAFE_STORAGE_V10_PREFIX,
        plaintext,
        password,
        iterations,
    )


def decrypt_v10_bytes(
    ciphertext: bytes,
    password: str,
    *,
    iterations: int = SAFE_STORAGE_PBKDF2_ITERATIONS,
) -> str:
    return _decrypt_prefixed_cbc_bytes(
        SAFE_STORAGE_V10_PREFIX,
        ciphertext,
        password,
        iterations,
    )


def encrypt_v10_base64(
    plaintext: str,
    password: str,
    *,
    iterations: int = SAFE_STORAGE_PBKDF2_ITERATIONS,
) -> str:
    return base64.b64encode(
        encrypt_v10_bytes(plaintext, password, iterations=iterations)
    ).decode("ascii")


def decrypt_v10_base64(
    encoded: str,
    password: str,
    *,
    iterations: int = SAFE_STORAGE_PBKDF2_ITERATIONS,
) -> str:
    return decrypt_v10_bytes(
        _decode_base64_payload(encoded),
        password,
        iterations=iterations,
    )


def encrypt_v11_bytes(plaintext: str, password: str) -> bytes:
    return _encrypt_prefixed_cbc_bytes(
        SAFE_STORAGE_V11_PREFIX,
        plaintext,
        password,
        SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
    )


def decrypt_v11_bytes(ciphertext: bytes, password: str) -> str:
    return _decrypt_prefixed_cbc_bytes(
        SAFE_STORAGE_V11_PREFIX,
        ciphertext,
        password,
        SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
    )


def encrypt_v11_base64(plaintext: str, password: str) -> str:
    return base64.b64encode(encrypt_v11_bytes(plaintext, password)).decode("ascii")


def decrypt_v11_base64(encoded: str, password: str) -> str:
    return decrypt_v11_bytes(_decode_base64_payload(encoded), password)


def read_macos_keychain_password(
    service: str = SAFE_STORAGE_SERVICE,
    account: str = SAFE_STORAGE_ACCOUNT,
) -> str:
    if sys.platform != "darwin":
        raise VaultError(
            "macOS Keychain is unavailable on this platform; "
            "provide --vault-key or OPENBOT_VAULT_KEY"
        )
    attempts = [
        ["/usr/bin/security", "find-generic-password", "-w", "-s", service, "-a", account],
        ["/usr/bin/security", "find-generic-password", "-w", "-s", service],
    ]
    last_code = 1
    for cmd in attempts:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise VaultError(f"failed to run macOS security tool: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise VaultError("timed out reading OpenBot Safe Storage key from macOS Keychain") from exc
        if proc.returncode == 0:
            secret = proc.stdout.rstrip("\r\n")
            if not secret:
                raise VaultError("macOS Keychain returned an empty OpenBot Safe Storage key")
            return secret
        last_code = proc.returncode
        if proc.returncode != 44:
            break
    raise VaultError(
        f"unable to read '{service}' from macOS Keychain (exit {last_code}); "
        "unlock Keychain or pass --vault-key / OPENBOT_VAULT_KEY"
    )


@functools.lru_cache(maxsize=1)
def _load_libsecret_and_glib() -> tuple[ctypes.CDLL, ctypes.CDLL] | None:
    secret_candidates = [
        ctypes.util.find_library("secret-1"),
        "libsecret-1.so.0",
        "libsecret-1.so",
    ]
    glib_candidates = [
        ctypes.util.find_library("glib-2.0"),
        "libglib-2.0.so.0",
        "libglib-2.0.so",
    ]
    libsecret: ctypes.CDLL | None = None
    seen_secret: set[str] = set()
    for candidate in secret_candidates:
        if not candidate or candidate in seen_secret:
            continue
        seen_secret.add(candidate)
        try:
            loaded = ctypes.CDLL(candidate)
        except OSError:
            continue
        if hasattr(loaded, "secret_password_lookupv_sync") and hasattr(
            loaded, "secret_password_free"
        ):
            libsecret = loaded
            break
    if libsecret is None:
        return None

    libglib: ctypes.CDLL | None = None
    seen_glib: set[str] = set()
    for candidate in glib_candidates:
        if not candidate or candidate in seen_glib:
            continue
        seen_glib.add(candidate)
        try:
            loaded = ctypes.CDLL(candidate)
        except OSError:
            continue
        if all(
            hasattr(loaded, name)
            for name in (
                "g_hash_table_new",
                "g_hash_table_insert",
                "g_hash_table_unref",
                "g_str_hash",
                "g_str_equal",
                "g_error_free",
            )
        ):
            libglib = loaded
            break
    if libglib is None:
        return None

    libglib.g_hash_table_new.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    libglib.g_hash_table_new.restype = ctypes.c_void_p
    libglib.g_hash_table_insert.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    libglib.g_hash_table_insert.restype = ctypes.c_int
    libglib.g_hash_table_unref.argtypes = [ctypes.c_void_p]
    libglib.g_hash_table_unref.restype = None
    libglib.g_error_free.argtypes = [ctypes.c_void_p]
    libglib.g_error_free.restype = None

    libsecret.secret_password_lookupv_sync.argtypes = [
        ctypes.POINTER(_SecretSchema),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    libsecret.secret_password_lookupv_sync.restype = ctypes.c_void_p
    libsecret.secret_password_free.argtypes = [ctypes.c_void_p]
    libsecret.secret_password_free.restype = None
    return libsecret, libglib


def _lookup_libsecret_password() -> str | None:
    libs = _load_libsecret_and_glib()
    if libs is None:
        return None
    libsecret, libglib = libs
    str_hash = ctypes.cast(libglib.g_str_hash, ctypes.c_void_p)
    str_equal = ctypes.cast(libglib.g_str_equal, ctypes.c_void_p)
    for schema_name, attributes in _LIBSECRET_QUERIES:
        schema_bytes = schema_name.encode("utf-8")
        schema = _SecretSchema()
        schema.name = schema_bytes
        schema.flags = _SECRET_SCHEMA_NONE
        keepalive: list[object] = [schema_bytes]
        hash_table = libglib.g_hash_table_new(str_hash, str_equal)
        if not hash_table:
            continue
        try:
            for index, (attr_key, attr_value) in enumerate(attributes.items()):
                key_buf = ctypes.create_string_buffer(attr_key.encode("utf-8"))
                val_buf = ctypes.create_string_buffer(attr_value.encode("utf-8"))
                keepalive.append(key_buf)
                keepalive.append(val_buf)
                schema.attributes[index] = _SecretSchemaAttribute(
                    ctypes.cast(key_buf, ctypes.c_char_p),
                    _SECRET_SCHEMA_ATTRIBUTE_STRING,
                )
                libglib.g_hash_table_insert(
                    hash_table,
                    ctypes.cast(key_buf, ctypes.c_void_p),
                    ctypes.cast(val_buf, ctypes.c_void_p),
                )
            err_ptr = ctypes.c_void_p()
            secret_ptr = libsecret.secret_password_lookupv_sync(
                ctypes.byref(schema),
                hash_table,
                None,
                ctypes.byref(err_ptr),
            )
            if err_ptr.value:
                libglib.g_error_free(err_ptr)
                if secret_ptr:
                    libsecret.secret_password_free(secret_ptr)
                continue
            if secret_ptr:
                try:
                    raw = ctypes.string_at(secret_ptr)
                finally:
                    libsecret.secret_password_free(secret_ptr)
                if raw:
                    try:
                        return raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
        finally:
            libglib.g_hash_table_unref(hash_table)
    return None


def _run_keyring_lookup(cmd: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    secret = proc.stdout.rstrip("\r\n")
    return secret if secret else None


def _lookup_active_linux_keyring_password() -> str | None:
    secret = _lookup_libsecret_password()
    if secret is not None:
        return secret
    secret_tool = shutil.which("secret-tool")
    if secret_tool is not None:
        for query in _LINUX_SECRET_TOOL_QUERIES:
            secret = _run_keyring_lookup([secret_tool, *query])
            if secret is not None:
                return secret
    return None


def find_linux_keyring_source(
    data_dir: Path | None = None,
    *,
    hosted_keyring_path: Path = Path(LINUX_HOSTED_KEYRING_PATH),
) -> LinuxKeyringSource | None:
    if data_dir is not None:
        owner_home = infer_openbot_owner_home(data_dir)
    else:
        owner_home = linux_service_user_home()
    if owner_home is None:
        return None

    hosted_pw = (
        owner_home / ".config" / LINUX_HOSTED_STATE_DIRNAME / LINUX_KEYRING_PASSWORD_FILENAME
    )
    has_hosted_pw = is_regular_file(hosted_pw)
    has_hosted_kr = is_regular_file(hosted_keyring_path)
    if has_hosted_pw and has_hosted_kr:
        return LinuxKeyringSource(
            kind="hosted",
            keyring_path=hosted_keyring_path,
            password_path=hosted_pw,
        )
    if has_hosted_pw and not has_hosted_kr:
        raise VaultError(
            f"OpenBot hosted keyring password exists at {hosted_pw}, "
            f"but keyring file is missing: {hosted_keyring_path}"
        )

    container_pw = (
        owner_home / ".config" / LINUX_CONTAINER_STATE_DIRNAME / LINUX_KEYRING_PASSWORD_FILENAME
    )
    container_kr = owner_home / ".local" / "share" / "keyrings" / LINUX_KEYRING_FILENAME
    has_container_pw = is_regular_file(container_pw)
    has_container_kr = is_regular_file(container_kr)
    if has_container_pw and has_container_kr:
        return LinuxKeyringSource(
            kind="container",
            keyring_path=container_kr,
            password_path=container_pw,
        )
    if has_container_pw and not has_container_kr:
        raise VaultError(
            f"OpenBot container keyring password exists at {container_pw}, "
            f"but keyring file is missing: {container_kr}"
        )
    if has_container_kr and not has_container_pw:
        raise VaultError(
            f"OpenBot container keyring exists at {container_kr}, "
            f"but password file is missing: {container_pw}"
        )

    if has_hosted_kr and not has_hosted_pw:
        try:
            default_home = linux_service_user_home().resolve()
        except OSError:
            default_home = None
        if default_home is not None and owner_home.resolve() == default_home:
            raise VaultError(
                f"OpenBot hosted keyring exists at {hosted_keyring_path}, "
                f"but password file is missing: {hosted_pw}"
            )
    return None


def _apply_keyring_daemon_env(output: str) -> int | None:
    daemon_pid: int | None = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if not key.isidentifier():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ[key] = value
        if key == "GNOME_KEYRING_PID" and value.isdigit():
            daemon_pid = int(value)
    return daemon_pid


def _run_isolated_keyring_session() -> int:
    pw_file = os.environ.get(_KEYRING_PASSWORD_FILE_ENV, "")
    out_file = os.environ.get(_KEYRING_OUTPUT_FILE_ENV, "")
    err_file = os.environ.get(_KEYRING_ERROR_FILE_ENV, "")
    if not pw_file or not out_file or not err_file:
        return 2

    def _fail(message: str) -> int:
        try:
            write_bytes_atomic(Path(err_file), message.encode("utf-8"), mode=0o600)
        except OSError:
            pass
        return 1

    gnome_keyring_daemon = shutil.which("gnome-keyring-daemon")
    if gnome_keyring_daemon is None:
        return _fail("gnome-keyring-daemon is not installed")

    try:
        password_bytes = Path(pw_file).read_bytes()
    except OSError as exc:
        return _fail(f"failed reading keyring password file: {exc}")

    daemon_pid: int | None = None
    try:
        try:
            unlock_proc = subprocess.run(
                [gnome_keyring_daemon, "--unlock", "--components=secrets"],
                input=password_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _fail(f"gnome-keyring-daemon unlock failed: {exc}")
        if unlock_proc.returncode != 0:
            return _fail(
                f"gnome-keyring-daemon --unlock exited with status {unlock_proc.returncode}"
            )
        daemon_pid = _apply_keyring_daemon_env(
            unlock_proc.stdout.decode("utf-8", errors="replace")
        )

        try:
            start_proc = subprocess.run(
                [gnome_keyring_daemon, "--start", "--components=secrets"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _fail(f"gnome-keyring-daemon start failed: {exc}")
        if start_proc.returncode != 0:
            return _fail(
                f"gnome-keyring-daemon --start exited with status {start_proc.returncode}"
            )
        started_pid = _apply_keyring_daemon_env(
            start_proc.stdout.decode("utf-8", errors="replace")
        )
        if started_pid is not None:
            daemon_pid = started_pid

        secret = _lookup_active_linux_keyring_password()
        if not secret:
            return _fail("OpenBot safeStorage entry not found in unlocked keyring")
        write_bytes_atomic(Path(out_file), secret.encode("utf-8"), mode=0o600)
        return 0
    finally:
        if daemon_pid is not None and daemon_pid > 0:
            try:
                os.kill(daemon_pid, signal.SIGTERM)
            except OSError:
                pass


def _read_isolated_linux_keyring(source: LinuxKeyringSource) -> str:
    dbus_run_session = shutil.which("dbus-run-session")
    if dbus_run_session is None:
        raise VaultError(
            f"dbus-run-session is unavailable to unlock OpenBot {source.kind} keyring "
            f"at {source.keyring_path}; provide --vault-key or OPENBOT_VAULT_KEY"
        )
    if shutil.which("gnome-keyring-daemon") is None:
        raise VaultError(
            f"gnome-keyring-daemon is unavailable to unlock OpenBot {source.kind} keyring "
            f"at {source.keyring_path}; provide --vault-key or OPENBOT_VAULT_KEY"
        )

    temp_dir = Path(tempfile.mkdtemp(prefix="openbot-keyring-"))
    try:
        os.chmod(temp_dir, 0o700)
        data_dir = temp_dir / "data"
        keyrings_dir = data_dir / "keyrings"
        run_dir = temp_dir / "run"
        keyrings_dir.mkdir(parents=True, mode=0o700)
        run_dir.mkdir(parents=True, mode=0o700)

        try:
            keyring_bytes = source.keyring_path.read_bytes()
            password_bytes = source.password_path.read_bytes()
        except OSError as exc:
            raise VaultError(
                f"failed reading OpenBot {source.kind} keyring files: {exc}"
            ) from exc

        write_bytes_atomic(keyrings_dir / LINUX_KEYRING_FILENAME, keyring_bytes, mode=0o600)
        write_bytes_atomic(keyrings_dir / "default", b"login", mode=0o600)
        copied_pw = temp_dir / LINUX_KEYRING_PASSWORD_FILENAME
        write_bytes_atomic(copied_pw, password_bytes, mode=0o600)

        out_file = temp_dir / "secret.out"
        err_file = temp_dir / "error.out"

        package_parent = str(Path(__file__).resolve().parent.parent)
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        pythonpath = (
            f"{package_parent}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else package_parent
        )
        child_env = {
            "HOME": str(temp_dir),
            "XDG_DATA_HOME": str(data_dir),
            "XDG_RUNTIME_DIR": str(run_dir),
            "PATH": os.environ.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin"),
            "PYTHONPATH": pythonpath,
            "LC_ALL": "C",
            _KEYRING_PASSWORD_FILE_ENV: str(copied_pw),
            _KEYRING_OUTPUT_FILE_ENV: str(out_file),
            _KEYRING_ERROR_FILE_ENV: str(err_file),
        }

        try:
            proc = subprocess.run(
                [
                    dbus_run_session,
                    "--",
                    sys.executable,
                    "-c",
                    "from openbot_setup.safe_storage import _run_isolated_keyring_session; "
                    "raise SystemExit(_run_isolated_keyring_session())",
                ],
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VaultError(
                f"failed unlocking OpenBot {source.kind} keyring at {source.keyring_path}: {exc}; "
                "provide --vault-key or OPENBOT_VAULT_KEY"
            ) from exc

        if proc.returncode != 0:
            detail = ""
            if is_regular_file(err_file):
                try:
                    detail = err_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    detail = ""
            suffix = f" ({detail})" if detail else f" (exit {proc.returncode})"
            raise VaultError(
                f"unable to read OpenBot {source.kind} keyring at {source.keyring_path}{suffix}; "
                "provide --vault-key or OPENBOT_VAULT_KEY"
            )

        if not is_regular_file(out_file):
            raise VaultError(
                f"unable to read OpenBot {source.kind} keyring at {source.keyring_path}; "
                "provide --vault-key or OPENBOT_VAULT_KEY"
            )
        secret = out_file.read_text(encoding="utf-8")
        if not secret:
            raise VaultError(
                f"OpenBot {source.kind} keyring returned an empty secret; "
                "provide --vault-key or OPENBOT_VAULT_KEY"
            )
        return secret
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def read_linux_keyring_password(data_dir: Path | None = None) -> str:
    source = find_linux_keyring_source(data_dir)
    if source is not None:
        return _read_isolated_linux_keyring(source)
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        secret = _lookup_active_linux_keyring_password()
        if secret is not None:
            return secret
    raise VaultError(
        "unable to read OpenBot keyring password from Linux OpenBot keyring "
        "or active Secret Service session; provide --vault-key or OPENBOT_VAULT_KEY"
    )


class SafeStorageResolver:
    def __init__(
        self,
        password: str | None = None,
        *,
        data_dir: Path | None = None,
        platform: str | None = None,
        service: str = SAFE_STORAGE_SERVICE,
        account: str = SAFE_STORAGE_ACCOUNT,
        file_owner: tuple[int, int] | None = None,
    ) -> None:
        self._explicit_password = password
        self._data_dir = data_dir
        self._platform = sys.platform if platform is None else platform
        self._service = service
        self._account = account
        self._file_owner = file_owner
        self._keyring_password: str | None = None
        self._file_key: bytes | None = None

    def _resolve_file_key(self) -> bytes:
        if self._file_key is None:
            if self._data_dir is None:
                raise VaultError(
                    f"OpenBot data directory is required to locate {SECRET_STORAGE_KEY_FILENAME}"
                )
            self._file_key = read_secret_storage_key_file(
                self._data_dir / SECRET_STORAGE_KEY_FILENAME
            )
        return self._file_key

    def resolve_password(self) -> str:
        if self._explicit_password is not None:
            return self._explicit_password
        if self._keyring_password is None:
            if self._platform == "darwin":
                self._keyring_password = read_macos_keychain_password(
                    service=self._service,
                    account=self._account,
                )
            elif self._platform.startswith("linux"):
                self._keyring_password = read_linux_keyring_password(data_dir=self._data_dir)
            else:
                raise VaultError(
                    f"keyring lookup is unsupported on platform {self._platform!r}; "
                    "provide --vault-key or OPENBOT_VAULT_KEY"
                )
        return self._keyring_password

    def decrypt_bytes(self, raw: bytes, label: str) -> str:
        try:
            if raw.startswith(SAFE_STORAGE_OBK1_PREFIX):
                return decrypt_obk1_bytes(raw, self._resolve_file_key())
            if raw.startswith(SAFE_STORAGE_V11_PREFIX):
                password = (
                    self._explicit_password
                    if self._explicit_password is not None
                    else self._resolve_linux_v11_password()
                )
                return decrypt_v11_bytes(raw, password)
            if raw.startswith(SAFE_STORAGE_V10_PREFIX):
                if self._platform.startswith("linux"):
                    password = (
                        self._explicit_password
                        if self._explicit_password is not None
                        else SAFE_STORAGE_LINUX_BASIC_PASSWORD
                    )
                    return decrypt_v10_bytes(
                        raw,
                        password,
                        iterations=SAFE_STORAGE_LINUX_PBKDF2_ITERATIONS,
                    )
                if self._platform == "darwin":
                    return decrypt_v10_bytes(
                        raw,
                        self.resolve_password(),
                        iterations=SAFE_STORAGE_PBKDF2_ITERATIONS,
                    )
                if self._explicit_password is None:
                    raise VaultError(
                        f"vault key is required to decrypt v10 payload on {self._platform!r}"
                    )
                return decrypt_v10_bytes(
                    raw,
                    self._explicit_password,
                    iterations=SAFE_STORAGE_PBKDF2_ITERATIONS,
                )
            raise VaultError("unsupported encrypted payload format")
        except VaultError as exc:
            raise VaultError(f"{label}: {exc}") from exc

    def _resolve_linux_v11_password(self) -> str:
        if self._keyring_password is None:
            self._keyring_password = read_linux_keyring_password(data_dir=self._data_dir)
        return self._keyring_password

    def decrypt_base64(self, encoded: str, label: str) -> str:
        try:
            raw = _decode_base64_payload(encoded)
        except VaultError as exc:
            raise VaultError(f"{label}: {exc}") from exc
        return self.decrypt_bytes(raw, label)

    def encrypt_base64(self, plaintext: str, label: str) -> str:
        try:
            if self._explicit_password is not None:
                if self._platform.startswith("linux"):
                    return encrypt_v11_base64(plaintext, self._explicit_password)
                return encrypt_v10_base64(
                    plaintext,
                    self._explicit_password,
                    iterations=SAFE_STORAGE_PBKDF2_ITERATIONS,
                )
            if self._data_dir is not None and is_regular_file(
                self._data_dir / SECRET_STORAGE_KEY_FILENAME
            ):
                return encrypt_obk1_base64(plaintext, self._resolve_file_key())
            if self._platform == "darwin":
                return encrypt_v10_base64(
                    plaintext,
                    self.resolve_password(),
                    iterations=SAFE_STORAGE_PBKDF2_ITERATIONS,
                )
            if self._platform.startswith("linux"):
                if find_linux_keyring_source(self._data_dir) is not None:
                    password = self._resolve_linux_v11_password()
                    return encrypt_v11_base64(plaintext, password)
                try:
                    password = self._resolve_linux_v11_password()
                    return encrypt_v11_base64(plaintext, password)
                except VaultError:
                    if self._data_dir is not None:
                        key = ensure_secret_storage_key_file(
                            self._data_dir / SECRET_STORAGE_KEY_FILENAME,
                            owner=self._file_owner,
                        )
                        self._file_key = key
                        return encrypt_obk1_base64(plaintext, key)
                    raise
            raise VaultError(
                f"vault encryption is unsupported on platform {self._platform!r}; "
                "provide --vault-key or OPENBOT_VAULT_KEY"
            )
        except VaultError as exc:
            raise VaultError(f"{label}: {exc}") from exc
