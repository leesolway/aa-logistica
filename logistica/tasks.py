from allianceauth.services.hooks import get_extension_logger
from celery import shared_task
from corptools.models import CorporateContract, EveLocation, MapSystem
from django.core.cache import cache
from esi.errors import TokenError
from esi.exceptions import (
    ESIBucketLimitException,
    ESIErrorLimitException,
    HTTPClientError,
    HTTPServerError,
)
from esi.models import Token

from . import providers
from .models import LogisticaConfiguration

logger = get_extension_logger(__name__)

REQ_SCOPE = "esi-universe.read_structures.v1"
RESOLVE_BATCH_SIZE = 50

# Locations ESI refused (no docking access, deleted structure, ...) are not
# retried until this cooldown expires, so they can't fill every batch.
FAILURE_COOLDOWN_SECONDS = 24 * 60 * 60
FAILURE_CACHE_KEY = "logistica:location_failed:{}"

# NPC station IDs live in this range; anything at or above it is a player structure.
STATION_ID_MIN = 60000000
STATION_ID_MAX = 64000000


class _LocationUnresolvable(Exception):
    """ESI said this location can't be resolved with what we have."""


def _is_npc_station(location_id):
    return STATION_ID_MIN <= location_id < STATION_ID_MAX


def _save_location(location_id, name, system_id):
    system = MapSystem.objects.filter(system_id=system_id).first()
    if system is None:
        logger.error(
            f"Logistica: Unknown system {system_id} for location {location_id} — is the map populated?"
        )
        raise _LocationUnresolvable

    loc, _ = EveLocation.objects.get_or_create(
        location_id=location_id,
        defaults={"location_name": name, "system": system},
    )
    loc.location_name = name
    loc.system = system
    loc.save()
    return loc


def _resolve_station(location_id):
    """Resolve an NPC station via the public stations endpoint (no token needed)."""
    try:
        station = providers.esi.client.Universe.GetUniverseStationsStationId(
            station_id=location_id
        ).result(use_etag=False)
    except HTTPClientError as e:
        raise _LocationUnresolvable from e
    return _save_location(location_id, station.name, station.system_id)


def _resolve_structure(location_id, tokens):
    """Resolve a player structure, trying each token until one has access."""
    for token in tokens:
        try:
            structure = providers.esi.client.Universe.GetUniverseStructuresStructureId(
                structure_id=location_id, token=token
            ).result(use_etag=False)
        except TokenError:
            continue
        except HTTPClientError as e:
            if e.status_code in (401, 403):
                continue  # this token can't see it; try the next one
            raise _LocationUnresolvable from e
        return _save_location(location_id, structure.name, structure.solar_system_id)

    raise _LocationUnresolvable


def _link_contracts(location_id, loc):
    CorporateContract.objects.filter(
        start_location_id=location_id, start_location_name__isnull=True
    ).update(start_location_name=loc)
    CorporateContract.objects.filter(
        end_location_id=location_id, end_location_name__isnull=True
    ).update(end_location_name=loc)


def _unresolved_location_ids():
    return set(
        CorporateContract.objects.filter(
            start_location_name__isnull=True,
            start_location_id__isnull=False,
        ).values_list("start_location_id", flat=True)
    ) | set(
        CorporateContract.objects.filter(
            end_location_name__isnull=True,
            end_location_id__isnull=False,
        ).values_list("end_location_id", flat=True)
    )


def _get_tokens():
    config = LogisticaConfiguration.get_solo()
    if not config.esi_character:
        logger.warning(
            "Logistica: No ESI character configured — only NPC stations will be resolved"
        )
        return []

    tokens = list(
        Token.objects.filter(
            character_id=config.esi_character.character_id,
            scopes__name=REQ_SCOPE,
        )
    )
    if not tokens:
        logger.warning(
            f"Logistica: Character {config.esi_character} has no token with {REQ_SCOPE} — only NPC stations will be resolved"
        )
    return tokens


@shared_task(name="logistica.tasks.resolve_contract_locations")
def resolve_contract_locations():
    """Resolve CorporateContract locations that are unresolved."""
    location_ids = _unresolved_location_ids()
    if not location_ids:
        return "Nothing to resolve"

    # Locations corptools (or an earlier run) already knows need no ESI call.
    linked = 0
    for loc in EveLocation.objects.filter(
        location_id__in=location_ids, system__isnull=False
    ):
        _link_contracts(loc.location_id, loc)
        location_ids.discard(loc.location_id)
        linked += 1

    cooling = cache.get_many([FAILURE_CACHE_KEY.format(i) for i in location_ids])
    pending = sorted(
        i for i in location_ids if FAILURE_CACHE_KEY.format(i) not in cooling
    )
    tokens = _get_tokens()
    if not tokens:
        pending = [i for i in pending if _is_npc_station(i)]
    batch = pending[:RESOLVE_BATCH_SIZE]

    resolved = 0
    failed = 0
    for location_id in batch:
        try:
            if _is_npc_station(location_id):
                loc = _resolve_station(location_id)
            else:
                loc = _resolve_structure(location_id, tokens)
        except (ESIErrorLimitException, ESIBucketLimitException) as e:
            logger.warning(f"Logistica: ESI rate limited ({e}) — stopping this run")
            break
        except _LocationUnresolvable:
            logger.info(
                f"Logistica: Could not resolve location {location_id} — retrying in {FAILURE_COOLDOWN_SECONDS // 3600}h"
            )
            cache.set(
                FAILURE_CACHE_KEY.format(location_id), True, FAILURE_COOLDOWN_SECONDS
            )
            failed += 1
            continue
        except HTTPServerError as e:
            logger.warning(
                f"Logistica: ESI returned HTTP {e.status_code} for location {location_id} — skipping for this run"
            )
            failed += 1
            continue
        except Exception:
            logger.exception(
                f"Logistica: Unexpected error resolving location {location_id} — skipping for this run"
            )
            failed += 1
            continue

        _link_contracts(location_id, loc)
        resolved += 1

    summary = (
        f"Linked {linked} known, resolved {resolved}, failed {failed}; "
        f"{len(pending) - len(batch)} left for later runs, {len(cooling)} in cooldown"
    )
    logger.info(f"Logistica: {summary}")
    return summary
