"""Idempotent REST reconciler for the mega-media stack.

Reads /etc/reconciler/config.yaml (from a ConfigMap) plus API keys mounted
as env vars, then converges Prowlarr's Applications/Indexers/DownloadClients
plus each *arr's DownloadClients (the main SABnzbd one and any tag-routed
extras) and RootFolder against the desired state.
Safe to re-run on a CronJob schedule; each resource is keyed and PUT in
place rather than recreated.

Bypasses raw DB inserts (the chart's previous approach) — talks to the
documented REST APIs, which are stable across major *arr versions where
the DB schema is not.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import yaml

try:  # optional: the process runs fine without it, metrics just go dark
    import prometheus_client
except ImportError:  # pragma: no cover - exercised only when the dep is absent
    prometheus_client = None  # type: ignore[assignment]

log = logging.getLogger("reconciler")


@dataclass
class ArrService:
    name: str                                 # "sonarr"
    impl: str                                 # "Sonarr" (Prowlarr's Implementation/ConfigContract prefix)
    url: str                                  # http://mega-sonarr.media.svc.cluster.local:8989
    api_key: str
    api_version: str                          # "v3" for sonarr/radarr, "v1" for lidarr/prowlarr
    root_folder_path: str | None = None       # resolved by helm: defaults to /media/<mediaDir>, overridable via arrs.<svc>.rootFolderPath
    search: dict[str, Any] = field(default_factory=dict)  # syncCategories etc., merged into Prowlarr Application fields
    min_version: str | None = None             # optional known-good floor; below it we warn about possible schema/API drift
    download_category: str | None = None       # SABnzbd category this *arr files jobs under; None = DEFAULT_CATEGORIES
    media_management: dict[str, Any] = field(default_factory=dict)  # keys merged into /config/mediamanagement
    extra_download_clients: list[dict[str, Any]] = field(default_factory=list)  # tag-routed SABnzbd clients
    quality_definitions: dict[str, dict[str, Any]] = field(default_factory=dict)  # quality name -> size fields


# Lidarr is still on v1; Sonarr and Radarr are on v3.
ARR_API_VERSIONS = {
    "sonarr": "v3",
    "radarr": "v3",
    "lidarr": "v1",
}


def load_config() -> dict[str, Any]:
    with open("/etc/reconciler/config.yaml") as f:
        return yaml.safe_load(f)


def env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"missing required env var: {name}")
    return val


def wait_for_ready(services: list[ArrService], timeout: int = 300) -> list[ArrService]:
    """Poll each /ping until 200 or timeout, returning the services that became
    ready. *arr instances refuse POSTs while their DB migrations are still
    running, so this avoids racing a fresh install. Unreachable services are
    skipped with a warning rather than aborting the reconcile — one bad *arr
    (broken image, crash loop) shouldn't starve the others."""
    deadline = time.time() + timeout
    pending = list(services)
    ready: list[ArrService] = []
    while pending and time.time() < deadline:
        still_pending: list[ArrService] = []
        for svc in pending:
            try:
                r = httpx.get(f"{svc.url}/ping", timeout=5)
                if r.status_code == 200:
                    log.info("ready: %s", svc.name)
                    ready.append(svc)
                    continue
            except httpx.RequestError as e:
                log.debug("not ready %s: %s", svc.name, e)
            still_pending.append(svc)
        if still_pending:
            time.sleep(3)
        pending = still_pending
    if pending:
        names = ", ".join(s.name for s in pending)
        log.warning("services did not become ready (skipping): %s", names)
    return ready


def arr_client(svc: ArrService) -> httpx.Client:
    return httpx.Client(
        base_url=f"{svc.url}/api/{svc.api_version}",
        headers={"X-Api-Key": svc.api_key},
        timeout=30,
    )


def upsert(client: httpx.Client, resource: str, desired: dict[str, Any],
           key: str = "name", skip_if_exists: bool = False) -> None:
    """GET /api/<ver>/<resource>, find by `key` (default "name"), PUT if present,
    POST if not. Use key="path" for RootFolders, whose natural identity is the
    filesystem path rather than a display name.

    Set skip_if_exists=True for resources the *arr API treats as immutable
    (e.g. Radarr's RootFolders only accept POST/DELETE — PUT returns 405).
    A path that already exists is already correct; nothing to update.

    More than one record under the identity is collapsed to one first: see
    `collapse_duplicates`."""
    identity = desired.get(key)
    existing = client.get(f"/{resource}").raise_for_status().json()
    matches = [r for r in existing if r.get(key) == identity]
    match = collapse_duplicates(client, resource, identity, matches) if len(matches) > 1 else next(iter(matches), None)
    if match:
        if skip_if_exists:
            log.info("exists %s: %s (skip)", resource, identity)
            return
        merged = {**match, **desired, "id": match["id"]}
        r = client.put(f"/{resource}/{match['id']}", json=merged)
        if r.status_code >= 400:
            log.error("PUT %s/%s failed: %s %s", resource, identity, r.status_code, r.text)
            r.raise_for_status()
        log.info("updated %s: %s", resource, identity)
    else:
        r = client.post(f"/{resource}", json=desired)
        if r.status_code >= 400:
            log.error("POST %s/%s failed: %s %s", resource, identity, r.status_code, r.text)
            r.raise_for_status()
        log.info("created %s: %s", resource, identity)


def collapse_duplicates(client: httpx.Client, resource: str, identity: Any,
                        matches: list[dict[str, Any]]) -> dict[str, Any]:
    """Several records under one managed name: keep the lowest id, DELETE the
    others when they are identical to it apart from their id, and return the
    one kept. The *arrs want names unique, so until then every PUT fails with
    "Should be unique" (two identical "Plex" notifications in Radarr,
    2026-12-22). This is the one exception to never pruning: a record identical
    to the managed one is a copy of it, not something a person made. If any
    differs, nothing is deleted and RuntimeError names the ids, for a person
    to sort out."""
    keep, *extra = sorted(matches, key=lambda rec: rec["id"])
    same = {k: v for k, v in keep.items() if k != "id"}
    differ = [rec["id"] for rec in extra if {k: v for k, v in rec.items() if k != "id"} != same]
    if differ:
        raise RuntimeError(f"{len(matches)} {resource} records named {identity!r} "
                           f"(ids {[rec['id'] for rec in matches]}) and {differ} differ from {keep['id']}: "
                           "none deleted; remove the extra by hand")
    for rec in extra:
        client.delete(f"/{resource}/{rec['id']}").raise_for_status()
        log.warning("deleted duplicate %s %r (id %s, a copy of id %s)", resource, identity, rec["id"], keep["id"])
    return keep


# SABnzbd download-client field names differ per *arr: Sonarr says "Tv",
# Radarr "Movie", Lidarr "Music", and Prowlarr has a single category/priority.
# An *arr silently ignores field names it doesn't know, so sending Sonarr's
# names to Radarr looks like it works while the setting never lands.
SAB_FIELDS: dict[str, tuple[str, str | None, str | None]] = {
    # name: (category field, recent-priority field, older-priority field)
    "sonarr": ("tvCategory", "recentTvPriority", "olderTvPriority"),
    "radarr": ("movieCategory", "recentMoviePriority", "olderMoviePriority"),
    "lidarr": ("musicCategory", "recentMusicPriority", "olderMusicPriority"),
    "prowlarr": ("category", "priority", None),
}

DEFAULT_CATEGORIES = {"sonarr": "tv", "radarr": "movies", "lidarr": "music", "prowlarr": "prowlarr"}


def sab_download_client_for_arr(arr_name: str, sab_url: str, sab_port: int, sab_api_key: str,
                                category: str | None = None,
                                recent_priority: int = -100,
                                older_priority: int = -100,
                                name: str = "SABnzbd",
                                tags: list[int] | None = None) -> dict[str, Any]:
    """Schema for adding SABnzbd as a download client on an *arr.

    Priorities are SABnzbd job priorities: -100 = the category's default,
    -1 low, 0 normal, 1 high, 2 force. "Recent" is anything aired/released in
    the last 14 days — raising it lets new episodes overtake a backlog.

    `tags` is sent only when given, so the main client keeps any tags set in
    the UI; an extra client always carries its routing tag."""
    cat_field, recent_field, older_field = SAB_FIELDS.get(arr_name, SAB_FIELDS["prowlarr"])
    fields: list[dict[str, Any]] = [
        {"name": "host", "value": sab_url},
        {"name": "port", "value": sab_port},
        {"name": "useSsl", "value": False},
        {"name": "apiKey", "value": sab_api_key},
        {"name": cat_field, "value": category or DEFAULT_CATEGORIES.get(arr_name, arr_name)},
    ]
    if recent_field:
        fields.append({"name": recent_field, "value": recent_priority})
    if older_field:
        fields.append({"name": older_field, "value": older_priority})
    client = {
        "enable": True,
        "name": name,
        "implementation": "Sabnzbd",
        "configContract": "SabnzbdSettings",
        "priority": 1,
        "fields": fields,
    }
    if tags is not None:
        client["tags"] = tags
    return client


# ---------------------------------------------------------------------------
# Extra, tag-routed download clients (arrs.<svc>.extraDownloadClients).
#
# Sonarr and Radarr send an item that carries tags to the download clients
# sharing one of them, and every other item to the clients with no tags. So a
# second SABnzbd client with its own category and a tag takes exactly the
# items with that tag. Created without its tag, it would instead share every
# untagged item with the main client, so the tag comes first and the client is
# never written without it.
# ---------------------------------------------------------------------------

def ensure_tag(client: httpx.Client, label: str) -> int:
    """The id of tag `label`, creating it if missing. *arr tag labels are lowercase."""
    label = label.lower()
    for tag in client.get("/tag").raise_for_status().json():
        if str(tag.get("label", "")).lower() == label:
            return tag["id"]
    r = client.post("/tag", json={"label": label})
    if r.status_code >= 400:
        log.error("POST tag/%s failed: %s %s", label, r.status_code, r.text)
        r.raise_for_status()
    log.info("created tag: %s", label)
    return r.json()["id"]


def quality_profile_id(client: httpx.Client, name: str) -> int:
    for profile in client.get("/qualityprofile").raise_for_status().json():
        if profile.get("name") == name:
            return profile["id"]
    raise RuntimeError(f"quality profile {name!r} not found (recyclarr may not have created it yet)")


def auto_tag_for_profile(tag_label: str, tag_id: int, profile_name: str, profile_id: int) -> dict[str, Any]:
    """An auto-tagging rule: items on `profile_name` get the tag, and lose it
    when they leave the profile (removeTagsAutomatically)."""
    return {
        "name": tag_label,
        "removeTagsAutomatically": True,
        "tags": [tag_id],
        "specifications": [{
            "name": f"Quality profile is {profile_name}",
            "implementation": "QualityProfileSpecification",
            "negate": False,
            "required": True,
            "fields": [{"name": "value", "value": profile_id}],
        }],
    }


def _dir(path: str) -> str:
    return path.rstrip("/") + "/"  # the *arrs store mapping paths with a trailing slash


def reconcile_remote_path_mapping(client: httpx.Client, host: str, remote_path: str, local_path: str) -> bool:
    """One Remote Path Mapping, keyed by (host, remotePath). Writes only on a
    difference; returns whether it wrote. The *arr requires localPath to exist."""
    desired = {"host": host, "remotePath": _dir(remote_path), "localPath": _dir(local_path)}
    existing = client.get("/remotepathmapping").raise_for_status().json()
    match = next((m for m in existing if str(m.get("host", "")).lower() == host.lower()
                  and _dir(str(m.get("remotePath", ""))) == desired["remotePath"]), None)
    if match and _dir(str(match.get("localPath", ""))) == desired["localPath"]:
        return False
    if match:
        r = client.put(f"/remotepathmapping/{match['id']}", json={**match, **desired})
    else:
        r = client.post("/remotepathmapping", json=desired)
    if r.status_code >= 400:
        log.error("%s remotepathmapping %s failed: %s %s", "PUT" if match else "POST",
                  desired["remotePath"], r.status_code, r.text)
        r.raise_for_status()
    log.info("%s remote path mapping: %s %s -> %s", "updated" if match else "created",
             host, desired["remotePath"], desired["localPath"])
    return True


def reconcile_extra_download_client(client: httpx.Client, arr: ArrService, extra: dict[str, Any],
                                    sab: dict[str, Any], sab_api_key: str) -> list[str]:
    """Converge one extra client and what routes to it: tag, Remote Path
    Mapping, the client, then the auto-tagging rule. Returns failure labels."""
    tag = str(extra.get("tag") or "").strip()
    category = str(extra.get("category") or "").strip()
    name = extra.get("name") or f"SABnzbd ({tag})"
    label = f"{arr.name}:downloadclient/{name}"
    if not tag or not category:
        log.error("%s skipped: extraDownloadClients entries need `tag` and `category`", label)
        return [label]
    try:
        tag_id = ensure_tag(client, tag)
    except (httpx.HTTPError, RuntimeError, KeyError) as e:
        log.warning("%s skipped: tag %r unavailable, and the client is never written untagged: %s",
                    label, tag, e)
        return [label]
    failures: list[str] = []
    mapping = extra.get("remotePathMapping")
    if mapping:
        # Before the client, so the *arr's download-folder health check (run
        # when a client is added) already finds the folder.
        try:
            reconcile_remote_path_mapping(client, sab["host"], mapping["remotePath"], mapping["localPath"])
        except (httpx.HTTPError, RuntimeError, KeyError) as e:
            log.warning("%s: remote path mapping skipped: %s", arr.name, e)
            failures.append(f"{arr.name}:remotepathmapping/{mapping.get('remotePath')}")
    desired = sab_download_client_for_arr(
        arr.name, sab_url=sab["host"], sab_port=sab["port"], sab_api_key=sab_api_key,
        category=category,
        recent_priority=int(sab.get("recentPriority", -100)),
        older_priority=int(sab.get("olderPriority", -100)),
        name=name, tags=[tag_id],
    )
    try:
        upsert(client, "downloadclient", desired)
    except (httpx.HTTPError, RuntimeError) as e:
        log.warning("%s skipped: %s", label, e)
        failures.append(label)
    profile = extra.get("autoTagQualityProfile")
    if profile:
        try:
            upsert(client, "autotagging",
                   auto_tag_for_profile(tag, tag_id, profile, quality_profile_id(client, profile)))
        except (httpx.HTTPError, RuntimeError, KeyError) as e:
            log.warning("%s: auto-tagging %s skipped: %s", arr.name, tag, e)
            failures.append(f"{arr.name}:autotagging/{tag}")
    return failures


def plex_notification_for_arr(client: httpx.Client, host: str, port: int,
                              token: str) -> dict[str, Any]:
    """Desired "Plex" connection (Settings > Connect) so the *arr tells Plex to
    rescan the affected folder on import, upgrade, rename and delete — instead
    of Plex only noticing on its own periodic scan.

    Which events the PlexServer notifier supports differs per *arr and version
    (Sonarr has onImportComplete, Lidarr has onReleaseImport/onTrackRetag...),
    so they are read from the live /notification/schema rather than hardcoded:
    every supportsOn<X> flag the schema sets becomes on<X> = True."""
    schema = client.get("/notification/schema").raise_for_status().json()
    plex = next((s for s in schema if s.get("implementation") == "PlexServer"), None)
    if not plex:
        raise RuntimeError("no PlexServer notification in this *arr's schema")
    triggers = {
        "on" + k[len("supportsOn"):]: True
        for k, v in plex.items()
        if k.startswith("supportsOn") and v is True
    }
    return {
        "name": "Plex",
        "implementation": "PlexServer",
        "configContract": plex.get("configContract", "PlexServerSettings"),
        **triggers,
        "fields": [
            {"name": "host", "value": host},
            {"name": "port", "value": port},
            {"name": "useSsl", "value": False},
            {"name": "authToken", "value": token},
            {"name": "updateLibrary", "value": True},
        ],
        "tags": [],
    }


QUALITY_SIZE_FIELDS = ("minSize", "maxSize", "preferredSize")


def reconcile_quality_definitions(client: httpx.Client, desired: dict[str, dict[str, Any]]) -> list[str]:
    """Size limits (MB per minute; maxSize/preferredSize null = unlimited) for
    named qualities. Only the given fields of the given qualities are touched,
    and a row is PUT only when one differs. For qualities Recyclarr does not
    size: TRaSH's guide covers most, and Recyclarr rewrites those on every
    sync. Returns the names it could not find."""
    rows = {row["quality"]["name"]: row for row in client.get("/qualitydefinition").raise_for_status().json()}
    missing = [name for name in desired if name not in rows]
    for name, fields in desired.items():
        row = rows.get(name)
        if row is None:
            continue
        wanted = {k: fields[k] for k in QUALITY_SIZE_FIELDS if k in fields}
        if all(row.get(k) == v for k, v in wanted.items()):
            continue
        r = client.put(f"/qualitydefinition/{row['id']}", json={**row, **wanted})
        if r.status_code >= 400:
            log.error("PUT qualitydefinition/%s failed: %s %s", name, r.status_code, r.text)
            r.raise_for_status()
        log.info("updated quality definition %s: %s", name, wanted)
    return missing


def reconcile_media_management(client: httpx.Client, desired: dict[str, Any]) -> bool:
    """Merge `desired` keys into /config/mediamanagement (e.g. importExtraFiles,
    extraFileExtensions). A config resource is a singleton: GET it, PUT it back
    with our keys only when something actually differs, so a steady-state loop
    makes no writes. Returns True when it wrote."""
    current = client.get("/config/mediamanagement").raise_for_status().json()
    if all(current.get(k) == v for k, v in desired.items()):
        return False
    r = client.put(f"/config/mediamanagement/{current['id']}", json={**current, **desired})
    if r.status_code >= 400:
        log.error("PUT config/mediamanagement failed: %s %s", r.status_code, r.text)
        r.raise_for_status()
    log.info("updated config/mediamanagement: %s", ", ".join(sorted(desired)))
    return True


def prowlarr_application_for_arr(svc: ArrService, prowlarr_url: str) -> dict[str, Any]:
    """Schema for registering an *arr in Prowlarr's Applications table.

    Everything under arrs.<svc>.search in values.yaml gets merged into the
    fields list. That's where syncCategories lives — without it Prowlarr
    has no categories to push searches against and the *arr never sees
    new releases."""
    fields: list[dict[str, Any]] = [
        {"name": "prowlarrUrl", "value": prowlarr_url},
        {"name": "baseUrl", "value": svc.url},
        {"name": "apiKey", "value": svc.api_key},
    ]
    for k, v in svc.search.items():
        fields.append({"name": k, "value": v})
    return {
        "name": svc.impl,
        "syncLevel": "fullSync",
        "implementation": svc.impl,
        "configContract": f"{svc.impl}Settings",
        "fields": fields,
    }


def first_profile_id(client: httpx.Client, resource: str) -> int:
    """Resolve the id of an arbitrary {quality,metadata} profile. *arrs
    ship with defaults seeded by initdb, so the list is non-empty as soon
    as /ping returns 200 — but we still guard with a clear error to avoid
    cryptic KeyErrors if a user has wiped them out."""
    profiles = client.get(f"/{resource}").raise_for_status().json()
    if not profiles:
        raise RuntimeError(f"no {resource} entries; cannot derive a default")
    return profiles[0]["id"]


def root_folder_for_arr(svc: ArrService, client: httpx.Client) -> dict[str, Any]:
    """Desired RootFolder spec. Sonarr/Radarr accept {path} alone; Lidarr
    requires defaultQualityProfileId + defaultMetadataProfileId which can only be
    learned at runtime from the live *arr (their ids depend on what migrations
    seeded).

    `path` is resolved by helm into `arrs.<svc>.rootFolderPath` (which defaults
    to `/media/<mediaDir>` but is overridable). For Lidarr the `name`
    field is required and shown in the UI; derive it from the path basename."""
    if not svc.root_folder_path:
        raise RuntimeError(f"{svc.name}: rootFolderPath not configured")
    path = svc.root_folder_path
    if svc.name in ("sonarr", "radarr"):
        return {"path": path}
    common = {
        "name": path.rstrip("/").rsplit("/", 1)[-1] or path,
        "path": path,
        "defaultQualityProfileId": first_profile_id(client, "qualityprofile"),
        "defaultMetadataProfileId": first_profile_id(client, "metadataprofile"),
        "defaultMonitorOption": "all",
        "defaultNewItemMonitorOption": "all",
        "defaultTags": [],
    }
    return common  # lidarr


def prowlarr_indexer(spec: dict[str, Any]) -> dict[str, Any]:
    """Pass-through for user-defined indexer specs from values.yaml. The
    indexer's API key is loaded from the env var named in spec.apiKeyEnv;
    any string field equal to "$API_KEY" inside settings is replaced with
    that value (matches the historical convention from the SQL hook)."""
    settings = dict(spec.get("settings", {}))
    api_key_env = spec.get("apiKeyEnv")
    if api_key_env:
        api_key = env(api_key_env)
        for k, v in settings.items():
            if v == "$API_KEY":
                settings[k] = api_key
    fields = [{"name": k, "value": v} for k, v in settings.items()]
    return {
        "enable": spec.get("enabled", True),
        "name": spec["name"],
        "implementation": spec["type"],
        "configContract": f"{spec['type']}Settings",
        "priority": spec.get("priority", 25),
        "fields": fields,
    }


def _version_tuple(version: str) -> tuple[int, ...]:
    """Parse a dotted numeric version ("4.0.1.929") into a comparable tuple.
    Non-numeric segments (e.g. a build hash) stop the parse — we only compare
    the leading numeric prefix, which is enough for a known-good floor."""
    parts: list[int] = []
    for seg in version.split("."):
        if seg.isdigit():
            parts.append(int(seg))
        else:
            break
    return tuple(parts)


def check_version(client: httpx.Client, svc: ArrService) -> str | None:
    """Advisory preflight: log the *arr's running version and warn if it's below
    the configured known-good floor (svc.min_version). Never raises and never
    blocks the reconcile — the reconciler relies on the REST *contract*, which is
    stable across minor versions where the DB schema is not, so this is a
    diagnostic signal for drift, not a gate. Returns the version string."""
    try:
        status = client.get("/system/status").raise_for_status().json()
    except (httpx.HTTPError, RuntimeError, ValueError) as e:
        log.warning("%s: could not read /system/status: %s", svc.name, e)
        return None
    if not isinstance(status, dict):
        log.warning("%s: /system/status returned unexpected shape", svc.name)
        return None
    version = status.get("version")
    log.info("%s version: %s", svc.name, version)
    if svc.min_version and version and (
        _version_tuple(version) < _version_tuple(svc.min_version)
    ):
        log.warning(
            "%s version %s is below the known-good floor %s — reconcile may hit "
            "schema/API drift; pin the image or raise the floor once verified",
            svc.name, version, svc.min_version,
        )
    return version


def build_services(config: dict[str, Any]) -> tuple[list[ArrService], ArrService]:
    """Returns (non-prowlarr arrs, prowlarr) — separated because Prowlarr's
    role in reconciliation is different from the others."""
    arrs: list[ArrService] = []
    prowlarr: ArrService | None = None
    for raw in config["arrs"]:
        impl = raw["name"].capitalize()
        svc = ArrService(
            name=raw["name"],
            impl=impl,
            url=raw["url"],
            api_key=env(raw["apiKeyEnv"]),
            api_version=ARR_API_VERSIONS.get(raw["name"], "v1"),
            root_folder_path=raw.get("rootFolderPath"),
            search=raw.get("search") or {},
            min_version=raw.get("minVersion"),
            download_category=raw.get("downloadCategory"),
            media_management=raw.get("mediaManagement") or {},
            extra_download_clients=raw.get("extraDownloadClients") or [],
            quality_definitions=raw.get("qualityDefinitions") or {},
        )
        if raw["name"] == "prowlarr":
            prowlarr = svc
        else:
            arrs.append(svc)
    if not prowlarr:
        raise RuntimeError("prowlarr entry missing from reconciler config")
    return arrs, prowlarr


class Telemetry:
    """Prometheus surface for the reconcile loop. Degrades to no-ops when
    prometheus_client isn't installed so the reconciler never hard-depends on
    it (unit tests, minimal images). `ready` is flipped True by main() once the
    loop is up and serving, backing /readyz (see main() for why not "first pass
    completed")."""

    def __init__(self) -> None:
        self.ready = False
        self._enabled = prometheus_client is not None
        if not self._enabled:
            return
        # A dedicated registry (not the global default) so constructing more
        # than one Telemetry — in tests, or a future refactor — never trips
        # "Duplicated timeseries in CollectorRegistry".
        self._registry = prometheus_client.CollectorRegistry()
        G = prometheus_client.Gauge
        reg = self._registry
        self._runs = prometheus_client.Counter(
            "megamedia_reconcile_runs_total", "Reconcile iterations attempted", registry=reg)
        self._last_ts = G(
            "megamedia_last_reconcile_timestamp_seconds",
            "Unix time of the last completed reconcile", registry=reg)
        self._duration = G(
            "megamedia_reconcile_duration_seconds", "Duration of the last reconcile", registry=reg)
        self._failures = G(
            "megamedia_reconcile_failures", "Per-resource failures in the last reconcile",
            registry=reg)
        self._success = G(
            "megamedia_reconcile_success",
            "1 if the last reconcile had zero failures, else 0", registry=reg)
        self._reachable = G(
            "megamedia_service_reachable", "1 if the *arr answered /ping", ["service"],
            registry=reg)

    def record_run(self, duration: float, failures: int, now: float) -> None:
        self.ready = True
        if not self._enabled:
            return
        self._runs.inc()
        self._last_ts.set(now)
        self._duration.set(duration)
        self._failures.set(failures)
        self._success.set(0 if failures else 1)

    def set_reachable(self, service: str, ok: bool) -> None:
        if self._enabled:
            self._reachable.labels(service=service).set(1 if ok else 0)

    def render(self) -> tuple[bytes, str]:
        if not self._enabled:
            return b"# prometheus_client not installed\n", "text/plain"
        return (prometheus_client.generate_latest(self._registry),
                prometheus_client.CONTENT_TYPE_LATEST)


def serve_health(telemetry: Telemetry, port: int) -> ThreadingHTTPServer:
    """Tiny always-on HTTP surface: /healthz (liveness), /readyz (gated on the
    first completed reconcile) and /metrics. Runs in a daemon thread so it never
    blocks shutdown. Deliberately dependency-free — a stdlib handler, not a web
    framework, which is where Python containers actually get heavy."""

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: bytes, ctype: str = "text/plain") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._reply(200, b"ok")
            elif path == "/readyz":
                self._reply(200, b"ready") if telemetry.ready else self._reply(503, b"not ready")
            elif path == "/metrics":
                body, ctype = telemetry.render()
                self._reply(200, body, ctype)
            else:
                self._reply(404, b"not found")

        def log_message(self, *_args: Any) -> None:  # silence per-request logging
            pass

    httpd = ThreadingHTTPServer(("", port), Handler)
    threading.Thread(target=httpd.serve_forever, name="health", daemon=True).start()
    log.info("health/metrics server listening on :%d (/healthz /readyz /metrics)", port)
    return httpd


def reconcile_once(config: dict[str, Any], telemetry: Telemetry | None = None) -> list[str]:
    """Run a single convergence pass. Returns the list of per-resource failure
    labels (empty on full success). Never raises for per-resource errors — each
    upsert is wrapped so one bad row doesn't abort the rest. Safe to call
    repeatedly from the loop; each call re-resolves ready services."""
    arrs, prowlarr = build_services(config)

    wait_timeout = int(os.environ.get("WAIT_TIMEOUT", "300"))
    ready = wait_for_ready([*arrs, prowlarr], timeout=wait_timeout)
    ready_names = {s.name for s in ready}
    if telemetry:
        for svc in (*arrs, prowlarr):
            telemetry.set_reachable(svc.name, svc.name in ready_names)
    prowlarr_ready = prowlarr.name in ready_names
    arrs = [a for a in arrs if a.name in ready_names]
    if not prowlarr_ready:
        log.warning(
            "prowlarr not ready; skipping prowlarr-side reconcile "
            "(applications, indexers, download client)"
        )

    sab = config.get("sabnzbd")
    sab_enabled = bool(sab and sab.get("enabled", True))
    sab_api_key = env(sab["apiKeyEnv"]) if sab_enabled else ""

    def sab_dc(svc: ArrService) -> dict[str, Any]:
        return sab_download_client_for_arr(
            svc.name,
            sab_url=sab["host"],
            sab_port=sab["port"],
            sab_api_key=sab_api_key,
            category=svc.download_category,
            recent_priority=int(sab.get("recentPriority", -100)),
            older_priority=int(sab.get("olderPriority", -100)),
        )

    plex = config.get("plex") or {}
    plex_enabled = bool(plex.get("enabled"))
    plex_token = env(plex["tokenEnv"]) if plex_enabled else ""

    # Wrap individual upserts so one bad row (e.g. Prowlarr rejecting an
    # Application because the target *arr's API schema is incompatible)
    # doesn't abort the whole reconcile. Counts failures for the metrics /
    # summary without losing the progress made.
    failures: list[str] = []

    def try_upsert(client: httpx.Client, resource: str, desired: dict[str, Any],
                   key: str = "name", context: str = "") -> None:
        identity = desired.get(key, "?")
        try:
            upsert(client, resource, desired, key=key)
        except (httpx.HTTPError, RuntimeError) as e:
            label = f"{context}:{resource}/{identity}" if context else f"{resource}/{identity}"
            log.warning("%s skipped: %s", label, e)
            failures.append(label)

    if prowlarr_ready:
        with arr_client(prowlarr) as c:
            check_version(c, prowlarr)
            for arr in arrs:
                try_upsert(c, "applications", prowlarr_application_for_arr(arr, prowlarr.url),
                           context="prowlarr")
            for indexer in config.get("indexers", []):
                try_upsert(c, "indexer", prowlarr_indexer(indexer), context="prowlarr")
            if sab_enabled:
                try_upsert(c, "downloadclient", sab_dc(prowlarr), context="prowlarr")

    for arr in arrs:
        with arr_client(arr) as c:
            check_version(c, arr)
            if sab_enabled:
                try_upsert(c, "downloadclient", sab_dc(arr), context=arr.name)
                for extra in arr.extra_download_clients:
                    failures.extend(reconcile_extra_download_client(c, arr, extra, sab, sab_api_key))
            if plex_enabled:
                try:
                    upsert(c, "notification",
                           plex_notification_for_arr(c, plex["host"], int(plex.get("port", 32400)),
                                                     plex_token))
                except (httpx.HTTPError, RuntimeError) as e:
                    log.warning("%s: plex notification skipped: %s", arr.name, e)
                    failures.append(f"{arr.name}:notification/Plex")
            if arr.quality_definitions:
                try:
                    for name in reconcile_quality_definitions(c, arr.quality_definitions):
                        log.warning("%s: no quality named %r", arr.name, name)
                        failures.append(f"{arr.name}:qualitydefinition/{name}")
                except (httpx.HTTPError, RuntimeError, KeyError) as e:
                    log.warning("%s: quality definitions skipped: %s", arr.name, e)
                    failures.append(f"{arr.name}:qualitydefinition")
            if arr.media_management:
                try:
                    reconcile_media_management(c, arr.media_management)
                except (httpx.HTTPError, RuntimeError, KeyError) as e:
                    log.warning("%s: media management skipped: %s", arr.name, e)
                    failures.append(f"{arr.name}:config/mediamanagement")
            # Root folders depend on profile ids the *arr seeds during its
            # first migration. On a brand-new install the GET /qualityprofile
            # call has occasionally returned empty even after /ping succeeded;
            # log and continue so one slow *arr doesn't block reconciling the
            # others. The next loop tick retries.
            try:
                upsert(c, "rootfolder", root_folder_for_arr(arr, c),
                       key="path", skip_if_exists=True)
            except (httpx.HTTPError, RuntimeError) as e:
                log.warning("%s: root folder skipped: %s", arr.name, e)
                failures.append(f"{arr.name}:rootfolder")

    if failures:
        log.error("reconciliation completed with %d failure(s): %s",
                  len(failures), ", ".join(failures))
    else:
        log.info("reconciliation complete")
    return failures


def _truthy(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    oneshot = _truthy("RECONCILE_ONESHOT")
    interval = int(os.environ.get("RECONCILE_INTERVAL", "300"))
    metrics_port = int(os.environ.get("METRICS_PORT", "8000"))

    # SIGTERM/SIGINT set the stop event; the loop wakes from its sleep and exits
    # cleanly so Kubernetes rollouts don't wait out the termination grace period.
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_a: stop.set())

    telemetry = Telemetry()
    if not oneshot:
        serve_health(telemetry, metrics_port)
        # Readiness = "the loop is up and serving", not "a reconcile finished".
        # The first pass can block in wait_for_ready polling *arrs that are still
        # starting; gating readiness on that would wedge the pod un-ready (and
        # its readiness probe failing) for minutes on a fresh install.
        telemetry.ready = True

    while not stop.is_set():
        started = time.time()
        # Reload config every iteration: the ConfigMap is a volume mount (not a
        # subPath), so kubelet syncs edits in place and the loop picks them up
        # with no pod restart.
        try:
            failures = reconcile_once(load_config(), telemetry)
            telemetry.record_run(time.time() - started, len(failures), time.time())
        except Exception:  # noqa: BLE001 - a loop must not die on a transient error
            log.exception("reconcile iteration failed; retrying next tick")
        if oneshot:
            break
        # Interruptible sleep: SIGTERM during the wait returns immediately.
        stop.wait(interval)

    log.info("reconciler exiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
