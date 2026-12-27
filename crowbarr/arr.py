"""Read-only v3 API catalog adapters for Sonarr and Radarr."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path, PureWindowsPath

import httpx

from .config import ArrConnection


@dataclass(frozen=True)
class ManagedFile:
    provider: str
    file_id: int
    item_id: int
    path: str
    remote_path: str
    title: str
    season: int | None = None
    episodes: list[int] = field(default_factory=list)
    episode_title: str = ""
    audio_languages: list[str] = field(default_factory=list)
    poster: bool = False
    year: int | None = None

    def record(self) -> dict:
        return asdict(self)


def map_path(remote: str, connection: ArrConnection) -> Path:
    normalized = remote.replace("\\", "/")
    if ".." in normalized.split("/"):
        raise ValueError("Remote media path contains parent traversal")
    windows = bool(PureWindowsPath(remote).drive)
    comparison = normalized.casefold() if windows else normalized
    for mapping in sorted(connection.mappings, key=lambda m: len(m.remote), reverse=True):
        prefix = mapping.remote.casefold() if windows else mapping.remote
        boundary = prefix.rstrip("/") + "/"
        if comparison.rstrip("/") == prefix.rstrip("/"):
            return Path(mapping.local).resolve()
        if comparison.startswith(boundary):
            relative = normalized[len(boundary) :]
            result = (Path(mapping.local) / relative).resolve()
            if not result.is_relative_to(Path(mapping.local).resolve()):
                raise ValueError("Mapped media escapes its configured directory")
            return result
    if windows:
        raise ValueError("Windows media paths need a path mapping")
    if not Path(remote).is_absolute():
        raise ValueError("API returned a relative media path without a library directory")
    return Path(remote).resolve()


def _remote_path(item: dict, file: dict) -> str:
    if file.get("path"):
        return file["path"]
    if item.get("path") and file.get("relativePath"):
        return item["path"].replace("\\", "/").rstrip("/") + "/" + file["relativePath"].replace("\\", "/")
    raise ValueError("Imported media has no file path in the API response")


class ArrClient:
    def __init__(self, provider: str, connection: ArrConnection, transport=None):
        if provider not in {"sonarr", "radarr"}:
            raise ValueError("Unknown arr service")
        if not connection.url or not connection.api_key:
            raise ValueError("Both service URL and API key are required for library sync")
        self.provider, self.connection = provider, connection
        self.skipped: list[str] = []  # titles with files that monitored_only leaves out
        self.client = httpx.Client(
            timeout=20,
            follow_redirects=False,
            trust_env=False,
            headers={"X-Api-Key": connection.api_key},
            transport=transport,
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def get_list(self, endpoint: str, **params) -> list[dict]:
        response = self.client.get(self.connection.url + "/api/v3/" + endpoint, params=params)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError("Unexpected arr API response; expected a list of records")
        return data

    def event_files(self, payload: dict) -> list[ManagedFile]:
        """Fetch only the imported item; never trust webhook paths or monitoring flags."""
        kind = "series" if self.provider == "sonarr" else "movie"
        item_id = int(payload.get(kind, {}).get("id", 0))
        if item_id <= 0:
            raise ValueError("Import event needs a managed item ID")
        response = self.client.get(self.connection.url + f"/api/v3/{kind}/{item_id}")
        response.raise_for_status()
        item = response.json()
        if self.connection.monitored_only and not item.get("monitored"):
            return []
        if self.provider == "radarr":
            return [self._file(item, item["movieFile"])] if item.get("hasFile") else []
        file_id = int(payload.get("episodeFile", {}).get("id", 0))
        files = self.get_list("episodefile", seriesId=item_id)
        episodes = self.get_list("episode", seriesId=item_id)
        eligible = {
            e.get("episodeFileId")
            for e in episodes
            if e.get("hasFile") and (e.get("monitored") or not self.connection.monitored_only)
        }
        return [self._file(item, f, episodes) for f in files if f["id"] in eligible and f["id"] == file_id]

    def catalog(self) -> list[ManagedFile]:
        return self._sonarr() if self.provider == "sonarr" else self._radarr()

    def _file(self, item: dict, file: dict, episodes: list[dict] | None = None) -> ManagedFile:
        from .catalog import language_codes

        remote = _remote_path(item, file)
        matched = sorted([e for e in episodes or [] if e.get("episodeFileId") == file["id"]],
                         key=lambda e: e.get("episodeNumber", 0))
        info = file.get("mediaInfo") or {}
        return ManagedFile(
            self.provider,
            int(file["id"]),
            int(item["id"]),
            str(map_path(remote, self.connection)),
            remote,
            item.get("title", ""),
            matched[0].get("seasonNumber") if matched else file.get("seasonNumber"),
            [e["episodeNumber"] for e in matched if "episodeNumber" in e],
            " / ".join(e.get("title", "") for e in matched),
            language_codes(info.get("audioLanguages") or info.get("audioLanguage") or []),
            any(i.get("coverType") == "poster" for i in item.get("images", [])),
            item.get("year"),
        )

    def _radarr(self) -> list[ManagedFile]:
        result = []
        for movie in self.get_list("movie"):
            if not movie.get("hasFile", False):
                continue
            if self.connection.monitored_only and not movie.get("monitored", False):
                self.skipped.append(movie.get("title", ""))
                continue
            file = movie.get("movieFile")
            if not isinstance(file, dict) or not file.get("id"):
                raise ValueError("Radarr reports an imported movie without movieFile metadata")
            result.append(self._file(movie, file))
        return result

    def _sonarr(self) -> list[ManagedFile]:
        result = []
        for series in self.get_list("series"):
            if self.connection.monitored_only and not series.get("monitored", False):
                if (series.get("statistics") or {}).get("episodeFileCount"):
                    self.skipped.append(series.get("title", ""))
                continue
            files = self.get_list("episodefile", seriesId=series["id"])
            episodes = self.get_list("episode", seriesId=series["id"]) if files else []
            eligible_ids = None
            if self.connection.monitored_only and files:
                eligible_ids = {
                    e["episodeFileId"]
                    for e in episodes
                    if e.get("monitored", False) and e.get("hasFile", False) and e.get("episodeFileId")
                }
            # Multi-episode releases are represented once by episode-file ID.
            seen = set()
            for file in files:
                file_id = file["id"]
                if file_id in seen or (eligible_ids is not None and file_id not in eligible_ids):
                    continue
                seen.add(file_id)
                result.append(self._file(series, file, episodes))
        return result
