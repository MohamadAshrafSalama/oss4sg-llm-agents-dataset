"""Focused lifecycle checks; fake VMs do not establish live deployment success."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
import os

from . import test_pipeline as fixtures
from .storage import atomic_json, read_json
from agent_survey import SurveyValidator
from .runtime import ResearchVMs
from sdg_voting import aggregate, validate_vote


class AggregateTests(TestCase):
    @staticmethod
    def vote(*, project='yes', goal='yes', target='yes'):
        return {
            'oss4sg': {'status': project},
            'goals': [{'goal': g, 'status': goal if g == 4 else 'no'} for g in range(1, 18)],
            'targets': [{'target_id': '4.1', 'status': target}],
        }

    def test_project_requires_five_yes_votes(self):
        votes = [self.vote() for _ in range(5)]
        self.assertEqual(aggregate(votes)['oss4sg']['status'], 'yes')
        votes[2] = self.vote(project='no')
        self.assertEqual(aggregate(votes)['oss4sg']['status'], 'no')

    def test_goal_and_reported_target_each_require_three_yes_votes(self):
        for goal_yes, target_yes, expected_goal, expected_target in [
            (3, 2, 'yes', 'no'),
            (2, 3, 'no', 'yes'),
        ]:
            with self.subTest(goal_yes=goal_yes, target_yes=target_yes):
                votes = [self.vote(goal='yes' if i < goal_yes else 'no',
                                   target='yes' if i < target_yes else 'no') for i in range(5)]
                result = aggregate(votes)
                self.assertEqual(result['goals']['4']['status'], expected_goal)
                self.assertEqual(result['targets']['4.1']['status'], expected_target)

    def test_four_responses_leave_decisions_incomplete(self):
        for fourth in ('yes', 'no'):
            with self.subTest(fourth=fourth):
                votes = [self.vote() for _ in range(3)]
                votes.append(self.vote(project=fourth, goal=fourth, target=fourth))
                result = aggregate(votes)
                for decision in (result['oss4sg'], result['goals']['4'], result['targets']['4.1']):
                    self.assertIsNone(decision['status'])
                    self.assertEqual(decision['technical_status'], 'incomplete')


class ValidateVoteTests(TestCase):
    @staticmethod
    def vote():
        return {
            'oss4sg': {'status': 'yes'},
            'goals': [{'goal': g, 'status': 'no'} for g in range(1, 18)],
        }

    def validate(self, vote):
        validate_vote(vote, sources=set(), target_ids=set(), required_targets=set())

    def test_valid_vote_is_accepted(self):
        self.validate(self.vote())

    def test_missing_goals_is_rejected(self):
        vote = self.vote()
        del vote['goals']
        with self.assertRaisesRegex(ValueError, 'oss4sg and goals'):
            self.validate(vote)

    def test_sixteen_goals_is_rejected_naming_the_missing_goal(self):
        vote = self.vote()
        vote['goals'] = vote['goals'][:-1]
        with self.assertRaisesRegex(ValueError, r'missing \[17\]'):
            self.validate(vote)

    def test_repeated_goal_number_is_rejected(self):
        vote = self.vote()
        vote['goals'][-1] = {'goal': 1, 'status': 'no'}
        with self.assertRaisesRegex(ValueError, r'repeated \[1\]'):
            self.validate(vote)

    def test_maybe_goal_status_is_rejected(self):
        vote = self.vote()
        vote['goals'][3]['status'] = 'maybe'
        with self.assertRaisesRegex(ValueError, "Goal 4 status must be 'yes' or 'no', got 'maybe'"):
            self.validate(vote)

    def test_maybe_oss4sg_status_is_rejected(self):
        vote = self.vote()
        vote['oss4sg']['status'] = 'maybe'
        with self.assertRaisesRegex(ValueError, "OSS4SG status must be 'yes' or 'no', got 'maybe'"):
            self.validate(vote)

    def test_oss4sg_as_string_is_rejected(self):
        vote = self.vote()
        vote['oss4sg'] = 'yes'
        with self.assertRaisesRegex(ValueError, "OSS4SG status must be 'yes' or 'no', got 'yes'"):
            self.validate(vote)


class ReadyRunner(fixtures.FakeRunner):
    def __init__(self, backend, ready=True):
        super().__init__(backend)
        self.ready = ready

    def run(self, name, attempt, heartbeat):
        result = super().run(name, attempt, heartbeat)
        atomic_json(Path(attempt)/'agent/review-readiness.json', {
            'ready_for_voters': self.ready, 'rationale': 'Enough relevant evidence' if self.ready else 'Required evidence missing',
            'additional_checks': [], 'remaining_uncertainties': []})
        return result


class DeleteVMs(fixtures.FakeVMs):
    def __init__(self, fail_delete=False):
        super().__init__()
        self.deleted, self.fail_delete = [], fail_delete

    def state(self, name):
        return super().state(name) if name in self.vms else None

    def delete(self, name, destination):
        if not self.vms[name]['clean']:
            assert name in self.archives and name in self.resets
        if self.fail_delete:
            raise RuntimeError('Fixture deletion failed')
        self.deleted.append(name)
        del self.vms[name]
        return {'deleted': True, 'vm': name}


class VotedPipelineTests(TestCase):
    setUp = fixtures.PipelineTests.setUp
    make = fixtures.PipelineTests.make

    def test_ten_workers_share_thirteen_slots_without_repeating_projects(self):
        class ResultsVMs(DeleteVMs):
            peak = 0
            requested_capacity = None

            def require_vm_capacity(self, count):
                self.requested_capacity = count

            def prepare(self, name):
                result = super().prepare(name)
                self.peak = max(self.peak, len(self.vms))
                return result

            def delete(self, name, destination):
                self.deleted.append(name)
                del self.vms[name]
                return {'deleted': True, 'vm': name}

        backend = ResultsVMs()
        # A ten-party barrier fails if fewer than ten investigators can run.
        runner = fixtures.FakeRunner(backend, count=10)
        urls = [f'https://github.com/example/repo-{n}' for n in range(26)]

        def voter(attempt):
            atomic_json(attempt/'final-result.json', {'fixture': True})
            return {'valid_reviewers': 5, 'failed_reviewers': 0}

        summary = self.make(urls, backend, runner, workers=10, voter=voter,
                            delete_after_project=True, results_only=True).run()
        self.assertEqual(summary['counts']['completed'], 26)
        self.assertEqual(summary['worker_errors'], [])
        self.assertEqual(backend.requested_capacity, 13)
        self.assertLessEqual(backend.peak, 13)
        self.assertEqual(len({call[1] for call in runner.calls}), 26)
        self.assertEqual(len(runner.calls), 26)
        self.assertEqual(backend.vms, {})

    def voter(self, attempt):
        assert read_json(attempt/'agent/review-readiness.json')['rationale']
        atomic_json(attempt/'final-result.json', {'fixture': True, 'decision': 'model votes'})
        self.voted.append(str(attempt))
        return {'valid_reviewers': 5, 'failed_reviewers': 0}

    def test_two_projects_vote_archive_reset_delete_then_fresh_guest(self):
        self.voted = []
        backend = DeleteVMs()
        runner = ReadyRunner(backend)
        urls = ['https://github.com/example/first', 'https://github.com/example/second']
        pipeline = self.make(urls, backend, runner, workers=1, voter=self.voter,
                             delete_after_project=True, stop_at_end=True)
        summary = pipeline.run()
        self.assertEqual(summary['counts']['completed'], 2)
        self.assertEqual(len(self.voted), 2)
        self.assertGreaterEqual(len(backend.prepared), 2)
        self.assertEqual(len(backend.deleted), len(backend.prepared))
        self.assertEqual(backend.vms, {})
        for row in summary['projects']:
            self.assertTrue(row['vm_deleted'])
            self.assertTrue(row['voted_form_saved'])

    def test_results_only_saves_votes_deletes_and_advances_without_archive_or_reset(self):
        class ResultsVMs(DeleteVMs):
            def archive(self, *args):
                raise AssertionError('Results-only must not archive the workspace')
            def reset(self, *args):
                raise AssertionError('Results-only must not reboot a VM before deleting it')
            def delete(self, name, destination):
                self.deleted.append(name)
                del self.vms[name]
                return {'deleted': True, 'vm': name}
        self.voted = []
        backend = ResultsVMs()
        pipeline = self.make(['https://github.com/example/first', 'https://github.com/example/second'],
            backend, ReadyRunner(backend), workers=1, voter=self.voter,
            delete_after_project=True, results_only=True)
        summary = pipeline.run()
        self.assertEqual(summary['counts']['completed'], 2)
        self.assertGreaterEqual(len(backend.prepared), 2)
        self.assertEqual(len(backend.deleted), len(backend.prepared))
        for row in summary['projects']:
            self.assertTrue(row['voted_form_saved'])
            self.assertTrue(row['cleanup_complete'])
            self.assertTrue(row['vm_deleted'])
            self.assertFalse(row['archive_required'])
            self.assertFalse(row['archive_saved'])
            self.assertIsNone(row['reset_clean'])
            self.assertFalse((Path(row['attempt'])/'guest-workspace.tar.gz').exists())

    def test_evidence_limitations_do_not_skip_voting(self):
        self.voted = []
        backend = DeleteVMs()
        pipeline = self.make(['https://github.com/example/notready'], backend, ReadyRunner(backend, False),
            workers=1, voter=self.voter, delete_after_project=True)
        summary = pipeline.run()
        self.assertEqual(summary['counts']['completed'], 1)
        self.assertEqual(len(self.voted), 1)
        notes = read_json(Path(self.voted[0])/'review-notes.json')
        self.assertFalse(notes['reviewer_judgment']['ready_for_voters'])
        self.assertTrue(summary['projects'][0]['archive_saved'])
        self.assertTrue(summary['projects'][0]['vm_deleted'])

    def test_delete_failure_blocks_next_project(self):
        self.voted = []
        backend = DeleteVMs(fail_delete=True)
        runner = ReadyRunner(backend)
        summary = self.make(['https://github.com/example/first', 'https://github.com/example/second'],
            backend, runner, workers=1, voter=self.voter, delete_after_project=True).run()
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(summary['counts']['failed'], 1)
        self.assertEqual(summary['counts']['pending'], 1)


class ReadinessTests(TestCase):
    def test_no_readiness_file_or_guest_check_is_required(self):
        env = Mock()
        validator = SurveyValidator(env, {}, '.', None)
        self.assertEqual(validator.validate_readiness(), [])
        env.execute.assert_not_called()
        self.assertIsNone(validator.review_readiness_raw)


class DeletionTests(TestCase):
    def test_live_vm_is_retained_and_success_removes_only_owned_files(self):
        import tempfile
        import ubuntu_vm
        import vm_manager
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);data = root/'data';data.mkdir();project = root/'project';(project/'results').mkdir(parents=True)
            runtime = root/'scratch/study-vms/test-1';runtime.mkdir(parents=True)
            state = {'name': 'test-1', 'disk': str(data/'test-1.qcow2'),
                'baseline': str(data/'test-1-golden.qcow2'), 'seed': str(data/'test-1-seed.iso'),
                'runtime': str(runtime)}
            for name in ('test-1.qcow2', 'test-1-golden.qcow2', 'test-1-seed.iso',
                         'test-1.baseline.json', 'test-1.provisioned', 'unrelated.qcow2'):
                (data/name).write_text('fixture')
            atomic_json(project/'results/agent_vm_test-1_state.json', state)
            backend = ResearchVMs(project, 'fixture')
            backend.stop = Mock(return_value={'stopped': True})
            backend.log_offsets = Mock(return_value={})
            backend.capture_logs = Mock(return_value={})
            with patch.object(ubuntu_vm, 'DATA', data), patch.object(ubuntu_vm, 'allocated_node'), \
                 patch.object(ubuntu_vm, 'status', return_value={'active': True, 'controller_active': False}) as status, \
                 patch.object(vm_manager, 'launch_running', return_value=False), \
                 patch.dict(os.environ, {'SLURM_TMPDIR': str(root/'scratch')}):
                with patch('repo_assessment.runtime.time.monotonic', side_effect=[0, 16]):
                    with self.assertRaises(RuntimeError):
                        backend.delete('test-1', root/'evidence')
                self.assertTrue((data/'test-1.qcow2').exists())
                status.return_value = {'active': False, 'controller_active': False}
                result = backend.delete('test-1', root/'evidence')
            self.assertTrue(result['deleted'])
            self.assertIsNone(backend.state('test-1'))
            self.assertFalse(runtime.exists())
            self.assertTrue((data/'unrelated.qcow2').exists())
            self.assertFalse((data/'test-1.provisioned').exists())
