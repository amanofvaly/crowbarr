"""A film gets the right subtitle even when a provider offers the wrong one first."""

import hashlib
import json

import httpx
import pytest
from test_processor import alignment_stub, long_video, queued, wrong_episode  # noqa: F401

from crowbarr import bazarr
from crowbarr.arr import ArrClient
from crowbarr.config import ArrConnection, Connection, Settings
from crowbarr.db import Database
from crowbarr.integrations import deliver_plex
from crowbarr.library import scan_arr, signature
from crowbarr.processor import process

FILM = {"kind": "movies", "item_id": 1, "title": "Harry Potter and the Half-Blood Prince", "year": 2009}


def option(number, release, score=99, by_hash=False):
    return {
        "provider": "opensubtitlescom",
        "url": f"https://subtitles.example/{number}",
        "release_info": [release],
        "uploader": "someone",
        "language": "en",
        "score": score,
        "matches": ["hash"] if by_hash else ["title", "year"],
    }


class Provider:
    """Bazarr as it behaves: every search gives the same subtitles new IDs."""

    def __init__(self, monkeypatch, options, history=(), write=None):
        self.searches, self.downloaded = 0, []
        self.options, self.write = options, write

        def search(*args):
            self.searches += 1
            candidates = [{**o, "subtitle": f"{self.searches}-{i}"} for i, o in enumerate(options)]
            return {"state": "alternatives_available", "target": FILM, "history": list(history),
                    "candidates": candidates}

        provider = self

        class Client:
            def __init__(self, *args): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass

            def download(self, kind, item, candidate, series):
                provider.downloaded.append(candidate["url"].rsplit("/", 1)[1])
                if provider.write:
                    provider.write(candidate)

        monkeypatch.setattr(bazarr, "inspect_sources", search)
        monkeypatch.setattr(bazarr, "BazarrClient", Client)


@pytest.fixture
def film(tmp_path):
    path = tmp_path / "film" / "film.mkv"
    path.parent.mkdir()
    path.touch()
    path.with_suffix(".en.srt").write_text("original")
    return path


def attempts(film, tmp_path, times):
    settings = Settings(bazarr_download_alternatives=True, max_provider_attempts=3)
    return [bazarr.try_alternative(settings, None, film, tmp_path, 1) for _ in range(times)]


def test_the_same_subtitle_is_not_downloaded_again_under_a_new_search_id(film, tmp_path, monkeypatch):
    provider = Provider(monkeypatch, [option(1, "a", 100), option(2, "b", 99), option(3, "c", 98)])
    results = attempts(film, tmp_path, 4)
    assert provider.downloaded == ["1", "2", "3"]
    assert results[-1]["state"] == "exhausted"


def test_attempts_wasted_by_older_versions_do_not_use_up_the_budget(film, tmp_path, monkeypatch):
    key = hashlib.sha256(str(film).encode()).hexdigest()
    (tmp_path / "providers").mkdir()
    (tmp_path / "providers" / f"attempts-{key}.json").write_text('["x","y","z"]')
    provider = Provider(monkeypatch, [option(1, "a")])
    attempts(film, tmp_path, 1)
    assert provider.downloaded == ["1"]


def test_a_subtitle_named_for_another_film_is_never_downloaded(film, tmp_path, monkeypatch):
    provider = Provider(monkeypatch, [
        option(1, "Pride.and.Prejudice.2005.720p.BrRip.x264.BOKUTOX.YIFY", 100, by_hash=True),
        option(2, "Harry.Potter.and.the.Half.Blood.Prince.2009.720p.BrRip.x264.YIFY"),
    ])
    attempts(film, tmp_path, 3)
    assert provider.downloaded == ["2"]


@pytest.mark.parametrize("release", [
    "720p.BluRay.x264-REFiNED",
    "Harry.Potter.i.Ksiaze.Polkrwi.2009.720p",
    "Harry Potter and the Half-Blood Prince 1080p",
    "Harry.Potter.and.the.Half.Blood.Prince.fixed.2012",
])
def test_a_release_name_that_does_not_contradict_the_film_is_kept(release):
    assert not bazarr.names_another_film(option(1, release), FILM)


def test_a_year_in_the_title_is_not_taken_for_a_release_year():
    work = {"title": "Blade Runner 2049", "year": 2017}
    assert not bazarr.names_another_film(option(1, "Blade.Runner.2049.2017.1080p"), work)
    assert not bazarr.names_another_film(option(1, "Blade.Runner.2049.1080p"), work)


def test_a_hash_match_goes_first_until_one_fails(film, tmp_path, monkeypatch):
    options = [option(1, "720p", 100, True), option(2, "720p x264", 100, True), option(3, "x")]
    provider = Provider(monkeypatch, options)
    attempts(film, tmp_path, 3)
    assert provider.downloaded == ["1", "3", "2"]


def test_a_hash_match_that_failed_before_crowbarr_saw_the_film_counts(film, tmp_path, monkeypatch):
    provider = Provider(monkeypatch, [option(1, "720p", 100, True), option(2, "x")], [{"matches": ["hash"]}])
    attempts(film, tmp_path, 1)
    assert provider.downloaded == ["2"]


def test_only_an_untouched_download_is_deleted(film, tmp_path, monkeypatch):
    downloaded = film.with_suffix(".en.hi.srt")
    Provider(monkeypatch, [option(1, "a")], write=lambda c: downloaded.write_text("wrong"))
    attempts(film, tmp_path, 1)
    original = film.with_suffix(".en.srt")
    assert not bazarr.remove_rejected_download(tmp_path, film, original, "wrong film")
    downloaded.write_text("edited by a person")
    assert not bazarr.remove_rejected_download(tmp_path, film, downloaded, "wrong film")
    assert original.exists() and downloaded.exists()
    downloaded.write_text("wrong")
    assert bazarr.remove_rejected_download(tmp_path, film, downloaded, "wrong film")
    assert not downloaded.exists()
    assert "wrong" in [p.read_text() for p in (tmp_path / "provider-backups").rglob("*.srt")]


def test_a_rejected_download_is_gone_when_crowbarr_writes_its_own(long_video, tmp_path, monkeypatch):  # noqa: F811
    transcriber = wrong_episode(long_video)
    original = long_video.with_suffix(".en.srt")
    downloaded = long_video.with_suffix(".en.hi.srt")
    settings, db, job = queued(long_video, tmp_path)
    settings = settings.model_copy(update={
        "bazarr": settings.bazarr.model_copy(update={"url": "http://bazarr"}),
        "radarr": settings.radarr.model_copy(update={"url": "http://radarr"}),
        "bazarr_download_alternatives": True,
    })
    Provider(monkeypatch, [option(1, "a")], write=lambda c: downloaded.write_text(original.read_text()))
    bazarr.try_alternative(settings, db, long_video, db.path.parent, job["id"])
    assert downloaded.exists()
    job["signature"] = signature(long_video, None, settings)

    result = process(job, settings, db.path.parent, db, transcriber, alignment_stub)

    assert result["state"] == "completed"
    assert not downloaded.exists() and original.exists()
    assert json.loads(result["report"])["removed_downloads"] == [downloaded.name]
    # The stored input matches the folder, so the next scan does not audit it again.
    assert db.get(job["id"])["signature"] == signature(long_video, None, settings)


def radarr(tmp_path, movies, monitored_only=True):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=movies))
    connection = ArrConnection(url="http://radarr", api_key="k", monitored_only=monitored_only)
    settings = Settings(radarr=connection)
    db = Database(tmp_path / "crowbarr.db")
    scan_arr(settings, db, lambda provider, c: ArrClient(provider, c, transport=transport))
    return " ".join(n["message"] for n in db.snapshot()["notices"])


def test_films_skipped_as_unmonitored_are_named(tmp_path):
    movies = [
        {"id": 1, "title": "Half-Blood Prince", "monitored": False, "hasFile": True,
         "movieFile": {"id": 1, "path": "/movies/a.mkv"}},
        {"id": 2, "title": "Not downloaded", "monitored": False, "hasFile": False},
    ]
    notice = radarr(tmp_path, movies)
    assert "1 film not checked" in notice and "Half-Blood Prince" in notice
    assert "Not downloaded" not in notice
    assert "not checked" not in radarr(tmp_path, movies, monitored_only=False)


def plex(monkeypatch, tmp_path, streams):
    output = tmp_path / "film.crowbarr.en.srt"
    output.write_text("ours")
    real_client, selected = httpx.Client, []
    video = (f'<MediaContainer><Video ratingKey="7"><Media><Part id="55" file="/m/film.mkv">{streams}'
             "</Part></Media></Video></MediaContainer>")

    def handler(request):
        path = request.url.path
        if path == "/library/parts/55":
            selected.append(request.url.params["subtitleStreamID"])
        if path.startswith("/library/streams/"):
            return httpx.Response(200, text="ours" if path.endswith("/2") else "theirs")
        if path == "/library/sections":
            return httpx.Response(200, text='<MediaContainer><Directory key="1" type="movie"/></MediaContainer>')
        return httpx.Response(200, text=video)

    monkeypatch.setattr(httpx, "Client",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    delivery = deliver_plex(Connection(url="http://plex", api_key="k"), "/m/film.mkv", str(output), [])
    assert delivery["state"] == "discovered"
    return selected


OURS = '<Stream id="2" key="/library/streams/2" streamType="3" languageCode="eng"/>'


@pytest.mark.parametrize(("other", "expected"), [
    ('id="1" languageCode="eng" selected="1"', ["2"]),
    ('id="1" languageCode="eng"', []),
    ('id="1" languageCode="fra" selected="1"', []),
])
def test_plex_switches_from_the_replaced_subtitle_only(monkeypatch, tmp_path, other, expected):
    streams = f'<Stream {other} key="/library/streams/1" streamType="3"/>' + OURS
    assert plex(monkeypatch, tmp_path, streams) == expected
