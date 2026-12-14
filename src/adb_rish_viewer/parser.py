import html
import re
from dataclasses import dataclass

PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
SAFE_TEXT_RE = re.compile(r"^[A-Za-z0-9._/@:+\- ]+$")
POPUP_RE = re.compile(r"(Pop-Up Window|PopupWindow:)")
FOCUS_RE = re.compile(r"mCurrentFocus=.*\su\d+\s+([^/}\s]+)(?:/([^}\s]+))?")
FOCUSED_APP_RE = re.compile(r"mFocusedApp=.*\s([A-Za-z][A-Za-z0-9_.]*)/([^\s}]+)")
ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
BOUNDS_RE = re.compile(r"\d+")


@dataclass(frozen=True)
class UiElement:
    x: int
    y: int
    text: str
    package: str
    resource_id: str = ""
    clickable: bool = False
    redacted: bool = False

    def to_dict(self) -> dict:
        return {
            "x": self.x,
            "y": self.y,
            "text": self.text,
            "package": self.package,
            "resource_id": self.resource_id,
            "clickable": self.clickable,
            "redacted": self.redacted,
        }


@dataclass(frozen=True)
class FocusState:
    package: str
    activity: str
    is_popup: bool = False


def validate_package(pkg: str) -> str:
    pkg = (pkg or "").strip()
    if not PKG_RE.match(pkg):
        raise ValueError(f"Invalid Android package name: {pkg!r}")
    return pkg


def validate_type_text(text: str) -> str:
    if not text or not SAFE_TEXT_RE.match(text):
        raise ValueError("Text may only contain letters, digits, spaces and . _ / @ : + -")
    return text


def parse_focus(dumpsys_output: str, target_pkg: str | None = None) -> FocusState | None:
    cur_line = ""
    app_line = ""
    for line in dumpsys_output.splitlines():
        if "mCurrentFocus=" in line and not cur_line:
            cur_line = line
        if "mFocusedApp=" in line and not app_line:
            app_line = line

    if cur_line and POPUP_RE.search(cur_line) and app_line:
        m_app = FOCUSED_APP_RE.search(app_line)
        if m_app:
            pkg, act = m_app.group(1), m_app.group(2)
            if target_pkg is None or pkg == target_pkg:
                return FocusState(package=pkg, activity=act, is_popup=True)

    if cur_line:
        m_cur = FOCUS_RE.search(cur_line)
        if m_cur:
            return FocusState(package=m_cur.group(1), activity=m_cur.group(2) or "")

    if app_line:
        m_app = FOCUSED_APP_RE.search(app_line)
        if m_app:
            return FocusState(package=m_app.group(1), activity=m_app.group(2))
    return None


def parse_ui_nodes(
    xml_text: str,
    allowed_pkg: str | None = None,
    mask_passwords: bool = True,
) -> list[UiElement]:
    elements: list[UiElement] = []
    chunks = xml_text.replace("><", ">\n<").splitlines()
    for line in chunks:
        if "<node " not in line:
            continue
        attrs = dict(ATTR_RE.findall(line))
        pkg = attrs.get("package", "")
        if allowed_pkg is not None and pkg != allowed_pkg:
            continue

        is_password = attrs.get("password", "false").lower() == "true"
        raw_text = html.unescape(attrs.get("text") or attrs.get("content-desc") or "")
        if not raw_text and not is_password:
            continue

        coords = [int(n) for n in BOUNDS_RE.findall(attrs.get("bounds", ""))]
        if len(coords) != 4:
            continue
        cx = (coords[0] + coords[2]) // 2
        cy = (coords[1] + coords[3]) // 2

        redacted = is_password and mask_passwords
        display = "[REDACTED]" if redacted else raw_text[:200]
        if not display:
            continue

        elements.append(
            UiElement(
                x=cx,
                y=cy,
                text=display,
                package=pkg,
                resource_id=attrs.get("resource-id", ""),
                clickable=attrs.get("clickable", "false").lower() == "true",
                redacted=redacted,
            )
        )
    return elements


def find_matching_element(elements: list[UiElement], query: str) -> UiElement | None:
    exact = None
    partial = None
    for el in elements:
        if el.text == query:
            exact = el
        elif query in el.text and partial is None:
            partial = el
    return exact or partial


def diff_elements(previous: list[UiElement], current: list[UiElement]) -> dict:
    prev_texts = [e.text for e in previous]
    curr_texts = [e.text for e in current]
    prev_set = set(prev_texts)
    curr_set = set(curr_texts)
    added = [t for t in curr_texts if t not in prev_set]
    removed = [t for t in prev_texts if t not in curr_set]
    return {
        "changed": bool(added or removed),
        "added": list(dict.fromkeys(added)),
        "removed": list(dict.fromkeys(removed)),
    }
