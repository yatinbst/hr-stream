import re


class InvalidRange(ValueError):
    pass


def parse_range_header(value: str | None, size: int) -> tuple[int, int]:
    """Return inclusive byte offsets; reject malformed and multi-range requests."""
    if size < 0:
        raise ValueError("File size cannot be negative")
    if value is None:
        return (0, max(0, size - 1))
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip())
    if not match or size == 0:
        raise InvalidRange("Invalid byte range")
    first, last = match.groups()
    if not first and not last:
        raise InvalidRange("Invalid byte range")
    if not first:
        suffix_length = int(last)
        if suffix_length <= 0:
            raise InvalidRange("Invalid byte range")
        return (max(0, size - suffix_length), size - 1)
    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or end < start:
        raise InvalidRange("Unsatisfiable byte range")
    return (start, min(end, size - 1))
