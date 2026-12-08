import json
import sys
from pathlib import Path

MAX_OUTPUT = 16 * 1024**2
MAX_SECTIONS = 10_000
MAX_LOCATION = 240


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from documents import ReadingLimitError, sections

    suffix, source = sys.argv[1:]
    if suffix not in {".pdf", ".epub"}:
        return 10
    try:
        rows = bytearray(b"[")
        for number, (location, text) in enumerate(sections(Path(source).read_bytes(), suffix), 1):
            if number > MAX_SECTIONS:
                return 11
            value = json.dumps((location[:MAX_LOCATION], text), ensure_ascii=False).encode("utf-8")
            if len(rows) + len(value) + 1 + (number > 1) > MAX_OUTPUT:
                return 11
            if number > 1:
                rows.extend(b",")
            rows.extend(value)
        rows.extend(b"]")
        sys.stdout.buffer.write(rows)
        return 0
    except ReadingLimitError:
        return 11
    except Exception:
        return 10


if __name__ == "__main__":
    raise SystemExit(main())
