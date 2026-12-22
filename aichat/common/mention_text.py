import re


def without_code(text: str) -> str:
    """Remove Markdown backtick code so examples do not become mentions."""
    lines = []
    fence = ""
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1].startswith(fence):
                fence = ""
                lines.append(line[marker.end() :])
        elif marker:
            fence = marker[1]
            lines.append("\n" if line.endswith("\n") else "")
        else:
            lines.append(line)
    return re.sub(r"(`+)([\s\S]*?)\1", " ", "".join(lines))
