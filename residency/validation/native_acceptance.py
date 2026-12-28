"""Acceptance requests against the private Windows llama-server."""
import base64
import http.client
import json
from pathlib import Path


CHAT = '/v1/chat/completions'


def message(role, content):
    return {'role': role, 'content': content}


def stream_chat(port, key, body, cancel=False):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=45)
    parts = []
    done = False
    try:
        conn.request('POST', CHAT, json.dumps(body).encode(), {
            'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
        with conn.getresponse() as response:
            if response.status != 200:
                return response.status, {'text': '', 'done': False}
            for _ in range(128):
                line = response.readline(8192).strip()
                if not line or not line.startswith(b'data: '):
                    if not line and response.isclosed():
                        break
                    continue
                data = line[6:]
                if data == b'[DONE]':
                    done = True
                    break
                choice = json.loads(data)['choices'][0]
                content = choice.get('delta', {}).get('content') or ''
                parts.append(content)
                if cancel and content:
                    break
            return response.status, {'text': ''.join(parts), 'done': done}
    finally:
        conn.close()


def _recall(port, key, http, request, evidence, checkpoint, cases):
    def tokenize(content):
        status,result=http(port,'/tokenize',key,
                           {'content':content,'parse_special':True,'add_special':False},12)
        tokens=result.get('tokens')
        if status!=200 or not tokens:
            raise RuntimeError(f'Tokenizer returned HTTP {status} without tokens')
        return tokens

    filler=tokenize('The conference room has a table, chairs and a clock.\n')
    ending=tokenize('Return only the audit reference from the first sentence.'
                    '<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n')
    for limit,reference in cases:
        first=tokenize(f'<|im_start|>user\nThe unique audit reference is {reference}.\n')
        repetitions=(limit-32-len(first)-len(ending))//len(filler)
        tokens=first+filler*repetitions+ending
        label=f'recall-{limit}'
        timeout=720 if limit==32768 else 180
        body={'prompt':tokens,'n_predict':24,'temperature':0,'seed':42,
              'stream':False,'cache_prompt':False}
        status,result=request(label,lambda:http(port,'/completion',key,body,timeout),timeout)
        text=result.get('content','').strip()
        passed=(status==200 and text==reference and result.get('truncated') is False
                and limit-64<=len(tokens)<=limit-32)
        evidence[label]={'http_status':status,'passed':passed,'input_tokens':len(tokens),
                         'text':text,'truncated':result.get('truncated'),'timings':result.get('timings')}
        checkpoint(evidence)
        if not passed:
            break


def run_near_limit(port, key, http, request, evidence, checkpoint):
    _recall(port,key,http,request,evidence,checkpoint,[(32768,'HARBOR-2574')])


def run_checks(port, key, http, request, evidence, checkpoint):
    def post(label, path, body, timeout=45):
        return request(label, lambda: http(port,path,key,body,timeout), timeout)

    def chat_body(content, **options):
        return {'messages': [message('user',content)], 'temperature': 0, 'seed': 42,
                'max_tokens': 64, 'chat_template_kwargs': {'enable_thinking': False}, **options}

    def answer(result):
        choices = result.get('choices') or [{}]
        return choices[0].get('message', {})

    def record(label, status, passed, **data):
        evidence[label] = {'http_status': status, 'passed': status==200 and bool(passed), **data}
        checkpoint(evidence)

    for run in (1,2):
        label=f'arithmetic-{run}'
        status,result=post(label,CHAT,chat_body('What is 19 plus 23? Reply with just the number.'))
        text=(answer(result).get('content') or '').strip()
        record(label,status,text=='42',text=text)

    status,result=post('json',CHAT,chat_body(
        'Return a JSON object with status set to the string ready.',
        response_format={'type':'json_object'}))
    text=answer(result).get('content') or ''
    try:
        ready=json.loads(text)=={'status':'ready'}
    except ValueError:
        ready=False
    record('json',status,ready,text=text)

    body=chat_body('Reply with only the word ready.',stream=True)
    status,result=request('stream',lambda:stream_chat(port,key,body),45)
    record('stream',status,result['done'] and result['text'].strip()=='ready',**result)

    body=chat_body('List the positive integers in order starting with 1.',stream=True)
    status,result=request('cancel',lambda:stream_chat(port,key,body,cancel=True),45)
    record('cancel',status,result['text'] and not result['done'],**result)

    image=base64.b64encode(Path(__file__).with_name('acceptance-red.png').read_bytes()).decode()
    parts=[{'type':'text','text':'Reply with just the dominant color in this image.'},
           {'type':'image_url','image_url':{'url':'data:image/png;base64,'+image}}]
    status,result=post('image-after-cancel',CHAT,chat_body(parts))
    text=(answer(result).get('content') or '').strip()
    record('image-after-cancel',status,text.casefold().rstrip('.')=='red',text=text)

    tool={'type':'function','function':{'name':'lookup_temperature',
          'description':'Return the temperature for a city.',
          'parameters':{'type':'object','properties':{'city':{'type':'string'}},'required':['city']}}}
    body=chat_body('Call lookup_temperature to get the temperature for Amman in Celsius.',
                   tools=[tool],max_tokens=96)
    status,result=post('tool-call',CHAT,body)
    calls=answer(result).get('tool_calls') or []
    try:
        call=calls[0]
        called=(len(calls)==1 and bool(call['id']) and call['function']['name']=='lookup_temperature'
                and json.loads(call['function']['arguments'])=={'city':'Amman'})
    except (IndexError,KeyError,TypeError,ValueError):
        called=False
    record('tool-call',status,called,tool_calls=calls)
    if called:
        body['messages'] += [
            {'role':'assistant','content':'','tool_calls':calls},
            {'role':'tool','tool_call_id':calls[0]['id'],'content':'{"temperature_c":23}'},
            message('user','Answer from the tool result. Reply with only the number.')]
        status,result=post('tool-result',CHAT,body)
        text=(answer(result).get('content') or '').strip()
        record('tool-result',status,text=='23',text=text)

    _recall(port,key,http,request,evidence,checkpoint,
            [(2048,'ORBIT-7429'),(8192,'LANTERN-3685'),(32768,'HARBOR-2574')])
