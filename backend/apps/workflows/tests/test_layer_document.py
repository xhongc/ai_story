from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.workflows.layer_document import validate_layer_document


class LayerDocumentTests(SimpleTestCase):
    def test_valid_document_preserves_layer_order_and_ids(self):
        common = {'name': 'Fixture', 'visible': True, 'x': 0, 'y': 0, 'scale': 1}
        points = [{'x': 0, 'y': 0}, {'x': 20, 'y': 10}]
        document = {'schema_version': 1, 'width': 320, 'height': 240, 'layers': [
            dict(common, id='source', type='image', asset_id='asset', width=320, height=240),
            dict(common, id='title', type='text', text='Title', size=24, color='#ffffff'),
            dict(common, id='line', type='brush', points=points, size=2, color='#ff0000'),
            dict(common, id='arrow', type='arrow', points=points, size=2, color='#000000'),
        ]}
        self.assertEqual(validate_layer_document(document), document)

    def test_invalid_sources_geometry_and_duplicate_ids_are_rejected(self):
        image = {'id': 'image', 'name': 'Fixture', 'visible': True, 'x': 0,
                 'y': 0, 'scale': 1, 'type': 'image', 'asset_id': 'asset',
                 'width': 320, 'height': 240}
        for layers in ([image, image], [dict(image, url='https://example.invalid/file')],
                       [dict(image, x=float('nan'))], [dict(image, width=True)]):
            with self.subTest(layers=layers), self.assertRaises(ValidationError):
                validate_layer_document({'schema_version': 1, 'width': 320, 'height': 240, 'layers': layers})
