"""Общая настройка тестов: корень проекта в путях импорта."""
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def home(tmp_path):
    """Временная копия проекта: словари марок есть, логи пишутся во временную папку."""
    shutil.copytree(ROOT / "brands", tmp_path / "brands")
    return tmp_path
