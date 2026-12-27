"""Translate Ollama chat requests for the AWAC-selected native runner."""
import base64
import binascii
from datetime import datetime, timezone
import json
import re


MODEL_4B = 'qwen3.5:4b-q4_K_M'
MODEL_RP = 'gemma4-uncensored:12b-q4_k_m'
RP_CONTEXT = 262144
# Controller-owned generation policy for the RP model. This is an upper
# generation budget, not a minimum number of tokens; EOS/stop may end sooner.
RP_MAX_OUTPUT_TOKENS = 4096
RP_REQUEST_POLICY = 'CHATPOLICY3'
SAMPLING_OPTIONS = {
    'temperature': 'temperature', 'seed': 'seed', 'top_k': 'top_k',
    'top_p': 'top_p', 'min_p': 'min_p', 'typical_p': 'typical_p',
    'repeat_last_n': 'repeat_last_n', 'repeat_penalty': 'repeat_penalty',
    'presence_penalty': 'presence_penalty', 'frequency_penalty': 'frequency_penalty',
    'stop': 'stop', 'num_predict': 'max_tokens',
}


def _apply_rp_request_policy(result, *, chat):
    """Keep the controller's upper bound and adapt system roles for Gemma."""
    limit = result.get('max_tokens')
    if limit is None or (type(limit) is int and limit in (-1, -2)):
        limit = RP_MAX_OUTPUT_TOKENS
    if type(limit) is not int or limit < 1:
        raise ValueError('Invalid RP output token limit')
    result['max_tokens'] = min(limit, RP_MAX_OUTPUT_TOKENS)
    if not chat:
        return result
    result['chat_template_kwargs'] = {'enable_thinking': False}
    messages = result['messages']
    systems = [row for row in messages if row['role'] == 'system']
    if not systems or (len(systems) == 1 and messages[0]['role'] == 'system'):
        return result
    # Only merge ordinary text system instructions. Do not silently drop
    # tool-call or other semantic metadata on a malformed system message.
    for row in systems:
        if not isinstance(row.get('content'), str) or any(
                row.get(key) is not None for key in
                ('tool_calls', 'tool_call_id', 'reasoning_content')):
            raise ValueError('Unsupported system message metadata')
    instructions = [row['content'] for row in systems]
    first = dict(systems[0]) if len(systems) == 1 else {'role': 'system'}
    first['content'] = '\n\n'.join(instructions)
    result['messages'] = [first, *(row for row in messages if row['role'] != 'system')]

    return result


def _image_part(encoded):
    if not isinstance(encoded, str):
        raise ValueError('Invalid image data')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError('Invalid base64 image') from None
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        kind = 'png'
    elif raw.startswith(b'\xff\xd8\xff'):
        kind = 'jpeg'
    elif raw.startswith(b'RIFF') and raw[8:12] == b'WEBP':
        kind = 'webp'
    else:
        raise ValueError('Unsupported image type')
    return {'type': 'image_url', 'image_url': {'url': f'data:image/{kind};base64,{encoded}'}}


def _messages(messages):
    if not isinstance(messages, list) or not messages:
        raise ValueError('Chat requires messages')
    pending = {}
    converted = []
    for index, row in enumerate(messages):
        if not isinstance(row, dict) or row.get('role') not in ('system', 'user', 'assistant', 'tool'):
            raise ValueError('Invalid chat role')
        role = row['role']
        content = row.get('content', '')
        if not isinstance(content, str):
            raise ValueError('Invalid chat content')
        item = {'role': role, 'content': content}
        if 'images' in row:
            if role != 'user' or not isinstance(row['images'], list):
                raise ValueError('Invalid chat images')
            item['content'] = [{'type': 'text', 'text': content}] + [_image_part(x) for x in row['images']]
        if role == 'assistant' and row.get('thinking'):
            if not isinstance(row['thinking'], str):
                raise ValueError('Invalid thinking history')
            item['reasoning_content'] = row['thinking']
        if 'tool_calls' in row:
            if role != 'assistant' or not isinstance(row['tool_calls'], list):
                raise ValueError('Invalid chat tool calls')
            calls = []
            for offset, call in enumerate(row['tool_calls']):
                if not isinstance(call, dict) or not isinstance(call.get('function'), dict):
                    raise ValueError('Invalid chat tool call')
                function = call['function']
                name, arguments = function.get('name'), function.get('arguments')
                call_id = call.get('id', f'call_{index}_{offset}')
                if not isinstance(name, str) or not name or not isinstance(arguments, dict):
                    raise ValueError('Invalid chat tool function')
                if not isinstance(call_id, str) or not call_id or call_id in pending:
                    raise ValueError('Invalid chat tool call ID')
                pending[call_id] = name
                calls.append({'id': call_id, 'type': 'function', 'function': {
                    'name': name, 'arguments': json.dumps(arguments, separators=(',', ':'), allow_nan=False)}})
            item['tool_calls'] = calls
        if role == 'tool':
            name, call_id = row.get('tool_name'), row.get('tool_call_id')
            if call_id is None:
                call_id = next((key for key, value in pending.items() if value == name), None)
            if not isinstance(call_id, str) or call_id not in pending or name not in (None, pending[call_id]):
                raise ValueError('Chat tool result has no matching call')
            item['tool_call_id'] = call_id
            del pending[call_id]
        converted.append(item)
    return converted


def _apply_ollama_options(result, options):
    if not isinstance(options, dict):
        raise ValueError('Invalid generation options')
    for option, value in options.items():
        # AWAC sets the context when the native runner starts.
        if option == 'num_ctx':
            continue
        if option in SAMPLING_OPTIONS:
            result[SAMPLING_OPTIONS[option]] = value
        else:
            raise ValueError(f'Unsupported native sampling option: {option}')


def ollama_chat_to_native(body, model, context):
    if not isinstance(body, dict) or body.get('model') != model:
        raise ValueError('Requested model does not match authorized model')
    fields = {'model', 'messages', 'options', 'format', 'stream', 'think', 'keep_alive', 'tools'}
    unknown = body.keys() - fields
    if unknown:
        raise ValueError(f'Unsupported chat field: {min(unknown)}')
    result = {'model': model, 'messages': _messages(body.get('messages')),
              'stream': body.get('stream', True)}
    if type(result['stream']) is not bool:
        raise ValueError('Invalid chat stream setting')
    if model == MODEL_RP:
        if context != RP_CONTEXT:
            raise ValueError('RP requires the approved 256K context')
        if any(row.get('images') for row in body['messages']):
            raise ValueError('The roleplay runner is text only')
    if result['stream']:
        result['stream_options'] = {'include_usage': True}
    _apply_ollama_options(result, body.get('options', {}))
    thinking = body.get('think')
    if model == MODEL_RP and thinking is None:
        thinking = False
    if thinking is not None:
        if type(thinking) is not bool:
            raise ValueError('Unsupported thinking setting')
        result['chat_template_kwargs'] = {'enable_thinking': thinking}
    output = body.get('format')
    if output == 'json':
        result['response_format'] = {'type': 'json_object'}
    elif isinstance(output, dict):
        result['response_format'] = {'type': 'json_schema', 'json_schema': {'schema': output}}
    elif output not in (None, ''):
        raise ValueError('Unsupported chat output format')
    if 'tools' in body:
        if not isinstance(body['tools'], list):
            raise ValueError('Invalid chat tool definitions')
        result['tools'] = body['tools']
    return _apply_rp_request_policy(result, chat=True) if model == MODEL_RP else result


def openai_chat_to_native(body, model):
    if model == MODEL_RP and 'repetition_penalty' in body:
        # PocketRisu's custom provider uses the longer spelling.
        if 'repeat_penalty' in body:
            raise ValueError('Conflicting repetition penalties')
        body = dict(body)
        body['repeat_penalty'] = body.pop('repetition_penalty')
    fields = set(SAMPLING_OPTIONS.values()) | {
        'model', 'messages', 'stream', 'stream_options', 'response_format', 'tools',
        'tool_choice', 'parallel_tool_calls', 'max_completion_tokens', 'n',
    }
    if body.keys() - fields or body.get('model') != model or body.get('n', 1) != 1:
        raise ValueError('Unsupported OpenAI chat request')
    result = dict(body)
    result['stream'] = body.get('stream', False)
    if model == MODEL_RP:
        result['chat_template_kwargs'] = {'enable_thinking': False}
    messages = body.get('messages')
    if type(result['stream']) is not bool or not isinstance(messages, list) or not messages:
        raise ValueError('Invalid OpenAI chat messages or stream setting')
    if 'max_completion_tokens' in result:
        if 'max_tokens' in result:
            raise ValueError('Conflicting token limits')
        result['max_tokens'] = result.pop('max_completion_tokens')
    for message in messages:
        if not isinstance(message, dict) or message.get('role') not in ('system', 'user', 'assistant', 'tool'):
            raise ValueError('Invalid OpenAI chat role')
        if message.keys() - {'role', 'content', 'name', 'tool_calls', 'tool_call_id', 'reasoning_content'}:
            raise ValueError('Unsupported OpenAI chat message')
        content = message.get('content')
        if content is None and message.get('role') == 'assistant' and message.get('tool_calls'):
            continue
        if isinstance(content, str):
            continue
        if not isinstance(content, list) or not content or message['role'] != 'user':
            raise ValueError('Unsupported OpenAI chat content')
        for part in content:
            if not isinstance(part, dict):
                raise ValueError('Invalid OpenAI chat content part')
            if part.get('type') == 'text' and set(part) == {'type', 'text'} and isinstance(part['text'], str):
                continue
            if model == MODEL_RP:
                raise ValueError('The roleplay runner is text only')
            image = part.get('image_url') if part.get('type') == 'image_url' else None
            if not isinstance(image, dict) or set(image) != {'url'} or not isinstance(image['url'], str):
                raise ValueError('Invalid OpenAI image part')
            if _image_part(image['url'].partition(',')[2])['image_url']['url'] != image['url']:
                raise ValueError('OpenAI images must be inline data URLs')
    return _apply_rp_request_policy(result, chat=True) if model == MODEL_RP else result


def ollama_generate_to_native(body, model, context):
    fields = {'model', 'prompt', 'system', 'images', 'stream', 'think', 'options', 'format', 'keep_alive', 'raw',
              'id', 'suffix'}
    if body.keys() - fields or body.get('raw', False) is not False or body.get('suffix', '') != '':
        raise ValueError('Unsupported native generate request')
    if 'id' in body and (not isinstance(body['id'], str) or not re.fullmatch(
            r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', body['id'])):
        raise ValueError('Invalid generation request ID')
    prompt = body.get('prompt')
    system = body.get('system', '')
    if not isinstance(prompt, str) or not prompt or not isinstance(system, str):
        raise ValueError('Invalid native generate prompt')
    message = {'role': 'user', 'content': prompt}
    if 'images' in body:
        message['images'] = body['images']
    request = {key: value for key, value in body.items()
               if key not in {'prompt', 'system', 'images', 'raw', 'id', 'suffix'}}
    request['messages'] = ([{'role': 'system', 'content': system}] if system else []) + [message]
    return ollama_chat_to_native(request, model, context)


def generate_response(chat_response):
    message = chat_response.pop('message')
    chat_response['response'] = message['content']
    if 'thinking' in message:
        chat_response['thinking'] = message['thinking']
    return chat_response


def openai_completion_to_native(body, model):
    fields = set(SAMPLING_OPTIONS.values()) | {'model', 'prompt', 'stream', 'stream_options', 'n'}
    if body.get('model') != model or body.keys() - fields or body.get('n', 1) != 1:
        raise ValueError('Unsupported OpenAI completion request')
    result = dict(body, stream=body.get('stream', False))
    if not isinstance(result.get('prompt'), str) or not result['prompt'] or type(result['stream']) is not bool:
        raise ValueError('Invalid completion prompt or stream setting')
    return _apply_rp_request_policy(result, chat=False) if model == MODEL_RP else result


def ollama_raw_to_native(body, model, context):
    if body.keys() - {'model', 'prompt', 'raw', 'stream', 'options', 'keep_alive', 'think'}:
        raise ValueError('Unsupported raw generate request')
    if body.get('think', False) not in (False, None):
        raise ValueError('Raw generation does not apply thinking templates')
    request = {'model': body.get('model'), 'prompt': body.get('prompt'), 'stream': body.get('stream', True)}
    _apply_ollama_options(request, body.get('options', {}))
    return openai_completion_to_native(request, model)


def _completion_frames(source):
    while line := source.readline(1024 * 1024):
        if len(line) >= 1024 * 1024:
            raise ValueError('Native chat stream frame too large')
        if not line.startswith(b'data: '):
            continue
        data = line[6:].strip()
        if data == b'[DONE]':
            return
        yield json.loads(data)
    raise ValueError('Native completion stream ended before completion')


def native_openai_stream(source, model):
    for frame in _completion_frames(source):
        if 'model' in frame:
            frame['model'] = model
        yield b'data: ' + json.dumps(frame).encode() + b'\n\n'
    yield b'data: [DONE]\n\n'


def native_raw_response(payload, model):
    choice, = payload['choices']
    reason = choice.get('finish_reason')
    if not reason or not isinstance(choice.get('text'), str):
        raise ValueError('Native raw response is incomplete')
    result = generate_response(_response(model, payload.get('created'), choice['text'], reason=reason))
    _stats(result, payload.get('usage') or {}, payload.get('timings') or {})
    return result


def native_raw_stream(source, model):
    finish = None
    created = None
    usage, timings = {}, {}
    for frame in _completion_frames(source):
        if frame.get('error'):
            raise ValueError('Native raw stream reported an error')
        created = frame.get('created', created)
        usage.update(frame.get('usage') or {})
        timings.update(frame.get('timings') or {})
        if not frame.get('choices'):
            continue
        choice, = frame['choices']
        fragment = choice['text']
        if finish or not isinstance(fragment, str):
            raise ValueError('Unexpected native raw stream frame')
        if fragment:
            yield generate_response(_response(model, created, fragment))
        finish = choice.get('finish_reason')
    if finish is None:
        raise ValueError('Native raw stream ended before a completed choice')
    yield native_raw_response({'created': created, 'choices':[{'text':'', 'finish_reason':finish}],
                               'usage':usage, 'timings':timings}, model)


def _response(model, created, content='', thinking='', reason=None):
    time = (datetime.fromtimestamp(created, timezone.utc) if type(created) is int
            else datetime.now(timezone.utc))
    message = {'role': 'assistant', 'content': content or ''}
    if thinking:
        message['thinking'] = thinking
    result = {'model': model, 'created_at': time.isoformat().replace('+00:00', 'Z'),
              'message': message, 'done': reason is not None}
    if reason is not None:
        result['done_reason'] = 'stop' if reason == 'tool_calls' else reason
    return result


def _stats(result, usage, timings):
    for source, target in [('prompt_tokens', 'prompt_eval_count'),
                           ('completion_tokens', 'eval_count')]:
        if type(usage.get(source)) is int:
            result[target] = usage[source]
    for source, target in [('prompt_ms', 'prompt_eval_duration'), ('predicted_ms', 'eval_duration')]:
        if type(timings.get(source)) in (int, float) and timings[source] >= 0:
            result[target] = round(timings[source] * 1_000_000)


def _tool_calls(calls):
    converted = []
    for value in calls:
        name = value.get('name')
        arguments = json.loads(value.get('arguments', '{}'))
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise ValueError('Invalid native tool call')
        converted.append({'function': {'name': name, 'arguments': arguments}})
    return converted


def native_chat_response(payload, model):
    choices = payload.get('choices', [])
    if len(choices) != 1 or not choices[0].get('finish_reason'):
        raise ValueError('Native chat response has no completed choice')
    choice = choices[0]
    message = choice['message']
    result = _response(model, payload.get('created'), message.get('content'),
                       message.get('reasoning_content'), choice['finish_reason'])
    if message.get('tool_calls'):
        result['message']['tool_calls'] = _tool_calls(call['function'] for call in message['tool_calls'])
    _stats(result, payload.get('usage') or {}, payload.get('timings') or {})
    return result


def native_chat_stream(source, model):
    created = None
    finish = None
    calls = {}
    usage = {}
    timings = {}
    while line := source.readline(1024 * 1024):
        if len(line) >= 1024 * 1024:
            raise ValueError('Native chat stream frame too large')
        if not line.startswith(b'data: '):
            continue
        data = line[6:].strip()
        if data == b'[DONE]':
            if finish is None:
                break
            final = _response(model, created, reason=finish)
            if calls:
                final['message']['tool_calls'] = _tool_calls(calls[key] for key in sorted(calls))
            _stats(final, usage, timings)
            yield final
            return
        payload = json.loads(data)
        if payload.get('error'):
            raise ValueError('Native chat stream reported an error')
        created = payload.get('created', created)
        usage.update(payload.get('usage') or {})
        timings.update(payload.get('timings') or {})
        choices = payload.get('choices') or []
        if not choices:
            continue
        if len(choices) != 1 or choices[0].get('index') != 0 or finish:
            raise ValueError('Unexpected native chat choice')
        choice = choices[0]
        delta = choice.get('delta') or {}
        content = delta.get('content')
        thinking = delta.get('reasoning_content')
        if content or thinking:
            yield _response(model, created, content, thinking)
        for call in delta.get('tool_calls') or []:
            index = call['index']
            if type(index) is not int or index < 0:
                raise ValueError('Invalid native tool call index')
            parts = calls.setdefault(index, {})
            for field, value in (call.get('function') or {}).items():
                if field in ('name', 'arguments'):
                    if not isinstance(value, str):
                        raise ValueError('Invalid native tool fragment')
                    parts[field] = parts.get(field, '') + value
        finish = choice.get('finish_reason') or None
    raise ValueError('Native chat stream ended before completion')
