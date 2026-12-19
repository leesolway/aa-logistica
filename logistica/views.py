import re
from collections import defaultdict

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.models import User
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from eve_sde.models import SolarSystem

from corptools.models import CorporateContract, MapSystem

from .models import ContractThreshold, LogisticaConfiguration

_PREFIX_RE = re.compile(r"^\[([^\]]+)\]")


def _get_assignee_ids(state):
    """Return all character, corp and alliance IDs belonging to the given AA state."""
    if not state:
        return set()

    chars = User.objects.filter(profile__state=state).values_list(
        "character_ownerships__character__character_id",
        "character_ownerships__character__corporation_id",
        "character_ownerships__character__alliance_id",
    )
    ids = set()
    for char_id, corp_id, alliance_id in chars:
        if char_id:
            ids.add(char_id)
        if corp_id:
            ids.add(corp_id)
        if alliance_id:
            ids.add(alliance_id)
    return ids


def _get_title_prefix(title):
    """Return the bracketed prefix from a title like '[SM] Nighthawk', or None."""
    m = _PREFIX_RE.match(title or "")
    return m.group(1) if m else None


def _build_location_groups(rows):
    """
    Group a flat list of rows into the nested structure the template expects.

    Each row must have a 'location_name' key. Returns:
        {
            "<location>": {
                "by_prefix": {"SM": {"rows": [...], "below_count": N}, ...},
                "unprefixed": [...],
                "total": N,
            },
            ...
        }
    """
    # Bucket rows by location, then by prefix within each location.
    buckets = {}
    for row in rows:
        location = row["location_name"]
        if location not in buckets:
            buckets[location] = {"by_prefix": defaultdict(list), "unprefixed": []}
        prefix = _get_title_prefix(row["title"])
        if prefix:
            buckets[location]["by_prefix"][prefix].append(row)
        else:
            buckets[location]["unprefixed"].append(row)

    # Sort rows within each bucket and attach metadata.
    by_location = {}
    for location, data in buckets.items():
        by_prefix = {}
        for prefix in sorted(data["by_prefix"]):
            prefix_rows = sorted(data["by_prefix"][prefix], key=lambda r: r["title"].lower())
            by_prefix[prefix] = {
                "rows": prefix_rows,
                "below_count": sum(1 for r in prefix_rows if r["below_threshold"]),
            }
        unprefixed = sorted(data["unprefixed"], key=lambda r: r["title"].lower())
        total = sum(len(g["rows"]) for g in by_prefix.values()) + len(unprefixed)
        by_location[location] = {"by_prefix": by_prefix, "unprefixed": unprefixed, "total": total}

    return by_location


def _filter_threshold_only(by_location):
    """Return a copy of by_location containing only rows that have a configured threshold."""
    filtered = {}
    for location, groups in by_location.items():
        by_prefix = {}
        for prefix, grp in groups["by_prefix"].items():
            t_rows = [r for r in grp["rows"] if r["threshold"] is not None]
            if t_rows:
                by_prefix[prefix] = {
                    "rows": t_rows,
                    "below_count": sum(1 for r in t_rows if r["below_threshold"]),
                }
        unprefixed = [r for r in groups["unprefixed"] if r["threshold"] is not None]
        if by_prefix or unprefixed:
            total = sum(len(g["rows"]) for g in by_prefix.values()) + len(unprefixed)
            filtered[location] = {"by_prefix": by_prefix, "unprefixed": unprefixed, "total": total}
    return filtered


@login_required
@permission_required("logistica.view_logistica")
def index(request):
    """Main logistics dashboard."""
    config = LogisticaConfiguration.get_solo()
    assignee_ids = _get_assignee_ids(config.aa_state)

    base_qs = CorporateContract.objects.filter(
        contract_type="item_exchange",
        status="outstanding",
        assignee_id__in=assignee_ids,
        date_expired__gt=timezone.now(),
    )

    thresholds = list(ContractThreshold.objects.select_related("solar_system").all())

    # Aggregate contract counts grouped by (system, title).
    contract_counts = list(
        base_qs.values("title", "start_location_name__system_id")
        .annotate(count=Count("contract_id"))
        .order_by("start_location_name__system_id")
    )

    # Build a system ID → name lookup covering both contracts and thresholds.
    system_ids = {
        r["start_location_name__system_id"]
        for r in contract_counts
        if r["start_location_name__system_id"]
    }
    system_ids.update(t.solar_system_id for t in thresholds)
    system_name_map = {ms.pk: ms.name for ms in MapSystem.objects.filter(pk__in=system_ids)}

    # Build a (system_id, title) → [contract, ...] lookup for the expand/detail view.
    contract_details = defaultdict(list)
    for contract in base_qs.select_related("issuer_name").values(
        "contract_id", "title", "issuer_id", "issuer_name__name",
        "price", "date_issued", "date_expired", "start_location_name__system_id",
    ):
        key = (contract["start_location_name__system_id"], contract["title"] or "")
        contract_details[key].append(contract)

    # Build enriched rows: one per (system, title) with threshold info attached.
    rows = []
    covered_thresholds = set()

    for agg in contract_counts:
        system_id = agg["start_location_name__system_id"]
        title = agg["title"] or ""

        matching = [t for t in thresholds if t.solar_system_id == system_id and t.matches_title(title)]
        covered_thresholds.update(t.pk for t in matching)
        primary = matching[0] if matching else None

        rows.append({
            "title": title,
            "count": agg["count"],
            "location_name": system_name_map.get(system_id) or "Unknown System",
            "threshold": primary.minimum_count if primary else None,
            "below_threshold": primary is not None and agg["count"] < primary.minimum_count,
            "contracts": contract_details.get((system_id, title), []),
        })

    # Add a zero-count row for every threshold that had no matching contracts.
    for t in thresholds:
        if t.pk not in covered_thresholds:
            rows.append({
                "title": t.title,
                "count": 0,
                "location_name": t.solar_system.name,
                "threshold": t.minimum_count,
                "below_threshold": True,
                "contracts": [],
            })

    by_location = _build_location_groups(rows)

    threshold_only = request.GET.get("threshold_only") == "1"
    if threshold_only:
        by_location = _filter_threshold_only(by_location)

    return render(request, "logistica/index.html", {
        "title": "Logistica",
        "by_location": by_location,
        "total": base_qs.count(),
        "threshold_only": threshold_only,
    })


@login_required
@permission_required("logistica.manage_contract_thresholds")
def threshold_list(request):
    """List and manage contract thresholds."""
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add":
            system_id = request.POST.get("solar_system")
            title = request.POST.get("title", "").strip()
            match_type = request.POST.get("match_type", ContractThreshold.MATCH_EXACT)
            minimum_count = request.POST.get("minimum_count", "").strip()
            valid_match_types = {choice for choice, _ in ContractThreshold.MATCH_CHOICES}
            system = (
                SolarSystem.objects.filter(pk=int(system_id)).first()
                if system_id and system_id.isdigit()
                else None
            )
            if not (system_id and title and minimum_count):
                messages.error(request, "All fields are required.")
            elif not minimum_count.isdigit() or int(minimum_count) < 1:
                messages.error(request, "Minimum count must be a whole number of 1 or more.")
            elif len(title) > 255:
                messages.error(request, "Title must be 255 characters or fewer.")
            elif match_type not in valid_match_types:
                messages.error(request, "Invalid match type.")
            elif system is None:
                messages.error(request, "Unknown solar system.")
            else:
                ContractThreshold.objects.create(
                    solar_system=system,
                    title=title,
                    match_type=match_type,
                    minimum_count=int(minimum_count),
                )
                messages.success(request, f'Threshold added for "{title}".')

        elif action == "delete":
            threshold_id = request.POST.get("threshold_id")
            threshold = get_object_or_404(ContractThreshold, pk=threshold_id)
            threshold.delete()
            messages.success(request, f'Threshold "{threshold.title}" deleted.')

        return redirect("logistica:thresholds")

    thresholds = ContractThreshold.objects.select_related("solar_system").all()
    systems = MapSystem.objects.order_by("name")
    context = {
        "title": "Contract Thresholds",
        "thresholds": thresholds,
        "systems": systems,
        "threshold_system_ids": set(thresholds.values_list("solar_system_id", flat=True)),
        "match_choices": ContractThreshold.MATCH_CHOICES,
    }
    return render(request, "logistica/thresholds.html", context)
