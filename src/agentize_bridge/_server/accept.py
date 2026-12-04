from urllib.request import parse_http_list

from .._core.result import BINARY_MEDIA_TYPES

JSON_MEDIA_TYPE = "application/json"
DECLARED_MEDIA_TYPES = {
    "json": frozenset({JSON_MEDIA_TYPE}),
    "binary": BINARY_MEDIA_TYPES,
}
_COMMAND_MEDIA_TYPES = BINARY_MEDIA_TYPES | {JSON_MEDIA_TYPE}


def accepted_media_types(headers: list[str]) -> frozenset[str]:
    """匹配命令使用的媒体类型，具体媒体范围优先于通配符。"""
    if not headers:
        return _COMMAND_MEDIA_TYPES

    weights: dict[str, float] = {}
    for item in parse_http_list(",".join(headers)):
        media_range, *parameters = (part.strip() for part in item.lower().split(";"))
        quality = 1.0
        if parameters:
            # Bridge 发出的媒体类型没有参数，媒体协商只需要读取权重。
            name, _, value = parameters[0].partition("=")
            if len(parameters) != 1 or name.strip() != "q":
                continue
            try:
                quality = float(value)
            except ValueError:
                continue
        if 0.0 <= quality <= 1.0:
            weights[media_range] = max(quality, weights.get(media_range, 0.0))

    wildcard = weights.get("*/*", 0.0)
    return frozenset(
        media_type for media_type in _COMMAND_MEDIA_TYPES
        if weights.get(media_type, weights.get(f"{media_type.split('/')[0]}/*", wildcard)) > 0.0
    )
