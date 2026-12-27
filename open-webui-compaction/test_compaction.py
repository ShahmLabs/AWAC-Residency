"""Run the installed compaction decisions without importing the web server or its database."""
import ast
import asyncio
from dataclasses import dataclass
from itertools import takewhile
import json
from pathlib import Path
import re
import unittest


source = Path(__file__).with_name('context_compaction.py')
nodes = ast.parse(source.read_text(encoding='utf-8')).body
functions = {
    'MessageSplit', 'split_messages', '_apply_latest_summary_checkpoint', '_get_context_summary_from_message',
    '_resolve_token_threshold', '_parse_positive_int', '_clamp_retention_percentage', '_estimate_request_tokens',
    '_estimate_messages_tokens', '_estimate_tokens', '_reported_tokens', '_usage_token_count', '_find_compaction_boundary',
}


async def load_config():
    return {'enable': True, 'token_threshold': 49152, 'token_cap': 49152, 'retention_percentage': 40}


namespace = {'dataclass': dataclass, 'takewhile': takewhile, 'JSONCodec': json, '__name__': __name__,
             '_load_config': load_config, 'get_content_from_message': lambda msg: msg['content'],
             'BASE64_DATA_URI_RE': re.compile(r'data:[\w/+.;=%-]*;base64,[A-Za-z0-9+/=]*')}
exec(compile(ast.Module(body=[n for n in nodes if getattr(n, 'name', '') in functions
                             or isinstance(n, ast.ImportFrom) and n.module == '__future__'], type_ignores=[]),
             str(source), 'exec'), namespace)


class CompactionTests(unittest.TestCase):
    def split(self, messages, **kwargs):
        return asyncio.run(namespace['split_messages'](messages, {}, **kwargs))

    def test_oversized_old_tool_outputs_leave_token_headroom_at_a_whole_turn(self):
        history = []
        for index in range(20):
            history.extend([{'role': 'user', 'content': f'Question {index}'},
                            {'role': 'assistant', 'content': '', 'output': [{'type': 'message', 'text': 'x' * 36000}]}])
        latest = {'role': 'user', 'content': 'Continue'}
        split = self.split([*history, latest])
        self.assertTrue(split.compacted)
        self.assertEqual(split.messages[0]['role'], 'user')
        self.assertIs(split.messages[-1], latest)
        self.assertLessEqual(namespace['_estimate_messages_tokens'](split.messages), 49152 * 40 // 100)

    def test_large_current_prompt_is_not_re_summarized_between_small_tool_rounds(self):
        current = {'role': 'user', 'content': 'oak ' * 51000}
        history = [current]
        for index in range(3):
            history.extend([{'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(index)}]},
                            {'role': 'tool', 'content': 'small reply', 'tool_call_id': str(index)}])
        self.assertEqual(self.split(history, in_tool_loop=True).compacted, [])

    def test_next_turn_summarizes_completed_large_prompt_and_reuses_checkpoint(self):
        first = {'role': 'user', 'content': 'oak ' * 51000}
        response = {'role': 'assistant', 'content': 'ORCHID-6583', 'usage': {'prompt_tokens': 60336}}
        latest = {'role': 'user', 'content': 'What was the reference?'}
        split = self.split([first, response, latest])
        self.assertEqual(split.compacted, [first, response])
        self.assertEqual(split.messages, [latest])
        saved = {**latest, 'contextSummary': 'Reference ORCHID-6583'}
        reply = {'role': 'assistant', 'content': 'ORCHID-6583', 'usage': {'prompt_tokens': 10084}}
        followup = {'role': 'user', 'content': 'Repeat it.'}
        split = self.split([first, response, saved, reply, followup])
        self.assertEqual(split.compacted, [])
        self.assertEqual(split.summary, 'Reference ORCHID-6583')


if __name__ == '__main__':
    unittest.main()
