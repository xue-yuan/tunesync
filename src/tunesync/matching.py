"""Score Apple Music candidates against a Spotify track.

An ISRC names one recording, so an ISRC hit is taken as a match. Without
one, catalog search results are scored on title, artist and duration, and a
mismatch in version words ("live", "remix", "acoustic"...) costs a lot,
because those are different recordings with the same title.

The same recording is often on many releases: the artist's own album and a
pile of "Top Hits 2024"-style compilations, all with one ISRC and one score.
Among equals, the release named like the Spotify album wins and compilations
(various-artists or DJ-mix releases) lose, so files land in their real album.

Everything here is pure and offline, so it is tested directly.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

# Score thresholds: at or above MATCHED is accepted without review; between
# UNCERTAIN and MATCHED is shown for review; below UNCERTAIN is "not found"
# (the closest candidates are still kept so one can be picked by hand).
MATCHED = 0.82
UNCERTAIN = 0.55

WEIGHTS = {"title": 0.45, "artist": 0.35, "duration": 0.20}
VERSION_PENALTY = 0.30
EXPLICIT_PENALTY = 0.05

# Ranking only, never the reported score: a compilation still counts as the
# right recording, it is just the last choice of release.
SAME_ALBUM_BONUS = 0.05
COMPILATION_PENALTY = 0.15

# Words that make a different recording of the same song.
VERSION_WORDS = (
    "live",
    "remix",
    "acoustic",
    "instrumental",
    "karaoke",
    "demo",
    "sped up",
    "slowed",
    "unplugged",
    "orchestral",
    "a cappella",
    "acapella",
)

# A file in a DJ library is also another version when it is someone's edit,
# an extended cut, a bootleg, a mashup or a cut from a DJ mix ("[Mixed]",
# often a minute or two). Only for matching files: Apple Music matching
# keeps VERSION_WORDS.
FILE_VERSION_WORDS = VERSION_WORDS + (
    "edit", "extended", "rework", "bootleg", "mashup", "flip", "vip", "dub", "mixed",
)
# DJ-pool and radio labels that name the same recording, dropped first so
# "Radio Edit" or "(Clean)" is not taken for someone's edit.
_SAME_RECORDING = re.compile(
    r"\b(?:radio edit|single edit|album edit|short edit|clean edit|dirty edit|explicit edit"
    r"|clean|dirty|explicit|intro|outro|quick hit)\b"
)
_FEATURED = re.compile(r"(?:[\(\[]\s*|\s)(?:feat\.?|ft\.?|featuring|with)\s+([^\)\]]+)", re.IGNORECASE)
# Han, kana and hangul: names in these scripts are romanised differently by
# every service, so credits in them cannot be compared name by name.
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")

_BRACKETED = re.compile(r"\s*[\(\[（【「][^\)\]）】」]*[\)\]）】」]")
_DASH_SUFFIX = re.compile(r"\s+[-–—]\s+.*$")
_FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s.*$", re.IGNORECASE)
_NON_WORD = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|＆|、|/|\bx\b|\band\b|\bfeat\.?|\bft\.?|\bwith\b)\s*")


def fold(text: str | None) -> str:
    """Lowercase, width-normalised, punctuation-free text for comparison."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = text.replace("&", " and ").replace("’", "'").replace("'", "")
    return _SPACES.sub(" ", _NON_WORD.sub(" ", text)).strip()


def core_title(title: str | None) -> str:
    """The title without brackets, " - Remastered" style suffixes or feat.

    Keeps the original casing, because it is also used as a search term.
    Falls back to the whole title when stripping would leave nothing (a
    title written entirely in brackets).
    """
    original = unicodedata.normalize("NFKC", title or "").strip()
    core = _FEAT.sub("", _DASH_SUFFIX.sub("", _BRACKETED.sub("", original))).strip()
    return core or original


def version_words(title: str | None) -> frozenset[str]:
    folded = f" {fold(title)} "
    return frozenset(w for w in VERSION_WORDS if f" {w} " in folded)


def file_version_words(title: str | None) -> frozenset[str]:
    """Version words of a title, for telling a file's recording apart."""
    folded = f" {_SAME_RECORDING.sub(' ', fold(title))} "
    return frozenset(w for w in FILE_VERSION_WORDS if f" {w} " in folded)


def featured_artists(title: str | None) -> list[str]:
    """Artists a title credits with "feat." / "ft." / "with", folded."""
    names: list[str] = []
    for found in _FEATURED.finditer(unicodedata.normalize("NFKC", title or "")):
        names += split_artists(found.group(1))
    return names


def _same_artist(a: str, b: str) -> bool:
    a, b = a.removeprefix("the "), b.removeprefix("the ")
    if a == b or (min(len(a), len(b)) >= 3 and (a in b or b in a)):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.85


def credits_clash(
    title: str | None, artists: list[str], file_title: str | None, file_artist: str | None
) -> bool:
    """Whether a file credits other guests than the Spotify track: each side
    names someone the other does not ("Stan" with Elton John, the file with
    Dido). One side merely crediting fewer people is no clash, and credits in
    CJK scripts are not compared, being romanised differently everywhere."""
    texts = [title, file_title, file_artist, *artists]
    if any(_CJK.search(text or "") for text in texts):
        return False
    names = [fold(a) for a in artists if fold(a)] + featured_artists(title)
    guests = [fold(a) for a in artists[1:] if fold(a)] + featured_artists(title)
    file_names = split_artists(file_artist) + featured_artists(file_title)
    only_spotify = [n for n in guests if not any(_same_artist(n, m) for m in file_names)]
    only_file = [n for n in file_names if not any(_same_artist(n, m) for m in names)]
    return bool(only_spotify and only_file)


def title_similarity(a: str | None, b: str | None) -> float:
    core_a, core_b = fold(core_title(a)), fold(core_title(b))
    if not core_a or not core_b:
        return 0.0
    score = max(
        SequenceMatcher(None, core_a, core_b).ratio(),
        SequenceMatcher(None, fold(a), fold(b)).ratio(),
    )
    shorter = min(len(core_a), len(core_b))
    if shorter >= 3 and (core_a in core_b or core_b in core_a):
        score = max(score, 0.9)
    return score


def split_artists(text: str | None) -> list[str]:
    parts = _ARTIST_SPLIT.split(unicodedata.normalize("NFKC", text or ""))
    return [p for p in (fold(part) for part in parts) if p]


def artist_similarity(source: list[str], candidate: str | None) -> float:
    """1.0 when any credited Spotify artist appears in the Apple Music credit."""
    names = [fold(name) for name in source if fold(name)]
    whole = fold(candidate)
    if not names or not whole:
        return 0.0
    parts = split_artists(candidate)
    for name in names:
        if name in parts or (len(name) >= 2 and f" {name} " in f" {whole} "):
            return 1.0
    best = max(
        SequenceMatcher(None, name, other).ratio()
        for name in names
        for other in [whole, *parts]
    )
    return best


def duration_similarity(a_ms: int | None, b_ms: int | None) -> float:
    """1.0 within 2 seconds, falling to 0 at 15 seconds; 0.5 when unknown."""
    if not a_ms or not b_ms:
        return 0.5
    diff = abs(a_ms - b_ms) / 1000
    if diff <= 2:
        return 1.0
    if diff >= 15:
        return 0.0
    return 1 - (diff - 2) / 13


def score(source: dict[str, Any], candidate: dict[str, Any]) -> float:
    """How likely ``candidate`` (Apple Music) is ``source`` (Spotify), 0..1."""
    total = (
        WEIGHTS["title"] * title_similarity(source.get("title"), candidate.get("name"))
        + WEIGHTS["artist"]
        * artist_similarity(source.get("artists") or [], candidate.get("artist"))
        + WEIGHTS["duration"]
        * duration_similarity(source.get("duration_ms"), candidate.get("duration_ms"))
    )
    if version_words(source.get("title")) != version_words(candidate.get("name")):
        total -= VERSION_PENALTY
    explicit = source.get("explicit")
    if explicit is not None and bool(explicit) != bool(candidate.get("explicit")):
        total -= EXPLICIT_PENALTY
    return round(max(0.0, min(1.0, total)), 3)


def is_compilation(candidate: dict[str, Any]) -> bool:
    """A release that collects other releases' recordings.

    Decided by the album's credit when known: an album credited to someone
    other than the song's artist ("Various Artists" or a localised form, a DJ) is one,
    flagged or not, and the artist's own album is not, even when Apple flags
    it (it does, for some ordinary albums). Both names come from Apple, so
    they are localised alike. Otherwise Apple's ``isCompilation`` flag, and
    any DJ mix.
    """
    if " dj mix " in f" {fold(candidate.get('album'))} ":
        return True
    album_artist, artist = candidate.get("album_artist"), candidate.get("artist")
    if album_artist and artist:
        return artist_similarity(split_artists(album_artist), artist) < 0.8
    return bool(candidate.get("compilation"))


def same_album(source_album: str | None, candidate_album: str | None) -> bool:
    """Spotify and Apple name one release alike, give or take " - Single" or
    "(Deluxe Edition)"."""
    a, b = fold(core_title(source_album)), fold(core_title(candidate_album))
    return bool(a) and a == b


def preference(source: dict[str, Any], candidate: dict[str, Any]) -> float:
    """Tie-breaker between candidates: the real album over a compilation."""
    value = 0.0
    if same_album(source.get("album"), candidate.get("album")):
        value += SAME_ALBUM_BONUS
    if is_compilation(candidate):
        value -= COMPILATION_PENALTY
    return value


def rank(
    source: dict[str, Any], candidates: list[dict[str, Any]]
) -> list[tuple[float, dict[str, Any]]]:
    """Candidates best first. An ISRC hit outranks any score; then the score,
    nudged by :func:`preference`."""
    isrc = (source.get("isrc") or "").upper()
    seen: set[str] = set()
    scored = []
    for candidate in candidates:
        key = candidate.get("id") or ""
        if key in seen:
            continue
        seen.add(key)
        hit = bool(isrc) and (candidate.get("isrc") or "").upper() == isrc
        value = score(source, candidate)
        scored.append((hit, value + preference(source, candidate), value, candidate))
    scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [(value, candidate) for _, _, value, candidate in scored]


def classify(source: dict[str, Any], best: dict[str, Any] | None, value: float) -> str:
    """matched / uncertain / not_found for the best-ranked candidate."""
    if best is None:
        return "not_found"
    isrc = (source.get("isrc") or "").upper()
    if isrc and (best.get("isrc") or "").upper() == isrc:
        return "matched"
    if value >= MATCHED:
        return "matched"
    if value >= UNCERTAIN:
        return "uncertain"
    return "not_found"


def search_terms(title: str | None, artists: list[str]) -> list[str]:
    """Queries to try in order: title with main artist, then the title alone."""
    core = core_title(title)
    terms = []
    if artists:
        terms.append(f"{core} {artists[0]}")
    terms.append(core)
    return [t for i, t in enumerate(terms) if t.strip() and t not in terms[:i]]
