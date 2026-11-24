"""Money handling. All amounts are integer paise (1 rupee = 100 paise).

Floats are never used for money: 0.1 + 0.2 != 0.3 in floating point, and a
one-paisa error is exactly the kind of bug this project hunts (loophole L5).
"""

import re

_RUPEE_TEXT = re.compile(r"\d+(\.\d{1,2})?")


def parse_rupees(text: str) -> int:
    """Strictly parse a rupee amount like "8000" or "5000.99" into paise.

    Rejects anything that is not a plain positive number with at most two
    decimal places: "", "-50", "100.005", "1e3", "1,000", "NaN", "0.00".
    """
    if not isinstance(text, str) or not _RUPEE_TEXT.fullmatch(text.strip()):
        raise ValueError(f"not a valid rupee amount: {text!r}")
    rupees, _, paise = text.strip().partition(".")
    value = int(rupees) * 100 + int(paise.ljust(2, "0") or "0")
    if value <= 0:
        raise ValueError(f"amount must be greater than zero: {text!r}")
    return value


def to_rupee_str(paise: int) -> str:
    """Paise -> the API/YAML string form, e.g. 500099 -> "5000.99"."""
    sign = "-" if paise < 0 else ""
    rupees, rest = divmod(abs(paise), 100)
    return f"{sign}{rupees}.{rest:02d}"


def format_inr(paise: int) -> str:
    """Paise -> display form with Indian digit grouping, e.g. 15000000 -> "₹1,50,000.00"."""
    sign = "-" if paise < 0 else ""
    rupees, rest = divmod(abs(paise), 100)
    digits = str(rupees)
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    grouped = ",".join(groups + [tail])
    return f"{sign}₹{grouped}.{rest:02d}"
