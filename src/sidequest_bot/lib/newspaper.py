"""Render a Discord-sized front page with the guild site's crest, type and rotating paintings."""

from datetime import date
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    from sidequest_bot.api_client import WeeklyIssue

ART = Path(__file__).with_name("herald_art")
PLATES = ("hero-art.jpg", "panel-raid.jpg", "panel-journey.jpg")
WIDTH = 1280
PAD = 48
CENTER = WIDTH // 2
PAPER = "#f0e2bf"
INK = "#261e14"
RED = "#7b261e"


def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(ART / "LibertinusSerifDisplay.ttf", size)


def _fit(text: str, font: ImageFont.FreeTypeFont, *, rows: int) -> list[str]:
    """Wrap to the press width. Bound even unbroken officer headlines and long links."""
    limit = WIDTH - PAD * 2
    remaining = " ".join(text.split())
    lines = []
    while remaining and len(lines) < rows:
        if font.getlength(remaining) <= limit:
            lines.append(remaining)
            break
        last = len(lines) + 1 == rows
        suffix = "..." if last else ""
        low, high = 1, len(remaining)
        while high - low > 1:
            middle = (high + low) // 2
            if font.getlength(remaining[:middle] + suffix) <= limit:
                low = middle
            else:
                high = middle
        space = remaining.rfind(" ", 0, low + 1)
        cut = space if space > 0 else low
        lines.append(remaining[:cut] + suffix)
        remaining = remaining[cut:].strip()
    return lines


def render_newspaper(issue: WeeklyIssue) -> bytes:
    """Return one PNG teaser. The embed and its permalink carry the full text and source links."""
    mast, headline, small = _font(102), _font(64), _font(38)
    title = _fit(issue.headline, headline, rows=2)
    teasers = [
        section.lines[0].text
        for section in issue.sections
        if section.lines and section.lines[0].text not in {issue.headline, "Full calendar and sign-ups"}
    ]
    if issue.lesson.title != issue.headline:
        teasers.insert(0, f"Handbook: {issue.lesson.title}")
    else:
        teasers.insert(0, issue.quiz.question)
    briefs = [_fit(text, small, rows=1)[0] for text in teasers[:3] if text.strip()]
    image = Image.new("RGB", (WIDTH, 570 + 74 * len(title) + 50 * len(briefs)), PAPER)
    draw = ImageDraw.Draw(image)
    stamp = date.fromisoformat(issue.week).strftime("%B %d, %Y").replace(" 0", " ")
    draw.text((PAD, 44), f"Issue No. {issue.number}", font=small, fill=RED, anchor="lm")
    draw.text((WIDTH - PAD, 44), stamp, font=small, fill=RED, anchor="rm")
    for y in (75, 82, 216, 223, image.height - 34, image.height - 27):
        draw.line((PAD, y, WIDTH - PAD, y), fill=RED, width=2)
    left = "The SideQuest"
    right = "Herald"
    with Image.open(ART / "crest.png") as crest:
        x = round(CENTER + (mast.getlength(left) - mast.getlength(right) - crest.width) / 2)
        image.paste(crest, (x, 110), crest)
        draw.text((x - 14, 151), left, font=mast, fill=INK, anchor="rm")
        draw.text((x + crest.width + 14, 151), right, font=mast, fill=INK, anchor="lm")
    y = 243
    for line in title:
        draw.text((CENTER, y + 30), line, font=headline, fill=INK, anchor="mm")
        y += 74
    with Image.open(ART / PLATES[(issue.number - 1) % len(PLATES)]) as plate:
        image.paste(plate, (PAD, y))
        y += plate.height + 27
    for line in briefs:
        draw.text((CENTER, y), line, font=small, fill=INK, anchor="mm")
        y += 50
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()
