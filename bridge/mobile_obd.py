"""Снимок с iPhone. Только разбор ответов ELM (ATH1, ATS1), без транспорта и сессии MCP."""
from __future__ import annotations

import re
import time

from . import diagnose, dtc_text, obd2
from .isotp import Reassembler, build_frames

# Жёстко заданный набор на обеих сторонах. На телефон команды из сети не приходят.
READS = ("03", "07", "010C", "0105", "0142", "0106", "0107", "0103",
         "010B", "0110", "011F", "010D")
CAN_HEADER = re.compile(r"(7E[89A-F]|18DAF1[0-9A-F]{2})((?:[0-9A-F]{2}){2,8})")


def _replies(command: str, raw: str, extended: bool):
    """ISO-TP по каждому адресу отдельно. Повреждённый ответ не означает ноль ошибок."""
    packets = Reassembler()
    complete = {}
    invalid = set()
    for line in raw.upper().splitlines():
        line = "".join(line.split())
        if not line or line == command:
            continue
        match = CAN_HEADER.fullmatch(line)
        if not match:
            # Например, BUFFER FULL после части ответа. Не доверяем этому запросу.
            return {}
        ecu, data = int(match[1], 16), bytes.fromhex(match[2])
        if (ecu > 0x7FF) != extended:
            continue
        kind = data[0] >> 4
        if (ecu in complete or kind not in (0, 1, 2) or
                (kind == 1 and len(data) != 8)):
            invalid.add(ecu)
            continue
        msg = packets.feed(0, ecu, data)
        if msg is None:
            continue
        p = msg.payload
        if command in ("03", "07"):
            if len(p) < 2 or p[0] != int(command, 16) + 0x40 or len(p) != 2 + p[1] * 2:
                continue
            codes = obd2.decode_dtc_payload(p, is_can=True)
            if len(codes) == p[1]:
                complete[ecu] = codes
        else:
            pid = int(command[2:], 16)
            if p[:2] == bytes((0x41, pid)) and len(p) == 2 + obd2.pid_len(pid):
                complete[ecu] = p[2:]
    return {addr: value for addr, value in complete.items() if addr not in invalid}


def _report(ecu: int, data: dict) -> dict:
    live = {}
    sensors = []
    for command in READS[2:]:
        if command not in data or command == "0103":
            continue
        key = command[2:]
        name, value, unit = obd2.decode_pid(int(key, 16), data[command])
        live[key] = value
        sensors.append(dict(id=key, name=name, value=value, unit=unit))
    rpm = live.get("0C")
    # Без оборотов нельзя судить о просадке на заглушенном моторе.
    if rpm is None or 0 < rpm <= 400:
        live.pop("42", None)
    stored = data.get("03", [])
    pending = [c for c in data.get("07", []) if c not in stored]
    stage = "off" if not rpm else ("2500" if 2000 <= rpm <= 3000 else "idle")
    snap = diagnose.Snapshot(ts=time.time(), stage=stage,
                             stored=stored, pending=pending, live=live,
                             fuel_status=data["0103"][0] if "0103" in data else None)
    report = diagnose.analyze(snap)

    def codes(mode):
        if mode not in data:
            return None
        return [dict(code=c, text=dtc_text.describe(c)) for c in data[mode]]

    return dict(ecu=f"{ecu:X}", stored=codes("03"), pending=codes("07"), sensors=sensors,
                facts=report.facts,
                causes=[dict(title=diagnose.CAUSES[key][0], why=why) for key, _, why in report.causes],
                plan=[dict(check=check, good=good, bad=bad) for _, check, good, bad in report.plan])


def analyze(packet: dict) -> dict:
    if not isinstance(packet, dict) or set(packet) != {"protocol", "answers"}:
        raise ValueError("Нужен один снимок ScanX.")
    proto, answers = packet["protocol"], packet["answers"]
    if proto not in ("6", "7", "8", "9"):
        raise ValueError("Эта версия работает с OBD-II по CAN.")
    if not isinstance(answers, dict) or set(answers) != set(READS):
        raise ValueError("Неверный набор запросов OBD-II.")
    blocks = {}
    for command in READS:
        raw = answers[command]
        if not isinstance(raw, str) or not raw.isascii() or len(raw) > 8192:
            raise ValueError("Неверный формат ответа ScanX.")
        for ecu, value in _replies(command, raw, proto in ("7", "9")).items():
            blocks.setdefault(ecu, {})[command] = value
    if not blocks:
        raise ValueError("Нет полных ответов ЭБУ. Проверь зажигание и разъём ScanX.")
    return {"blocks": [_report(ecu, blocks[ecu]) for ecu in sorted(blocks)]}


def demo_packet() -> dict:
    """Штатный эмулятор моста, включая отдельный ответ коробки."""
    from .transports.sim import apply_fault, demo_car
    car = demo_car()
    apply_fault(car, "leak")
    answers = {}
    for command in READS:
        lines = []
        for name in ("engine", "gearbox"):
            ecu = car.ecu(name)
            for reply in ecu.handle(bytes.fromhex(command), functional=True):
                for frame in build_frames(reply):
                    lines.append(f"{ecu.resp_id:X} " + frame.hex(" ").upper())
        answers[command] = "\r".join(lines) or "NO DATA"
    return dict(protocol="6", answers=answers)
