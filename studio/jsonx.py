"""Fast JSON helpers: uses orjson when installed, falling back transparently to stdlib json."""
import json
from typing import Any

try:
    import orjson as _orjson
except ImportError:
    _orjson = None


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    if _orjson is not None:
        return _orjson.loads(data)
    if isinstance(data, (bytes, bytearray, memoryview)):
        data = bytes(data).decode("utf-8")
    return json.loads(data)


def dumps_bytes(obj: Any, pretty: bool = False) -> bytes:
    if _orjson is not None:
        opt = _orjson.OPT_INDENT_2 if pretty else 0
        try:
            return _orjson.dumps(obj, option=opt)
        except TypeError:
            pass
    if pretty:
        return json.dumps(obj, indent=1, ensure_ascii=False).encode("utf-8")
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def dumps(obj: Any, pretty: bool = False) -> str:
    if _orjson is not None:
        try:
            opt = _orjson.OPT_INDENT_2 if pretty else 0
            return _orjson.dumps(obj, option=opt).decode("utf-8")
        except TypeError:
            pass
    if pretty:
        return json.dumps(obj, indent=1, ensure_ascii=False)
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
