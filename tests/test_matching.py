from tunesync.matching import (
    MATCHED,
    UNCERTAIN,
    artist_similarity,
    classify,
    core_title,
    credits_clash,
    file_version_words,
    is_compilation,
    rank,
    score,
    search_terms,
    title_similarity,
    version_words,
)


def song(name, artist, duration_ms=200_000, isrc=None, explicit=False, id="1"):
    return {
        "id": id,
        "name": name,
        "artist": artist,
        "duration_ms": duration_ms,
        "isrc": isrc,
        "explicit": explicit,
    }


SOURCE = {
    "title": "Blinding Lights",
    "artists": ["The Weeknd"],
    "duration_ms": 200_040,
    "isrc": None,
    "explicit": False,
}


def test_core_title_drops_decorations_but_keeps_casing():
    assert core_title("Yesterday - Remastered 2009") == "Yesterday"
    assert core_title("Stay (feat. Justin Bieber)") == "Stay"
    assert core_title("Song feat. Someone") == "Song"
    assert core_title("(I Can't Get No) Satisfaction") == "Satisfaction"
    assert core_title("(Interlude)") == "(Interlude)"


def test_version_words_tell_recordings_apart():
    assert version_words("Song - Live at Wembley") == {"live"}
    assert version_words("Song (Acoustic Version)") == {"acoustic"}
    assert version_words("Alive") == frozenset()


def test_title_similarity_ignores_remaster_suffixes():
    assert title_similarity("Yesterday - Remastered 2009", "Yesterday") >= 0.9
    assert title_similarity("晴天", "晴天") == 1.0
    assert title_similarity("Blinding Lights", "Save Your Tears") < 0.5


def test_artist_similarity_handles_joint_credits():
    assert artist_similarity(["Simon & Garfunkel"], "Simon & Garfunkel") == 1.0
    assert artist_similarity(["Justin Bieber"], "The Kid LAROI & Justin Bieber") == 1.0
    assert artist_similarity(["Daft Punk"], "Pharrell Williams") < 0.6


def test_exact_match_scores_high_and_versions_are_penalised():
    assert score(SOURCE, song("Blinding Lights", "The Weeknd")) >= MATCHED
    live = score(SOURCE, song("Blinding Lights (Live)", "The Weeknd"))
    assert live < MATCHED


def test_duration_and_explicit_break_ties():
    near = song("Blinding Lights", "The Weeknd", 200_500, id="a")
    far = song("Blinding Lights", "The Weeknd", 260_000, id="b")
    explicit = song("Blinding Lights", "The Weeknd", 200_500, explicit=True, id="c")
    ranked = rank(SOURCE, [far, explicit, near])
    assert [c["id"] for _, c in ranked] == ["a", "c", "b"]


def test_isrc_hit_outranks_and_matches():
    source = {**SOURCE, "isrc": "USUG11904206"}
    hit = song("Blinding Lights - Single", "The Weeknd", 201_000, isrc="usug11904206", id="hit")
    other = song("Blinding Lights", "The Weeknd", 200_040, id="other")
    ranked = rank(source, [other, hit])
    assert ranked[0][1]["id"] == "hit"
    assert classify(source, ranked[0][1], ranked[0][0]) == "matched"


def test_classify_thresholds():
    best = song("x", "y")
    assert classify(SOURCE, best, MATCHED) == "matched"
    assert classify(SOURCE, best, UNCERTAIN) == "uncertain"
    assert classify(SOURCE, best, UNCERTAIN - 0.01) == "not_found"
    assert classify(SOURCE, None, 0.0) == "not_found"


def test_rank_drops_duplicate_ids():
    same = song("Blinding Lights", "The Weeknd", id="dup")
    assert len(rank(SOURCE, [same, dict(same)])) == 1


def test_search_terms():
    assert search_terms("Stay (feat. Justin Bieber)", ["The Kid LAROI", "Justin Bieber"]) == [
        "Stay The Kid LAROI",
        "Stay",
    ]
    assert search_terms("Solo", []) == ["Solo"]


def test_compilations_rank_after_the_real_album_without_changing_the_score():
    source = {**SOURCE, "isrc": "USUG11904206", "album": "After Hours"}
    hit = dict(isrc="USUG11904206")
    hits = {**song("Blinding Lights", "The Weeknd", **hit, id="hits"),
            "album": "Top Hits 2020", "album_artist": "Various Artists", "compilation": True}
    deluxe = {**song("Blinding Lights", "The Weeknd", **hit, id="deluxe"),
              "album": "After Hours (Deluxe)", "album_artist": "The Weeknd"}
    single = {**song("Blinding Lights", "The Weeknd", **hit, id="single"),
              "album": "Blinding Lights - Single", "album_artist": "The Weeknd"}
    ranked = rank(source, [hits, single, deluxe])
    assert [c["id"] for _, c in ranked] == ["deluxe", "single", "hits"]
    assert {value for value, _ in ranked} == {1.0}


def test_right_recording_on_a_compilation_beats_wrong_one_on_the_album():
    source = {**SOURCE, "album": "After Hours"}
    hits = {**song("Blinding Lights", "The Weeknd", id="hits"),
            "album": "Top Hits 2020", "album_artist": "Various Artists", "compilation": True}
    live = {**song("Blinding Lights (Live)", "The Weeknd", id="live"),
            "album": "After Hours", "album_artist": "The Weeknd"}
    assert [c["id"] for _, c in rank(source, [live, hits])] == ["hits", "live"]


def test_is_compilation():
    assert is_compilation({"compilation": True})
    assert is_compilation({"artist": "Yeah Yeah Yeahs", "album_artist": "群星"})
    assert is_compilation({"artist": "Dr. Dre", "album": "90's Hip Hop Mix, Pt. 1 (DJ Mix)"})
    assert not is_compilation({"artist": "Ice Spice & Lil Tjay", "album_artist": "Ice Spice"})
    assert not is_compilation({"artist": "艾勒比", "album_artist": "艾勒比"})
    assert not is_compilation({"artist": "Boyz", "album": "Boyz on Top - Single"})
    assert not is_compilation({"artist": "Someone"})
    # Apple flags some ordinary albums; the artist's own credit wins.
    assert not is_compilation(
        {"compilation": True, "artist": "Shenseea & Tyga", "album_artist": "Shenseea"}
    )


def test_file_versions_count_edits_but_not_radio_labels():
    assert file_version_words("Lose Yourself (FRED MAKKARI Party People Edit)") == {"edit"}
    assert file_version_words("Gangsta's Paradise (Extended Version)") == {"extended"}
    assert file_version_words("Like A G6 (Curbi Bootleg)") == {"bootleg"}
    assert file_version_words("Deep Cover (ft. Snoop Dogg) [Mixed]") == {"mixed"}
    assert file_version_words("Song (Original Mix)") == frozenset()
    assert file_version_words("Song - Radio Edit") == frozenset()
    assert file_version_words("Song (Clean)") == frozenset()
    assert file_version_words("Song (Dirty Intro)") == frozenset()
    assert file_version_words("Song (Clean Extended)") == {"extended"}
    assert file_version_words("Credit Where It's Due") == frozenset()


def test_other_guests_on_both_sides_clash():
    assert credits_clash("Stan", ["Eminem", "Elton John"], "Stan (feat. Dido)", "Eminem")
    assert credits_clash(
        "DON'T KILL THE PARTY (feat. Tyga, Shoreline Mafia & Quavo) - Coast 2 Coast",
        ["Ty Dolla $ign", "Tyga", "Shoreline Mafia", "Quavo"],
        "DON'T KILL THE PARTY (feat. Quavo & Juicy J)",
        "Ty Dolla $ign",
    )
    # One side crediting fewer people is not another recording.
    assert not credits_clash("Stan", ["Eminem", "Dido"], "Stan", "Eminem")
    assert not credits_clash("C.R.E.A.M.", ["Wu-Tang Clan"], "C.R.E.A.M. (feat. Method Man)", "Wu-Tang Clan")
    assert not credits_clash("Sexy Bitch (feat. Akon)", ["David Guetta", "Akon"], "Sexy Bitch", "David Guetta & Akon")
    # Romanised differently by every service: not compared.
    assert not credits_clash("ROYAL MILK TEA", ["MEZZ", "なかむらみなみ"], "ROYAL MILK TEA", "MEZZ & Nakamura Minami")
