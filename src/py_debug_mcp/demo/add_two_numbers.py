"""Small target script for the py-debug-mcp mystery-number demo."""

from __future__ import annotations

from pathlib import Path


def _read_int(path: Path) -> int:
    return int(path.read_text(encoding="utf-8").strip())


def main() -> None:
    b = _read_int(Path.home() / "mystery_number.txt")
    a = _read_int(Path.home() / "mystery_addend.txt")
    _ = (a, b)

    print("computation complete")  # BP:MYSTERY_DONE


if __name__ == "__main__":
    main()
