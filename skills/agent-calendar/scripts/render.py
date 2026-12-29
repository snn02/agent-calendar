"""Render a bounded, privacy-reduced display result for Codex or Markdown."""

import argparse
import json
from pathlib import Path
import sys
import re
from datetime import date


def markup(data):
    def safe(s):
        return re.sub(r"([^\w\s])", r"\\\1", " ".join(str(s).split()))

    lines = []
    for day, parts in data["days"].items():
        lines.append("### " + safe(day))
        for e in parts["events"]:
            lines.append(
                "- **"
                + safe(e["time"])
                + "** · "
                + (
                    {"planning": "План", "actuals": "Факт", "selected": "Календарь"}[
                        e["role"]
                    ]
                )
                + " · "
                + safe(e["title"])
                + (" · " + safe(e["category"]) if e["category"] else "")
                + (" · Пересечение" if e["conflict"] else "")
            )
        if not parts["events"]:
            lines.append("Событий нет")
    return "\n".join(lines)


def render(data, view, focus):
    date.fromisoformat(focus)
    if focus not in data["days"] or view not in ("day", "week", "month"):
        raise ValueError()
    snapshot = dict(data, view=view, focus=focus)
    raw = (
        json.dumps(snapshot, ensure_ascii=True, allow_nan=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    tpl = (Path(__file__).resolve().parents[1] / "assets" / "calendar.html").read_text("utf8")
    if tpl.count("__CALENDAR_DATA__") != 1:
        raise ValueError()
    result = tpl.replace("__CALENDAR_DATA__", raw)
    if len(result.encode("utf8")) > 990000:
        raise ValueError()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--view", choices=["day", "week", "month"], default="week")
    parser.add_argument("--date")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        if sys.stdin.isatty():
            raise ValueError()
        raw = sys.stdin.buffer.read(2000001)
        if len(raw) > 2000000:
            raise ValueError()
        data = json.loads(raw.decode("utf-8-sig"))
        if not args.output:
            sys.stdout.reconfigure(encoding="utf-8")
            print(markup(data))
            return
        if not args.output.is_absolute() or args.output.suffix != ".html":
            raise ValueError()
        text = render(data, args.view, args.date or data["today"])
        with args.output.open("x", encoding="utf8") as f:
            f.write(text)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        sys.exit("Проверьте display, дату, размер периода и новый путь вывода.")


if __name__ == "__main__":
    main()
