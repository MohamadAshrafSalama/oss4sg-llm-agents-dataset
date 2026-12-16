"""Bounded, blind evidence reviews. Preserve raw votes; never rewrite assessments."""
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_compaction import EventJournal, FileAdmissionPool
from repo_assessment.pipeline import observations
from repo_assessment.storage import atomic_json

STATES = {'yes', 'no'}


def validate_vote(vote, sources, target_ids, required_targets):
    """Reject a vote that does not hold the required binary decisions.

    Raises ValueError naming the problem, so an invalid vote is still
    rejected under ``python -O`` and the retry journal entry says why.
    ``sources``, ``target_ids`` and ``required_targets`` are accepted for
    caller compatibility and are not used.
    """
    if not isinstance(vote, dict) or not {'oss4sg', 'goals'} <= set(vote):
        raise ValueError('Vote must be an object with oss4sg and goals fields')
    oss4sg = vote['oss4sg']
    if not isinstance(oss4sg, dict) or oss4sg.get('status') not in STATES:
        status = oss4sg.get('status') if isinstance(oss4sg, dict) else oss4sg
        raise ValueError(f"OSS4SG status must be 'yes' or 'no', got {status!r}")
    goals = vote['goals']
    if not isinstance(goals, list):
        raise ValueError(f'Goals must be a list of 17 goal decisions, got {type(goals).__name__}')
    numbers = [item.get('goal') if isinstance(item, dict) else None for item in goals]
    if len(goals) != 17 or set(numbers) != set(range(1, 18)):
        missing = sorted(set(range(1, 18)) - {n for n in numbers if isinstance(n, int)})
        repeated = sorted({n for n in numbers if isinstance(n, int) and numbers.count(n) > 1})
        raise ValueError(
            'Goals must hold exactly the goal numbers 1 to 17; '
            f'missing {missing}, repeated {repeated}, got {len(goals)} entries')
    for item in goals:
        if item.get('status') not in STATES:
            raise ValueError(
                f"Goal {item.get('goal')} status must be 'yes' or 'no', "
                f"got {item.get('status')!r}")


def target_notes(vote):
    """Optional target notes never invalidate the required goal/OSS4SG votes."""
    values = vote.get('targets', [])
    if not isinstance(values, list):
        return []
    return [t for t in values if isinstance(t, dict) and isinstance(t.get('target_id'), str)
            and t.get('status') in STATES]


def aggregate(votes, required_targets=()):
    """Five binary votes; incomplete voting never produces a final label."""
    def decision(values, threshold=3):
        counts = Counter(values)
        if any(value not in STATES for value in values) or len(values) > 5:
            raise ValueError('Expected at most five yes/no votes per decision')
        status = ('yes' if counts['yes'] >= threshold else 'no') if len(values) == 5 else None
        return {'status': status, 'counts': dict(counts), 'successful_votes': len(values),
                'planned_reviewers': 5, 'technical_status': 'completed' if len(values) == 5 else 'incomplete'}
    targets = sorted(set(required_targets) | {t['target_id'] for v in votes for t in target_notes(v)})
    return {
        'oss4sg': decision([v['oss4sg']['status'] for v in votes], threshold=5),
        'goals': {str(g): decision([next(t['status'] for t in v['goals'] if t['goal'] == g)
                                  for v in votes]) for g in range(1, 18)},
        'targets': {t: decision([next((x['status'] for x in target_notes(v) if x['target_id'] == t),
                                     'no') for v in votes]) for t in targets},
        'rule': 'OSS4SG: five-of-five YES required. All 17 goals and reported targets: three-of-five majority. '
                'Incomplete voting is a technical failure, not a class. Target omissions are no only under the explicit voter prompt rule.',
        'scope': 'Agreement over inspected repository evidence; not independently validated correctness.',
    }


def run_voting(agent_dir, resources, output, key_path, require_time, *,
               admission_dir=None, admission_slots=32):
    if type(admission_slots) is not int or not 1 <= admission_slots <= 32:
        raise ValueError('Model admission slots must be an integer between one and 32.')
    from mini_agent import PrivateKeyModel
    agent_dir, resources, output = Path(agent_dir), Path(resources), Path(output)
    draft_path = agent_dir/'draft-answer.txt'
    second_path = agent_dir/'reviewed-answer.txt'
    draft_path = draft_path if draft_path.exists() else agent_dir/'draft-survey.json'
    second_path = second_path if second_path.exists() else agent_dir/'accepted-survey.json'
    draft_text = draft_path.read_text()
    second_text = second_path.read_text()
    try:
        second = json.loads(second_text)
    except ValueError:
        second = None
    required = set()  # Target analysis is optional; all 17 goal decisions are required.
    official = json.loads((resources/'sdg_targets.json').read_text())
    target_ids = {t['id'] for g in official['goals'] for t in g['targets']}
    frames, seen = [], set()
    observed = observations(agent_dir)
    for frame in observed['source_reads']:
        identity = (frame['commit'], frame['path'], frame['start_line'], frame['end_line'], frame['text'])
        if identity in seen:
            continue
        seen.add(identity)
        frames.append({'source_id': 'S'+str(len(frames)+1), **{k: frame[k] for k in
            ('commit', 'path', 'start_line', 'end_line', 'text')}})
    identity = json.loads((agent_dir.parent/'identity.json').read_text()) if (agent_dir.parent/'identity.json').exists() else {}
    inventory_path = agent_dir.parent/'tree-inventory.json'
    inventory = json.loads(inventory_path.read_text()) if inventory_path.exists() else {}
    repository = {'url': identity.get('url'), 'commit': inventory.get('commit'), 'name': identity.get('key')}
    if not identity and isinstance(second, dict):
        repository = second.get('repository', repository)
    pack = {'repository': repository, 'tracked_file_count': inventory.get('tracked_file_count'),
            'observed_git_metadata': {k: inventory.get(k) for k in ('remote', 'commit', 'tracked_changes', 'unavailable')},
            'scope': 'Captured investigation, draft and review. No host evidence-validity or sufficiency gate.',
            'first_answer': draft_text, 'reviewed_answer': second_text,
            'required_target_ids': sorted(required), 'sources': frames,
            'investigation_coverage': second.get('coverage') if isinstance(second, dict) else None,
            'other_model_visible_investigation_outputs': list(dict.fromkeys(observed['tool_outputs'])),
            'observation_note': 'The agent chose its inspection. Read its answers together with captured observations; '
                'evidence correspondence and classification accuracy were not checked by code.'}
    output.mkdir(parents=True, exist_ok=False)
    atomic_json(output/'evidence-pack.json', pack)
    system = (
        "Act as an extremely skeptical devil's advocate against the proposed OSS4SG YES. Your task is to find the strongest evidence-based reason the positive argument fails. You are not a sign-off reviewer.\n\nStart from NO. Return YES only when the supplied sources make the project's deliberate social/environmental purpose clear and the strongest ordinary-utility explanation cannot adequately explain the decisive evidence. Do not rescue a weak case with charitable assumptions. If you need to invent beneficiaries, transfer another entity's mission, or construct a speculative chain of downstream benefits, the answer is NO.\n\nTreat the investigator and reviewed answer as disputed arguments, not evidence. Their agreement and confidence count for nothing. Locate support in the raw captures yourself. You have no source-inspection tools here; never claim to reopen a file or verify unavailable material. Other voters' decisions are unavailable and irrelevant.\n\nChallenge every YES with these questions:\n- What exact observed evidence establishes social purpose rather than merely useful functionality?\n- Who or what is intended to benefit, and where does that attribution come from?\n- What direct mechanism connects this project to that intended benefit?\n- Is the argument confusing free software with free services, a privacy feature with provider privacy, security capability with a protective mission, or an API name with intended beneficiaries?\n- After removing every unsupported claim, is the social purpose still clear?\n\nAn unanswered material objection defeats YES. A purely hypothetical objection does not defeat clear evidence. Genuine educational, privacy/security, accessibility and documented historical/secondary purposes can qualify. Do not demand a slogan, a disadvantaged group, measured impact, or a primary/current-only mission. Apply the same threshold across domains. Missing information is a limitation, not proof of universal absence; base NO on the failed positive argument and the observed purpose.\n\nIn your OSS4SG rationale, state the strongest objection, the decisive source evidence, and why the objection either defeats YES or is overcome. No generic endorsement. Never use prior labels as a tie-breaker.\n\nAssess all 17 SDGs separately using grounded functional or intended relevance and official target conditions. OSS4SG and SDG labels do not determine each other.\n\nReturn only JSON with oss4sg, goals, targets, limitations. oss4sg: {status: yes/no, rationale: string, source_ids: string[]}. goals: exactly 17 objects {goal: integer 1..17, status: yes/no, rationale: string, source_ids: string[]}. targets: {target_id: official ID, status: yes/no, rationale: string, source_ids: string[]} objects. Include every required target and every additional YES target; omitted targets mean NO under the existing contract. Target evidence_ids remains accepted as an alias for source_ids. limitations: string[]. Use only yes/no statuses, never abstain. Give concise reasons and real source references; never invent citations. No Markdown fences.\n")
    user = ('SDG interpretation guide:\n'+(resources/'sdg-guide.txt').read_text()+
            '\nOfficial full targets:\n'+json.dumps(official, ensure_ascii=False)+
            '\nPinned source evidence:\n'+json.dumps(pack, ensure_ascii=False))
    (output/'system.txt').write_text(system)
    (output/'user.txt').write_text(user)
    key = Path(key_path).read_text().strip()
    def reviewer(number):
        directory = output/f'reviewer-{number}'
        journal = EventJournal(directory, (key,))
        try:
            return review(number, directory, journal)
        except Exception as error:
            # Every submitted reviewer settles before the caller may clean up.
            # A failed reviewer never acquires a host-generated default vote.
            receipt = {'reviewer': number, 'valid': False,
                       'error_type': type(error).__name__,
                       'error': journal.redact(str(error))}
            atomic_json(directory/'result.json', receipt)
            journal.write('vote-error', receipt)
            return None, receipt

    def review(number, directory, journal):
        require_time(300)
        model = PrivateKeyModel(model_name='hosted_vllm/gpt-oss-120b', cost_tracking='ignore_errors',
            model_kwargs={'api_base': 'http://127.0.0.1:8080/v1', 'timeout': 600,
                          'max_completion_tokens': 8192, 'reasoning_effort': 'medium',
                          'temperature': .7, 'seed': 100+number})
        model.journal = journal
        if admission_dir is not None:
            model.admission = FileAdmissionPool(admission_dir, admission_slots, journal)
        messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]
        call_number = 0
        while True:
            # Preserve malformed replies and ask this voter to express its own decisions again.
            # No evidence test or host-generated default label is involved.
            require_time(900)
            call_number += 1
            response = model.raw_completion(messages, tools=False, purpose='blind_sdg_vote')
            choice = response['choices'][0]
            raw = choice['message'].get('content') or ''
            (directory/f'answer-{call_number:03d}-raw.txt').write_text(journal.redact(raw))
            (directory/'answer-raw.txt').write_text(journal.redact(raw))
            try:
                cleaned = raw.strip()
                if cleaned.startswith('```'):
                    cleaned = cleaned.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
                vote = json.loads(cleaned)
                validate_vote(vote, {f['source_id'] for f in frames}, target_ids, required)
            except (AssertionError, ValueError, KeyError, TypeError) as error:
                journal.write('vote-format-retry', {'call': call_number, 'error': str(error),
                    'gateway_request_id': response.get('gateway_request_id')})
                messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': user},
                    {'role': 'assistant', 'content': raw}, {'role': 'user', 'content':
                    'Express your own decisions as JSON only: {"oss4sg":{"status":"yes or no"},'
                    '"goals":[{"goal":1,"status":"yes or no"}, ... all integers through 17]}. '
                    'Use exactly yes or no for each status. Explanations are optional. Do not omit a goal.'}]
                continue
            atomic_json(directory/'vote.json', vote)
            receipt = {'reviewer': number, 'valid': True, 'calls': call_number,
                       'gateway_request_id': response.get('gateway_request_id')}
            atomic_json(directory/'result.json', receipt)
            journal.write('vote-result', receipt)
            return vote, receipt

    # Per-reviewer models, journals and message lists are independent. The
    # gateway enforces the shared global/account request cap across projects.
    # Collect in seed order even when reviewers finish in a different order.
    with ThreadPoolExecutor(max_workers=5, thread_name_prefix='sdg-voter') as pool:
        futures = [pool.submit(reviewer, number) for number in range(1, 6)]
        settled = [future.result() for future in futures]
    votes = [vote for vote, receipt in settled if receipt['valid']]
    receipts = [receipt for vote, receipt in settled]
    result = {'valid_reviewers': len(votes), 'failed_reviewers': 5-len(votes),
              'reviewers': receipts, 'decision': aggregate(votes, required),
              'profile': {'model': 'gpt-oss-120b', 'reasoning': 'medium', 'temperature': .7,
                          'seeds': [101, 102, 103, 104, 105], 'max_output_tokens': 8192},
              'blind_to_other_votes': True, 'prior_answers_supplied': True, 'automatic_retries': True,
              'evidence_checks_performed': False,
              'execution': {'mode': 'concurrent', 'max_workers': 5,
                            'result_order': 'reviewer_seed_ascending'}}
    result['optional_target_notes_unreadable'] = [
        {'reviewer': receipt['reviewer'], 'raw_targets': vote.get('targets')}
        for receipt, vote in zip([r for r in receipts if r['valid']], votes)
        if not isinstance(vote.get('targets', []), list) or len(target_notes(vote)) != len(vote.get('targets', []))]
    atomic_json(output/'result.json', result)
    final_path = output.parent/('final-result.json' if len(votes) == 5 else 'partial-voting-result.json')
    atomic_json(final_path, {
        'schema_version': 'voted-2.0-free-inspection', 'assessment_kind': 'provisional_voted_repository_assessment',
        'certification': 'not_a_formal_certification', 'repository': repository,
        'decision': result['decision'], 'investigator_assessment': second,
        'investigator_raw_answer': second_text, 'initial_raw_answer': draft_text,
        'review_readiness': None, 'evidence_checks_performed': False,
        'voter_evidence': pack, 'voter_arguments': votes, 'voting_profile': result['profile'],
        'valid_reviewers': len(votes), 'failed_reviewers': 5-len(votes),
        'provenance': {'final_form_author': 'Deterministic aggregation of model-authored votes; not a new model answer.',
            'draft': str(draft_path), 'reviewed_answer': str(second_path),
            'voting_receipts': str(output/'result.json'),
            'raw_voter_answers': [str(output/f'reviewer-{n}'/'answer-raw.txt') for n in range(1, 6)]},
        'human_validation': 'not_performed', 'requires_human_review': True})
    return result
