from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import httpx

from voicebot.stt_routerai import ProviderCallError, RouterAITranscriber


class RouterAITests(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_request_never_retries_without_provider_only(self):
        original = httpx.AsyncClient
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(503, json={"error": "approved providers unavailable"})

        def client(**kwargs):
            return original(transport=httpx.MockTransport(handle), **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice.ogg"
            path.write_bytes(b"synthetic")
            with patch("voicebot.stt_routerai.httpx.AsyncClient", side_effect=client):
                transcriber = RouterAITranscriber("TEST_ONLY")
                with self.assertRaisesRegex(ProviderCallError, "HTTP 503"):
                    await transcriber.transcribe(path, model="m", audio_format="ogg",
                                                 providers=("deepinfra", "groq"))
                with self.assertRaises(ProviderCallError) as caught:
                    await transcriber.transcribe(path, model="m", audio_format="ogg", providers=())
                self.assertFalse(caught.exception.sent)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["provider"], {"only": ["deepinfra", "groq"]})

    async def call(self,payload,status=200):
        original=httpx.AsyncClient
        captured=[]
        def handle(request):
            captured.append(request)
            return httpx.Response(status,json=payload)
        def client(**kwargs):
            return original(transport=httpx.MockTransport(handle),**kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'voice.ogg';path.write_bytes(b'test')
            with patch('voicebot.stt_routerai.httpx.AsyncClient',side_effect=client):
                result=await RouterAITranscriber('TEST_ONLY').transcribe(path,model='m',audio_format='ogg')
        self.assertEqual(len(captured),1)
        self.assertTrue(captured[0].url.path.endswith('/audio/transcriptions'))
        return result

    async def test_success_zero_cost_and_duration(self):
        result=await self.call({'text':' Текст. ','usage':{'cost':0,'duration_seconds':3}})
        self.assertEqual((result.text,result.cost,result.duration_seconds),('Текст.',0,3))

    async def test_alternate_response_and_missing_usage(self):
        result=await self.call({'choices':[{'message':{'content':'Текст'}}],'usage':'unknown'})
        self.assertEqual(result.text,'Текст')
        self.assertIsNone(result.cost)

    async def test_http_error_does_not_expose_payload_or_retry(self):
        with self.assertRaisesRegex(RuntimeError,'HTTP 429') as caught:
            await self.call({'private':'SECRET'},429)
        self.assertNotIn('SECRET',str(caught.exception))

    async def test_empty_and_invalid_responses_are_rejected(self):
        for payload in ({'private':'SECRET'},['SECRET']):
            with self.subTest(payload=payload),self.assertRaises(RuntimeError) as caught:
                await self.call(payload)
            self.assertNotIn('SECRET',str(caught.exception))

    def test_nonfinite_and_negative_usage_is_not_counted(self):
        for value in ('nan','inf',-1,'invalid'):
            self.assertIsNone(RouterAITranscriber._as_float(value))
