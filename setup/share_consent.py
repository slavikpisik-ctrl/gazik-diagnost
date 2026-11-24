"""Записать согласие делиться опытом: python setup/share_consent.py <корень> да|нет"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bridge import share  # noqa: E402

if __name__ == "__main__":
    share.set_consent(Path(sys.argv[1]), sys.argv[2].strip().lower() in ("да", "yes", "y", "д"))
    print("Делиться опытом:", "да" if share.consent(Path(sys.argv[1])) else "нет", "(поменять: попроси ИИ, инструмент share)")
