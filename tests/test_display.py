from unittest import TestCase
from datetime import datetime, UTC, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import runpy
import json
from agent_calendar.display import collect
from agent_calendar.__main__ import run, parser
from agent_calendar import Problem

start = datetime(2027, 1, 1, tzinfo=UTC)


def example():
    row = dict(
        start=start + timedelta(days=10, hours=9),
        end=start + timedelta(days=10, hours=10),
        uid="private-id",
        description="private-body",
        location="private-place",
        summary="План </script><script>window.bad=1</script>",
        busy=True,
        all_day=False,
        color="blue",
        category="Работа",
        project="А",
        answers={"ACCEPTED": 2},
    )
    other = dict(
        row,
        start=row["start"] + timedelta(minutes=30),
        summary="Обзор",
        project="Б",
        category="Встречи",
    )
    journal = dict(row, summary="Факт")
    data = collect(
        start,
        start + timedelta(days=90),
        ZoneInfo("UTC"),
        {"planning": [row, other], "actuals": [journal]},
    )
    data["today"] = "2027-01-11"
    return data


renderer = runpy.run_path(
    str(
        Path(__file__).resolve().parents[1]
        / "skills"
        / "agent-calendar"
        / "scripts"
        / "render.py"
    )
)


class Display(TestCase):
    def test_all_day_offset(self):
        src = dict(
            start=start + timedelta(hours=21),
            end=start + timedelta(hours=45),
            all_day=True,
            busy=True,
            summary="Demo",
            category="",
            color="",
            project="",
        )
        days = collect(
            start, start + timedelta(days=2), ZoneInfo("UTC"), {"actuals": [src]}
        )["days"]
        self.assertEqual(
            [day["events"][0]["time"] for day in days.values()],
            ["21:00–24:00", "00:00–21:00"],
        )

    def test_isolation(self):
        data = example()
        self.assertNotIn("private-", json.dumps(data))
        day = data["days"][data["today"]]
        self.assertEqual(
            [x["role"] for x in day["events"] if x["conflict"]],
            ["planning", "planning"],
        )
        self.assertEqual(day["free"], ["10:00–18:00"])

    def test_safe_render(self):
        data = example()
        result = renderer["render"](data, "week", data["today"])
        self.assertNotIn("</script><script>", result)
        self.assertNotIn("innerHTML", result)
        self.assertNotIn("<script>", renderer["markup"](data))
        self.assertNotIn("__CALENDAR_DATA__", result)
        with self.assertRaises(ValueError):
            renderer["render"](data, "day", "2029-01-01")

    def test_render_modes_load_packaged_template(self):
        data = example()
        for mode in ("day", "week", "month"):
            with self.subTest(mode=mode):
                output = renderer["render"](data, mode, data["today"])
                embedded, _ = json.JSONDecoder().raw_decode(output.split("const data=", 1)[1])
                self.assertEqual(embedded, dict(data, view=mode, focus=data["today"]))

    def test_limited_period(self):
        with self.assertRaises(Problem):
            collect(
                start, start + timedelta(days=101), ZoneInfo("UTC"), {"planning": []}
            )
        with self.assertRaises(Problem):
            run(
                parser().parse_args(
                    "display --compare --profile x --from 2027-01-01 --to 2027-01-02".split()
                )
            )
