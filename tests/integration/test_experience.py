"""Original evidence, project boundaries and versioned context without a provider call."""
import json
from pathlib import Path
import subprocess
import sys

import pytest
import lessons
from execution import experience, document_context
from execution.prompts import PromptParts
from storage import paths
from storage.files import atomic_write, run_directory
from storage.errors import ContractError
from native_fixtures import runtime
import runtime_test_home  # noqa: F401


def project(tmp_path, name='project'):
    root = tmp_path / name
    root.mkdir()
    paths.resolve(root, create=True, home=tmp_path / 'runtime-home')
    return root


def run(root, name, text, *, document='result', agent='main-example'):
    folder = run_directory(root, agent, name, create=True)
    atomic_write(folder / 'state.json', json.dumps({'agentId': agent, 'runId': name, 'status': 'completed'}).encode())
    atomic_write(folder / experience.RUN_FILES[document], text.encode())
    return folder


def lesson(root):
    lessons.operate(root, 'record', {'id': 'example', 'category': 'error', 'title': '재발 사례',
        'language': 'ko', 'occurrenceId': 'case-1', 'source': 'agent:main-example/run:run-first',
        'scope': 'editor', 'symptom': '중복 실행', 'cause': '미확인', 'solution': '미해결', 'verification': '미검증'})


def test_search_pages_are_project_scoped_and_read_complete_original(tmp_path):
    root = project(tmp_path)
    other = project(tmp_path, 'other')
    for n in range(3):
        run(root, f'run-{n}', '접두부\n' * 6000 + f'해결 근거 {n}\n' + '끝' * 9000)
    run(other, 'run-secret', '해결 근거 외부 프로젝트')
    identities = []
    offset = 0
    while True:
        page = experience.operate(root, 'runs', {'query': '해결 근거', 'offset': offset, 'limit': 1})
        assert page['totalCount'] == 3 and not page['warnings']
        row = page['entries'][0]
        identities.append(row['source']['runId'])
        read = experience.operate(root, 'read', {'source': row['source'], 'offset': row['start'], 'length': 800})
        assert '해결 근거' in read['text']
        pieces, position = [], 0
        while True:
            read = experience.operate(root, 'read', {'source': row['source'], 'offset': position, 'length': 3000})
            pieces.append(read['text'])
            if read['nextOffset'] is None: break
            position = read['nextOffset']
        assert ''.join(pieces) == experience.read_evidence(root, row['source'])['text']
        if page['nextOffset'] is None: break
        offset = page['nextOffset']
    assert len(set(identities)) == 3 and 'run-secret' not in identities


def test_selection_rejects_changed_original_and_keeps_read_outcomes_separate(tmp_path):
    root = project(tmp_path)
    folder = run(root, 'run-first', 'original')
    ref = experience.operate(root, 'runs', {})['entries'][0]['source']
    selected = experience.operate(root, 'select', {'source': ref})
    bundle, metrics = document_context.collect(root, root, selected['documentContext'], run_id='run-next')
    assert bundle['evidence'][0]['text'] == 'original'
    assert metrics['evidenceReads'][0]['revision'] == ref['revision']
    assert 'applying' in bundle['guidance'] and 'outcome' not in metrics['evidenceReads'][0]
    # Existing delivery path persists the exact evidence on each attempt without rewriting the request.
    target = run(root, 'run-next', '')
    state = {'statePath': str(target / 'state.json'), 'agentId': 'main-example', 'runId': 'run-next',
             'executionOptions': {'documentContext': selected['documentContext']}, 'provider': 'codex'}
    parts = PromptParts('fixed authority', 'current request')
    enriched = document_context.prepare(runtime, root, root, state, 1, parts)
    assert enriched.fixed == parts.fixed and enriched.dynamic.startswith(parts.dynamic)
    assert 'original' in enriched.dynamic and ref['revision'] in enriched.dynamic
    saved = json.loads((target / 'state.json').read_text())
    assert saved['documentContextAttempts']['1']['evidenceReads'][0]['revision'] == ref['revision']
    assert saved['documentContext']['deliveredContextBytes'] > 0
    atomic_write(folder / 'result.md', b'changed')
    with pytest.raises(ContractError, match='source changed'):
        experience.operate(root, 'select', {'source': ref})
    with pytest.raises(ContractError, match='source changed'):
        document_context.collect(root, root, selected['documentContext'], run_id='run-next')


def test_lesson_revision_covers_lifecycle_even_when_body_is_unchanged(tmp_path):
    root = project(tmp_path)
    lesson(root)
    rows = experience.operate(root, 'lessons', {'query': '재발', 'scope': 'editor'})
    ref = rows['entries'][0]['source']
    assert rows['entries'][0]['outcomes'] == dict(success=0, recurrence=0, correction=0, unused=0)
    assert experience.operate(root, 'lessons', {'scope': 'other'})['totalCount'] == 0
    detail = experience.operate(root, 'read', {'source': ref})
    assert detail['record']['occurrences'][0]['source'].endswith('run-first')
    selected = experience.operate(root, 'select', {'source': ref})
    bundle, metrics = document_context.collect(root, root, selected['documentContext'], run_id='run-next')
    assert bundle['evidence'][0]['record']['status'] == 'unresolved'
    assert metrics['evidenceReads'][0]['publications'] == []
    assert lessons.find(root, 'example')['applications'] == []
    # Existing lifecycle owner, no new publication route. A new candidate changes the selected record revision.
    lessons.operate(root, 'candidate', {'id': 'example', 'ruleName': 'rule-example', 'ruleText': '# Rule\n\n- Preserve state.',
        'trigger': 'same error', 'exceptions': 'none', 'scope': 'editor', 'authority': 'test-fixture-authority'})
    with pytest.raises(ContractError, match='source changed'):
        experience.operate(root, 'read', {'source': ref})


def test_search_and_read_reject_symlinks_and_path_injection(tmp_path):
    root = project(tmp_path)
    folder = run(root, 'run-first', 'safe')
    outside = tmp_path / 'secret.txt'; outside.write_text('secret')
    (folder / 'result.md').unlink(); (folder / 'result.md').symlink_to(outside)
    page = experience.operate(root, 'runs', {'query': 'secret'})
    assert not page['entries'] and page['warnings']
    with pytest.raises((ValueError, ContractError)):
        experience.read_evidence(root, {'kind': 'run', 'agentId': 'main-example', 'runId': 'run-first', 'document': 'result'})
    for ref in [{'kind': 'document', 'path': 'docs/../secret.txt'},
                {'kind': 'run', 'agentId': '../main', 'runId': 'run-first', 'document': 'result'},
                {'kind': 'run', 'agentId': 'main-example', 'runId': 'run-first', 'document': '../../secret'}]:
        with pytest.raises(ContractError): experience.operate(root, 'read', {'source': ref})


def test_canonical_document_selection_pins_dependencies(tmp_path):
    root = project(tmp_path)
    package = root / 'docs/refined/analysis/example'; package.mkdir(parents=True)
    entry = package / 'SKILL.md'
    entry.write_text('---\nname: example\ndescription: example\ndocument-type: processed\ncategory: analysis\ndomain: null\n---\n# Example\n\n' + '원문' * 9000)
    read = experience.operate(root, 'read', {'source': {'kind': 'document', 'path': str(entry.relative_to(root))}})
    assert read['text'] == entry.read_text() and read['nextOffset'] is None
    selected = experience.operate(root, 'select', {'source': read['source']})
    document_context.collect(root, root, selected['documentContext'], run_id='run-next')
    entry.write_text(entry.read_text() + '\nchanged')
    with pytest.raises((ValueError, ContractError), match='Stale document revision'):
        document_context.collect(root, root, selected['documentContext'], run_id='run-next')


def test_actual_cli_keeps_runtime_binding_and_rejects_forged_project(tmp_path):
    root = project(tmp_path)
    run(root, 'run-first', '원문 근거')
    binding = paths.resolve(root)
    script = Path(__file__).resolve().parents[2] / 'scripts/experience.py'
    command = [sys.executable, str(script), 'runs', '--project-root', str(root), '--runtime-home', binding['home'],
               '--project-id', binding['projectId'], '--input-json', json.dumps({'query': '원문'})]
    before = {str(p): p.read_bytes() for p in Path(binding['runtimeRoot']).rglob('*') if p.is_file()}
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)['entries'][0]['source']['runId'] == 'run-first'
    after = {str(p): p.read_bytes() for p in Path(binding['runtimeRoot']).rglob('*') if p.is_file()}
    assert before == after
    command[command.index('--project-id') + 1] = 'project-' + 'f' * 32
    rejected = subprocess.run(command, capture_output=True, text=True)
    assert rejected.returncode != 0 and 'binding mismatch' in rejected.stdout


def test_inline_context_is_captured_by_real_execution_argument_contract(tmp_path):
    root = project(tmp_path)
    run(root, 'run-first', '근거')
    ref = experience.operate(root, 'runs', {})['entries'][0]['source']
    context = experience.operate(root, 'select', {'source': ref})['documentContext']
    args = runtime.parse_args(['send', '--agent', 'main-example', '--message', 'fix', '--document-context-json', json.dumps(context)])
    assert runtime.requested_execution(args)['documentContext'] == context
