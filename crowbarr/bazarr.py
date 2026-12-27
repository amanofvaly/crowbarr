"""Bazarr 1.x API adapter. Search metadata is separate from media publication."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

import httpx

from .config import atomic_write


class BazarrClient:
    def __init__(self, connection):
        self.connection = connection
        self.client = httpx.Client(timeout=180, trust_env=False, headers={"X-Api-Key": connection.api_key})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def history(self, kind, item_id):
        key = "episodeid" if kind == "episodes" else "radarrid"
        response = self.client.get(
            self.connection.url + f"/api/{kind}/history", params={key: item_id, "length": 25}
        )
        response.raise_for_status()
        return response.json()["data"]

    def search(self, kind, item_id):
        key = "episodeid" if kind == "episodes" else "radarrid"
        response = self.client.get(self.connection.url + f"/api/providers/{kind}", params={key: item_id})
        response.raise_for_status()
        return response.json()["data"]

    def download(self, kind, item_id, candidate, series_id=None):
        payload = {
            "episodeid" if kind == "episodes" else "radarrid": item_id,
            "hi": str(candidate.get("hearing_impaired", "False")),
            "forced": str(candidate.get("forced", "False")),
            "original_format": str(candidate.get("original_format", "False")),
            "provider": candidate["provider"],
            "subtitle": candidate["subtitle"],
        }
        if kind == "episodes":
            payload["seriesid"] = series_id
        response = self.client.post(self.connection.url + f"/api/providers/{kind}", data=payload)
        response.raise_for_status()


def target(settings, db, media):
    with db.connect() as connection:
        record = connection.execute("SELECT * FROM managed_media WHERE path=?", (media,)).fetchone()
    if not record:
        return None
    if record["provider"] == "radarr":
        with db.connect() as connection:
            saved = connection.execute("SELECT metadata FROM library_metadata WHERE path=?", (media,)).fetchone()
        year = json.loads(saved["metadata"]).get("year") if saved else None
        return {"kind": "movies", "item_id": record["item_id"], "title": record["title"], "year": year}
    from .arr import ArrClient

    with ArrClient("sonarr", settings.sonarr) as client:
        episodes = client.get_list("episode", seriesId=record["item_id"])
    matches = [episode for episode in episodes if episode.get("episodeFileId") == record["file_id"]]
    if not matches:
        return None
    return {"kind": "episodes", "item_id": matches[0]["id"], "series_id": record["item_id"]}


def inspect_sources(settings, db, media, directory: Path, job_id: int):
    identified = target(settings, db, media)
    if not identified:
        return {"state": "unmapped", "reason": "No managed Sonarr/Radarr item maps to this media"}
    with BazarrClient(settings.bazarr) as client:
        history = client.history(identified["kind"], identified["item_id"])
        candidates = client.search(identified["kind"], identified["item_id"])
    payload = {
        "state": "alternatives_available" if candidates else "exhausted",
        "target": identified,
        "history": history,
        "candidates": candidates,
        "searched_at": time.time(),
    }
    atomic_write(directory / "providers" / f"{job_id}.json", json.dumps(payload))
    return payload


def reject_source(directory, media, source, reason):
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    path = directory / "rejections" / f"{hashlib.sha256(media.encode()).hexdigest()}.json"
    record = json.loads(path.read_text()) if path.exists() else {}
    record[digest] = {"reason": reason, "source": source.name, "time": time.time()}
    atomic_write(path, json.dumps(record))
    return digest


def identity(candidate) -> str:
    """A name for this subtitle that survives a new search.

    Bazarr's ``subtitle`` value is a fresh ID in every search, so it cannot tell whether
    a file was tried before. It is only used when a provider describes nothing else.
    """
    described = [str(candidate.get("url") or ""), *map(str, candidate.get("release_info") or [])]
    parts = [candidate["provider"], *described] if any(described) else [candidate["subtitle"]]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def names_another_film(candidate, work) -> bool:
    """Whether the release name is for a film with another title and another year.

    A file hash can score 100% on a subtitle uploaded against the wrong video. Release
    names that leave the title or the year out say nothing, so they are not excluded.
    """
    if not work.get("title") or not work.get("year"):
        return False
    words = set(re.findall(r"[a-z0-9]+", " ".join(map(str, candidate.get("release_info") or [])).lower()))
    years = {int(word) for word in words if re.fullmatch(r"(?:19|20)\d\d", word)}
    title = set(re.findall(r"[a-z0-9]+", work["title"].lower()))
    return bool(years) and all(abs(year - work["year"]) > 1 for year in years) and not title <= words


def _matched_by_hash(record) -> bool:
    return "hash" in (record.get("matches") or [])


def _tried_path(directory: Path, media) -> Path:
    # Older versions kept "attempts-" files of Bazarr's search IDs, which match nothing.
    return directory / "providers" / f"tried-{hashlib.sha256(str(media).encode()).hexdigest()}.json"


def _tried(directory: Path, media) -> list[dict]:
    path = _tried_path(directory, media)
    return json.loads(path.read_text()) if path.exists() else []


def remove_rejected_download(directory: Path, media, source: Path, reason: str) -> bool:
    """Delete a sidecar that Bazarr created for Crowbarr and the audit then rejected.

    A file that was there before the download, or that changed since, is left alone.
    """
    content = source.read_bytes()
    created = {"path": str(source), "sha256": hashlib.sha256(content).hexdigest()}
    if not any(created in entry["created"] for entry in _tried(directory, media)):
        return False
    key = hashlib.sha256(str(media).encode()).hexdigest()
    atomic_write(directory / "provider-backups" / key / f"{created['sha256']}-{source.name}", content)
    reject_source(directory, str(media), source, reason)
    source.unlink()
    return True


def try_alternative(settings, db, media, directory, job_id):
    """Bound provider retries and preserve every existing provider sidecar before upgrades."""
    from .library import subtitle_sources

    key = hashlib.sha256(str(media).encode()).hexdigest()
    ledger_path, ledger = _tried_path(directory, media), _tried(directory, media)
    payload = inspect_sources(settings, db, str(media), directory, job_id)
    if payload["state"] == "unmapped":
        return payload
    eligible = [
        candidate
        for candidate in payload["candidates"]
        if candidate.get("language") == settings.language
        and str(candidate.get("forced", "False")).lower() == "false"
        and not names_another_film(candidate, payload["target"])
    ]
    tried = {entry["id"] for entry in ledger}
    remaining = [candidate for candidate in eligible if identity(candidate) not in tried]
    if not remaining or len(ledger) >= settings.max_provider_attempts:
        return {"state": "exhausted", "attempts": len(ledger), "alternatives_seen": len(eligible)}
    if not settings.bazarr_download_alternatives:
        return {
            "state": "available",
            "alternatives": len(remaining),
            "reason": "Enable provider upgrades or select an alternative in Bazarr",
        }
    # This only runs when nothing Bazarr supplied so far was usable. Once a hash match is
    # among those, the hash is linked to wrong uploads and stops outranking release names.
    hash_failed = any(entry["hash"] for entry in ledger) or any(map(_matched_by_hash, payload.get("history", [])))
    selected = max(
        remaining,
        key=lambda candidate: (not (hash_failed and _matched_by_hash(candidate)), candidate.get("score", 0)),
    )
    # Bazarr performs the download using its configured provider permissions. It
    # can replace its own sidecar; retain original bytes privately before asking.
    before = {str(source): hashlib.sha256(source.read_bytes()).hexdigest()
              for source in subtitle_sources(media, settings)}
    for source in subtitle_sources(media, settings):
        content = source.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        atomic_write(directory / "provider-backups" / key / f"{digest}-{source.name}", content)
    ledger.append({"id": identity(selected), "hash": _matched_by_hash(selected), "created": []})
    atomic_write(ledger_path, json.dumps(ledger))  # journal before external side effect
    identified = payload["target"]
    with BazarrClient(settings.bazarr) as client:
        client.download(identified["kind"], identified["item_id"], selected, identified.get("series_id"))
    after = {str(source): hashlib.sha256(source.read_bytes()).hexdigest()
             for source in subtitle_sources(media, settings)}
    changed = any(before.get(path) != digest for path, digest in after.items())
    ledger[-1]["created"] = [
        {"path": path, "sha256": digest} for path, digest in after.items() if path not in before
    ]
    atomic_write(ledger_path, json.dumps(ledger))
    return {
        "state": "downloaded" if changed else "discarded",
        "reason": "Subtitle bytes changed; awaiting audio audit" if changed else
                  "Bazarr accepted the request but left no new or changed subtitle",
        "provider": selected["provider"],
        "score": selected.get("score"),
        "release_info": selected.get("release_info"),
        "attempts": len(ledger),
    }
