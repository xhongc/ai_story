from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.agent.services.builtin_models import BuiltinAgentModelRegistry
from apps.agent.services.gateway import AgentGateway
from apps.agent.views import _is_supported_assistant_model


@override_settings(AGENT_SHOW_FREE_MODELS=True)
class BuiltinModelTests(SimpleTestCase):
    def setUp(self):
        self.providers = {'opencode': {'models': {
            'big-pickle': {'name': 'Big Pickle'},
            'new-model-free': {'name': 'New Free Model'},
            'paid-model': {'name': 'Paid Model'},
        }}, 'other': {'models': {'other-free': {'name': 'Other'}}}}

    def test_list_uses_runtime_names_and_excludes_paid_and_other_providers(self):
        models = BuiltinAgentModelRegistry.list_models(self.providers)
        self.assertEqual([model['model_id'] for model in models], ['big-pickle', 'new-model-free'])
        self.assertEqual(models[1]['model_name'], 'New Free Model')

    def test_new_runtime_model_can_be_selected_and_resolved(self):
        with patch.object(AgentGateway, 'fetch_runtime_provider_map_safe', return_value=self.providers):
            selection = 'builtin:opencode/new-model-free'
            self.assertTrue(_is_supported_assistant_model(selection))
            self.assertEqual(AgentGateway()._resolve_model_target(selection), {
                'provider_id': 'opencode', 'model_id': 'new-model-free', 'variant': '',
            })
            self.assertIsNone(BuiltinAgentModelRegistry.get_model('builtin:opencode/removed-free'))

    def test_unavailable_runtime_does_not_offer_stale_models(self):
        self.assertEqual(BuiltinAgentModelRegistry.list_models(None), [])

    def test_unavailable_builtin_selection_never_queries_provider_uuid(self):
        for providers in (None, self.providers):
            with self.subTest(providers=providers):
                with patch.object(AgentGateway, 'fetch_runtime_provider_map_safe', return_value=providers):
                    with self.assertRaisesMessage(ValueError, '所选内置模型不可用'):
                        AgentGateway()._resolve_model_target('builtin:opencode/removed-free')

    @override_settings(AGENT_SHOW_FREE_MODELS=False)
    def test_disabled_builtin_selection_has_clear_error(self):
        with self.assertRaisesMessage(ValueError, 'AGENT_SHOW_FREE_MODELS'):
            AgentGateway()._resolve_model_target('builtin:opencode/new-model-free')

    @override_settings(AGENT_SHOW_FREE_MODELS=False)
    def test_disabled_setting_does_not_fetch_runtime(self):
        with patch.object(AgentGateway, 'fetch_runtime_provider_map_safe') as fetch:
            self.assertEqual(BuiltinAgentModelRegistry.list_models(), [])
            fetch.assert_not_called()

    def test_model_list_preserves_runtime_display_name(self):
        gateway = AgentGateway()
        gateway._v2 = True
        with patch.object(gateway._runtime(), 'request_v2', return_value=[
            {'providerID': 'opencode', 'id': 'new-model-free', 'name': 'New Free Model', 'enabled': True},
            {'providerID': 'opencode', 'id': 'disabled-free', 'enabled': False},
        ]):
            models = BuiltinAgentModelRegistry.list_models(gateway._fetch_runtime_provider_map())
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]['model_name'], 'New Free Model')
