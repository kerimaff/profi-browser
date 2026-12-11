"""Rate and eligibility rules for structured fields from a Profi.ru order."""
import re
from fractions import Fraction

EXCLUDED = re.compile(
    r"\b(?:только\s+очно|егэ|олимпиад\w*|студент\w*|взросл\w*)\b|\b(?:10|11)\s*"
    r"(?:[–—-]\s*11\s*)?(?:-?й\s*)?класс", re.I,
)
SUBJECT = re.compile(r"\b(?:математик\w*|алгебр\w*|геометр\w*|информатик\w*|физик\w*)\b", re.I)


def quote(subject, description, grade, online, commission, budget=None, minutes=60, lower=None):
    """Return rubles per hour, or None when the order is ineligible or ambiguous."""
    if not SUBJECT.search(subject) or EXCLUDED.search(f"{subject} {description}") or online is not True:
        return None
    if type(commission) is not int or not 0 <= commission <= 6000:
        return None
    oge = bool(re.search(r"\bогэ\b", f"{subject} {description}", re.I))
    if grade is not None and (type(grade) is not int or grade not in range(5, 10)):
        return None
    if not oge and grade is None:
        return None
    upper_level = oge or grade == 9
    minimum = 1400 if upper_level else 1200
    if budget is None:
        return 1500 if upper_level else 1300
    if type(budget) is not int or budget <= 0 or minutes not in (30, 60, 90):
        return None
    if lower is not None:
        if not 0 < lower <= budget or budget < minimum:
            return None
        midpoint_rounded = ((lower + budget + 100) // 200) * 100
        return min(budget, max(minimum, lower, midpoint_rounded))
    hourly = Fraction(budget * 60, minutes)
    if hourly < minimum:
        return None
    return max(minimum, int((hourly - 100) // 100) * 100)


def parse_budget(label, *, default_minutes=None):
    """Return a known ceiling and its duration. Reject lower bounds and unknown units."""
    label = " ".join(label.split()).casefold()
    if label in {"бюджет не указан", "по договорённости", "по договоренности"}:
        return None, 60
    match = re.fullmatch(
        r"(?:до |[0-9][0-9 ]*\s*[–—-]\s*)([0-9][0-9 ]*)\s*₽\s*"
        r"(?:(?:/\s*(ч|час)|за\s+(час|30\s*мин(?:ут)?|60\s*мин(?:ут)?|90\s*мин(?:ут)?)))?",
        label,
    )
    if not match:
        raise ValueError("нет однозначного потолка и длительности")
    unit = match[2] or match[3]
    if not unit:
        if default_minutes not in (30, 60, 90):
            raise ValueError("единица оплаты не подтверждена")
        return int(match[1].replace(" ", "")), default_minutes
    duration = re.match(r"\d+", unit)
    return int(match[1].replace(" ", "")), int(duration[0]) if duration else 60


def parse_hourly_budget(label):
    """Use the displayed amount as an hourly rate regardless of the suffix."""
    label = " ".join(label.split()).casefold()
    if label in {"бюджет не указан", "по договорённости", "по договоренности"}:
        return None, 60, None
    match = re.fullmatch(
        r"(?:до |от |([0-9][0-9 ]*)\s*[–—-]\s*)?([0-9][0-9 ]*)\s*₽"
        r"(?:\s*(?:/\s*(?:ч|час|\d+\s*мин(?:ут)?)|за\s+(?:час|\d+\s*мин(?:ут)?)))?",
        label,
    )
    if not match:
        raise ValueError("сумма бюджета не распознана")
    lower = int(match[1].replace(" ", "")) if match[1] else None
    return int(match[2].replace(" ", "")), 60, lower
