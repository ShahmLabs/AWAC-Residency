import io
import unittest

from native_chat import (MODEL_4B, native_chat_response, native_chat_stream, ollama_chat_to_native,
                         ollama_generate_to_native, ollama_raw_to_native)
from residency_control import MODEL_27B


class NativeChatTests(unittest.TestCase):
    def test_generate_accepts_photoprism_request_metadata(self):
        request = {'model': MODEL_4B, 'prompt': 'Describe the image.', 'stream': False,
                   'id': '82fe4cc8-f1ab-422b-8de5-00fea47b4fa7', 'suffix': ''}
        result = ollama_generate_to_native(request, MODEL_4B, 32768)
        self.assertEqual(result, {'model': MODEL_4B, 'stream': False,
                                  'messages': [{'role': 'user', 'content': 'Describe the image.'}]})
        for metadata in ({'id': 'invalid'}, {'suffix': 'nonempty'}, {'raw': True}, {'schema': {}}):
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                ollama_generate_to_native(request | metadata, MODEL_4B, 32768)

    def test_all_awac_profiles_ignore_client_context(self):
        for model, context in ((MODEL_4B, 16384), (MODEL_4B, 32768),
                               (MODEL_27B, 65536), (MODEL_27B, 131072)):
            for hint in (8192, 32768, 65536, 131072):
                options = {'num_ctx': hint, 'num_predict': 8}
                body = {'model': model, 'options': options}
                chat = dict(body, messages=[{'role': 'user', 'content': 'Hi'}])
                generate = dict(body, prompt='Hi')
                for translate, request in (
                    (ollama_chat_to_native, chat),
                    (ollama_generate_to_native, generate),
                    (ollama_raw_to_native, dict(generate, raw=True)),
                ):
                    with self.subTest(context=context, hint=hint, route=translate.__name__):
                        result = translate(request, model, context)
                        self.assertNotIn('num_ctx', result)
                        self.assertEqual(result['max_tokens'], 8)

    def test_preserves_generating_options_and_fixed_residency(self):
        body = {
            'model': MODEL_4B,
            'messages': [{'role': 'user', 'content': 'Return JSON.'}],
            'options': {'num_ctx': 32768, 'num_predict': 64, 'temperature': 0, 'seed': 42},
            'keep_alive': 0,
            'think': False,
            'format': 'json',
        }
        result = ollama_chat_to_native(body, MODEL_4B, 32768)
        self.assertEqual(result['max_tokens'], 64)
        self.assertEqual(result['temperature'], 0)
        self.assertEqual(result['seed'], 42)
        self.assertEqual(result['response_format'], {'type': 'json_object'})
        self.assertEqual(result['chat_template_kwargs'], {'enable_thinking': False})
        self.assertTrue(result['stream'])
        self.assertEqual(result['stream_options'], {'include_usage': True})
        self.assertNotIn('stream_options', ollama_chat_to_native(dict(body, stream=False), MODEL_4B, 32768))
        self.assertNotIn('keep_alive', result)
        self.assertNotIn('num_ctx', result)

    def test_translates_tool_round_trip_and_local_image(self):
        body = {'model': MODEL_4B, 'messages': [
            {'role': 'user', 'content': 'Read the image.', 'images': ['iVBORw0KGgo=']},
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'function': {'name': 'lookup', 'arguments': {'city': 'Amman'}}}]},
            {'role': 'tool', 'tool_name': 'lookup', 'content': '23 C'},
        ]}
        result = ollama_chat_to_native(body, MODEL_4B, 32768)
        user, assistant, tool = result['messages']
        self.assertEqual(user['content'][1]['image_url']['url'], 'data:image/png;base64,iVBORw0KGgo=')
        call = assistant['tool_calls'][0]
        self.assertEqual(call['type'], 'function')
        self.assertEqual(call['function']['arguments'], '{"city":"Amman"}')
        self.assertEqual(tool['tool_call_id'], call['id'])
        body['messages'][0]['images'] = ['https://example.com/private.png']
        with self.assertRaisesRegex(ValueError, 'image'):
            ollama_chat_to_native(body, MODEL_4B, 32768)

    def test_rejects_client_selected_model_and_device(self):
        body = {'model': MODEL_4B, 'messages': [{'role': 'user', 'content': 'Hi'}]}
        with self.assertRaisesRegex(ValueError, 'model'):
            ollama_chat_to_native(body, 'another-model', 32768)
        body['options'] = {'num_gpu': 999}
        with self.assertRaisesRegex(ValueError, 'num_gpu'):
            ollama_chat_to_native(body, MODEL_4B, 32768)

    def test_response_reports_native_counts_and_public_identity(self):
        payload = {
            'model': 'internal', 'created': 1760000000,
            'choices': [{'index': 0, 'finish_reason': 'stop',
                         'message': {'role': 'assistant', 'content': '42', 'reasoning_content': '19+23'}}],
            'usage': {'prompt_tokens': 28, 'completion_tokens': 2},
            'timings': {'prompt_ms': 3.5, 'predicted_ms': 7.5},
        }
        response = native_chat_response(payload, MODEL_4B)
        self.assertEqual(response['model'], MODEL_4B)
        self.assertEqual(response['message'], {'role': 'assistant', 'content': '42', 'thinking': '19+23'})
        self.assertTrue(response['done'])
        self.assertEqual(response['prompt_eval_count'], 28)
        self.assertEqual(response['eval_count'], 2)
        self.assertEqual(response['eval_duration'], 7_500_000)

    def test_stream_emits_complete_tool_arguments_and_requires_native_terminator(self):
        raw = (
            b'data: {"created":1760000000,"choices":[{"index":0,"delta":{"content":"Lookup."}}]}\n\n'
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"a","function":{"name":"lookup","arguments":"{\\"c\\":"}}]}}]}\n\n'
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"23}"}}]},"finish_reason":"tool_calls"}]}\n\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":30,"completion_tokens":96},"timings":{"prompt_ms":109264.25,"predicted_ms":2170.12}}\n\n'
            b'data: [DONE]\n\n'
        )
        records = list(native_chat_stream(io.BytesIO(raw), MODEL_4B))
        self.assertEqual(records[0]['message']['content'], 'Lookup.')
        self.assertFalse(records[0]['done'])
        self.assertTrue(records[-1]['done'])
        self.assertEqual(records[-1]['prompt_eval_count'], 30)
        self.assertEqual(records[-1]['eval_count'], 96)
        self.assertEqual(records[-1]['eval_duration'], 2_170_120_000)
        self.assertEqual(records[-1]['message']['tool_calls'][0]['function']['arguments'], {'c': 23})
        self.assertTrue(all(r['model'] == MODEL_4B for r in records))
        incomplete = native_chat_stream(io.BytesIO(raw.split(b'data: [DONE]')[0]), MODEL_4B)
        self.assertEqual(next(incomplete)['message']['content'], 'Lookup.')
        with self.assertRaisesRegex(ValueError, 'ended'):
            list(incomplete)
