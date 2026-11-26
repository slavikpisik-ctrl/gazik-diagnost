"""Газик Диагност: мост между ИИ и диагностическими адаптерами (ELM327, J2534)."""
import os as _os

__version__ = "1.19.0"
TITLE = "Газик Диагност"

# Раньше программа звалась «Автодиаг»: переменные AUTODIAG_* понимаем как GAZIK_* (и наоборот),
# чтобы старый пускач на ноутбуке и новые файлы работали вместе, пока не перезапустят установщик.
for _k, _v in list(_os.environ.items()):
    if _k.startswith("AUTODIAG_"):
        _os.environ.setdefault("GAZIK_" + _k[9:], _v)
    elif _k.startswith("GAZIK_"):
        _os.environ.setdefault("AUTODIAG_" + _k[6:], _v)
