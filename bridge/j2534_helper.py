"""Помощник J2534 другой разрядности: мост 64 бит, а драйвер адаптера 32 бит (Сканматик и др.).

64-битный процесс не может загрузить 32-битную DLL. Поэтому мост запускает этот файл
32-битным Python (хватает стандартной библиотеки - подходит и «встраиваемый» Python с
python.org, который мост скачивает сам) и шлёт ему по строке JSON на вызов:
    {"id": 1, "m": "connect", "a": [...]}  ->  {"id": 1, "r": ...} или {"id": 1, "e": {...}}
Сообщение PtMsg ходит словарём {"p", "d" (hex), "rx", "tx", "ts"}. Конец stdin - конец работы.
Первая строка помощника - готовность: {"ready": true, "bits": 32} или {"ready": false, "error": ...}.
"""
from __future__ import annotations

import json
import struct
import sys
from typing import Callable, List, Optional

METHODS = {"open", "close", "connect", "disconnect", "read_msgs", "write_msgs", "start_filter",
           "stop_filter", "clear_rx", "fast_init", "five_baud_init", "read_vbatt", "read_version",
           "set_config", "funct_table"}


def msg_to_dict(m) -> dict:
    return {"p": m.protocol, "d": bytes(m.data).hex(), "rx": m.rx_status, "tx": m.tx_flags, "ts": m.timestamp,
            "x": getattr(m, "extra", 0)}


def dict_to_msg(d: Optional[dict]):
    from .transports.j2534 import PtMsg
    if d is None:
        return None
    return PtMsg(protocol=int(d["p"]), data=bytes.fromhex(d.get("d", "")), rx_status=int(d.get("rx", 0)),
                 tx_flags=int(d.get("tx", 0)), timestamp=int(d.get("ts", 0)), extra=int(d.get("x", 0)))


def call(api, method: str, args: List):
    """Один вызов API с переводом аргументов и результата из/в JSON."""
    if method not in METHODS:
        raise ValueError(f"метод {method} помощнику не положен")
    if method == "write_msgs":
        args = [args[0], [dict_to_msg(x) for x in args[1]], args[2]]
    elif method == "start_filter":
        args = [args[0], args[1], dict_to_msg(args[2]), dict_to_msg(args[3]), dict_to_msg(args[4])]
    elif method == "fast_init":
        args = [args[0], dict_to_msg(args[1])]
    res = getattr(api, method)(*args)
    if method == "read_msgs":
        return [msg_to_dict(x) for x in res]
    if method == "fast_init":
        return msg_to_dict(res)
    if method == "five_baud_init":
        return bytes(res).hex()
    if method == "read_version":
        return list(res)
    return res


def serve(api, lines, write: Callable[[str], None]) -> None:
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        rid = req.get("id")
        try:
            write(json.dumps({"id": rid, "r": call(api, req.get("m", ""), req.get("a") or [])}))
        except Exception as exc:              # J2534Error несёт код - вернём и его
            write(json.dumps({"id": rid, "e": {"code": getattr(exc, "code", None),
                                               "msg": str(exc) or type(exc).__name__}}))


def main(argv: List[str], api_factory: Optional[Callable] = None) -> int:
    out = sys.stdout

    def write(text: str) -> None:
        out.write(text + "\n")
        out.flush()

    dll = argv[1] if len(argv) > 1 else ""
    try:
        if api_factory is None:
            import os
            from .transports.j2534 import J2534Api, prepare_dll_search
            extra = [d for d in os.environ.get("GAZIK_DLL_DIRS", "").split(os.pathsep) if d]
            prepare_dll_search(([os.path.dirname(dll)] if dll else []) + extra)
            api_factory = J2534Api
        api = api_factory(dll)
    except Exception as exc:
        write(json.dumps({"ready": False, "error": str(exc) or type(exc).__name__}))
        return 1
    write(json.dumps({"ready": True, "bits": struct.calcsize("P") * 8}))
    serve(api, sys.stdin, write)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
