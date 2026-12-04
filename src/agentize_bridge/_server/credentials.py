import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from tempfile import NamedTemporaryFile
from typing import Literal

AuthSetting = bool | timedelta | Literal["never"]

DEFAULT_TOKEN_FILE = Path("bridge-token.json")
DEFAULT_TOKEN_TTL = timedelta(days=30)
_MIN_TOKEN_LENGTH = 16


@dataclass(frozen=True, slots=True)
class Credential:
    token: str
    issued_at: datetime


def _is_valid_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) >= _MIN_TOKEN_LENGTH
        and value.isascii()
        and all(ch.isprintable() and not ch.isspace() for ch in value)
    )


def parse_auth_setting(auth: AuthSetting) -> tuple[bool, timedelta | None]:
    """解析 auth 配置，返回 (是否启用, 有效期)；有效期为 None 表示无限期。"""
    if isinstance(auth, bool):
        return auth, (DEFAULT_TOKEN_TTL if auth else None)
    if auth == "never":
        return True, None
    if isinstance(auth, timedelta):
        if auth <= timedelta(0):
            raise ValueError("auth 有效期必须大于 0")
        return True, auth
    raise ValueError("auth 必须是 bool、'never' 或大于 0 的 timedelta")


def _read_credential(path: Path) -> Credential:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("令牌文件必须是普通文件")
        if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise PermissionError("令牌文件必须由当前账户持有，且禁止其他账户访问")

        try:
            data = json.load(file)
            token = data["token"]
            issued_at = datetime.fromisoformat(data["issued_at"])
            if _is_valid_token(token) and issued_at.utcoffset() is not None:
                return Credential(token, issued_at.astimezone(UTC))
        except (KeyError, TypeError, ValueError, OverflowError):
            pass

    raise ValueError("令牌文件格式无效")


def _write_credential(path: Path, credential: Credential, *, replace: bool) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".agentize-token-",
            delete=False,
        ) as file:
            temporary = Path(file.name)
            json.dump(
                {"token": credential.token, "issued_at": credential.issued_at.isoformat()},
                file,
                indent=2,
            )
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        if replace:
            temporary.replace(path)
            temporary = None
        else:
            try:
                if os.name == "nt":
                    temporary.rename(path)
                    temporary = None
                else:
                    os.link(temporary, path)
            except FileExistsError:
                pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_or_create_credential(path: Path, ttl: timedelta | None) -> Credential:
    """读取现有凭据；不存在或按当前 ttl 已过期时自动生成；损坏或权限不符时报错保留现场。"""
    now = datetime.now(UTC)
    try:
        existing = _read_credential(path)
    except FileNotFoundError:
        fresh = Credential(token_urlsafe(32), now)
        _write_credential(path, fresh, replace=False)
        return _read_credential(path)

    if ttl is None or now < existing.issued_at + ttl:
        return existing

    rotated = Credential(token_urlsafe(32), now)
    _write_credential(path, rotated, replace=True)
    return rotated
