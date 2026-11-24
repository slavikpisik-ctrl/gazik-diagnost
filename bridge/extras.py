"""Дополнительные пакеты, которые мост доставляет себе сам (человек просил: «всё скачай что надо»).

Сейчас это bleak - Bluetooth LE для ELM327 без COM-порта (Rokodil ScanX и др.). SETUP тоже
ставит его, но если SETUP не перезапускали, мост при старте на Windows ставит пакет в своё
окружение (.venv) фоном и один раз; после неудачи повторяет не чаще раза в 6 часов.
Итог - в logs/extras.json, понятный текст - в status() и adapters().
Мостов на ноуте бывает два сразу (Claude Desktop поднимает свой и для удалённого чата) - поэтому
установка идёт под межпроцессной блокировкой logs/<имя>.lock, второй мост ждёт итога первого.
"""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional

PACKAGES = {"bleak": "bleak>=0.21"}
RETRY_AFTER = 6 * 3600
TIMEOUT = 300.0

_state: Dict[str, str] = {}          # имя -> "ok" / "installing" / "failed: ..."
_lock = threading.Lock()


def importable(name: str) -> bool:
    importlib.invalidate_caches()
    try:
        importlib.import_module(name)
        return True
    except Exception:                  # нет пакета или он сломан
        return False


def state(name: str) -> str:
    with _lock:
        return _state.get(name, "")


def _set(name: str, value: str) -> None:
    with _lock:
        _state[name] = value


def _journal(home: Path) -> Path:
    return home / "logs" / "extras.json"


def last_attempt(home: Path, name: str) -> Optional[dict]:
    try:
        data = json.loads(_journal(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    item = data.get(name)
    return item if isinstance(item, dict) else None


def _record(home: Path, name: str, result: str) -> None:
    path = _journal(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        data = {}
    data[name] = {"result": result, "t": time.time(), "v": _version()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:
        return "?"


def blocks_retry(last: Optional[dict]) -> bool:
    """Неудача недавно - не повторять. Записи старше 1.11.3 (без "v") не держат: там была гонка двух мостов."""
    return bool(last and last.get("result") != "ok" and last.get("v")
                and time.time() - float(last.get("t", 0)) < RETRY_AFTER)


LOCK_STALE = 600.0


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс. На Windows НЕ os.kill(pid, 0) - там это убийство процесса."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        h = k.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5        # нет доступа - значит процесс есть
        try:
            code = wintypes.DWORD()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259                   # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _holder(lock: Path) -> int:
    try:
        return int(lock.read_text(encoding="ascii").strip() or 0)
    except (OSError, ValueError):
        return 0


def _lock_dead(lock: Path, stale: float) -> bool:
    """Блокировку бросили: старая или процесс-держатель умер (мост перезапустили посреди установки)."""
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return False
    if age > stale:
        return True
    pid = _holder(lock)
    return age > 2.0 and pid != os.getpid() and not _pid_alive(pid)


def acquire(home: Path, name: str, stale: float = LOCK_STALE) -> Optional[Path]:
    """Межпроцессная блокировка файлом. None - держит другой живой мост."""
    lock = home / "logs" / f"{name}.lock"
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    for _ in range(3):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _lock_dead(lock, stale):
                try:
                    lock.unlink()
                except OSError:
                    pass
                continue
            return None
        except OSError:
            return None
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        return lock
    return None


def release(lock: Optional[Path]) -> None:
    if lock is None:
        return
    try:
        lock.unlink()
    except OSError:
        pass


def _await_other(home: Path, name: str, ready: Callable[[], bool], timeout: float,
                 poll: float = 1.0) -> str:
    """Ставит другой мост: ждать его итога (готово / его запись в журнале / снятая блокировка)."""
    lock = home / "logs" / f"{name}.lock"
    end = time.time() + timeout
    while time.time() < end:
        if ready():
            return "ok"
        if not lock.exists() or _lock_dead(lock, LOCK_STALE):
            break
        time.sleep(poll)
    if ready():
        return "ok"
    last = last_attempt(home, name) or {}
    return str(last.get("result") or "failed: другой мост не закончил установку")


def install(name: str, home: Path, runner: Callable = subprocess.run, timeout: float = TIMEOUT) -> str:
    """Поставить пакет в окружение моста (тем же python). Итог: 'ok' или 'failed: ...'."""
    _set(name, "installing")
    lock = acquire(home, name)
    if lock is None:
        result = _await_other(home, name, lambda: importable(name), timeout)
        lock = None if result == "ok" else acquire(home, name)
        if lock is None:
            _set(name, result)
            return result
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = runner([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q",
                       PACKAGES[name]],
                      stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
                      creationflags=flags)        # stdin/stdout моста - это канал MCP: не трогать
        if proc.returncode == 0 and importable(name):
            result = "ok"
        else:
            lines = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()
            result = "failed: " + (lines[-1].strip()[:200] if lines else f"pip вернул {proc.returncode}")
    except subprocess.TimeoutExpired:
        result = f"failed: pip не уложился в {timeout / 60:.0f} мин"
    except Exception as exc:
        result = f"failed: {exc}"
    finally:
        release(lock)
    _set(name, result)
    _record(home, name, result)
    return result


def ensure_background(home: Path, names: Iterable[str] = ("bleak",),
                      runner: Callable = subprocess.run) -> None:
    """При старте моста: чего нет - поставить фоном (после неудачи - не чаще раза в 6 ч)."""
    for name in names:
        if importable(name):
            _set(name, "ok")
            continue
        last = last_attempt(home, name)
        if blocks_retry(last):
            _set(name, str(last.get("result")))
            continue
        _set(name, "installing")
        threading.Thread(target=install, args=(name, home, runner), name=f"pip-{name}", daemon=True).start()


# Python 32 бит для помощника J2534 (драйверы Сканматика и многих других - 32-битные, а мост - 64):
# «встраиваемый» Python с python.org - просто архив, без установки, прав и реестра. Кладём в .py32.
PY32 = {"url": "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-win32.zip",
        "md5": "31e7648158376e92a4463aa6f22a78e1", "dir": ".py32"}


def _py32_ready(target: Path) -> bool:
    return (target / "python.exe").is_file()


def install_embedded_python(home: Path, opener: Optional[Callable] = None, timeout: float = 120.0) -> str:
    """Скачать и разложить встраиваемый Python 32 бит. Итог: 'ok' или 'failed: ...'.
    Под блокировкой: второй мост не трогает распаковку первого, а ждёт её итога."""
    import hashlib
    import io
    import shutil
    import zipfile
    _set("python32", "installing")
    target = home / PY32["dir"]
    if _py32_ready(target):
        _set("python32", "ok")
        return "ok"
    lock = acquire(home, "python32")
    if lock is None:
        result = _await_other(home, "python32", lambda: _py32_ready(target), timeout + 60)
        lock = None if result == "ok" else acquire(home, "python32")
        if lock is None:
            _set("python32", result)
            _forget()
            return result
    part = home / f"{PY32['dir']}.part{os.getpid()}"
    try:
        if _py32_ready(target):          # пока ждали блокировку, другой мост уже поставил
            result = "ok"
        else:
            if opener is None:
                import urllib.request
                opener = urllib.request.urlopen
            with opener(PY32["url"], timeout=timeout) as resp:
                data = resp.read()
            md5 = hashlib.md5(data).hexdigest()
            if md5 != PY32["md5"]:
                result = f"failed: контрольная сумма архива не сошлась ({md5})"
            else:
                shutil.rmtree(part, ignore_errors=True)
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    names = z.namelist()
                    z.extractall(part)
                exe = next((p for p in part.rglob("python.exe") if p.is_file()), None)
                if exe is None:
                    head = ", ".join(names[:6]) or "пусто"
                    result = f"failed: python.exe после распаковки не найден (в архиве: {head})"
                else:
                    shutil.rmtree(target, ignore_errors=True)
                    exe.parent.rename(target)
                    result = "ok" if _py32_ready(target) else "failed: python.exe пропал после переноса"
    except Exception as exc:
        result = "ok" if _py32_ready(target) else f"failed: {exc}"
    finally:
        shutil.rmtree(part, ignore_errors=True)
        release(lock)
    _set("python32", result)
    _record(home, "python32", result)
    _forget()
    return result


def _forget() -> None:
    try:
        from .transports import j2534
        j2534.forget_python_cache()
    except Exception:
        pass


def ensure_j2534_helper(home: Path, devices: Optional[list] = None,
                        installer: Callable = install_embedded_python) -> None:
    """Есть J2534 только 32 бит, мост 64 бит и подходящего Python нет - скачать его фоном."""
    from .transports import j2534
    if j2534.python_bits() != 64:
        return
    devs = j2534.list_devices() if devices is None else devices
    if not any(d.get("dll_bits") == 32 and not d.get("usable") for d in devs):
        return
    last = last_attempt(home, "python32")
    if blocks_retry(last):
        _set("python32", str(last.get("result")))
        return
    _set("python32", "installing")
    threading.Thread(target=installer, args=(home,), name="py32", daemon=True).start()


def describe(name: str) -> str:
    """Короткий текст для человека: '' если всё хорошо или ещё не пробовали."""
    s = state(name)
    if s == "installing" and name == "python32":
        return "докачиваю Python 32 бит для драйвера (python.org, ~10 МБ) - повтори через минуту"
    if s == "installing":
        return "ставлю сам (пакет bleak из интернета) - минуту-две, потом спроси adapters() ещё раз"
    if s.startswith("failed"):
        return f"сам не поставился ({s[8:]}) - запусти SETUP заново"
    return ""
