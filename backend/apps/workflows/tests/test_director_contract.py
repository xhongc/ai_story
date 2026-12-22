"""Contract boundaries shared by the UI and Agent submission paths."""
from copy import deepcopy

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.workflows.director_contract import validate_scene
from .test_director_state import SCENE


class DirectorContractTests(SimpleTestCase):
    def test_valid_numeric_boundaries(self):
        for field, values in {
            'position': [-100, 0, 100], 'rotation': [-6.283185307179586, 0, 6.283185307179586],
            'scale': [0.05, 1, 20],
        }.items():
            with self.subTest(field=field):
                scene = deepcopy(SCENE)
                scene['objects'][0][field] = values
                self.assertEqual(validate_scene(scene), scene)
        for fov in (15, 100):
            scene = deepcopy(SCENE)
            scene['cameras'][0]['fov'] = fov
            validate_scene(scene)
        for exposure in (0.2, 3):
            scene = deepcopy(SCENE)
            scene['exposure'] = exposure
            validate_scene(scene)

    def test_object_vector_types_lengths_and_ranges(self):
        cases = [None, '0,0,0', {}, [], [0, 0], [0, 0, 0, 0],
                 [True, 0, 0], ['0', 0, 0], [None, 0, 0], [-101, 0, 0], [101, 0, 0]]
        for value in cases:
            with self.subTest(value=value):
                scene = deepcopy(SCENE)
                scene['objects'][0]['position'] = value
                with self.assertRaises(ValidationError):
                    validate_scene(scene)

    def test_required_fields_at_each_level(self):
        for path, key in [((), 'version'), ((), 'objects'), ((), 'cameras'), ((), 'activeCameraId'),
                          (('objects', 0), 'id'), (('objects', 0), 'assetId'), (('cameras', 0), 'id')]:
            with self.subTest(path=path, key=key):
                scene = deepcopy(SCENE)
                target = scene
                for part in path:
                    target = target[part]
                del target[key]
                with self.assertRaises(ValidationError):
                    validate_scene(scene)

    def test_top_level_and_nested_types(self):
        for value in (None, [], 'scene', 3, True):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_scene(value)
        for field, value in [('objects', {}), ('cameras', {}), ('activeCameraId', 1),
                             ('showGround', 1), ('showGrid', 'true'), ('background', 'red'),
                             ('ground', '#123'), ('exposure', True), ('version', True)]:
            scene = deepcopy(SCENE)
            scene[field] = value
            with self.subTest(field=field), self.assertRaises(ValidationError):
                validate_scene(scene)

    def test_unknown_fields_are_rejected_at_every_object_level(self):
        for path in [(), ('objects', 0), ('cameras', 0)]:
            scene = deepcopy(SCENE)
            target = scene
            for part in path:
                target = target[part]
            target['unknown'] = 1
            with self.subTest(path=path), self.assertRaises(ValidationError):
                validate_scene(scene)

    def test_ids_names_and_colors(self):
        for field, value in [('id', ''), ('id', 'a' * 81), ('name', 'a' * 81),
                             ('color', '#gg0000'), ('visible', 1)]:
            scene = deepcopy(SCENE)
            scene['objects'][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                validate_scene(scene)
        scene = deepcopy(SCENE)
        scene['objects'][0].update(name='A' * 80, color='#Aa00Ff', visible=False)
        validate_scene(scene)

    def test_collection_limits_and_empty_objects(self):
        scene = deepcopy(SCENE)
        scene['objects'] = []
        validate_scene(scene)
        for count in (100, 101):
            scene['objects'] = [{'id': f'object-{i}', 'assetId': 'box'} for i in range(count)]
            if count == 100:
                validate_scene(scene)
            else:
                with self.assertRaises(ValidationError):
                    validate_scene(scene)
        for count in (0, 12, 13):
            scene = deepcopy(SCENE)
            scene['cameras'] = [{'id': f'camera-{i}'} for i in range(count)]
            scene['activeCameraId'] = 'camera-0'
            if count == 12:
                validate_scene(scene)
            else:
                with self.assertRaises(ValidationError):
                    validate_scene(scene)

    def test_asset_category_type_and_pose_rules(self):
        cases = [{'type': 'box'}, {'category': 'prop'}, {'pose': {'unknownJoint': [0, 0, 0]}},
                 {'assetId': 'box', 'pose': {}}, {'pose': {'head': [4, 0, 0]}}]
        for fields in cases:
            scene = deepcopy(SCENE)
            scene['objects'][0].update(fields)
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                validate_scene(scene)
        scene = deepcopy(SCENE)
        scene['objects'][0].update(type='actor', category='character', pose={})
        validate_scene(scene)

    def test_non_json_values_and_encoded_size_limit(self):
        for value in (float('nan'), float('-inf'), object(), {1, 2}):
            scene = deepcopy(SCENE)
            scene['exposure'] = value
            with self.subTest(value=repr(value)), self.assertRaises(ValidationError):
                validate_scene(scene)
        scene = deepcopy(SCENE)
        scene['objects'][0]['name'] = '长' * (1024 * 1024)
        with self.assertRaisesMessage(ValidationError, '1 MB'):
            validate_scene(scene)

    def test_duplicate_ids_within_each_collection(self):
        for collection in ('objects', 'cameras'):
            scene = deepcopy(SCENE)
            scene[collection].append(deepcopy(scene[collection][0]))
            with self.subTest(collection=collection), self.assertRaises(ValidationError):
                validate_scene(scene)

    def test_validation_does_not_mutate_candidate(self):
        scene = deepcopy(SCENE)
        original = deepcopy(scene)
        validate_scene(scene)
        self.assertEqual(scene, original)
