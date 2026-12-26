from __future__ import annotations
import base64
import contextlib
import hashlib
import os
import stat
import sys
import tempfile
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken
from core.config import get_settings
DPAPI_PREFIX = "dpapi:"
SERVER_PREFIX = "server:"
SERVER_KEY_ENV = "AOHUANG_CREDENTIAL_KEY"
_FILE_MODE = stat.S_IRUSR | stat.S_IWUSR
class CredentialError(ValueError):
    pass
def _dpapi():
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD),
                        ("pbData", ctypes.POINTER(ctypes.c_char))]
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR,
            ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    except (AttributeError, OSError):
        return None
    return crypt32, kernel32, ctypes, wintypes, DATA_BLOB
def _blob(ctypes, DATA_BLOB, payload: bytes):
    buffer = ctypes.create_string_buffer(payload, len(payload))
    return DATA_BLOB(len(payload), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer
def _dpapi_encrypt(plain: str) -> str | None:
    api = _dpapi()
    if api is None:
        return None
    crypt32, kernel32, ctypes, wintypes, DATA_BLOB = api
    source, keep = _blob(ctypes, DATA_BLOB, plain.encode("utf-8"))
    target = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(source), "aohuang",
                                    None, None, None, 0, ctypes.byref(target)):
        return None
    try:
        raw = ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))
    return DPAPI_PREFIX + base64.b64encode(raw).decode("ascii")
def _dpapi_decrypt(token: str) -> str | None:
    api = _dpapi()
    if api is None:
        return None
    crypt32, kernel32, ctypes, wintypes, DATA_BLOB = api
    try:
        raw = base64.b64decode(token[len(DPAPI_PREFIX):], validate=True)
    except (ValueError, TypeError):
        raise CredentialError("凭据内容不是合法的 base64") from None
    source, keep = _blob(ctypes, DATA_BLOB, raw)
    target = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(source), None, None,
                                     None, None, 0, ctypes.byref(target)):
        raise CredentialError(
            "凭据无法用当前 Windows 账户解密：可能换过登录账户，或凭据文件被复制到了别的机器")
    try:
        return ctypes.string_at(target.pbData, target.cbData).decode("utf-8")
    finally:
        kernel32.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))
def _fernet() -> Fernet:
    secret = get_settings().local_secret().encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key)
def _server_fernet() -> Fernet:
    key = os.environ.get(SERVER_KEY_ENV)
    if not key:
        raise CredentialError(f"服务端凭据密钥未配置（{SERVER_KEY_ENV}）")
    try:
        return Fernet(key.encode("ascii"))
    except (TypeError, ValueError):
        raise CredentialError(f"服务端凭据密钥格式无效（{SERVER_KEY_ENV}）") from None
def validate_server_key() -> None:
    _server_fernet()
def _write_file(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False,
                                         prefix=path.name, suffix=".tmp") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        with contextlib.suppress(OSError):
            os.chmod(handle.name, _FILE_MODE)
        os.replace(handle.name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(handle.name)
        raise
def encrypt(plain: str) -> str:
    if not plain:
        return ""
    if SERVER_KEY_ENV in os.environ:
        return encrypt_for_server(plain)
    protected = _dpapi_encrypt(plain)
    if protected is not None:
        return protected
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")
def encrypt_for_server(plain: str) -> str:
    if not plain:
        return ""
    token = _server_fernet().encrypt(plain.encode("utf-8")).decode("ascii")
    return SERVER_PREFIX + token
def decrypt(token: str) -> str:
    if not token:
        return ""
    if token.startswith(SERVER_PREFIX):
        fernet = _server_fernet()
        try:
            return fernet.decrypt(token[len(SERVER_PREFIX):].encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError):
            raise CredentialError("服务端凭据无法解密：密钥不匹配或凭据内容已损坏") from None
    if token.startswith(DPAPI_PREFIX):
        restored = _dpapi_decrypt(token)
        if restored is not None:
            return restored
        raise CredentialError("凭据是 DPAPI 格式，但当前环境没有 DPAPI 可用")
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        raise CredentialError(
            "凭据无法解密：local secret 已变更或凭据文件损坏，请重新填写 AppSecret"
        ) from None
def decrypt_with_local_secret(token: str, local_secret: str) -> str:
    if not token:
        return ""
    if token.startswith((DPAPI_PREFIX, SERVER_PREFIX)):
        return decrypt(token)
    key = base64.urlsafe_b64encode(hashlib.sha256(local_secret.encode("utf-8")).digest())
    try:
        return Fernet(key).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        raise CredentialError(
            "凭据无法解密：local secret 已变更或凭据文件损坏，请重新填写 AppSecret"
        ) from None
def try_decrypt(token: str) -> str:
    try:
        return decrypt(token)
    except CredentialError:
        return ""
def hints(app_key: str, app_secret: str) -> tuple[str, str]:
    key = (app_key or "").strip()
    secret = (app_secret or "").strip()
    key_hint = f"…{key[-4:]}" if len(key) > 4 else ("…" if key else "")
    secret_hint = f"…{secret[-4:]}" if len(secret) > 4 else ("…" if secret else "")
    return key_hint, secret_hint
