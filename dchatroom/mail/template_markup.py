"""Check HTML structure without rendering operator-supplied markup."""

from html.parser import HTMLParser
import re


_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_NON_BODY_TEXT = frozenset("head title style script template noscript textarea select".split())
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
        super().__init__(convert_charrefs=False)
        self.open_tags = []
        self.explicit_body = False
        self.body_text = []
        self.fragment_text = []

    def handle_starttag(self, tag, attrs):
        implied = _IMPLICIT_END.get(tag, ())
        while self.open_tags and self.open_tags[-1][0] in implied:
            self.open_tags.pop()
        if tag not in _VOID:
            _, _, visible, in_body = self.open_tags[-1] if self.open_tags else (None, None, True, False)
            if tag == "body":
                self.explicit_body = True
                in_body = True
            visible = visible and tag not in _NON_BODY_TEXT and all(name != "hidden" for name, _ in attrs)
            self.open_tags.append((tag, self.getpos()[0], visible, in_body))

    def handle_startendtag(self, tag, attrs):
        # Foreign elements can self-close. HTML ignores the slash on non-void elements.
        if tag not in {"svg", "math"} and not any(
            opened in {"svg", "math"} for opened, *_ in self.open_tags
        ):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        while self.open_tags:
            opened = self.open_tags[-1][0]
            if opened == tag:
                self.open_tags.pop()
                return
            if opened not in _OPTIONAL_END:
                break
            self.open_tags.pop()
        raise TemplateMarkupError("Unexpected or mismatched HTML closing tag.", self.getpos()[0])

    def handle_data(self, data):
        _, _, visible, in_body = self.open_tags[-1] if self.open_tags else (None, None, True, False)
        if visible:
            target = self.body_text if in_body else self.fragment_text
            target.append(data)


def check_template_markup(source: str) -> list[str]:
    """Check tag balance and return eligible text segments without parsing CSS."""
    parser = _MarkupCheck()
    try:
        parser.feed(source)
    except AssertionError:
        raise TemplateMarkupError("Malformed HTML declaration.", parser.getpos()[0]) from None
    for tag, line, _, _ in reversed(parser.open_tags):
        if tag not in _OPTIONAL_END:
            raise TemplateMarkupError("Unclosed HTML element.", line)
    if _MARKUP_START.match(parser.rawdata):
        raise TemplateMarkupError("Unfinished HTML markup.", parser.getpos()[0])
    return parser.body_text if parser.explicit_body else parser.fragment_text
