"""站内共用的输入边界和可比较数值。"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import json
import re
from typing import Any


NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
MAX_TIMESTAMP = 4_102_444_800_000
QUANTUM = Decimal("0.000001")
MAX_ABSOLUTE = Decimal("1000000000")


class RuleError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code = code
        self.status = status


def conflict(code: str, message: str):
    raise RuleError(code, message, 409)


def missing(kind: str, value: str):
    raise RuleError("not-found", f"找不到{kind} {value}", 404)


def key(value: Any, field: str = "编号") -> str:
    if not isinstance(value, str) or NAME.fullmatch(value) is None:
        raise RuleError("invalid-key", f"{field}应为有效的站内编号")
    return value


def label(value: Any, field: str = "说明", limit: int = 140) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise RuleError("invalid-text", f"{field}须填写且最多 {limit} 字符")
    if any(ord(c) < 32 for c in value):
        raise RuleError("invalid-text", f"{field}含控制字符")
    return value.strip()


def integer(value: Any, field: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise RuleError("invalid-integer", f"{field}应为 {low} 至 {high} 的整数")
    return value


def timestamp(value: Any, field: str = "站点时间") -> int:
    return integer(value, field, 0, MAX_TIMESTAMP)


def ordered(begin: int, end: int, field: str = "窗口", maximum: int = 86_400_000):
    if not begin < end or end - begin > maximum:
        raise RuleError("invalid-window", f"{field}须为正长度且在上限内")


def decimal(value: Any, field: str) -> Decimal:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        raise RuleError("invalid-number", f"{field}应为十进制数")
    if isinstance(value, str) and len(value) > 40:
        raise RuleError("invalid-number", f"{field}表示过长")
    try:
        result = Decimal(str(value))
        if not result.is_finite() or abs(result) > MAX_ABSOLUTE:
            raise InvalidOperation
        rounded = result.quantize(QUANTUM, rounding=ROUND_HALF_EVEN)
        return rounded.copy_abs() if not rounded else rounded
    except InvalidOperation as exc:
        raise RuleError("invalid-number", f"{field}超出测量范围") from exc


def number_text(value: Decimal) -> str:
    return format(value.quantize(QUANTUM, rounding=ROUND_HALF_EVEN), "f")


@dataclass(frozen=True)
class Interval:
    low: Decimal
    high: Decimal

    def __post_init__(self):
        if self.low > self.high:
            raise RuleError("reversed-bounds", "数值下界高于上界")

    @classmethod
    def center(cls, midpoint: Decimal, error: Decimal):
        if error < 0:
            raise RuleError("negative-error", "测量不确定量不得为负")
        return cls(midpoint - error, midpoint + error)

    def display(self) -> dict[str, str]:
        return {"lower": number_text(self.low), "upper": number_text(self.high)}

    def relative_to(self, bounds: "Interval") -> str:
        if self.low >= bounds.low and self.high <= bounds.high:
            return "within"
        if self.high < bounds.low:
            return "below"
        if self.low > bounds.high:
            return "above"
        return "overlap"


def required_choice(value: Any, choices: set[str], field: str) -> str:
    if not isinstance(value, str) or value not in choices:
        raise RuleError("invalid-choice", f"{field}不在可用范围")
    return value


def distinct_keys(values: Any, field: str, limit: int = 40) -> list[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= limit:
        raise RuleError("invalid-list", f"{field}数量应在 1 至 {limit} 之间")
    ids = [key(value, field) for value in values]
    if len(set(ids)) != len(ids):
        raise RuleError("duplicate-key", f"{field}重复")
    return ids


def nonempty_mapping(value: Any, field: str) -> dict:
    if not isinstance(value, dict) or not value:
        raise RuleError("invalid-object", f"{field}须为非空对象")
    return value


def exact_fields(data: dict, required: set[str], optional: set[str] = frozenset()):
    absent = required - data.keys()
    extra = data.keys() - required - optional
    if absent or extra:
        raise RuleError("invalid-fields", f"缺少字段 {sorted(absent)}，未知字段 {sorted(extra)}")


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def decode(value: str) -> Any:
    return json.loads(value)
