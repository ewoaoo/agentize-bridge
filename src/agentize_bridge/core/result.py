from dataclasses import dataclass

BINARY_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "application/octet-stream"})


@dataclass(frozen=True)
class BinaryResult:
    """命令返回的原始文件字节及其媒体类型。"""

    data: bytes
    media_type: str = "application/octet-stream"

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes):
            raise TypeError("BinaryResult.data 必须是 bytes")
        if not isinstance(self.media_type, str) or self.media_type not in BINARY_MEDIA_TYPES:
            raise ValueError(f"不支持的二进制媒体类型: {self.media_type}")
