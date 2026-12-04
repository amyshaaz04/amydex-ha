"""Use app navigation or, for Classic chat, the controller's native rooms."""


class AppLayout:
    def __init__(self, hass):
        self.hass = hass

    def documents(self, uid):
        store = self.hass.data.get('homzia.app_data_store')
        return ((store.data if store else {}) or {}).get('users', {}).get(uid, {}).get('documents', {})

    def controller(self):
        runtime = self.hass.data.get('homzia.app_runtime')
        return getattr(runtime, 'controller_id', None)

    def structure(self, uid):
        controller = self.controller()
        result = {'source': 'mobile_app', 'userId': uid, 'controllerId': controller, 'floors': [], 'rooms': []}
        if not controller:
            return result
        docs = self.documents(uid)
        prefix = f'users/{uid}/haDevices/{controller}/appData/navigation'
        deleted = docs.get(prefix, {}).get('deletedItemIds', {})
        items = [(p.rsplit('/', 1)[-1], v) for p, v in docs.items()
                 if p.startswith(prefix + '/items/') and p.count('/') == 7
                 and isinstance(v, dict) and not deleted.get(p.rsplit('/', 1)[-1])]
        items.sort(key=lambda item: (item[1].get('order', 0) if isinstance(item[1].get('order', 0), (int, float)) else 0, item[0]))

        def room(value, floor=None):
            if not isinstance(value, dict) or not isinstance(value.get('id'), str):
                return
            categories = value.get('categoryEntities') or {}
            categories = {str(k): [e for e in ids if isinstance(e, str) and len(e) < 240]
                          for k, ids in categories.items() if isinstance(ids, list)} if isinstance(categories, dict) else {}
            node = {'id': f'app:{uid}:{controller}:room:{value["id"]}', 'appId': value['id'],
                    'name': str(value.get('title') or value.get('label') or value['id']),
                    'floorId': floor['id'] if floor else None, 'floor': floor['name'] if floor else None,
                    'categories': categories, 'entityIds': list(dict.fromkeys(e for ids in categories.values() for e in ids))}
            result['rooms'].append(node)
            if floor is not None:
                floor['roomIds'].append(node['id'])

        for ident, item in items:
            if item.get('pageType') == 'floor':
                floor = {'id': f'app:{uid}:{controller}:floor:{ident}', 'appId': ident,
                         'name': str(item.get('label') or item.get('title') or ident), 'roomIds': []}
                result['floors'].append(floor)
                for area in (item.get('areas') or []):
                    room(area, floor)
            elif item.get('pageType') == 'area':
                room({**item, 'id': ident})
        return result

    def native_structure(self, uid):
        from homeassistant.helpers import area_registry, device_registry, entity_registry, floor_registry

        areas = area_registry.async_get(self.hass).async_list_areas()
        floors = floor_registry.async_get(self.hass).async_list_floors()
        devices = device_registry.async_get(self.hass)
        memberships = {}
        for entity in entity_registry.async_get(self.hass).entities.values():
            if entity.disabled_by:
                continue
            device = devices.async_get(entity.device_id) if entity.device_id else None
            area_id = entity.area_id or (device.area_id if device else None)
            if area_id:
                memberships.setdefault(area_id, []).append(entity.entity_id)
        floor_names = {floor.floor_id: floor.name for floor in floors}
        rooms = [
            {"id": area.id, "appId": area.id, "name": area.name,
             "floorId": area.floor_id, "floor": floor_names.get(area.floor_id),
             "categories": {}, "entityIds": memberships.get(area.id, [])}
            for area in areas
        ]
        return {
            "source": "controller", "userId": uid, "controllerId": self.controller(),
            "rooms": rooms,
            "floors": [
                {"id": floor.floor_id, "appId": floor.floor_id, "name": floor.name,
                 "roomIds": [room["id"] for room in rooms if room["floorId"] == floor.floor_id]}
                for floor in floors
            ],
        }

    def scoped_base(self, uid, phrase):
        return self.native_structure(uid) if phrase.get("classicNativeRooms") else self.structure(uid)

    def selected_rooms(self, uid, phrase):
        tree = self.scoped_base(uid, phrase)
        areas, floors = set(phrase.get('areaIds') or []), set(phrase.get('floorIds') or [])
        if not areas and not floors:
            return tree['rooms']
        selected_floors = {f['id'] for f in tree['floors'] if f['id'] in floors or f['appId'] in floors or f['id'] in areas}
        # Legacy/raw app room IDs are resolved only inside this user's own layout.
        # Deleted/foreign/old controller-registry IDs resolve to nothing.
        return [r for r in tree['rooms'] if r['id'] in areas or r['appId'] in areas or r['floorId'] in selected_floors]

    def selected_entities(self, uid, phrase):
        if not phrase.get('areaIds') and not phrase.get('floorIds'):
            return None
        return {e for r in self.selected_rooms(uid, phrase) for e in r['entityIds']}

    def scoped_structure(self, uid, phrase):
        tree = self.scoped_base(uid, phrase)
        tree['rooms'] = self.selected_rooms(uid, phrase)
        floor_ids = {r['floorId'] for r in tree['rooms']}
        tree['floors'] = [{**f, 'roomIds': [r['id'] for r in tree['rooms'] if r['floorId'] == f['id']]}
                          for f in tree['floors'] if f['id'] in floor_ids]
        return tree

    @staticmethod
    def program_ref(entity):
        for prefix, kind in [('scene.custom_', 'scenes'), ('widget.custom_remote.', 'remotes'),
                             ('widget.custom_climate.', 'climates'), ('custom_button.', 'buttons')]:
            if entity.startswith(prefix):
                return kind, entity.removeprefix(prefix)
        return None

    def program(self, uid, kind, ident):
        collection = {'scenes': 'customScenes', 'remotes': 'customAVRemotes', 'climates': 'customACRemotes',
                      'buttons': 'customButtons', 'automations': 'automations', 'schedules': 'schedules'}.get(kind)
        if not collection or not self.controller():
            return None
        path = f'users/{uid}/haDevices/{self.controller()}/appData/{collection}/items/{ident}'
        if kind in ('automations', 'schedules'):
            path = f'users/{uid}/haDevices/{self.controller()}/{collection}/{ident}'
        return self.documents(uid).get(path)

    def widgets(self, uid, phrase):
        if phrase.get("classicNativeRooms"):
            return []
        result = []
        for room in self.selected_rooms(uid, phrase):
            for entity in room['entityIds']:
                ref = self.program_ref(entity)
                if not ref:
                    continue
                document = self.program(uid, *ref)
                if not isinstance(document, dict):
                    continue
                result.append({'entity_id': entity, 'name': document.get('name') or entity,
                               'type': 'app_' + ref[0], 'state': document.get('executionStatus', 'configured'),
                               'areaId': room['id'], 'area': room['name'], 'floorId': room['floorId'], 'floor': room['floor'],
                               'attributes': {}, 'program': {'kind': ref[0], 'id': ref[1],
                               'commands': list((document.get('buttonOverrides') or {}).keys())}})
        return result
