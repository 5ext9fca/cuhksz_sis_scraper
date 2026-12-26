"""Read verified guest catalog entries by their exact subject and number."""
from dataclasses import asdict
import re
from time import perf_counter

from bs4 import BeautifulSoup, NavigableString, Tag

from .requirements import parse_requirements


class DetailDenied(Exception):
    """The directory explicitly denied access to an individual detail."""


def detail_denied(text):
    return bool(re.search(r"not authorized to access this component|没有权限访问此组件|无权访问此组件|\(40,\s*20\)", text, re.I))


def subjects_in(soup):
    return {el.get_text(strip=True).split(" - ", 1)[0]: el["id"].rsplit("$", 1)[1]
            for el in soup.select('span[id^="DERIVED_SSS_BCC_GROUP_BOX_1"][id*="$span$"]')}


def courses_in(soup, group):
    courses = {}
    for row in soup.select(f'tr[id^="trCOURSE_LIST${group}_row"]'):
        number = row.select_one('[id^="CRSE_NBR$span$"]')
        title = row.select_one('a[id^="CRSE_TITLE$"]')
        if not number or not title:
            raise ValueError("Incomplete SIS course row")
        code = number.get_text(strip=True)
        courses.setdefault(code, []).append(title["id"])
    return courses


def field_text(soup, prefix):
    parts = []
    for field in soup.select(f'[id^="{prefix}$"]'):
        parts_of_field = [
            str(node) if isinstance(node, NavigableString) else "\0"
            for node in field.descendants if isinstance(node, NavigableString) or node.name == "br"
        ]
        text = "\n".join(re.sub(r"[ \t\r\n]+", " ", line).strip()
                         for line in "".join(parts_of_field).split("\0")).strip()
        if text and text not in parts:
            parts.append(text)
    return "\n".join(parts)


def unit_fields(raw):
    raw = raw.strip() if raw else None
    return dict(units_raw=raw, units=float(raw) if raw and re.fullmatch(r"\d+(?:\.\d+)?", raw) else None)


def read_directory(initial_html, action, targets, limit, *, allow_missing=False, reopen=None, warn=None):
    soup = initial_html if isinstance(initial_html, Tag) else BeautifulSoup(initial_html, "html.parser")
    timings = []

    def navigate(key):
        start = perf_counter()
        html = action(key)
        timings.append(perf_counter() - start)
        return html if isinstance(html, Tag) else BeautifulSoup(html, "html.parser")

    records = []
    for subject, requested in targets.items():
        groups = subjects_in(soup)
        if subject not in groups:
            letter = "DERIVED_SSS_BCC_SSR_ALPHANUM_" + subject[0]
            if soup.find("a", id=letter):
                soup = navigate(letter)
            groups = subjects_in(soup)
        if subject not in groups:
            if allow_missing:
                if warn:
                    warn(f"{subject} 目录学科缺失，学分和注册要求待核实。")
                continue
            raise ValueError(f"Subject missing from the directory: {subject}")

        def listing(current):
            group = subjects_in(current).get(subject)
            if group is None:
                raise ValueError(f"Directory no longer shows {subject}")
            rows = courses_in(current, group)
            if not rows:
                current = navigate("DERIVED_SSS_BCC_SSR_EXPAND_COLLAPS$" + group)
                rows = courses_in(current, group)
            if not rows:
                raise ValueError(f"Empty directory listing for {subject}")
            return current, rows

        soup, rows = listing(soup)
        numbers = requested or list(rows)[:limit]
        for i, number in enumerate(numbers):
            if i:
                soup, rows = listing(soup)
            if number not in rows:
                if allow_missing:
                    if warn:
                        warn(f"{subject} {number} 目录记录缺失，学分和注册要求待核实。")
                    continue
                raise ValueError(f"Course missing from the directory: {subject} {number}")
            if len(rows[number]) != 1:
                if not allow_missing:
                    raise ValueError(f"Duplicate SIS catalog number {subject} {number}")
                if warn:
                    warn(f"{subject} {number} 目录存在多条同号记录，学分和注册要求待核实。")
                continue
            try:
                detail = navigate(rows[number][0])
            except DetailDenied:
                if not allow_missing or not reopen:
                    raise
                if warn:
                    warn(f"{subject} {number} 无权查看目录详情，学分和注册要求待核实。")
                if i == len(numbers) - 1 and subject == next(reversed(targets)):
                    return records, timings
                soup = reopen()
                if subject not in subjects_in(soup):
                    soup = navigate("DERIVED_SSS_BCC_SSR_ALPHANUM_" + subject[0])
                continue
            heading = detail.select_one("#DERIVED_CRSECAT_DESCR200")
            code, separator, title = (heading.get_text(strip=True) if heading else "").partition(" - ")
            expected = f"{subject} {number}"
            if " ".join(code.split()) != expected or not separator or not title:
                raise ValueError(f"Expected course detail for {expected}")
            requirements = field_text(detail, "DERIVED_CRSECAT_DESCR254A")
            records.append(dict(**unit_fields(field_text(detail, "DERIVED_CRSECAT_UNITS_RANGE")), course_code=expected, title=title,
                                description=field_text(detail, "SSR_CRSE_OFF_VW_DESCRLONG"),
                                enrollment_requirements=asdict(parse_requirements(requirements))))
            soup = navigate("DERIVED_SAA_CRS_RETURN_PB")
            if subject not in subjects_in(soup):
                raise ValueError(f"Return did not restore {subject}")
    return records, timings
