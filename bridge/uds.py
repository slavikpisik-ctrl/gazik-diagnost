"""UDS (ISO 14229) и родственный KWP2000: названия сервисов, отказы, ошибки (DTC).

Здесь только открытый стандарт: "грамматика", общая для всех марок.
Номера параметров и процедур конкретной марки лежат в brands/<марка>/.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from . import dtc_text

# --- сервисы ---------------------------------------------------------------
SERVICES_RU: Dict[int, str] = {
    0x10: "смена диагностической сессии",
    0x11: "сброс блока",
    0x12: "чтение стоп-кадра (KWP)",
    0x14: "стирание ошибок",
    0x17: "чтение статуса ошибки (KWP)",
    0x18: "чтение ошибок (KWP)",
    0x19: "чтение ошибок",
    0x1A: "чтение идентификации блока (KWP)",
    0x20: "завершение сессии (KWP)",
    0x21: "чтение блока данных (KWP)",
    0x22: "чтение параметра",
    0x23: "чтение памяти по адресу",
    0x24: "чтение масштаба параметра",
    0x27: "доступ по ключу (security access)",
    0x28: "управление обменом блока",
    0x29: "аутентификация",
    0x2A: "периодическая выдача параметров",
    0x2C: "динамическое описание параметра",
    0x2E: "запись параметра",
    0x2F: "управление исполнительным механизмом",
    0x30: "управление исполнительным механизмом (KWP)",
    0x31: "процедура (routine)",
    0x32: "остановка процедуры (KWP)",
    0x33: "результат процедуры (KWP)",
    0x34: "запрос загрузки (прошивка)",
    0x35: "запрос выгрузки (чтение прошивки)",
    0x36: "передача данных (прошивка)",
    0x37: "завершение передачи (прошивка)",
    0x38: "передача файла",
    0x3B: "запись блока данных (KWP)",
    0x3D: "запись памяти по адресу",
    0x3E: "tester present (я на связи)",
    0x85: "управление записью ошибок",
    0x86: "реакция на событие",
    0x87: "управление скоростью связи",
}

# --- отрицательные ответы (NRC) -------------------------------------------
NRC_RU: Dict[int, str] = {
    0x10: "общий отказ",
    0x11: "сервис не поддерживается",
    0x12: "подфункция не поддерживается",
    0x13: "неверная длина или формат запроса",
    0x14: "ответ слишком длинный",
    0x21: "блок занят, повторить позже",
    0x22: "условия не выполнены",
    0x24: "нарушен порядок запросов",
    0x25: "нет ответа от подчинённого узла",
    0x26: "неисправность мешает выполнить запрос",
    0x31: "запрос вне допустимого диапазона (такого параметра/процедуры нет)",
    0x33: "доступ запрещён (нужен ключ или авторизация)",
    0x34: "требуется аутентификация",
    0x35: "неверный ключ",
    0x36: "превышено число попыток ключа",
    0x37: "не истекла задержка после неверного ключа",
    0x70: "загрузка/выгрузка отклонена",
    0x71: "передача данных приостановлена",
    0x72: "сбой программирования",
    0x73: "неверный номер блока данных",
    0x78: "запрос принят, ответ готовится (ждать)",
    0x7E: "подфункция недоступна в текущей сессии",
    0x7F: "сервис недоступен в текущей сессии",
    0x81: "обороты слишком высокие",
    0x82: "обороты слишком низкие",
    0x83: "двигатель работает",
    0x84: "двигатель не работает",
    0x85: "двигатель работал слишком мало",
    0x86: "температура слишком высокая",
    0x87: "температура слишком низкая",
    0x88: "скорость слишком высокая",
    0x89: "скорость слишком низкая",
    0x8A: "педаль газа нажата слишком сильно",
    0x8B: "педаль газа нажата слишком слабо",
    0x8C: "коробка не в нейтрали",
    0x8D: "коробка не на передаче",
    0x8F: "педаль тормоза не нажата",
    0x90: "селектор не в положении P",
    0x91: "блокировка гидротрансформатора включена",
    0x92: "напряжение слишком высокое",
    0x93: "напряжение слишком низкое",
}

# --- стандартные параметры идентификации (ISO 14229-1, приложение C) --------
IDENT_DIDS: Dict[int, str] = {
    0xF187: "номер запчасти",
    0xF189: "версия ПО",
    0xF191: "номер железа",
    0xF197: "название системы",
    0xF18C: "серийный номер",
    0xF190: "VIN",
    0xF19E: "файл описания (ODX)",
}

DTC_STATUS_BITS = [
    (0x01, "активна сейчас"),
    (0x02, "проявлялась в этой поездке"),
    (0x04, "ожидает подтверждения"),
    (0x08, "подтверждена (сохранена)"),
    (0x10, "проверка не завершена после сброса"),
    (0x20, "проявлялась после сброса"),
    (0x40, "проверка не завершена в этой поездке"),
    (0x80, "горит лампа"),
]


@dataclass
class UdsResult:
    """Разобранный ответ блока."""
    ok: bool
    sid: int
    data: bytes = b""          # ответ целиком
    nrc: Optional[int] = None

    @property
    def nrc_text(self) -> str:
        if self.nrc is None:
            return ""
        return NRC_RU.get(self.nrc, "неизвестный код отказа")

    def describe(self) -> str:
        if self.ok:
            return "ответ положительный: " + hexs(self.data)
        if self.nrc is None:
            return f"ответ не соответствует запросу: {hexs(self.data)}"
        return f"ОТКАЗ 0x{self.nrc:02X}: {self.nrc_text} (ответ {hexs(self.data)})"


@dataclass
class Dtc:
    """Одна ошибка из ответа UDS 19 02."""
    raw: bytes                 # 3 байта
    status: int

    @property
    def code(self) -> str:
        """Вид как в дилерском сканере: P0301 00 (код + тип неисправности)."""
        return f"{dtc2_to_sae(self.raw[0], self.raw[1])} {self.raw[2]:02X}"

    @property
    def flags(self) -> List[str]:
        return [name for bit, name in DTC_STATUS_BITS
                if self.status & bit and bit in (0x01, 0x04, 0x08, 0x80)]

    def describe(self) -> str:
        flags = ", ".join(self.flags) or "пассивна"
        sae = dtc2_to_sae(self.raw[0], self.raw[1])
        text = dtc_text.describe(sae)
        kind = dtc_text.FTB.get(self.raw[2])
        if kind:
            text += f"; {kind}"
        return (f"{self.code} - {text} "
                f"(сырой {self.raw.hex().upper()}, статус 0x{self.status:02X}: {flags})")


def hexs(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def parse_hex(text: str) -> bytes:
    """'22 F1 87' / '22F187' / '0x22,0xF1' -> bytes. Бросает ValueError."""
    cleaned = text.replace("0x", " ").replace("0X", " ")
    for ch in ",;:-_":
        cleaned = cleaned.replace(ch, " ")
    parts = cleaned.split()
    if not parts:
        raise ValueError("пустая строка вместо байтов")
    out = bytearray()
    for part in parts:
        if len(part) % 2:
            raise ValueError(f"нечётное число hex-цифр: '{part}'")
        try:
            out.extend(bytes.fromhex(part))
        except ValueError:
            raise ValueError(f"это не hex: '{part}'") from None
    return bytes(out)


def dtc2_to_sae(b0: int, b1: int) -> str:
    """Два байта кода -> P0301 / C1234 / B.... / U...."""
    letter = "PCBU"[(b0 >> 6) & 0x03]
    return f"{letter}{(b0 >> 4) & 0x03}{b0 & 0x0F:X}{b1 >> 4:X}{b1 & 0x0F:X}"


def service_name(sid: int) -> str:
    return SERVICES_RU.get(sid, f"неизвестный сервис 0x{sid:02X}")


def describe_request(payload: bytes) -> str:
    """Человеческое описание запроса тестера."""
    if not payload:
        return "пусто"
    sid = payload[0]
    name = service_name(sid)
    if sid == 0x10 and len(payload) >= 2:
        sub = payload[1] & 0x7F
        kinds = {0x01: "обычная", 0x02: "программирование", 0x03: "расширенная"}
        return f"{name}: {kinds.get(sub, f'особая 0x{sub:02X}')}"
    if sid in (0x22, 0x2E) and len(payload) >= 3:
        did = (payload[1] << 8) | payload[2]
        extra = f" ({IDENT_DIDS[did]})" if did in IDENT_DIDS else ""
        tail = f", данные {hexs(payload[3:])}" if sid == 0x2E and len(payload) > 3 else ""
        return f"{name} 0x{did:04X}{extra}{tail}"
    if sid == 0x31 and len(payload) >= 4:
        kinds = {0x01: "старт", 0x02: "стоп", 0x03: "запрос результата"}
        rid = (payload[2] << 8) | payload[3]
        tail = f", параметры {hexs(payload[4:])}" if len(payload) > 4 else ""
        return f"{name} 0x{rid:04X}: {kinds.get(payload[1], hex(payload[1]))}{tail}"
    if sid == 0x27 and len(payload) >= 2:
        step = "запрос зерна (seed)" if payload[1] % 2 else "отправка ключа"
        return f"{name}: {step}, уровень 0x{payload[1]:02X}"
    if sid == 0x19 and len(payload) >= 2:
        return f"{name}, подфункция 0x{payload[1]:02X}"
    if sid == 0x2F and len(payload) >= 3:
        did = (payload[1] << 8) | payload[2]
        return f"{name} 0x{did:04X}, параметры {hexs(payload[3:])}"
    if sid in (0x1A, 0x21, 0x30, 0x3B) and len(payload) >= 2:
        tail = f", данные {hexs(payload[2:])}" if len(payload) > 2 else ""
        return f"{name} 0x{payload[1]:02X}{tail}"
    if sid == 0x01 and len(payload) >= 2:
        return f"OBD: живые данные, PID 0x{payload[1]:02X}"
    if sid in (0x03, 0x07, 0x0A):
        return "OBD: чтение ошибок"
    if sid == 0x04:
        return "OBD: стирание ошибок"
    if sid == 0x09 and len(payload) >= 2:
        return f"OBD: сведения об автомобиле, 0x{payload[1]:02X}"
    return name


def parse_response(request: bytes, response: bytes) -> UdsResult:
    """Сопоставить ответ с запросом."""
    sid = request[0] if request else 0
    if not is_response_to(request, response):
        return UdsResult(ok=False, sid=sid, data=response, nrc=None)
    if response[0] == 0x7F:
        return UdsResult(ok=False, sid=sid, data=response, nrc=response[2])
    return UdsResult(ok=True, sid=sid, data=response)


def is_response_to(request: bytes, response: bytes) -> bool:
    """Относится ли ответ к этому запросу (плюс или отказ)."""
    if not request or not response:
        return False
    if response[0] == 0x7F:
        return len(response) >= 3 and response[1] == request[0]
    if response[0] != ((request[0] + 0x40) & 0xFF):
        return False
    if request[0] == 0x22 and len(request) == 3:
        # При чтении одного DID блок повторяет его в ответе. Предыдущий DID мог запоздать.
        return response[1:3] == request[1:3]
    return True


def decode_dtcs_19_02(response: bytes) -> List[Dtc]:
    """Ответ на 19 02 <маска>: 59 02 <доступная маска> (3 байта кода + статус)*."""
    if len(response) < 3 or response[0] != 0x59:
        return []
    body = response[3:]
    return [Dtc(raw=bytes(body[i:i + 3]), status=body[i + 3])
            for i in range(0, len(body) - 3, 4)]


def decode_text(data: bytes) -> str:
    """Данные параметра: если это текст - текстом, иначе hex."""
    stripped = data.rstrip(b"\x00 \xff")
    if stripped and all(0x20 <= b < 0x7F for b in stripped):
        return stripped.decode("ascii").strip()
    return hexs(data)
