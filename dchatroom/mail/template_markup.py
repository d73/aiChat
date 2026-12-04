"""Check HTML structure without rendering operator-supplied markup."""

from html.parser import HTMLParser
import re


_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_MARKUP_START = re.compile(r"<[a-zA-Z/!?]")
_OPTIONAL_END = frozenset(
    "html head body li dt dd p rt rp optgroup option colgroup thead tbody tfoot tr td th".split()
)
_IMPLICIT_END = {
    "li": {"li"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"},
    "rt": {"rt", "rp"}, "rp": {"rt", "rp"}, "option": {"option"},
    "optgroup": {"option", "optgroup"}, "body": {"head"},
    "tr": {"td", "th", "tr"}, "td": {"td", "th"}, "th": {"td", "th"},
    "thead": {"colgroup"}, "tbody": {"colgroup", "thead", "tbody", "td", "th", "tr"},
    "tfoot": {"colgroup", "thead", "tbody", "td", "th", "tr"},
}


class TemplateMarkupError(ValueError):
    def __init__(self, message: str, line: int):
        super().__init__(message)
        self.line = line


class _MarkupCheck(HTMLParser):
    def __init__(self):
        super().__init__()
        self.open_tags = []

    def handle_starttag(self, tag, attrs):
        implied = _IMPLICIT_END.get(tag, ())
        while self.open_tags and self.open_tags[-1][0] in implied:
            self.open_tags.pop()
        if tag not in _VOID:
            self.open_tags.append((tag, self.getpos()[0]))

    def handle_startendtag(self, tag, attrs):
        # Foreign elements can self-close. HTML ignores the slash on non-void elements.
        if tag not in {"svg", "math"} and not any(
            opened in {"svg", "math"} for opened, _ in self.open_tags
        ):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        while self.open_tags:
            opened, _ = self.open_tags[-1]
            if opened == tag:
                self.open_tags.pop()
                return
            if opened not in _OPTIONAL_END:
                break
            self.open_tags.pop()
        raise TemplateMarkupError("Unexpected or mismatched HTML closing tag.", self.getpos()[0])


def check_template_markup(source: str) -> None:
    """Check tag balance and incomplete markup, tolerating HTML optional end tags."""
    parser = _MarkupCheck()
    try:
        parser.feed(source)
    except AssertionError:
        raise TemplateMarkupError("Malformed HTML declaration.", parser.getpos()[0]) from None
    for tag, line in reversed(parser.open_tags):
        if tag not in _OPTIONAL_END:
            raise TemplateMarkupError("Unclosed HTML element.", line)
    if _MARKUP_START.match(parser.rawdata):
        raise TemplateMarkupError("Unfinished HTML markup.", parser.getpos()[0])
