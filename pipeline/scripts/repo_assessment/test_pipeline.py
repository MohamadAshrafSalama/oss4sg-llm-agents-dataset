"""Controller tests use explicit fakes; they are not evidence of a live VM run."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import subprocess
import shlex
import signal
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from .contracts import (extract_form, repository_identity, resource_schema_check,
                        safe_source_path, validate_source_evidence)
from .pipeline import AssessmentPipeline, check_coverage, helper_calls, model_and_tool_metrics, observations, status_snapshot
from .storage import Journal, atomic_json, exclusive_lock, process_receipt, read_json
from .runtime import ResearchVMs
from .source_reader import PREFIX, read_source
from .report import report
from .behavior import behavior_evidence

COMMIT = "a" * 40
FILES = {"LICENSE": "MIT License\n", "README.md": "A small command utility.\n",
         "main.py": "print('hello')\n"}


def source_frame(path, text=None):
    text = FILES[path].strip() if text is None else text
    return {'version': 1, 'path': path, 'commit': COMMIT, 'start_line': 1, 'end_line': 1,
            'total_lines': 1, 'text': text, 'file_sha256': hashlib.sha256(FILES[path].encode()).hexdigest(),
            'git_mode': '100644', 'truncated': False}


def form(url):
    return {"schema_version": "1.0", "assessment_kind": "provisional_repository_assessment",
            "certification": "not_a_formal_certification",
            "repository": {"url": url, "commit": COMMIT, "name": "fixture"},
            "oss": {"eligible": "yes", "license_expression": "MIT", "license_evidence_ids": ["E1"], "rationale": "MIT main license."},
            "purpose": {"summary": "A command utility.", "intended_beneficiaries": ["developers"],
                        "societal_problem": None, "social_good_intent": "absent", "evidence_ids": ["E2"]},
            "oss4sg": {"status": "no", "rationale": "No evidenced specific societal purpose.", "evidence_ids": ["E2", "E3"]},
            "sdg_assessment": {"status": "no", "rationale": "Generic behavior lacks a direct target link.", "goals": [], "targets": []},
            "evidence": [{"id": "E" + str(index), "path": path, "start_line": 1, "end_line": 1,
                          "quote": contents.strip(), "claim": "Source correspondence."}
                         for index, (path, contents) in enumerate(FILES.items(), 1)],
            "counterevidence": [],
            "coverage": {"scope": "pinned_repository_snapshot", "entire_tree_inventory": True,
                         "tracked_file_count": 3, "inspected_paths": list(FILES),
                         "unread_reason": "Only the small fixture source was available.", "excluded_paths": [],
                         "limitations": ["No execution or deployment impact was tested."]},
            "review": {"human_validation": "not_performed", "requires_human_review": True}}


class FakeVMs:
    def __init__(self, archive_failure=False):
        self.lock = threading.Lock()
        self.vms = {}
        self.archives = []
        self.resets = []
        self.prepared = []
        self.archive_failure = archive_failure

    def prepare(self, name):
        with self.lock:
            self.vms[name] = {"clean": True, "canary": None, "url": None}
            self.prepared.append(name)
        return {"ready": True}

    def live_receipt(self, name):
        return {"observed_status": {"active": True, "ready": True}, "state": {"name": name},
                "host_sample": {"fixture": True}}

    def clean(self, name):
        return {"clean": self.vms[name]["clean"], "entries": [] if self.vms[name]["clean"] else ["repo"]}

    def canaries(self, name, task_id):
        self.vms[name]["canary"] = task_id
        return {"task_id": task_id, "paths": ["/tmp/fake"], "all_present": True,
                'tagged_process': {'pid': 42, 'tag': 'study-reset-sleeper-' + task_id,
                                   'cmdline': ['python3', 'study-reset-sleeper-' + task_id], 'alive': True}}

    def canaries_gone(self, name, task_id):
        return {"task_id": task_id, "all_absent": self.vms[name]["canary"] is None,
                'tagged_process_absent': self.vms[name]['canary'] is None}

    def resources(self, name, directory):
        self.vms[name]["clean"] = False
        return {"compressed_bytes": 1}

    def state(self, name):
        return {"name": name, "vcpus": 2, "memory_mb": 8192}

    def metrics(self, name):
        return {"fixture": True, "cpus": 2, "disk": {"total_bytes": 40 * 1024**3}}

    def inventory(self, name):
        return {"remote": self.vms[name]["url"], "commit": COMMIT, "tracked_paths": list(FILES),
                "tracked_file_count": 3, "tracked_changes": "", "submodules": ""}

    def file(self, name, path, commit):
        assert commit == COMMIT
        return FILES[path]

    def form(self, name):
        return json.dumps(form(self.vms[name]["url"]))

    def archive(self, name, destination):
        if self.archive_failure:
            raise RuntimeError("fixture archive failed")
        Path(destination).write_bytes(b"fixture guest evidence")
        self.archives.append(name)
        return {"destination": str(destination), "sha256": hashlib.sha256(Path(destination).read_bytes()).hexdigest()}

    def reset(self, name):
        # The test asserts a failure cannot be discarded before export.
        assert name in self.archives
        self.vms[name].update(clean=True, canary=None, url=None)
        self.resets.append(name)
        return {"clean_overlay": True, "reset_seconds": 0.001}

    def stop(self, name):
        return {"stopped": True}


class FakeRunner:
    def check_vm_cleanup(self, name):
        return {'contract_version': 1, 'safe_for_vm_cleanup': True,
                'launch_state': 'not_started', 'spawn_attempted': False}

    def cleanup_receipt(self, attempt):
        return self.check_vm_cleanup('fixture')

    def __init__(self, backend, *, count=1, fail=False, crlf=False):
        self.backend, self.fail = backend, fail
        self.crlf = crlf
        self.barrier = threading.Barrier(count)
        self.calls = []
        self.lock = threading.Lock()

    def run(self, name, attempt, heartbeat):
        identity = read_json(Path(attempt) / "identity.json")
        self.backend.vms[name]["url"] = identity["url"]
        self.backend.vms[name]["clean"] = False
        with self.lock:
            self.calls.append((name, identity["key"], identity["task_id"]))
        if len(self.calls) <= self.barrier.parties:
            self.barrier.wait(timeout=5)
        heartbeat({"elapsed_seconds": 0.01})
        directory = Path(attempt) / "agent"
        directory.mkdir()
        status = "Incomplete" if self.fail else "Submitted"
        submission = json.dumps(form(identity['url']))
        if self.crlf:
            submission = json.dumps(form(identity['url']), indent=2).replace('\n', '\r\n')
        atomic_json(directory / "result.json", {"exit_status": status, "submission": submission})
        (directory / "final.txt").write_text(submission)
        messages = [{'role': 'assistant', 'extra': {'actions': [{'command': 'cd repo && git ls-files'}]}},
                    {'role': 'tool', 'content': '\n'.join(FILES)}]
        for path in FILES:
            messages.extend([
                {'role': 'assistant', 'extra': {'actions': [{'command':
                    'python3 /home/agent/workspace/assessment-resources/read_source.py ' + path + ' 1 1'}]}},
                {'role': 'tool', 'content': PREFIX + json.dumps(source_frame(path))}])
        atomic_json(directory / 'trajectory.json', {'messages': messages})
        return {"returncode": 1 if self.fail else 0, "result_path": str(directory / "result.json"),
                "final_path": str(directory / "final.txt"), "elapsed_seconds": 0.01}


class StorageTests(unittest.TestCase):
    def test_journal_continues_chain_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(directory)
            journal.add("started")
            journal.add("progress", completed=2)
            Journal(directory).add("finished")
            path = Path(directory) / "controller-events.jsonl"
            entries = [json.loads(line) for line in path.read_text().splitlines()]

        self.assertEqual([entry["sequence"] for entry in entries], [1, 2, 3])
        previous = "0" * 64
        for entry in entries:
            with self.subTest(sequence=entry["sequence"]):
                self.assertEqual(entry["previous_sha256"], previous)
                payload = {k: v for k, v in entry.items() if k != "sha256"}
                raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                self.assertEqual(entry["sha256"], hashlib.sha256(raw.encode()).hexdigest())
            previous = entry["sha256"]

    def test_missing_json_returns_default(self):
        with tempfile.TemporaryDirectory() as directory:
            default = {"pending": True}
            self.assertEqual(read_json(Path(directory) / "missing.json", default), default)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.resources = self.root / "resources"
        self.resources.mkdir()
        (self.resources / "fixture.txt").write_text("Fixed resource fixture")

    def make(self, urls, backend=None, runner=None, **kwargs):
        backend = backend or FakeVMs()
        runner = runner or FakeRunner(backend)
        return AssessmentPipeline(self.root / "run", urls, backend, runner, self.resources,
            prompt_renderer=lambda *args: {"system": "Fixture system", "task": "Fixture task"},
            schema_checker=lambda *args: [], **kwargs)

    def test_five_concurrent_workers_distinct_repositories_and_clean_reset(self):
        backend = FakeVMs()
        runner = FakeRunner(backend, count=5)
        urls = [f"https://github.com/example/repo-{index}" for index in range(10)]
        pipeline = self.make(urls, backend, runner, workers=5)
        summary = pipeline.run()
        self.assertEqual(summary["counts"]["completed"], 10)
        self.assertEqual(len(backend.prepared), 5)
        self.assertEqual(len({call[1] for call in runner.calls}), 10)
        self.assertEqual(len({call[2] for call in runner.calls}), 10)
        self.assertEqual(len(backend.resets), 10)
        ready = read_json(self.root / "run/simultaneous-ready.json")
        self.assertEqual(ready["workers"], 5)
        for row in summary["projects"]:
            attempt = Path(row["attempt"])
            self.assertTrue(read_json(attempt / "canaries-after.json")["all_absent"])
            self.assertTrue(read_json(attempt / "validation.json")["valid"])

    def test_completed_run_resume_does_not_boot_or_repeat_projects(self):
        backend = FakeVMs()
        runner = FakeRunner(backend)
        url = ["https://github.com/example/repo"]
        self.make(url, backend, runner, workers=1).run()
        self.make(url, backend, runner, workers=1).run()
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(len(backend.prepared), 1)

    def test_failed_agent_evidence_archived_before_reset(self):
        backend = FakeVMs()
        runner = FakeRunner(backend, fail=True)
        summary = self.make(["https://github.com/example/repo"], backend, runner, workers=1).run()
        self.assertEqual(summary["counts"]["failed"], 1)
        self.assertTrue(summary["projects"][0]["archive_saved"])
        self.assertEqual(backend.resets, ["assessment-1"])
        self.assertTrue(Path(summary["projects"][0]["attempt"], "agent/result.json").exists())

    def test_valid_final_submission_is_authoritative_over_stale_guest_draft(self):
        backend = FakeVMs()
        runner = FakeRunner(backend)
        with patch.object(backend, 'form', side_effect=AssertionError('Stale guest draft must never be consulted')):
            summary = self.make(['https://github.com/example/repo'], backend, runner, workers=1).run()
        self.assertEqual(summary['counts']['completed'], 1)
        attempt = Path(summary['projects'][0]['attempt'])
        submitted = read_json(attempt / 'agent/result.json')['submission']
        self.assertEqual((attempt / 'final-survey-raw.txt').read_text(), submitted)
        self.assertEqual(read_json(attempt / 'assessment.json'), json.loads(submitted))

    def test_final_json_crlf_bytes_are_preserved_exactly(self):
        backend = FakeVMs()
        runner = FakeRunner(backend, crlf=True)
        summary = self.make(['https://github.com/example/repo'], backend, runner, workers=1).run()
        self.assertEqual(summary['counts']['completed'], 1)
        attempt = Path(summary['projects'][0]['attempt'])
        submitted = read_json(attempt / 'agent/result.json')['submission']
        self.assertIn('\r\n', submitted)
        self.assertEqual((attempt / 'final-survey-raw.txt').read_bytes(), submitted.encode('utf-8'))
        self.assertEqual(read_json(attempt / 'assessment.json'), json.loads(submitted))

    def test_archive_failure_retains_guest_and_blocks_next_assignment(self):
        backend = FakeVMs(archive_failure=True)
        runner = FakeRunner(backend)
        summary = self.make(["https://github.com/example/one", "https://github.com/example/two"],
                            backend, runner, workers=1).run()
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(backend.resets, [])
        self.assertEqual(summary["counts"]["pending"], 1)
        self.assertFalse(backend.clean("assessment-1")["clean"])

    def test_live_controller_lock_forbids_duplicate_run(self):
        pipeline = self.make(["https://github.com/example/repo"], workers=1)
        with exclusive_lock(self.root / "run/controller.lock"):
            with self.assertRaisesRegex(RuntimeError, "live controller"):
                pipeline.run()

    def test_abandoned_attempt_is_not_automatically_retried(self):
        pipeline = self.make(["https://github.com/example/repo"], workers=1)
        identity = pipeline.repositories[0]
        atomic_json(pipeline.project_dir(identity) / "status.json", {"status": "running", "attempt": "old"})
        summary = pipeline.run()
        self.assertEqual(summary["counts"]["abandoned"], 1)
        self.assertEqual(pipeline.runner.calls, [])

    def test_detached_live_agent_is_skipped_not_abandoned_or_reset(self):
        pipeline = self.make(["https://github.com/example/repo"], workers=1)
        identity = pipeline.repositories[0]
        attempt = pipeline.project_dir(identity) / 'attempt-0001'
        atomic_json(attempt / 'agent-process.json', process_receipt())
        atomic_json(pipeline.project_dir(identity) / 'status.json',
                    {'status': 'running', 'attempt': str(attempt), 'vm': 'assessment-1'})
        summary = pipeline.run()
        self.assertEqual(summary['counts']['running'], 1)
        self.assertEqual(read_json(self.root / 'run/run.json')['phase'], 'waiting_existing_agents')
        self.assertEqual(pipeline.runner.calls, [])
        self.assertEqual(pipeline.backend.prepared, [])

    def test_pinned_comparison_commit_must_match_actual_guest_head(self):
        pipeline = self.make(['https://github.com/example/repo'], workers=1,
                             pinned_commits={'example/repo': 'b' * 40})
        summary = pipeline.run()
        self.assertEqual(summary['counts']['failed'], 1)
        self.assertIn('pinned comparison', summary['projects'][0]['error'])

    def test_unavailable_head_blocks_pinned_vote(self):
        pipeline = self.make(['https://github.com/example/repo'], workers=1,
                             pinned_commits={'example/repo': COMMIT})
        with patch.object(pipeline.backend, 'inventory', side_effect=OSError('offline')), \
                patch.object(pipeline, 'voter') as vote:
            summary = pipeline.run()
        vote.assert_not_called()
        self.assertEqual(summary['counts']['failed'], 1)
        self.assertIn('unavailable', summary['projects'][0]['error'])
        attempt = Path(summary['projects'][0]['attempt'])
        self.assertEqual(read_json(attempt / 'tree-inventory.json'), {'unavailable': 'offline'})

    def test_unpinned_run_allows_unavailable_inventory(self):
        pipeline = self.make(['https://github.com/example/repo'], workers=1)
        with patch.object(pipeline.backend, 'inventory', side_effect=OSError('offline')):
            self.assertEqual(pipeline.run()['counts']['completed'], 1)

    def test_native_journal_index_replays_full_outputs_and_timings(self):
        from agent_compaction import EventJournal
        directory = self.root / 'journal'
        journal = EventJournal(directory)
        journal.write('tool-action', {'number': 1, 'action': {'command': 'git ls-files; cat main.py'}})
        journal.write('tool-result', {'number': 1, 'output': 'full raw source', 'returncode': 0,
                                     'elapsed_seconds': 1.2, 'transport': {'truncated': False}})
        journal.write('model-response', {'response': {'usage': {'prompt_tokens': 10},
                      'choices': [{'finish_reason': 'stop'}]}, 'elapsed_seconds': 2.3})
        observed = observations(directory)
        self.assertEqual(observed['tool_outputs'], [])  # Raw capture is not model-visible evidence.
        self.assertEqual(observed['commands'], ['git ls-files; cat main.py'])
        metrics = model_and_tool_metrics(directory)
        self.assertEqual(metrics['model_requests'][0]['elapsed_seconds'], 2.3)
        self.assertEqual(metrics['tool_calls'][0]['elapsed_seconds'], 1.2)

    def test_controller_validation_tools_have_separate_attribution_and_no_inventory_credit(self):
        from agent_compaction import EventJournal
        directory = self.root / 'journal'
        journal = EventJournal(directory)
        journal.write('tool-action', {'number': 1, 'action': {'command': 'python3 helper'}})
        journal.write('tool-result', {'number': 1, 'output': 'native', 'returncode': 0})
        journal.write('tool-action', {'number': 2, 'action': {'command': 'git ls-files', '_origin': 'controller_source_validation'}})
        journal.write('tool-result', {'number': 2, 'output': 'controller', 'returncode': 0})
        journal.write('tool-result', {'number': 3, 'output': 'missing action', 'returncode': 0})
        metrics = model_and_tool_metrics(directory)
        self.assertEqual(metrics['counts']['native_tool_calls'], 1)
        self.assertEqual(metrics['counts']['controller_validation_commands'], 1)
        self.assertEqual(metrics['counts']['unattributed_transport_commands'], 1)
        self.assertEqual(metrics['counts']['transport_commands'], 3)
        self.assertEqual(observations(directory)['commands'], ['python3 helper'])

    def test_status_uses_live_project_receipts_when_aggregate_is_stale(self):
        pipeline = self.make(['https://github.com/example/one', 'https://github.com/example/two'])
        directory = self.root / 'run'
        atomic_json(directory / 'run.json', {'repositories': pipeline.repositories, 'phase': 'running'})
        stale = {'counts': {'pending': 2, 'running': 0}, 'projects':
                 [{**identity, 'status': 'pending'} for identity in pipeline.repositories]}
        atomic_json(directory / 'summary.json', stale)
        before = (directory / 'summary.json').read_bytes()
        for identity in pipeline.repositories:
            atomic_json(pipeline.project_dir(identity) / 'status.json', {'status': 'running'})
        current = status_snapshot(directory)
        self.assertEqual(current['summary']['counts']['running'], 2)
        self.assertEqual(current['summary']['counts']['pending'], 0)
        self.assertEqual(current['observation']['saved_summary_counts']['pending'], 2)
        self.assertFalse(current['observation']['files_modified'])
        self.assertEqual((directory / 'summary.json').read_bytes(), before)

    def test_report_aggregates_nine_matched_runs_as_three_variants(self):
        roots = []
        for repo in range(3):
            for variant in ('baseline', 'evidence_first', 'target_first'):
                directory = self.root / f'comparison-{repo}-{variant}'
                backend = FakeVMs()
                runner = FakeRunner(backend)
                pipeline = AssessmentPipeline(directory, [f'https://github.com/example/repo-{repo}'],
                    backend, runner, self.resources, workers=1, variant=variant,
                    pinned_commits={f'example/repo-{repo}': COMMIT},
                    prompt_renderer=lambda *args: {'system': 'fixture', 'task': 'fixture'},
                    schema_checker=lambda *args: [])
                pipeline.run()
                roots.append(directory)
        summary = report(roots, self.root / 'comparison')
        self.assertEqual(len(summary['projects']), 9)
        self.assertEqual(len(summary['variants']), 3)
        self.assertTrue(all(value['completed'] == 3 for value in summary['variants'].values()))
        self.assertTrue(all(item['same_inspected_commit'] for item in summary['matched_repositories']))
        self.assertTrue((self.root / 'comparison/project-comparison.csv').exists())

    def test_duplicate_normalized_urls_rejected(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.make(["https://github.com/Example/Repo.git", "https://github.com/example/repo"])


class ContractTests(unittest.TestCase):
    def test_full_python_context_excludes_docstring_and_comment_return_fragments(self):
        source = '"""Module notes\nreturn value\n"""\n# return value\ndef run(value):\n    return value\n'
        for line in (2, 4):
            with self.subTest(line=line):
                result = behavior_evidence('main.py', 'return value', source_text=source,
                                           start_line=line, end_line=line)
                self.assertEqual(result['status'], 'header_only')
                self.assertTrue(result['contextual'])
        result = behavior_evidence('main.py', 'return value', source_text=source, start_line=6, end_line=6)
        self.assertEqual(result['status'], 'behavior_observed')

    def test_contextual_python_leaf_allows_real_partial_control_body(self):
        source = 'def run(value):\n    if value:\n        return 1\n    elif value is None:\n        return 2\n    return 3\n'
        quote = '    elif value is None:\n        return 2'
        self.assertEqual(behavior_evidence('main.py', quote)['status'], 'uncertain_manual_review')
        result = behavior_evidence('main.py', quote, source_text=source, start_line=4, end_line=5)
        self.assertEqual(result['status'], 'behavior_observed')

    def test_contextual_class_dto_fields_and_header_defaults_are_not_handling(self):
        source = 'class ProjectInfoDTO(BaseModel):\n    """Project metadata"""\n    locale: str\n    name: Optional[str] = ""\n    short_description: Optional[str] = Field(default="")\n    description: Optional[str] = ""\n'
        result = behavior_evidence('dto.py', source.rstrip(), source_text=source, start_line=1, end_line=6)
        self.assertNotEqual(result['status'], 'behavior_observed')
        source = 'def run(value=factory()):\n    return value\n'
        result = behavior_evidence('main.py', 'factory()', source_text=source, start_line=1, end_line=1)
        self.assertNotEqual(result['status'], 'behavior_observed')

    def test_context_never_credits_unquoted_body_elsewhere_in_claimed_span(self):
        source = 'import typing as t\n\ndef run():\n    return 1\n'
        result = behavior_evidence('main.py', 'import typing as t', source_text=source, start_line=1, end_line=4)
        self.assertNotEqual(result['status'], 'behavior_observed')

    def test_generic_full_context_masks_quote_inside_external_comment_or_string(self):
        for path, source, line in [('main.c', '/*\nreturn value;\n*/\nint run(){ return 1; }\n', 2),
                                   ('main.js', 'const description = `\nreturn value;\n`;\nfunction run(){ return 1; }\n', 2)]:
            with self.subTest(path=path):
                result = behavior_evidence(path, 'return value;', source_text=source, start_line=line, end_line=line)
                self.assertEqual(result['status'], 'header_only')

    def test_context_handles_unicode_columns_crlf_and_ambiguous_duplicate_quotes(self):
        source = 'def run(): π = "value"; return 1\r\n'
        result = behavior_evidence('main.py', 'return 1', source_text=source, start_line=1, end_line=1)
        self.assertEqual(result['status'], 'behavior_observed')
        self.assertEqual(result['pinned_source_sha256'], hashlib.sha256(source.encode()).hexdigest())
        source = '"""return 1"""\ndef run():\n    return 1\n'
        result = behavior_evidence('main.py', 'return 1', source_text=source, start_line=1, end_line=3)
        self.assertEqual(result['status'], 'uncertain_manual_review')

    def test_contextual_verdict_cannot_override_missing_model_visible_read_or_hash(self):
        data = form('https://github.com/example/repo')
        observed = {'commands': ['git ls-files'], 'tool_outputs': [],
                    'source_reads': [source_frame(path) for path in FILES]}
        proof = {'evidence_id': 'E3', 'path': 'main.py', 'start_line': 1, 'end_line': 1,
                 **behavior_evidence('main.py', FILES['main.py'].strip(), source_text=FILES['main.py'], start_line=1, end_line=1)}
        result = check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)}, observed, [proof])
        self.assertTrue(result['valid'])
        self.assertTrue(result['contextual_behavior_required'])
        proof['pinned_source_sha256'] = 'b' * 64
        self.assertFalse(check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)}, observed, [proof])['valid'])
        proof['pinned_source_sha256'] = hashlib.sha256(FILES['main.py'].encode()).hexdigest()
        observed['source_reads'] = [source_frame('LICENSE'), source_frame('README.md')]
        self.assertFalse(check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)}, observed, [proof])['valid'])

    def test_post_pipeline_context_rejects_docstring_quote_with_unquoted_real_body(self):
        identity = repository_identity('https://github.com/example/repo')
        data = form(identity['url'])
        data['evidence'][2].update({'start_line': 2, 'end_line': 2, 'quote': 'return value'})
        files = {**FILES, 'main.py': '"""Description\nreturn value\n"""\ndef run(value):\n    return value\n'}
        result = validate_source_evidence(data, identity, {'commit': COMMIT, 'tracked_paths': list(files)}, files.__getitem__)
        self.assertFalse(result['valid'])
        self.assertEqual(result['source_behavior_checks'][0]['status'], 'header_only')

    def test_python_imports_docstrings_signatures_are_not_behavior(self):
        snippets = ['from __future__ import annotations\nimport typing as t\n',
                    '"""Module description only."""',
                    'def run(value):\n    """Only a docstring."""\n    pass',
                    'import typing as t\nif t.TYPE_CHECKING:\n    from thing import Thing',
                    'import typing as t\nT = t.TypeVar("T")']
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                self.assertEqual(behavior_evidence('main.py', snippet)['status'], 'header_only')

    def test_incomplete_python_docstring_or_signature_is_not_regex_execution(self):
        for snippet in ['def run(value):',
                        '"""Module description:\nreturn records to caller',
                        'def fetch_records(\n    endpoint=get_default(),\n):']:
            with self.subTest(snippet=snippet):
                self.assertEqual(behavior_evidence('main.py', snippet)['status'], 'uncertain_manual_review')

    def test_generic_string_keywords_and_ruby_dependency_calls_are_not_body(self):
        cases = [('main.rb', 'require_relative("records")'),
                 ('main.js', 'const DESCRIPTION = "return the records to the user";'),
                 ('main.c', 'static const char *description = "return records";'),
                 ('main.js', "const DESCRIPTION = \"user's records; return records\";"),
                 ('main.js', 'const DESCRIPTION = `return records ${example()}`;'),
                 ('main.js', 'const DESCRIPTION = "unfinished description: return records'),
                 ('main.js', 'export const flags = { return: false };'),
                 ('main.rb', 'FLAGS = [:return, :yield]'),
                 ('main.ts', '@Controller("records")\nexport class RecordsController {')]
        for path, snippet in cases:
            with self.subTest(path=path, snippet=snippet):
                self.assertNotEqual(behavior_evidence(path, snippet)['status'], 'behavior_observed')

    def test_python_actual_return_call_and_control_body_are_behavior(self):
        snippets = ['return session.get(url)', 'print("hello")', 'self.value = 0',
                    'def run(value):\n    return value + 1',
                    'if enabled:\n    process_items(items)',
                    'def run():\n    count = 1\n    return count']
        for snippet in snippets:
            with self.subTest(snippet=snippet):
                self.assertEqual(behavior_evidence('main.py', snippet)['status'], 'behavior_observed')

    def test_generic_headers_are_not_behavior_and_calls_returns_are(self):
        for path, snippet in [('main.c', '#include <stdio.h>\n// header only'),
                              ('main.ts', 'import {x,y} from "thing";\n// header only'),
                              ('main.go', 'package main\nimport "thing"')]:
            with self.subTest(path=path):
                self.assertEqual(behavior_evidence(path, snippet)['status'], 'header_only')
        for path, snippet in [('main.c', 'return result;'), ('main.js', 'saveResult(result);'),
                              ('main.cpp', 'client->send(result);'), ('main.rb', 'render json: location')]:
            with self.subTest(path=path):
                self.assertEqual(behavior_evidence(path, snippet)['status'], 'behavior_observed')

    def test_ambiguous_language_snippet_is_manual_review_not_inferred_behavior(self):
        result = behavior_evidence('main.rs', 'fn answer() -> i32 {\n    42\n}')
        self.assertEqual(result['status'], 'uncertain_manual_review')

    def test_observed_imports_only_source_quote_cannot_satisfy_coverage_gate(self):
        data = form('https://github.com/example/repo')
        data['evidence'][2]['quote'] = 'import typing as t'
        reads = [source_frame('LICENSE'), source_frame('README.md'), source_frame('main.py', 'import typing as t')]
        observed = {'commands': ['git ls-files'], 'tool_outputs': [], 'source_reads': reads}
        result = check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)}, observed)
        self.assertFalse(result['valid'])
        self.assertEqual(result['implementation_behavior_evidence_ids'], [])
        self.assertEqual(result['implementation_behavior_checks'][0]['status'], 'header_only')
        self.assertTrue(any('actual function/method/test body' in error for error in result['errors']))

    def test_observed_real_behavior_quote_satisfies_coverage_gate(self):
        data = form('https://github.com/example/repo')
        observed = {'commands': ['git ls-files'], 'tool_outputs': [],
                    'source_reads': [source_frame(path) for path in FILES]}
        result = check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)}, observed)
        self.assertTrue(result['valid'])
        self.assertEqual(result['implementation_behavior_evidence_ids'], ['E3'])

    def test_body_elsewhere_in_read_does_not_rescue_import_only_citation(self):
        data = form('https://github.com/example/repo')
        data['evidence'][2]['quote'] = 'import typing as t'
        read = source_frame('main.py', 'import typing as t\n\ndef run():\n    return 1')
        read['end_line'] = 4
        result = check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)},
                                {'commands': ['git ls-files'], 'tool_outputs': [],
                                 'source_reads': [source_frame('LICENSE'), source_frame('README.md'), read]})
        self.assertFalse(result['valid'])
        self.assertEqual(result['implementation_behavior_evidence_ids'], [])

    def test_quote_outside_claimed_lines_cannot_earn_canonical_read_credit(self):
        cases = [('import typing as t\n\nprint("hello")', 'print("hello")'),
                 ('import typing as t\nprint("hello")\nreturn 1', 'print("hello")\nreturn 1')]
        for source, quote in cases:
            with self.subTest(quote=quote):
                data = form('https://github.com/example/repo')
                data['evidence'][2].update({'start_line': 2, 'end_line': 2, 'quote': quote})
                read = source_frame('main.py', source)
                read['end_line'] = 3
                result = check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)},
                                        {'commands': ['git ls-files'], 'tool_outputs': [],
                                         'source_reads': [source_frame('LICENSE'), source_frame('README.md'), read]})
                self.assertFalse(result['valid'])
                self.assertEqual(result['implementation_behavior_evidence_ids'], [])
                self.assertTrue(any('E3' in error for error in result['errors']))
    def generated_program(self, method):
        backend = ResearchVMs(Path('/unused'), '123')
        recorded = []
        tag = 'study-reset-sleeper-' + 'a' * 32
        def capture(name, command, timeout=120):
            recorded.append(command)
            return json.dumps({'all_present': True, 'tagged_process': {'alive': True, 'cmdline': [tag]}})
        with patch.object(backend, 'checked', side_effect=capture):
            if method == 'inventory':
                backend.inventory('assessment-1')
            else:
                getattr(backend, method)('assessment-1', 'a' * 32)
        return shlex.split(recorded[0])[-1]

    def test_generated_canary_program_waits_for_exact_nul_separated_argv(self):
        program = self.generated_program('canaries')
        files, reads = {}, []
        tag = 'study-reset-sleeper-' + 'a' * 32
        class FakePath:
            def __init__(self, value): self.value = str(value)
            @property
            def parent(self): return FakePath(self.value.rsplit('/', 1)[0])
            def mkdir(self, **kwargs): pass
            def write_text(self, value): files[self.value] = value
            def is_file(self): return self.value in files
            def read_bytes(self):
                reads.append(self.value)
                # Reproduce the actual first-batch empty-proc startup receipt,
                # then supply genuine NUL-joined argv to the generated program.
                return b'' if len(reads) == 1 else chr(0).join(['python3', '-c', 'import time; time.sleep(86400)', tag, '']).encode()
        process = SimpleNamespace(pid=771, poll=lambda: None)
        output = io.StringIO()
        with patch('pathlib.Path', FakePath), patch('subprocess.Popen', return_value=process), \
                patch('time.sleep'), redirect_stdout(output):
            exec(program, {})
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt['tagged_process']['cmdline'][-2], tag)
        self.assertTrue(receipt['tagged_process']['alive'])
        self.assertEqual(len(reads), 2)

    def test_generated_git_inventory_splits_real_nul_joined_paths(self):
        program = self.generated_program('inventory')
        def git(command, **kwargs):
            if 'ls-files' in command: return b'LICENSE\0README.md\0main.py\0'
            if 'rev-parse' in command: return (COMMIT + '\n').encode()
            if 'remote' in command: return b'https://github.com/example/repo\n'
            return b''
        output = io.StringIO()
        with patch('subprocess.check_output', side_effect=git), redirect_stdout(output):
            exec(program, {})
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt['tracked_paths'], ['LICENSE', 'README.md', 'main.py'])
        self.assertEqual(receipt['tracked_file_count'], 3)

    def test_generated_reset_scan_finds_nul_separated_tagged_process(self):
        program = self.generated_program('canaries_gone')
        tag = 'study-reset-sleeper-' + 'a' * 32
        class FakePath:
            def __init__(self, value): self.value = str(value)
            def exists(self): return False
            def glob(self, pattern): return [FakePath('/proc/771/cmdline')]
            @property
            def parent(self): return FakePath('/proc/771')
            @property
            def name(self): return self.value.rsplit('/', 1)[-1]
            def read_bytes(self): return chr(0).join(['python3', '-c', 'sleep', tag, '']).encode()
        output = io.StringIO()
        with patch('pathlib.Path', FakePath), redirect_stdout(output):
            exec(program, {})
        receipt = json.loads(output.getvalue())
        self.assertFalse(receipt['tagged_process_absent'])
        self.assertEqual(receipt['remaining_processes'][0]['cmdline'][-2], tag)

    @unittest.skipUnless(Path('/proc/self/cmdline').exists(), 'Requires Linux /proc for actual child process proof')
    def test_generated_canary_program_observes_real_linux_child_and_cleans_it(self):
        program = self.generated_program('canaries')
        with tempfile.TemporaryDirectory() as temporary:
            original = ResearchVMs.canary_paths('a' * 32)
            replacements = [str(Path(temporary) / str(index)) for index in range(len(original))]
            program = program.replace('paths=' + repr(original), 'paths=' + repr(replacements))
            output = io.StringIO()
            receipt = None
            namespace = {}
            try:
                with redirect_stdout(output): exec(program, namespace)
                receipt = json.loads(output.getvalue())
                self.assertTrue(receipt['tagged_process']['alive'])
                self.assertIn(receipt['tagged_process']['tag'], receipt['tagged_process']['cmdline'])
            finally:
                process = namespace.get('proc')
                if process and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)

    def test_echoed_helper_command_is_not_an_execution_receipt(self):
        helper = '/home/agent/workspace/assessment-resources/read_source.py'
        self.assertEqual(helper_calls('echo python3 ' + helper + ' main.py 1 20'), [])
        self.assertEqual(len(helper_calls('python3 ' + helper + ' main.py 1 20')), 1)
        self.assertEqual(len(helper_calls('cd repo && python3 ' + helper + ' main.py 1 20')), 1)
        self.assertEqual(len(helper_calls('git ls-files\npython3 ' + helper + ' main.py 1 20')), 1)
    def test_readme_and_license_only_cannot_claim_source_inspection(self):
        data = form('https://github.com/example/repo')
        observed = {'commands': ['git ls-files'], 'tool_outputs': [],
                    'source_reads': [source_frame('LICENSE'), source_frame('README.md')]}
        data['evidence'] = data['evidence'][:2]  # Still claims main.py in inspected_paths.
        result = check_coverage(data, {'commit': COMMIT, 'tracked_paths': list(FILES)}, observed)
        self.assertFalse(result['valid'])
        self.assertTrue(any('main.py' in error for error in result['errors']))
        self.assertTrue(any('implementation citation' in error for error in result['errors']))

    def test_omitted_raw_middle_is_not_a_model_visible_source_read(self):
        from agent_compaction import EventJournal
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            journal = EventJournal(directory)
            command = 'python3 /home/agent/workspace/assessment-resources/read_source.py main.py 1 1'
            journal.write('tool-action', {'number': 1, 'action': {'command': command}})
            raw = 'prefix' * 2000 + PREFIX + json.dumps(source_frame('main.py')) + 'suffix' * 2000
            journal.write('tool-result', {'number': 1, 'output': raw, 'returncode': 0})
            journal.write('model-request', {'purpose': 'agent', 'payload': {'messages': [
                {'role': 'assistant', 'tool_calls': [{'id': 'call1', 'function': {'name': 'bash', 'arguments': json.dumps({'command': command})}}]},
                {'role': 'tool', 'tool_call_id': 'call1', 'content': 'prefix [output excerpt] suffix'}]}})
            result = observations(directory)
            self.assertEqual(result['source_reads'], [])
            self.assertNotIn("print('hello')", '\n'.join(result['tool_outputs']))

    def test_model_visible_frame_must_be_bound_to_its_read_helper_action(self):
        from agent_compaction import EventJournal
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            journal = EventJournal(directory)
            command = 'git ls-files main.py; cat README.md'
            journal.write('model-request', {'purpose': 'agent', 'payload': {'messages': [
                {'role': 'assistant', 'tool_calls': [{'id': 'call1', 'function': {'name': 'bash', 'arguments': json.dumps({'command': command})}}]},
                {'role': 'tool', 'tool_call_id': 'call1', 'content': PREFIX + json.dumps(source_frame('main.py'))}]}})
            self.assertEqual(observations(directory)['source_reads'], [])

    def test_canonical_helper_reads_real_committed_lines_and_rejects_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root / 'main.py').write_text('first\nsecond\nthird\n')
            subprocess.run(['git', '-C', str(root), 'add', 'main.py'], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                            'commit', '-qm', 'fixture'], check=True)
            result = json.loads(read_source('main.py', 2, 50, str(root))[len(PREFIX):])
            self.assertEqual(result['text'], 'second\nthird')
            self.assertEqual((result['start_line'], result['end_line']), (2, 3))
            (root / 'main.py').write_text('modified\n')
            with self.assertRaises(subprocess.CalledProcessError):
                read_source('main.py', 1, 10, str(root))

    def test_generated_inventory_and_reset_programs_have_no_literal_nul(self):
        backend = ResearchVMs(Path('/unused'), '123')
        commands = []
        def capture(name, command, timeout=120):
            commands.append(command)
            return '{}'
        with patch.object(backend, 'checked', side_effect=capture):
            backend.inventory('assessment-1')
            backend.canaries_gone('assessment-1', 'a' * 32)
        for command in commands:
            self.assertNotIn('\x00', command)

    def test_ready_barrier_rejects_active_process_with_broken_qmp_or_not_ready(self):
        backend = ResearchVMs(Path('/unused'), '123')
        for status in ({'active': True, 'ready': False, 'live_status': {'status': 'running', 'running': True}},
                       {'active': True, 'ready': True, 'live_status': {'status': 'unresponsive'}},
                       {'active': True, 'ready': True, 'live_status': {'status': 'paused', 'running': False}},
                       {'active': False, 'ready': True, 'live_status': {'status': 'running', 'running': True}}):
            with self.subTest(status=status), patch.object(backend, 'state', return_value={'job_id': '123'}), \
                    patch.object(backend, 'command', return_value=status):
                with self.assertRaisesRegex(RuntimeError, 'not confirmed live'):
                    backend.live_receipt('assessment-1')

    def test_ready_barrier_rejects_different_allocation(self):
        backend = ResearchVMs(Path('/unused'), '123')
        status = {'active': True, 'ready': True, 'live_status': {'status': 'running', 'running': True}}
        with patch.object(backend, 'state', return_value={'job_id': 'other'}), \
                patch.object(backend, 'command', return_value=status):
            with self.assertRaisesRegex(RuntimeError, 'different Slurm'):
                backend.live_receipt('assessment-1')

    def test_unsafe_or_non_repository_urls_are_rejected(self):
        for value in ("git@github.com:owner/repo", "https://github.com/o/r/tree/main",
                      "https://secret@github.com/o/r", "https://example.com/o/r", "https://github.com/o/r?key=x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                repository_identity(value)

    def test_path_and_quote_correspondence_not_just_existence(self):
        identity = repository_identity("https://github.com/example/repo")
        data = form(identity["url"])
        inventory = {"commit": COMMIT, "tracked_paths": list(FILES)}
        data["evidence"][0]["quote"] = "invented license"
        result = validate_source_evidence(data, identity, inventory, FILES.__getitem__)
        self.assertFalse(result["valid"])
        self.assertIn("absent", result["errors"][0])
        data["evidence"][0]["path"] = "../host/secret"
        result = validate_source_evidence(data, identity, inventory, FILES.__getitem__)
        self.assertFalse(result["valid"])
        self.assertIn("leave", result["errors"][0])

    def test_wrong_commit_does_not_pass(self):
        identity = repository_identity("https://github.com/example/repo")
        result = validate_source_evidence(form(identity["url"]), identity,
                                         {"commit": "b" * 40, "tracked_paths": list(FILES)}, FILES.__getitem__)
        self.assertFalse(result["valid"])

    def test_real_resource_schema_adapter(self):
        resources = Path(__file__).resolve().parents[1] / "repo_assessment_resources"
        self.assertEqual(resource_schema_check(form("https://github.com/example/repo"), resources), [])

    def test_final_form_must_be_exact_json_object(self):
        with self.assertRaises((ValueError, json.JSONDecodeError)):
            extract_form("Here is the final answer: {}")
        with self.assertRaises(ValueError):
            extract_form("[]")


if __name__ == "__main__":
    unittest.main()
