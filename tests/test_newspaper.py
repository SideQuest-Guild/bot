"""Unit tests for the Herald's generated newspaper front-page image."""

from io import BytesIO

from PIL import Image

from sidequest_bot.api_client import WeeklyIssue, WeeklyLesson, WeeklyLine, WeeklyQuiz, WeeklySection
from sidequest_bot.lib.newspaper import render_newspaper


def _issue(**overrides: object) -> WeeklyIssue:
    base: dict[str, object] = {
        "week": "2026-01-05",
        "number": 3,
        "headline": "Hyjal Summit opens its gates",
        "intro": "This week the guild cleared Hyjal Summit for the first time, and two new recruits signed the ledger.",
        "sections": [
            WeeklySection(
                title="Raids",
                lines=[WeeklyLine(text="Hyjal Summit: Archimonde tuned down 5%", url="https://example.com/a")],
            )
        ],
        "lesson": WeeklyLesson(
            title="Threat basics", body=["Tanks pull first.", "DPS waits for the pull."], tip="Use Sunder Armor early."
        ),
        "macros": [],
        "quiz": WeeklyQuiz(question="Who tanks Archimonde?", choices=["The Warrior", "The Paladin"]),
        "hunt": None,
        "prize": "A Primal Mooncloth bag",
        "cover": "",
        "caption": "",
    }
    base.update(overrides)
    return WeeklyIssue.model_validate(base)


class TestRenderNewspaper:
    def test_returns_a_valid_png(self) -> None:
        data = render_newspaper(_issue())

        image = Image.open(BytesIO(data))
        assert image.format == "PNG"
        assert image.width > 0
        assert image.height > 0

    def test_longer_content_draws_a_taller_image(self) -> None:
        short = render_newspaper(_issue(intro="Short week."))
        long_sections = [
            WeeklySection(title=f"Section {n}", lines=[WeeklyLine(text=f"Line {n}.{i}") for i in range(4)])
            for n in range(4)
        ]
        tall = render_newspaper(_issue(sections=long_sections))

        assert Image.open(BytesIO(tall)).height > Image.open(BytesIO(short)).height

    def test_no_sections_still_renders(self) -> None:
        data = render_newspaper(_issue(sections=[]))

        image = Image.open(BytesIO(data))
        assert image.format == "PNG"
