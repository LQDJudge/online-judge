from datetime import datetime

from django.utils import timezone

from judge.models import RecapSnapshot

from .context import Capture, ICT
from .contests import Competition
from .contributions import add_impact, collect_publications
from .learning import collect_learning, course_creators
from .solving import collect_code


def check_window(year, cutoff):
    if year != 2026 or timezone.is_naive(cutoff):
        raise ValueError("Expected an aware cutoff for the 2026 recap")
    if (
        not datetime(year, 1, 1, tzinfo=ICT)
        < cutoff
        <= datetime(year + 1, 1, 1, tzinfo=ICT)
        or cutoff > timezone.now()
    ):
        raise ValueError(
            "The exclusive cutoff must be within the completed part of the year"
        )


def capture(year, cutoff):
    check_window(year, cutoff)
    ctx = Capture(year, cutoff)
    competition = Competition(ctx)
    collect_code(ctx, competition)
    collect_learning(ctx, competition)
    course_creators(ctx)
    rated = competition.finish()
    collect_publications(ctx, rated)
    snapshots = []
    for u, s in sorted(ctx.students.items()):
        if not s.first:
            continue
        add_impact(ctx, u, s)
        character = s.finish(ctx.joined[u].astimezone(ICT), year)
        snapshots.append(
            RecapSnapshot(profile_id=u, character_key=character, facts=s.facts)
        )
    return ctx.community, snapshots
