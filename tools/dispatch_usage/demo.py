"""Synthetic offline demo; temporary data is removed on exit."""
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

import usage


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        project = root / 'projects' / 'fictional'
        project.mkdir(parents=True)
        with patch.object(usage, 'ROOT', root), patch.object(
                usage.subprocess, 'run', side_effect=AssertionError('external call')):
            first = dict(task_id='demo_task', dispatch_id='demo_first',
                         model='fictional-model', input_tokens=10)
            usage.record(project, first)
            usage.record(project, first)
            usage.record(project, dict(task_id='demo_task', dispatch_id='demo_next',
                                       follow_up_of='demo_first'))
            before = (project / 'dispatch_usage.json').read_bytes()
            try:
                usage.record(project, dict(first, input_tokens=-1))
            except ValueError:
                pass
            else:
                raise AssertionError('invalid tokens accepted')
            assert before == (project / 'dispatch_usage.json').read_bytes()
            result = usage.summarize(usage.ledger(project)[1])
            assert result['dispatches'] == 2 and result['follow_ups'] == 1
            assert result['by_model']['unknown']['input_tokens_known_sum'] is None
            print(json.dumps(dict(summary='PASS', external_calls=0, usage=result)))


if __name__ == '__main__':
    main()
