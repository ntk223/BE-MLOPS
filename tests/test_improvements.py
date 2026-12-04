"""Regression tests for authorization, grounding and LLM observability."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from fastapi.testclient import TestClient
from jose import jwt
from learnguard_backend.api.auth import AuthenticationService, hash_password, verify_password
from learnguard_backend.api.app import create_app, _cited_evidence, _overall_status
from learnguard_backend.db.models import UserRecord
from learnguard_backend.services.briefs import AdvisorBriefService, brief_prompt
from learnguard_backend.services.chat import AdvisorChatService
from learnguard_backend.settings import BackendSettings

SECRET = 'test-secret-for-jwt-not-for-deployment-123456'

class AuthorizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = hash_password('a-long-test-password')

    def setUp(self):
        self.user = UserRecord(7, 'advisor@example.test', 'Advisor', 'advisor', self.password_hash)
        self.users = Mock()
        self.users.get_by_email.return_value = self.user
        self.users.get_by_id.return_value = self.user
        self.service = AuthenticationService(self.users, SECRET)

    def test_password_and_signed_expiring_token(self):
        self.assertTrue(verify_password('a-long-test-password', self.password_hash))
        self.assertFalse(verify_password('wrong', self.password_hash))
        token = self.service.create_access_token(self.user)
        self.assertEqual(self.service.require_role(token, {'advisor'}).user_id, 7)
        self.user.active = False
        with self.assertRaises(ValueError): self.service.require_role(token, {'advisor'})

    def test_expired_and_wrong_audience_rejected(self):
        for audience, expires in [('learnguard-api', -10), ('other', 600)]:
            token = jwt.encode({'sub': '7', 'iss': 'learnguard', 'aud': audience,
                'exp': datetime.now(timezone.utc) + timedelta(seconds=expires)}, SECRET, algorithm='HS256')
            with self.assertRaises(ValueError): self.service.require_role(token, {'advisor'})

    def test_http_auth_and_admin_boundary(self):
        with patch('learnguard_backend.api.app.get_session_factory'), \
             patch('learnguard_backend.api.app.SQLUserRepository', return_value=self.users), \
             patch('learnguard_backend.api.app.SQLAuditLogRepository'):
            client = TestClient(create_app(BackendSettings(database_url='sqlite://', jwt_secret=SECRET)))
            self.assertEqual(client.get('/briefs/chat/quick-prompts').status_code, 401)
            response = client.post('/auth/login', json={'email': 'advisor@example.test', 'password': 'a-long-test-password'})
            self.assertEqual(response.status_code, 200)
            headers = {'Authorization': 'Bearer ' + response.json()['access_token']}
            self.assertEqual(client.get('/briefs/chat/quick-prompts', headers=headers).status_code, 200)
            self.assertEqual(client.get('/evaluations', headers=headers).status_code, 403)
            self.assertEqual(client.post('/auth/login', json={'email': 'a@b.c', 'password': 'wrong'}).status_code, 401)

    def test_other_advisor_cannot_read_chat(self):
        with patch('learnguard_backend.api.app.get_session_factory'), \
             patch('learnguard_backend.api.app.SQLUserRepository', return_value=self.users), \
             patch('learnguard_backend.api.app.SQLChatRepository') as chats:
            chats.return_value.get_session.return_value = SimpleNamespace(user_id=99)
            client = TestClient(create_app(BackendSettings(database_url='sqlite://', jwt_secret=SECRET)))
            headers = {'Authorization': 'Bearer ' + self.service.create_access_token(self.user)}
            self.assertEqual(client.get('/briefs/chat/sessions/1', headers=headers).status_code, 403)

class LLMContractTests(unittest.TestCase):
    def test_runner_does_not_expose_dsn_and_respects_output_directory(self):
        from learnguard_backend.api import eval_runner
        with patch.object(eval_runner.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stderr='')) as run:
            eval_runner._subprocess_runner({'ml_repo_dir': '/tmp/ml', 'evaluations_dir': '/tmp/custom-reports',
                'pg_dsn': 'postgresql://private-test-dsn'}, 'test-run')
        argv = run.call_args.args[0]
        self.assertNotIn('postgresql://private-test-dsn', argv)
        self.assertEqual(argv[argv.index('--evaluations-dir') + 1], '/tmp/custom-reports')
        self.assertEqual(run.call_args.kwargs['env']['LEARNGUARD_PG_DSN'], 'postgresql://private-test-dsn')

    def test_shared_guidelines_and_canonical_citation(self):
        prompt, provenance = brief_prompt()
        self.assertIn('HƯỚNG DẪN CỐ VẤN', prompt)
        self.assertIn('nhân quả', prompt)
        self.assertEqual(len(provenance['guidelines_sha256']), 64)
        fake = SimpleNamespace(complete=lambda *a, **k: SimpleNamespace(content=json.dumps({
            'summary': 'Summary', 'reasons': [{'text': 'Low clicks', 'evidence_features': ['clicks__n_clicks_before_cutoff']}],
            'support_suggestions': ['Review'], 'limitations': ['Day 27']})))
        result = AdvisorBriefService(fake).generate('x', {'features': {'n_clicks_before_cutoff': 0},
            'top_signals': [{'feature_name': 'clicks__n_clicks_before_cutoff', 'contribution': .3}]})
        citation = _cited_evidence(result)[0]
        self.assertEqual(citation['feature_name'], citation['raw_feature_name'])
        self.assertNotEqual(citation['display_name'], citation['feature_name'])
        self.assertEqual(result.provenance, provenance)

    def test_chat_records_success_and_provider_failure(self):
        records = []
        fake = Mock()
        fake.complete.return_value = SimpleNamespace(content='Hello', model='test', latency_ms=3,
            cost_usd=.001, usage=SimpleNamespace(total_tokens=5, prompt_tokens=2, completion_tokens=3))
        service = AdvisorChatService(fake)
        service.reply(1, 'Xin chào', [], {}, on_call=records.append)
        self.assertEqual(records[0].status, 'ok')
        self.assertEqual(records[0].cost_usd, .001)
        fake.complete.side_effect = RuntimeError('offline')
        service.reply(1, 'Xin chào', [], {}, on_call=records.append)
        self.assertEqual(records[1].status, 'api_error')

    def test_all_skipped_is_not_pass(self):
        self.assertEqual(_overall_status({'total': 9, 'skipped': 9}), 'skipped')
