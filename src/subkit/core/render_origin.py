"""ASS rendering context retained through copies/edits, independent of the character ledger.

Copied characters are insertions. Their old source styles, coordinate system and
file-level Name decisions still matter to rendering, but must never count as a
second occurrence of source text. Optional Run.render_src/render_e travel with
the run through moves and splits; character identity and the ledger use Run.src.
An empty insertion tag can retain the line's original source context after all
its source characters are replaced, without rescaling newly typed ASS tags.
"""

from __future__ import annotations

from ..model.document import Comment, Member, Run
from .editor_text import is_private_run

# Member.extra switch: preview and export leave out the tags the source subtitle carried in this line (a fansub's
# glow, its own \k timing, \fad, \pos …).  The runs stay as they are; switching it off renders them again.
SOURCE_TAGS_OFF = "source_tags_off"
# Member.extra mark: the Effect field was set in DuoSub, for the episode's canvas, so export writes it as it is (as
# tags typed in DuoSub).  A field still as the source line has it is in the source's canvas and gets rescaled.
EFFECT_OWN = "effect_own"


def run_source(member: Member | Comment, run: Run) -> str | None:
    return run.src or run.render_src


def source_id(member: Member) -> str | None:
    return next((sid for r in member.runs if (sid := run_source(member, r))), None)


def source_events(member: Member | Comment) -> set[tuple[str, int]]:
    return {(sid, event) for r in member.runs
            if (sid := run_source(member, r)) is not None
            and (event := r.e if r.src is not None else r.render_e) is not None}


def source_effect(member: Member, sources) -> str | None:
    """The Effect field of the source line the member's text came from (its first source run); None for a typed line
    or a source that is not loaded."""
    for r in member.runs:
        sid = run_source(member, r)
        event = r.e if r.src is not None else r.render_e
        src = sources.get(sid) if sid is not None else None
        if src is not None and event is not None and 0 <= event < len(src.events):
            return src.events[event].effect or ""
    return None


def effect_from_source(member: Member, sources) -> bool:
    """The member's Effect field is its source line's own, in the source's canvas: not set in DuoSub, nor rewritten
    for the episode's canvas in the project file by other means (that field differs from the source's)."""
    return (bool(member.effect) and not member.extra.get(EFFECT_OWN)
            and source_effect(member, sources) == member.effect)


def is_source_tag(run: Run) -> bool:
    """A tag run carried over from the source subtitle; not DuoSub's own gloss / Raw marks or tags typed in DuoSub."""
    return run.kind == "tag" and run.src is not None and bool(run.text) and not is_private_run(run)


def has_source_tags(member: Member) -> bool:
    return any(is_source_tag(r) for r in member.runs)


def rendered_runs(member: Member) -> list[Run]:
    """The runs preview and export render: without the source's tags when the member has them switched off."""
    if not member.extra.get(SOURCE_TAGS_OFF):
        return member.runs
    return [r for r in member.runs if not is_source_tag(r)]


def rendered_text(member: Member) -> str:
    return "".join(r.text for r in rendered_runs(member))
