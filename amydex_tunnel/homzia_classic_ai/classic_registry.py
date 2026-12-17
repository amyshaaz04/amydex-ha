"""Project the shared Classic layout into Home Assistant's room registries."""

from collections import Counter

from homeassistant.helpers import area_registry, floor_registry


def navigation(home):
    if not home:
        return []
    if home.get("navigation") is not None:
        return home["navigation"]
    source = home.get("copy", {}).get("data", {})
    nav_document = source.get("navigation", {}).get("document") or {}
    deleted = nav_document.get("deletedItemIds") or {}
    result = {}
    for section, kind in (
        ("navigation", None), ("floors", "floor"), ("floor_pages", "floor"),
        ("areas", "area"), ("area_pages", "area"),
        ("pages", "blank"), ("custom_pages", "blank"),
    ):
        group = source.get(section, {})
        document = group.get("document") or {}
        removed = {**(document.get("deletedItemIds") or {}), **deleted}
        items = dict(group.get("items") or {})
        for row in document.get("data") or []:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                items.setdefault(row["id"], row)
        for key, row in items.items():
            if not isinstance(row, dict) or removed.get(key) is True:
                continue
            entry = dict(row, id=key)
            if kind:
                entry.setdefault("pageType", kind)
            if isinstance(entry.get("areas"), list):
                entry["areas"] = [area for area in entry["areas"] if isinstance(area, dict)
                                  and removed.get(area.get("id")) is not True]
            result[key] = {**entry, **result.get(key, {})}
    return [*result.values(), *(home.get("nativeNavigation") or [])]


def rooms(home):
    floors, areas = {}, {}
    for row in navigation(home):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        kind = row.get("pageType")
        if kind == "floor" or (kind is None and isinstance(row.get("areas"), list)):
            floors[row["id"]] = _name(row)
            for area in row["areas"] if isinstance(row.get("areas"), list) else []:
                if isinstance(area, dict) and isinstance(area.get("id"), str):
                    areas[area["id"]] = (_name(area), row["id"])
        elif kind == "area" or (kind is None and isinstance(row.get("categoryEntities"), dict)):
            areas.setdefault(row["id"], (_name(row), None))
    return floors, areas


def _name(row):
    return next((value.strip() for field in ("label", "title", "name", "id")
                 if isinstance(value := row.get(field), str) and value.strip()), "")


def _unique_names(names, qualifiers):
    counts = Counter(name.casefold() for name in names.values())
    reserved = set(counts)
    result = {}
    for row_id, name in names.items():
        if counts[name.casefold()] == 1:
            result[row_id] = name
            continue
        qualifier = qualifiers.get(row_id)
        base = f"{name} ({qualifier})" if qualifier else name
        candidate = base
        number = 2
        while candidate.casefold() in reserved:
            candidate = f"{base} {number}"
            number += 1
        reserved.add(candidate.casefold())
        result[row_id] = candidate
    return result


def _plan(registry, desired, prior, *, floor):
    list_entries = registry.async_list_floors if floor else registry.async_list_areas
    key = "floor_id" if floor else "id"
    prefix = "ha_floor_" if floor else "ha_area_"
    existing = {getattr(entry, key): entry for entry in list_entries()}
    by_name = {entry.name.casefold(): entry for entry in existing.values()}
    changes = {}
    claimed = set()
    for row_id, value in desired.items():
        name = value if floor else value[0]
        native = existing.get(prior.get(row_id))
        if native is None and row_id.startswith(prefix):
            native = existing.get(row_id[len(prefix):])
            if native is None:
                raise ValueError("A Home Assistant room was deleted. Refresh the layout and try again.")
        same_name = by_name.get(name.casefold())
        if native is not None and same_name is not None and native != same_name:
            raise ValueError("A Home Assistant room already uses this name")
        native = native or same_name
        if native is not None and getattr(native, key) in claimed:
            raise ValueError("Classic room names must be unique")
        changes[row_id] = (native, value)
        if native is not None:
            claimed.add(getattr(native, key))
    return changes, set(prior.values()).intersection(existing) - claimed


def _apply(registry, changes, *, floors=None):
    floor = floors is None
    key = "floor_id" if floor else "id"
    mapped = {}
    for row_id, (native, value) in changes.items():
        fields = {"name": value if floor else value[0]}
        if not floor:
            fields["floor_id"] = floors.get(value[1])
        if native is None:
            native = registry.async_create(**fields)
        elif any(getattr(native, field) != value for field, value in fields.items()):
            native = registry.async_update(getattr(native, key), **fields)
        mapped[row_id] = getattr(native, key)
    return mapped


def sync_registry(hass, previous, current, removed_native=()):
    floors, areas = rooms(current)
    floor_names = _unique_names(floors, {})
    area_names = _unique_names(
        {row_id: name for row_id, (name, _) in areas.items()},
        {row_id: floor_names.get(parent) for row_id, (_, parent) in areas.items()},
    )
    areas = {row_id: (area_names[row_id], parent) for row_id, (_, parent) in areas.items()}

    previous = previous or {}
    old = previous.get("registryRooms", {})
    prior_floors = dict(old.get("floors", {}))
    prior_areas = dict(old.get("areas", {}))
    for row_id in removed_native:
        if row_id.startswith("ha_floor_"):
            prior_floors[row_id] = row_id[len("ha_floor_"):]
        elif row_id.startswith("ha_area_"):
            prior_areas[row_id] = row_id[len("ha_area_"):]
    floor_registry_instance = floor_registry.async_get(hass)
    area_registry_instance = area_registry.async_get(hass)
    floor_changes, removed_floors = _plan(floor_registry_instance, floor_names, prior_floors, floor=True)
    area_changes, removed_areas = _plan(area_registry_instance, areas, prior_areas, floor=False)
    floor_ids = _apply(floor_registry_instance, floor_changes)
    area_ids = _apply(area_registry_instance, area_changes, floors=floor_ids)
    removed_areas.update(
        area.id for area in area_registry_instance.async_list_areas()
        if area.floor_id in removed_floors
    )
    for area_id in removed_areas:
        area_registry_instance.async_delete(area_id)
    for floor_id in removed_floors:
        floor_registry_instance.async_delete(floor_id)
    current["registryRooms"] = {"floors": floor_ids, "areas": area_ids}


def registry_deletions(hass, home, children_by_floor=None):
    """Remove deleted rooms from the live layout and cascade floor deletion."""
    floor_registry_instance = floor_registry.async_get(hass)
    area_registry_instance = area_registry.async_get(hass)
    floor_ids = {entry.floor_id for entry in floor_registry_instance.async_list_floors()}
    areas = {entry.id: entry for entry in area_registry_instance.async_list_areas()}
    links = (home or {}).get("registryRooms", {})
    floors, placements = rooms(home)

    def native_id(row_id, group, prefix):
        return links.get(group, {}).get(row_id) or (
            row_id.removeprefix(prefix) if row_id.startswith(prefix) else None
        )

    removed_floors = {
        row_id: linked for row_id in floors
        if (linked := native_id(row_id, "floors", "ha_floor_")) and linked not in floor_ids
    }
    removed_areas = set()
    cascade = {
        area_id: floor_id for floor_id, children in (children_by_floor or {}).items()
        if floor_id not in floor_ids for area_id in children
    }
    for row_id, (_, parent) in placements.items():
        linked = native_id(row_id, "areas", "ha_area_")
        if parent in removed_floors:
            removed_areas.add(row_id)
            if linked:
                cascade[linked] = removed_floors[parent]
        elif linked and linked not in areas:
            removed_areas.add(row_id)

    deleted_native_areas = set()
    for area_id, old_floor in cascade.items():
        entry = areas.get(area_id)
        if entry is not None and entry.floor_id in (None, old_floor):
            area_registry_instance.async_delete(area_id)
            deleted_native_areas.add(area_id)
    removed_areas.update(
        row_id for row_id in placements
        if native_id(row_id, "areas", "ha_area_") in deleted_native_areas
    )
    if home is None or not (removed_floors or removed_areas):
        return home

    rows = []
    for row in navigation(home):
        if row["id"] in removed_floors or row["id"] in removed_areas:
            continue
        if isinstance(row.get("areas"), list):
            row = {**row, "areas": [area for area in row["areas"]
                                    if area.get("id") not in removed_areas]}
        rows.append(row)
    updated = {**home, "navigation": rows, "revision": home.get("revision", 0) + 1}
    updated.pop("nativeNavigation", None)
    updated["registryRooms"] = {
        group: {row_id: linked for row_id, linked in links.get(group, {}).items()
                if row_id not in removed}
        for group, removed in (("floors", removed_floors), ("areas", removed_areas))
    }
    return updated


def edit_shared_layout(hass, previous, current):
    """Allow app edits and renames without creating, moving or removing registry rooms."""
    old_floors, old_areas = rooms(previous)
    new_floors, new_areas = rooms(current)
    links = previous.get("registryRooms") or {}
    floors = floor_registry.async_get(hass)
    areas = area_registry.async_get(hass)
    floor_entries = {entry.floor_id: entry for entry in floors.async_list_floors()}
    area_entries = {entry.id: entry for entry in areas.async_list_areas()}
    floor_ids = dict(links.get("floors", {}))
    area_ids = dict(links.get("areas", {}))

    for row_id in new_floors:
        if row_id.startswith("ha_floor_"):
            native_id = row_id.removeprefix("ha_floor_")
            if native := floor_entries.get(native_id):
                floor_ids.setdefault(row_id, native_id)
                old_floors.setdefault(row_id, native.name)

    for row_id in new_areas:
        if row_id.startswith("ha_area_"):
            native_id = row_id.removeprefix("ha_area_")
            if native := area_entries.get(native_id):
                area_ids.setdefault(row_id, native_id)
                if row_id not in old_areas:
                    parent = next(
                        (row for row in new_floors if floor_ids.get(row) == native.floor_id),
                        None,
                    ) if native.floor_id else None
                    if native.floor_id and parent is None:
                        raise ValueError("Refresh this floor before editing its areas.")
                    old_areas[row_id] = (native.name, parent)

    if old_floors.keys() != new_floors.keys() or {
        key: parent for key, (_, parent) in old_areas.items()
    } != {key: parent for key, (_, parent) in new_areas.items()}:
        raise PermissionError("An administrator must create, move or remove controller rooms.")

    def plan(entries, mapping, before, after):
        occupied = {entry.name.casefold(): identifier for identifier, entry in entries.items()}
        changes = {}
        for row, name in after.items():
            if name == before[row]:
                continue
            identifier = mapping.get(row)
            if identifier not in entries:
                raise ValueError("Refresh the shared layout before renaming this room.")
            if not name or len(name) > 100:
                raise ValueError("Enter a room name from 1 to 100 characters.")
            other = occupied.get(name.casefold())
            if other is not None and other != identifier:
                raise ValueError("A controller room already uses this name.")
            if identifier in changes:
                raise ValueError("The layout has duplicate room links.")
            occupied[name.casefold()] = identifier
            changes[identifier] = name
        return changes

    floor_changes = plan(floor_entries, floor_ids, old_floors, new_floors)
    area_changes = plan(
        area_entries, area_ids,
        {key: name for key, (name, _) in old_areas.items()},
        {key: name for key, (name, _) in new_areas.items()},
    )
    for identifier, name in floor_changes.items():
        floors.async_update(identifier, name=name)
    for identifier, name in area_changes.items():
        areas.async_update(identifier, name=name)
    current["registryRooms"] = {"floors": floor_ids, "areas": area_ids}
