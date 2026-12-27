from datetime import datetime, timezone
import re
import sys
import time


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso(value: str) -> datetime:
    """兼容 3.10 的 UTC 后缀和小数秒；保留原生的时区与异常类型。"""
    if sys.version_info < (3, 11) and isinstance(value, str):
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        # 3.10 只接受 3 或 6 位；新版按微秒截断而不是四舍五入。
        value = re.sub(r"(?<=\d\d:\d\d:\d\d)[.,]([0-9]+)",
                       lambda m: "." + m[1][:6].ljust(6, "0"), value)
    return datetime.fromisoformat(value)


def elapsed_ms(started_at: float) -> int:
    return round((time.perf_counter() - started_at) * 1000)
