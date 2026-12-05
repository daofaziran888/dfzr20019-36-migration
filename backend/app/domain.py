"""桥段交接与装机登记的领域规则。

本模块只保留纯函数与领域异常：桩号/单位换算、桥梁与段号别名归一化、
以及"归档来源能不能唯一确定归属"的判定。数据库与 HTTP 语义留在服务层，
这样规则可以被登记接口、导入接口和测试直接复用。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import re
import unicodedata


class DomainError(Exception):
    """可映射为 HTTP 响应（默认 409）的领域错误。"""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


UNIT_FACTORS = {
    "mm": Decimal("0.001"),
    "毫米": Decimal("0.001"),
    "cm": Decimal("0.01"),
    "厘米": Decimal("0.01"),
    "m": Decimal("1"),
    "米": Decimal("1"),
    "km": Decimal("1000"),
    "千米": Decimal("1000"),
    "公里": Decimal("1000"),
}

UNIT_LABELS = {
    "mm": "mm",
    "毫米": "mm",
    "cm": "cm",
    "厘米": "cm",
    "m": "m",
    "米": "m",
    "km": "km",
    "千米": "km",
    "公里": "km",
}

DEFAULT_UNIT = "m"
DEFAULT_TABLE_VERSION = "v2"


def clean_text(value: object) -> str:
    """去掉首尾空白并做 NFKC 归一化；不改变原文中的有效字符。"""

    return unicodedata.normalize("NFKC", str(value or "")).strip()


def normalize_unit(value: object) -> str:
    """把常见桩号单位写法归一到 mm/cm/m/km。"""

    text = clean_text(value).casefold().replace(" ", "")
    if text in UNIT_FACTORS:
        return UNIT_LABELS[text]
    raise DomainError(f"无法识别的桩号单位：{value!s}", 422)


def is_known_unit(value: object) -> bool:
    try:
        normalize_unit(value)
    except DomainError:
        return False
    return True


def _decimal(value: object) -> Decimal:
    text = clean_text(value).replace(",", "").replace("，", "")
    if not text:
        raise DomainError("桩号不能为空", 422)
    try:
        return Decimal(text)
    except InvalidOperation as error:
        raise DomainError(f"无法识别的桩号：{value!s}", 422) from error


def parse_chainage(value: object, default_unit: str | None = None) -> tuple[Decimal, str]:
    """解析桩号，返回 (米数, 文件中的单位)。

    支持 ``K1+200``（千米加米，即 1200 米）、``1200``、``1.2km``、
    ``1200米`` 等现场常见写法。没有显式单位时使用 ``default_unit``，
    再缺省则按米。
    """

    text = clean_text(value).replace(" ", "")
    if not text:
        raise DomainError("桩号不能为空", 422)

    # K1+200 / 1+200 形式的里程桩号，主数按千米、副数按米。
    plus = re.fullmatch(r"(?:K|k)?(\d+(?:\.\d+)?)\+(\d+(?:\.\d+)?)", text)
    if plus:
        kilometres = _decimal(plus.group(1))
        metres = _decimal(plus.group(2))
        return kilometres * Decimal("1000") + metres, "m"

    suffix = re.fullmatch(
        r"(-?\d+(?:\.\d+)?)(mm|cm|m|km|毫米|厘米|米|千米|公里)?",
        text,
        flags=re.IGNORECASE,
    )
    if not suffix:
        raise DomainError(f"无法识别的桩号：{value!s}", 422)
    number = _decimal(suffix.group(1))
    unit = normalize_unit(suffix.group(2)) if suffix.group(2) else (
        normalize_unit(default_unit) if default_unit else DEFAULT_UNIT
    )
    return number * UNIT_FACTORS[unit], unit


def _trim_decimal(number: Decimal) -> str:
    text = format(number.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def format_chainage(metres: Decimal, unit: str, reference: object | None = None) -> str:
    """按目标单位输出桩号；有参考值时沿用参考值的 K1+200 写法。"""

    target = normalize_unit(unit)
    value = metres / UNIT_FACTORS[target]
    if reference is not None and "+" in clean_text(reference):
        # 参考桩号使用里程桩号写法时，输出时保持同一读法。
        whole_km = int(metres // Decimal("1000"))
        remainder = metres - Decimal(whole_km) * Decimal("1000")
        return f"K{whole_km}+{_trim_decimal(remainder).zfill(3)}"
    return _trim_decimal(value)


def _strip_generic_bridge_words(text: str) -> str:
    lowered = text.casefold()
    for word in ("桥梁", "bridge", "大桥", "桥", "the"):
        lowered = lowered.replace(word, "")
    lowered = re.sub(r"[^0-9a-z一-鿿]+", "", lowered)
    # ``BR-A``、``BRIDGE-B`` 去掉通用前缀后与 ``A``、``B`` 等价。
    if lowered.startswith("br") and len(lowered) > 2:
        lowered = lowered[2:]
    return lowered


def normalize_bridge_key(value: object) -> str:
    """地名/桥梁编号的同义写法归一。

    ``桥A``、``A桥``、``Bridge A``、``BR-A`` 都归到 ``A``；``白龙江大桥``
    与 ``白龙江桥`` 都归到 ``白龙江``。仅用于判断"是不是同一处"，
    展示时仍保留登记时的桥梁编号。
    """

    return _strip_generic_bridge_words(clean_text(value))


def same_bridge(left: object, right: object) -> bool:
    a = normalize_bridge_key(left)
    b = normalize_bridge_key(right)
    return bool(a) and bool(b) and a == b


def normalize_segment(value: object) -> str:
    """段号归一：``t-03``、``T3``、``3段`` 视为同一个段。"""

    text = clean_text(value).casefold()
    text = re.sub(r"^(?:section|seg|segment)", "", text)
    compact = re.sub(r"[^0-9a-z]+", "", text)
    compact = compact.removesuffix("duan")
    if not compact:
        return ""
    if compact.startswith("t") and compact[1:].isdigit():
        return "T" + str(int(compact[1:]))
    if compact.isdigit():
        return str(int(compact))
    return compact.upper()


def same_segment(left: object, right: object) -> bool:
    a = normalize_segment(left)
    b = normalize_segment(right)
    return bool(a) and bool(b) and a == b


def device_key(value: object) -> str:
    return clean_text(value).casefold()


def installation_number(handoff_ref: object, device: object) -> str:
    """同文件 + 同设备得到稳定的装机编号，重交不会生成第二个编号。"""

    payload = f"{clean_text(handoff_ref)}|{device_key(device)}".encode("utf-8")
    return "INST-" + hashlib.sha256(payload).hexdigest()[:12].upper()


def split_install_reference(value: object) -> tuple[str | None, str | None]:
    """从 ``桥A/T3``、``桥A T3``、``T3`` 等写法解析桥梁与段号提示。

    返回值可能是 (bridge, None)、(None, segment) 或 (None, None)。
    这里只产生"提示"，归属是否成立仍由归档来源核实。
    """

    text = clean_text(value)
    if not text:
        return None, None

    # 先按明确分隔符拆分；连字符留在桥梁编号里（如 BR-A/T3）。
    parts = [part for part in re.split(r"[/|,，;；\s]+", text) if part]
    if len(parts) >= 2:
        return parts[0], parts[1]

    segment_only = re.search(r"(?:^|[\s/])([Tt]?\d+(?:\.\d+)?|[A-Za-z]?\d+(?:段)?)(?:$|[\s/])", text)
    if segment_only and normalize_segment(text) == normalize_segment(segment_only.group(1)):
        return None, segment_only.group(1)

    # ``桥A`` / ``A桥`` 单独出现时视为桥梁提示。
    bridge_only = re.fullmatch(r"(?:桥梁?)(\w+)|(\w+)桥", text)
    if bridge_only:
        return bridge_only.group(1) or bridge_only.group(2), None
    return text, None


def _known_bridge_variants(bridge: object) -> set[str]:
    raw = clean_text(bridge)
    if not raw:
        return set()
    variants = {
        raw.casefold(),
        raw.replace(" ", "").casefold(),
        normalize_bridge_key(raw),
    }
    # 桥梁编号前后缀（BR-7 / QL-1）与纯数字/字母编号要能互相匹配，
    # 但去掉前缀后的短串必须至少两位，避免 ``桥A`` 误配 ``A``。
    for prefix in ("br-", "br_", "br ", "bridge-", "bridge_", "bridge ", "ql-", "ql_"):
        if raw.casefold().startswith(prefix):
            variants.add(raw[len(prefix):].casefold())
    return {variant for variant in variants if variant}


def extract_bridge_hints(text: object, known_bridges: list[str]) -> set[str]:
    """从归档来源/文件名中提取桥梁提示。

    只认显式写法（桥A、A桥、BR-A、bridge B）或已登记桥梁编号的完整词元，
    自由文本里的任意字母（如 ARCHIVE 的 A）不算桥梁提示。
    """

    source = clean_text(text)
    if not source:
        return set()
    hints: set[str] = set()

    for match in re.finditer(r"(?:桥梁|桥)\s*([A-Za-z0-9][A-Za-z0-9_-]*)", source):
        hints.add(match.group(1))
    for match in re.finditer(r"([A-Za-z0-9][A-Za-z0-9_-]*)\s*桥", source):
        hints.add(match.group(1))
    for match in re.finditer(
        r"(?:BRIDGE|BR|QL)(?:[-_ ]|$)([A-Za-z0-9][A-Za-z0-9_-]*)",
        source,
        flags=re.IGNORECASE,
    ):
        # 前缀后必须有分隔符，避免把 ``BRIDGE`` 自身拆成 ``B``＋``RIDGE``；
        # ``A-T3-ARCH`` 里的 ARCH 只是归档编号，不会命中 BR/QL 前缀。
        hints.add(match.group(1))

    tokens = set(re.findall(r"[A-Za-z0-9一-鿿_-]+", source))
    agenda = {token.casefold() for token in tokens}
    compact_source = re.sub(r"[^0-9a-z一-鿿]", "", source.casefold())
    for bridge in known_bridges:
        for variant in _known_bridge_variants(bridge):
            if variant in agenda:
                hints.add(bridge)
                break
            # 已登记编号整串出现在压缩文本里（A-T3-ARCH 中的桥 A 由显式
            # "桥A" 捕获；这里只补足 ``BR-7`` 这类编号写法）。
            if len(variant) >= 2 and variant in compact_source:
                hints.add(bridge)
                break

    unique: list[str] = []
    for hint in hints:
        if not clean_text(hint):
            continue
        if any(same_bridge(hint, existing) for existing in unique):
            continue
        unique.append(hint)
    return set(unique)


def is_ambiguous_source(text: object) -> bool:
    """归档来源为空或明显不完整时不算证据。"""

    source = clean_text(text)
    if not source:
        return True
    placeholders = {"待补", "未归档", "归档不全", "缺失", "unknown", "n/a", "-", "--", "?"}
    return source.casefold() in placeholders
