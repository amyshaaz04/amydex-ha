"""Keep controller discovery device-only; mobile navigation owns rooms."""
import ast
from collections.abc import Mapping
from pathlib import Path


def patch_sources(homeassistant_root):
    root = Path(homeassistant_root)
    path = root / 'helpers/device_registry.py'
    source = path.read_text()
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    insertions = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in ('async_get_or_create', 'async_get_or_create_child'):
            block = ast.get_source_segment(source, node) or ''
            if 'async_get_or_create(suggested_area)' not in block or 'suggested_area = None  # Homzia app rooms' in block:
                continue
            first = node.body[1] if isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant) and isinstance(node.body[0].value.value, str) else node.body[0]
            insertions.append((first.lineno - 1, ' ' * first.col_offset + 'suggested_area = None  # Homzia app rooms are configured on the phone.\n'))
    for index, text in sorted(insertions, reverse=True):
        lines.insert(index, text)
    updated = ''.join(lines)
    if updated.count('suggested_area = None  # Homzia app rooms') != 2:
        raise RuntimeError('Device registry room policy does not match this controller version')
    ast.parse(updated)
    path.write_text(updated)
    path = root / 'components/onboarding/views.py'
    source = path.read_text()
    start = source.find('            # Create default areas using the users supplied language.')
    if start >= 0:
        end = source.index('            await self._async_mark_done(hass)', start)
        source = source[:start] + '            # Floors and rooms are created in the Homzia mobile app.\n\n' + source[end:]
        ast.parse(source)
        path.write_text(source)


async def clear_controller_rooms(hass):
    from homeassistant.helpers import area_registry, floor_registry, device_registry, entity_registry
    from homeassistant.helpers.storage import Store
    areas = area_registry.async_get(hass)
    floors = floor_registry.async_get(hass)
    if not areas.areas and not floors.floors:
        return
    # Keep the original registry metadata for recovery, never the app documents.
    backup = Store(hass, 1, 'homzia.controller_rooms_before_app_only', private=True)
    if not await backup.async_load():
        devices = device_registry.async_get(hass)
        entities = entity_registry.async_get(hass)
        registered_devices = devices.devices
        device_entries = registered_devices.values() if isinstance(registered_devices, Mapping) else registered_devices
        await backup.async_save({
            'areas': [dict(id=a.id, name=a.name, floor_id=a.floor_id) for a in areas.areas.values()],
            'floors': [dict(id=f.floor_id, name=f.name, level=f.level) for f in floors.floors.values()],
            'device_areas': {d.id: d.area_id for d in device_entries if d.area_id},
            'entity_areas': {e.entity_id: e.area_id for e in entities.entities.values() if e.area_id},
        })
    for ident in list(areas.areas):
        areas.async_delete(ident)
    for ident in list(floors.floors):
        floors.async_delete(ident)
