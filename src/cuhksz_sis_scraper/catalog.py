"""Search the CUHK(SZ) SIS class offerings by term and subject."""
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from filelock import FileLock, Timeout as LockTimeout
from playwright.sync_api import Error as PlaywrightError, Frame, Locator, Page, sync_playwright

from .models import Course, Meeting, Section, TutorialSelection, SCHEMA_VERSION, validate_catalog
from .directory import detail_denied, unit_fields
from .requirements import parse_requirements
from .tabs import close_page, export_session, launch_context, query_popups
from .config import Browser, Profile
from .calendar import current_term
from .checkpoint import CatalogProgress
from .schemes import StudyPlan, profile_plan
from .schedule import LoginRequired, ScheduleError, _login_screen, _open_component, save_courses

_PATH = "/psc/csprd/EMPLOYEE/HRMS/c/SA_LEARNER_SERVICES.CLASS_SEARCH.GBL"
_DIRECTORY_PATH = "/psc/csprd/EMPLOYEE/HRMS/c/ESTABLISH_COURSES.SSS_BROWSE_CATLG.GBL"
_DIRECTORY = "https://sis.cuhk.edu.cn" + _DIRECTORY_PATH
_SEARCH = "https://sis.cuhk.edu.cn" + _PATH
_TERM = 'select[id^="CLASS_SRCH_WRK2_STRM"]'
_SUBJECT = 'select[id^="SSR_CLSRCH_WRK_SUBJECT"]'
_SUBMIT = "#CLASS_SRCH_WRK2_SSR_PB_CLASS_SRCH"
_NEW = "#CLASS_SRCH_WRK2_SSR_PB_NEW_SEARCH"
_ERROR = "#DERIVED_CLSMSG_ERROR_TEXT"
_HEADINGS = 'span[id^="DERIVED_CLSRCH_DESCR200$"]'
_LARGE = re.compile(r"搜索将返回\s*\d+\s*门以上的课程，是否继续[？?]")
_EMPTY = "搜索未返回与指定标准匹配的结果。"

# Each heading owns a scroll area. SIS renumbers the nested fields when a
# section group expands, so resolve the section suffixes inside the current DOM.
_READ_SECTIONS = """grid => Array.from(
    grid.querySelectorAll('a[id^="DERIVED_CLSRCH_SSR_CLASSNAME_LONG$"]'), link => {
        const suffix = link.id.slice(link.id.lastIndexOf('$'));
        const field = prefix => grid.querySelector('[id="' + prefix + suffix + '"]');
        const meetings = field('SSR_CLSRCH_MTG1$scroll');
        return {
            label: link.innerText.trim(),
            enrolled: field('SSR_CLS_DTL_WRK_ENRL_TOT')?.innerText.trim(),
            capacity: field('SSR_CLS_DTL_WRK_ENRL_CAP')?.innerText.trim(),
            session: field('PSXLATITEM_XLATSHORTNAME')?.innerText.trim(),
            status: field('win0divDERIVED_CLSRCH_SSR_STATUS_LONG')?.querySelector('img')?.alt,
            meetings: meetings && Array.from(meetings.rows).slice(1).map(row =>
                Array.from(row.cells, cell => cell.innerText.trim() || null))
        };
    })"""


def _frame(page: Page) -> Frame | None:
    for frame in page.frames:
        url = urlsplit(frame.url)
        if url.hostname == "sis.cuhk.edu.cn" and url.path == _PATH:
            if (frame.locator(_SUBMIT).filter(has_text="搜索").is_visible()
                    or frame.locator(_NEW).filter(has_text="新搜索").is_visible()):
                return frame
    return None


def _update(frame: Frame, action: Callable[[], object], path: str = _PATH) -> None:
    # PeopleSoft replaces controls asynchronously after a POST, even when the
    # next form has the same labels or the same empty-results message.
    with frame.page.expect_response(lambda response: response.request.method == "POST"
                                    and urlsplit(response.url).path == path) as event:
        action()
    response = event.value
    response.finished()
    if not response.ok:
        raise ScheduleError(f"SIS 请求失败 (HTTP {response.status})。")
    frame.locator("#processing:visible").wait_for(state="hidden")


def _select(frame: Frame, control: Locator, value: str) -> None:
    if control.input_value() != value:
        _update(frame, lambda: control.select_option(value=value))
        if control.input_value() != value:
            raise ScheduleError(f"SIS 未选中 {value}。")


def _section(row: dict) -> dict:
    label = re.fullmatch(r"(.+?)\s*\((\d+)\)", row["label"])
    if not label or not row.get("status") or not row.get("session"):
        raise ScheduleError(f"教学班字段不完整：{row['label']}")
    meetings = row.get("meetings")
    if meetings is None or any(len(values) != 4 for values in meetings):
        raise ScheduleError(f"教学班 {label[2]} 的排课列有变化。")
    section = label[1].strip()
    counts = {}
    for key in ("enrolled", "capacity"):
        value = row.get(key)
        counts[key] = int(value) if value and value.isdecimal() else None
    return asdict(Section.from_sis(class_number=label[2], section=section,
                                   component=section.rsplit("-", 1)[-1], session=row["session"],
                                   **counts, status=row["status"], meetings=[Meeting(*values) for values in meetings]))


def _page_range(count: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)(?:\s*[-–]\s*(\d+))?\s*(?:/|of)\s*(\d+)", count)
    if not match:
        raise ScheduleError(f"无法识别教学班分页数量 {count!r}。")
    return int(match[1]), int(match[2] or match[1]), int(match[3])


def _merge_page(records, rows, first, last, expected, total):
    count = f"{first}-{last}/{expected}"
    if ((total is not None and total != expected) or not 1 <= first <= last <= expected
            or first > len(records) + 1 or len(rows) != last - first + 1):
        raise ScheduleError(f"教学班分页不完整 ({count})。")
    for section in rows:
        number = section["class_number"]
        if number in records and records[number] != section:
            raise ScheduleError(f"教学班 {number} 的分页数据冲突。")
        records[number] = section
    if len(records) != last:
        raise ScheduleError(f"教学班分页含重复或遗漏记录 ({count})。")


def _grid_records(frame: Frame, grid: Locator, read: Callable[[], list[dict]],
                  view_all: Locator, next_page: Locator) -> list[dict]:
    counter = grid.locator(".PSGRIDCOUNTER").first
    records = {}
    total = None
    use_view_all = True
    while True:
        count = counter.inner_text().strip()
        first, last, expected = _page_range(count)
        rows = read()
        _merge_page(records, rows, first, last, expected, total)
        total = expected
        if last == expected:
            return list(records.values())
        action = view_all if use_view_all and view_all.is_visible() else next_page
        use_view_all = False
        if not action.is_visible():
            raise ScheduleError(f"SIS 缺少后续教学班分页 ({count})。")
        _update(frame, action.click)
        counter.filter(has_text=re.compile("^" + re.escape(count) + "$")).wait_for(state="hidden")


def _sections(frame: Frame, group: str) -> list[dict]:
    grid = frame.locator(f'[id="$ICField106$scroll${group}"]')
    return _grid_records(frame, grid, lambda: [_section(row) for row in grid.evaluate(_READ_SECTIONS)],
                         grid.locator(f'a[id="$ICField106$hviewall${group}"]'),
                         grid.locator(f'a[id="$ICField106$hdown${group}"]'))


def _tutorial_choices(frame: Frame, tutorials: set[str]) -> dict | None:
    for grid in frame.locator('table[id^="SSR_CLS_TBL_R"][id*="$scroll$"]').all():
        heading = grid.evaluate("e => e.parentElement.parentElement.innerText.split('\\n')[0].trim()")
        match = re.fullmatch(r"选择\s*指导教学\s*区段\s*[（(](必需|可选)[）)][：:]?", heading)
        if not match:
            continue
        prefix, group = (grid.get_attribute("id") or "").split("$scroll$")
        fields = grid.locator(f'[id^="{prefix}_RELATE_CLASS_NBR$"]')
        rows = _grid_records(frame, grid,
                             lambda: [dict(class_number=n.strip()) for n in fields.all_inner_texts()],
                             grid.locator(f'a[id="{prefix}$fviewall${group}"]'),
                             grid.locator(f'a[id="{prefix}$fdown${group}"]'))
        numbers = [row["class_number"] for row in rows]
        if not tutorials.issuperset(numbers):
            raise ScheduleError("关联页的指导教学班号与课程搜索结果不符。")
        return asdict(TutorialSelection(int(match[1] == "必需"), 1, numbers))
    return None


def _link_tutorials(frame: Frame, group: str, sections: list[dict]) -> None:
    tutorials = {s["class_number"] for s in sections if s["kind"] == "tutorial"}
    grid = frame.locator(f'[id="$ICField106$scroll${group}"]')
    for index, section in enumerate(sections, start=1):
        if section["kind"] != "lecture":
            continue
        if not tutorials:
            section["tutorial_selection"] = asdict(TutorialSelection(0, 0, []))
            continue
        number = section["class_number"]
        link = grid.locator('a[id^="DERIVED_CLSRCH_SSR_CLASSNAME_LONG$"]').filter(
            has_text=re.compile(r"\(" + re.escape(number) + r"\)\s*$"))
        seen = set()
        while not link.is_visible():
            count = grid.locator(".PSGRIDCOUNTER").first.inner_text().strip()
            first, last, _ = _page_range(count)
            if count in seen or first <= index <= last:
                raise ScheduleError(f"无法在搜索结果中定位教学班 {number}。")
            seen.add(count)
            direction = "hup" if index < first else "hdown"
            _update(frame, grid.locator(f'a[id="$ICField106${direction}${group}"]').click)
            grid.locator(".PSGRIDCOUNTER").first.filter(has_text=count).wait_for(state="hidden")
        suffix = (link.get_attribute("id") or "").rsplit("$", 1)[1]
        select = grid.locator(f'a[id="CLASS_SRCH_WRK2_SSR_PB_SELECT${suffix}"]')
        if not select.is_visible():
            continue
        _update(frame, select.click)
        cancel = frame.locator("#DERIVED_CLS_DTL_CANCEL_PB")
        cancel.wait_for()
        try:
            choices = _tutorial_choices(frame, tutorials)
            if choices is not None:
                section["tutorial_selection"] = choices
        finally:
            _update(frame, cancel.click)
            grid.wait_for()


def _read_course_entries(page: Page, subject: str, courses: list[dict], notify=None) -> None:
    """Attach the verbatim enrollment requisite from the curriculum directory."""
    remaining = courses
    while remaining:
        remaining = _read_entries_until_denied(page, subject, remaining, notify)


def _read_entries_until_denied(page, subject, courses, notify):
    page.goto(_DIRECTORY, wait_until="domcontentloaded")
    frame = page.main_frame
    try:
        letter = frame.locator(f"#DERIVED_SSS_BCC_SSR_ALPHANUM_{subject[0]}")
        labels = frame.locator('span[id^="DERIVED_SSS_BCC_GROUP_BOX_1"][id*="$span$"]')
        subject_label = labels.filter(has_text=re.compile(r"^" + re.escape(subject) + r"\s*-"))
        frame.get_by_text("浏览课程目录", exact=True).first.wait_for()
        if not subject_label.count() and letter.is_visible():
            _update(frame, letter.click, _DIRECTORY_PATH)
        if not subject_label.count():
            if notify:
                notify(f"{subject} 目录学科缺失，学分和注册要求待核实。")
            return []
        group = (subject_label.get_attribute("id") or "").rsplit("$", 1)[-1]
        rows = frame.locator(f'tr[id^="trCOURSE_LIST${group}_row"]')
        for index, offering in enumerate(courses):
            course = offering["course"]
            if not rows.first.is_visible():
                expand = frame.locator(f'[id="DERIVED_SSS_BCC_SSR_EXPAND_COLLAPS${group}"]')
                _update(frame, expand.click, _DIRECTORY_PATH)
            number = course["course_code"].split(maxsplit=1)[1]
            number_cell = frame.locator('[id^="CRSE_NBR$span$"]').filter(
                has_text=re.compile(r"^\s*" + re.escape(number) + r"\s*$"))
            link = rows.filter(has=number_cell).locator('a[id^="CRSE_TITLE$"]')
            if link.count() != 1:
                if notify:
                    notify(f"{course['course_code']} 目录记录缺失或不唯一，学分和注册要求待核实。")
                continue
            _update(frame, link.click, _DIRECTORY_PATH)
            alert = frame.locator("#alertmsg:visible")
            title = frame.locator("#DERIVED_CRSECAT_DESCR200")
            title.or_(alert).first.wait_for()
            if alert.count():
                if not detail_denied(alert.inner_text()):
                    raise ScheduleError(f"{course['course_code']} 目录详情出现未知提示。")
                if notify:
                    notify(f"{course['course_code']} 无权查看目录详情，学分和注册要求待核实。")
                # Reopen the directory before reading another course.
                return courses[index + 1:]
            heading = title.inner_text().partition(" - ")[0]
            if heading.split() != course["course_code"].split():
                raise ScheduleError(f"课程目录详情与 {course['course_code']} 不符：{heading}")
            unit = frame.locator('[id^="DERIVED_CRSECAT_UNITS_RANGE$"]')
            course.update(unit_fields(unit.first.inner_text() if unit.count() else None))
            fields = frame.locator('[id^="DERIVED_CRSECAT_DESCR254A$"]:visible')
            parts = dict.fromkeys(text.strip() for text in fields.all_inner_texts() if text.strip())
            course["enrollment_requirements"] = asdict(parse_requirements("\n".join(parts)))
            _update(frame, frame.locator("#DERIVED_SAA_CRS_RETURN_PB").click, _DIRECTORY_PATH)
            subject_label.wait_for()
        return []
    except (PlaywrightError, ScheduleError) as exc:
        if _login_screen(page):
            raise LoginRequired("课程目录会话已失效，请重新登录。") from exc
        raise


def normalize_course(course: str) -> str:
    match = re.fullmatch(r"([A-Z]+)\s*(\d{4}[A-Z]*)", course.strip().upper())
    if not match:
        raise ScheduleError("请提供完整课号，例如 CSC1001 或 MAT1011H。")
    return " ".join(match.groups())


def course_scope(course, subjects, plan):
    if course is None:
        return None, subjects
    if subjects is not None or plan is not None:
        raise ScheduleError("指定课号时不能同时指定学科或修读计划。")
    code = normalize_course(course)
    return code, [code.split()[0]]


def _search(frame: Frame, term_label: str, subject: str, plan: StudyPlan | None = None,
            course_code: str | None = None) -> list[dict]:
    _select(frame, frame.locator(_SUBJECT), subject)
    frame.locator('select[id^="SSR_CLSRCH_WRK_SSR_EXACT_MATCH1"]').select_option("E" if course_code else "G")
    frame.locator('input[id^="SSR_CLSRCH_WRK_CATALOG_NBR"]').fill(course_code.split()[1] if course_code else "0")
    frame.locator('input[type=checkbox][id^="SSR_CLSRCH_WRK_SSR_OPEN_ONLY"]').uncheck()
    _update(frame, frame.locator(_SUBMIT).click)
    confirm = frame.get_by_text(_LARGE)
    error = frame.locator(_ERROR)
    result = frame.locator(_NEW)
    confirm.or_(error).or_(result).first.wait_for()
    if confirm.is_visible():
        _update(frame, frame.locator('[id="#ICSave"]').click)
        error.or_(result).first.wait_for()
    if error.is_visible():
        message = error.inner_text()
        if message.strip() == _EMPTY:
            return []
        raise ScheduleError(f"{subject} 搜索失败：{message}")
    heading = frame.locator("#DERIVED_CLSRCH_SSS_PAGE_KEYDESCR").inner_text()
    if heading.split("|")[-1].strip() != term_label:
        raise ScheduleError(f"{subject} 搜索结果学期有误：{heading}")
    titles = frame.locator(_HEADINGS).evaluate_all("els => els.map(e => [e.id, e.innerText])")
    if not titles:
        raise ScheduleError(f"{subject} 缺少课程分组。")
    courses = []
    for field_id, title in titles:
        code, sep, name = title.strip().partition(" - ")
        if not sep or not name or code.split()[:1] != [subject]:
            raise ScheduleError(f"{subject} 搜索结果有异常课程：{title}")
        if course_code and normalize_course(code) != course_code:
            raise ScheduleError(f"精确查询 {course_code} 返回了 {code}。")
        if plan is not None and not plan.matches(code):
            continue
        group = field_id.rsplit("$", 1)[1]
        sections = _sections(frame, group)
        _link_tutorials(frame, group, sections)
        course = Course(code, name, parse_requirements(None))
        courses.append(dict(course=asdict(course), sections=sections))
    return courses


def fetch_catalog(page: Page, *, course: str | None = None, term: str | None = None, subjects: Sequence[str] | None = None,
                  on_status: Callable[[str], None] | None = None, plan: StudyPlan | None = None,
                  profile: Profile | str | Path | None = None) -> dict:
    """Read term offerings from an authenticated Simplified Chinese class-search Page."""
    course, subjects = course_scope(course, subjects, plan)
    if not course:
        plan = plan or profile_plan(Profile.load(profile))
    return _fetch_catalog(page, term or current_term(), subjects, on_status, plan, None, course)


def _fetch_catalog(page: Page, term: str, subjects: Sequence[str] | None,
                   on_status: Callable[[str], None] | None, plan: StudyPlan | None,
                   progress: CatalogProgress | None, course: str | None = None) -> dict:
    frame = _frame(page)
    if frame is None:
        if _login_screen(page):
            raise LoginRequired("请登录 SIS 并打开简体中文「课程搜索」。")
        raise ScheduleError("请打开简体中文「课程搜索」。")
    try:
        with query_popups(page):
            # Reset any criteria left by the user before running the first query.
            if frame.locator(_NEW).is_visible():
                _update(frame, frame.locator(_NEW).click)
            _update(frame, frame.locator("#CLASS_SRCH_WRK2_SSR_PB_CLEAR").click)
            term_select = frame.locator(_TERM)
            options = term_select.locator("option").evaluate_all("els => els.map(e => e.value)")
            if term not in options:
                raise ScheduleError(f"SIS 未列出学期 {term}。")
            _select(frame, term_select, term)
            term_label = term_select.locator("option:checked").inner_text()
            available = frame.locator(_SUBJECT + " option").evaluate_all(
                "els => els.map(e => e.value).filter(Boolean)")
        def read_subject(subject):
            nonlocal frame, term_select
            with query_popups(page):
                if frame.locator(_NEW).is_visible():
                    _update(frame, frame.locator(_NEW).click)
                _select(frame, term_select, term)
                batch = _search(frame, term_label, subject, plan, course)
                if batch:
                    _read_course_entries(page, subject, batch, on_status)
                    # SIS invalidates the previous component on navigation. Obtain a
                    # fresh search form even when the caller supplied a portal iframe.
                    page.goto(_SEARCH, wait_until="domcontentloaded")
                    frame = page.main_frame
                    term_select = frame.locator(_TERM)
                    term_select.wait_for()
            return batch

        return _collect(term, subjects, on_status, plan, progress, term_label, available, read_subject)
    except (PlaywrightError, ScheduleError) as exc:
        if not page.is_closed() and _login_screen(page):
            raise LoginRequired("课程搜索会话已失效，请在学校页面重新登录。") from exc
        raise


def _collect(term, subjects, on_status, plan, progress, term_label, available, read_subject):
    if isinstance(subjects, str):
        subjects = [subjects]
    selected = available if subjects is None else list(dict.fromkeys(
        s.strip().upper() for s in subjects))
    unknown = set(selected) - set(available)
    if unknown or not selected:
        raise ScheduleError(f"学科为空或 SIS 无此学科：{sorted(unknown)}")
    if plan is not None:
        prefixes = plan.subjects
        selected = [subject for subject in selected if subject in prefixes]
    if progress is not None:
        progress.restore(dict(term=term, subjects=sorted(selected),
                              requested=None if subjects is None else sorted({
                                  s.strip().upper() for s in subjects}),
                              plan=plan.metadata() if plan else None))
    courses = []
    for subject in selected:
        if progress is not None and subject in progress.batches:
            courses.extend(progress.batches[subject])
            if on_status:
                on_status(f"{subject}  已从断点恢复")
            continue
        if on_status:
            on_status(f"查询学科 {subject}（{len(selected)} 个学科）")
        batch = read_subject(subject)
        validate_catalog(dict(schema_version=SCHEMA_VERSION, term=term, subjects=[subject], offerings=batch))
        if plan:
            batch = [plan.annotate(c) for c in batch]
        if progress is not None:
            progress.commit(subject, batch)
        courses.extend(batch)
        if on_status:
            on_status(f"{subject}  {len(batch)} 门课程，{sum(len(c['sections']) for c in batch)} 个教学班")
    report = dict(schema_version=SCHEMA_VERSION, source="CUHK(SZ) SIS · 课程搜索", term=term, term_label=term_label,
                  subjects=selected, offerings=courses)
    validate_catalog(report)
    if plan is not None:
        report["study_plan"] = plan.metadata()
    return report


def export_catalog(output: str | Path, *, course: str | None = None, profile: Profile | str | Path | None = None,
                   term: str | None = None, subjects: Sequence[str] | None = None,
                   backend: str = "http", browser_file: str | Path | None = None,
                   plan: StudyPlan | None = None, restart: bool = False,
                   on_status: Callable[[str], None] | None = None) -> dict:
    """Read all requested subjects and atomically save their offerings."""
    term = term or current_term()
    if backend not in {"http", "browser"}:
        raise ScheduleError("backend 支持 http 或 browser。")
    profile = Profile.load(profile)
    course, subjects = course_scope(course, subjects, plan)
    if course and restart:
        raise ScheduleError("单课实时查询不能使用 --restart。")
    if not course:
        plan = plan or profile_plan(profile)
    browser = Browser.load(browser_file)

    def notify(message: str) -> None:
        if on_status is None:
            print(message, file=sys.stderr, flush=True)
        else:
            on_status(message)

    output = Path(output).expanduser().resolve()
    progress = CatalogProgress(output)
    lock = FileLock(str(progress.path) + ".lock")
    try:
        lock.acquire(timeout=0)
    except LockTimeout as exc:
        raise ScheduleError(f"另一个进程正在导出 {output}。") from exc
    try:
        if restart:
            progress.path.unlink(missing_ok=True)
        active_progress = None if course else progress

        def read(pw, component):
            from .http_catalog import read_catalog

            guest = pw.request.new_context(extra_http_headers={"Accept-Language": "en-US,en;q=0.9"})
            try:
                return read_catalog(component, guest, term, subjects, notify, plan, active_progress, course)
            finally:
                guest.dispose()

        def browse(page):
            return _fetch_catalog(page, term, subjects, notify, plan, active_progress, course)

        report = _run_search_session(browser, profile, backend, notify, read, browse)
        save_courses(report, output)
        if active_progress is not None:
            progress.path.unlink(missing_ok=True)
        return report
    finally:
        lock.release()


def _run_search_session(browser, profile, backend, notify, read, browse):
    with sync_playwright() as pw:
        if backend == "http":
            from .http_session import read_protected

            return read_protected(pw, browser, profile, notify, lambda c: read(pw, c))
        with export_session(launch_context(pw.chromium, browser)) as context:
            for attempt in range(2):
                page = _open_component(context, browser.headless, browser.login_timeout_ms, notify,
                                       url=_SEARCH, portal_url=_SEARCH.replace("/psc/", "/psp/"),
                                       ready=_frame, menu=re.compile("^课程搜索$"), name="课程搜索",
                                       profile=profile)
                try:
                    return browse(page)
                except LoginRequired:
                    if attempt or (browser.headless and not profile.username):
                        raise
                    notify("课程搜索会话已失效，重新登录后继续。")
                finally:
                    close_page(page)


def _list_options(term, backend, browser_file, profile):
    selector = _SUBJECT if term is not None else _TERM
    if backend not in {"http", "browser"}:
        raise ScheduleError("backend 支持 http 或 browser。")

    def read(pw, component):
        from .http_catalog import required, select
        component.open(_SEARCH)
        component.act("CLASS_SRCH_WRK2_SSR_PB_CLEAR")
        if term is not None:
            select(component, _TERM, term)
        options = required(component.form, selector).select("option[value]")
        return [(o["value"], o.get_text(strip=True)) for o in options if o["value"]]

    def browse(page):
        frame = _frame(page)
        if frame is None:
            raise LoginRequired("无法读取课程搜索表单。")
        if frame.locator(_NEW).is_visible():
            _update(frame, frame.locator(_NEW).click)
        _update(frame, frame.locator("#CLASS_SRCH_WRK2_SSR_PB_CLEAR").click)
        if term is not None:
            control = frame.locator(_TERM)
            if term not in control.locator("option").evaluate_all("opts => opts.map(o => o.value)"):
                raise ScheduleError(f"SIS 未列出学期 {term}。")
            _select(frame, control, term)
        return [(code, label) for code, label in frame.locator(selector + " option[value]").evaluate_all(
            "opts => opts.map(o => [o.value, o.text.trim()])") if code]

    options = _run_search_session(Browser.load(browser_file), Profile.load(profile), backend,
                                  lambda message: print(message, file=sys.stderr), read, browse)
    if not options or any(not label for _, label in options):
        raise ScheduleError("SIS 查询选项缺失或名称为空。")
    return options


def list_terms(*, backend="http", browser_file=None, profile=None) -> list[tuple[str, str]]:
    """Return the term codes and labels currently offered by Class Search."""
    return _list_options(None, backend, browser_file, profile)


def list_subjects(term: str | None = None, *, backend="http", browser_file=None, profile=None) -> list[tuple[str, str]]:
    """Return the subject dropdown for a selected SIS term in display order."""
    return _list_options(term or current_term(), backend, browser_file, profile)
