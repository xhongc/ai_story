from types import SimpleNamespace
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError
from unittest.mock import patch
from apps.models.reference_limits import reference_image_limit
from apps.workflows.image_derivation import vacant_position
from apps.workflows.serializers import WorkflowNodeRunSerializer
from apps.workflows.execution_service import _provider_snapshot

class ReferenceDetailTests(SimpleTestCase):
    def test_declared_limits_and_unknown(self):
        p=SimpleNamespace(extra_config={},executor_class='x.MetasoImageClient',model_name='image')
        self.assertEqual(reference_image_limit(p),3)
        p.executor_class='x.MetasoH3Client';p.model_name='happywan'
        self.assertEqual(reference_image_limit(p),50)
        p.executor_class='unknown';self.assertIsNone(reference_image_limit(p))
        p.extra_config={'max_reference_images':2};self.assertEqual(reference_image_limit(p),2)

    def test_placement_skips_existing_rectangles(self):
        nodes=[{'position_x':400,'position_y':0,'width':320,'height':300},
               {'position_x':400,'position_y':348,'width':320,'height':300}]
        self.assertEqual(vacant_position(nodes,400,0,320,300),(400,696))
        self.assertEqual(vacant_position(nodes,800,0,320,300),(800,0))

    def test_history_projects_only_resolved_media_inputs(self):
        run=SimpleNamespace(node_type='image_generation',execution_context={'secret':'do not expose','resolved_input':{
            'prompt':'参考图1', 'source_images':['https://image','data:image/png;base64,private'], 'api_key':'secret'}})
        projection=WorkflowNodeRunSerializer().get_generation_input(run)
        self.assertEqual(projection,{'resolved':True,'prompt':'参考图1','images':[{'number':1,'url':'https://image'}]})
        run.execution_context={};self.assertFalse(WorkflowNodeRunSerializer().get_generation_input(run)['resolved'])

    @patch('apps.workflows.execution_service.active_model_providers')
    def test_over_limit_rejected_before_provider_request(self, providers):
        p=SimpleNamespace(pk='provider',extra_config={},executor_class='x.MetasoImageClient',model_name='image')
        providers.return_value=p
        with patch('apps.models.capabilities.filter_capabilities') as filtered:
            filtered.return_value.filter.return_value.first.return_value=p
            with self.assertRaises(ValidationError):
                _provider_snapshot('image_generation',{'model':'image','source_images':['a','b','c','d']},{'upstream_nodes':[]})
