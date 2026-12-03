#!/usr/bin/env python3
"""job-mate: offline workspace protocol, Python standard library only."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

VERSION = '3.0.0'
SCHEMA = 2
PLATFORMS = ('boss', 'zhaopin', '51job', 'liepin')
ACTIONS = {'greet', 'reply', 'nudge', 'resume'}
OUTBOUND = ACTIONS | {'outbound'}
MESSAGES = OUTBOUND | {'inbound'}
RESULTS = {'sent', 'failed_no_send', 'uncertain'}
OBSERVATIONS = {'interview_invited', 'interview_decided', 'rejected', 'job_closed', 'declined', 'silent', 'replied', 'info'}
TERMINAL = {'rejected', 'job_closed', 'declined'}
MAX_RESUME = 5 * 1024 * 1024
BROWSE_INTERVAL_SECONDS = 1.5
OUTBOUND_INTERVAL_SECONDS = 60
VISIT_HISTORY_SECONDS = 86400
SEARCH_VISIT_KINDS = ('list', 'detail')
SCREEN_RESULTS = ('related', 'pending', 'qualified', 'excluded')
DEFAULT_ACTIVITY = {'在线', '刚刚活跃', '今日活跃', '本周活跃'}
STOP_REASONS = {'candidates_sufficient', 'candidates_exhausted', 'pace', 'platform', 'user_limit', 'interrupted'}


class Problem(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, code, message):
    if not condition:
        raise Problem(code, message)


def text(value, label, required=True, limit=100000):
    require(isinstance(value, str) and len(value) <= limit and (not required or value.strip()), 'INVALID_INPUT', label + '需要有效文字')
    return value.strip()


def strings(value, label, required=False):
    require(isinstance(value, list) and len(value) <= 100, 'INVALID_INPUT', label + '需要列表')
    result = [text(x, label, limit=1000) for x in value]
    require(not required or result, 'INVALID_INPUT', label + '不能为空')
    return list(dict.fromkeys(result))


def integer(value, low, high, label):
    require(type(value) is int and low <= value <= high, 'INVALID_INPUT', label + '超出范围')
    return value


def boolean(value, label):
    require(type(value) is bool, 'INVALID_INPUT', label + '需要 true/false')
    return value


def now():
    return time.time()


def stamp(ts=None):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now() if ts is None else ts))


def uid(prefix):
    return prefix + '-' + uuid.uuid4().hex


def fresh():
    return {'schemaVersion': SCHEMA, 'version': VERSION, 'revision': 0, 'profile': None,
            'resume': None, 'account': None, 'paused': False, 'run': None,
            'events': [], 'attempts': [], 'decisions': [], 'createdAt': stamp()}


def profile(value):
    require(isinstance(value, dict), 'INVALID_PROFILE', '资料必须是对象')
    allowed_fields = ('candidateFacts', 'targetRoles', 'locations', 'salary', 'requirements', 'exclusions', 'authorization', 'confirmation')
    require(set(value) <= set(allowed_fields), 'INVALID_PROFILE', '资料含未知字段，仅支持: ' + ', '.join(allowed_fields))
    p = {k: strings(value.get(k, []), k) for k in ('targetRoles', 'locations', 'requirements', 'exclusions')}
    p['candidateFacts'] = text(value.get('candidateFacts', ''), '有来源的个人事实', required=False)
    p['confirmation'] = text(value.get('confirmation', ''), '用户偏好来源', required=False, limit=10000)
    s = value.get('salary')
    if s is not None:
        require(isinstance(s, dict) and set(s) == {'min', 'max', 'currency', 'period', 'basis'}, 'INVALID_PROFILE', '薪资需要 min/max/currency/period/basis，或 null 表示不设门槛')
        require(all(type(s[k]) in (int, float) and 0 <= s[k] <= 100000000 for k in ('min', 'max')) and s['max'] >= s['min'], 'INVALID_PROFILE', '薪资区间无效')
        require(s['currency'] in ('CNY', 'HKD', 'USD') and s['period'] in ('month', 'year') and s['basis'] in ('gross', 'net', 'unspecified'),
                'INVALID_PROFILE', '薪资口径无效（currency: CNY/HKD/USD, period: month/year, basis: gross/net/unspecified）')
    p['salary'] = s
    auth = value.get('authorization', [])
    p['authorization'] = strings(auth, '长期发送授权')
    require(set(auth) <= ACTIONS, 'INVALID_PROFILE', '发送授权类型无效，可选: ' + ', '.join(sorted(ACTIONS)))
    return p


def workspace_platform(state):
    if 'platform' in state:
        return state['platform']
    if state['account'] is not None or state.get('accessRestriction'):
        return 'boss'
    return None


def check_workspace_platform(state, platform):
    require(platform in PLATFORMS, 'INVALID_PLATFORM', '支持的平台为 ' + '、'.join(PLATFORMS))
    require(workspace_platform(state) in (None, platform), 'PLATFORM_MISMATCH',
            '平台与工作区不同，请使用该平台的工作区')


def identity(value, run):
    require(isinstance(value, dict), 'INVALID_TARGET', '需要页面目标')
    require(value.get('account') == run['account'], 'ACCOUNT_MISMATCH', '页面账号与本轮账号不符')
    platform = value.get('platform', 'boss')
    require(platform == run.get('platform', 'boss'), 'INVALID_TARGET', '页面平台与本轮平台不符')
    return {k: text(value.get(k), k, limit=1000) for k in ('account', 'company', 'title', 'threadKey')} | {'platform': platform}


def scoped_target(run, req):
    target = identity(req.get('target'), run)
    require(not run['targets'] or target['threadKey'] in run['targets'], 'OUT_OF_SCOPE', '目标不在本轮范围')
    return target


def contacted(state, entry):
    if entry['kind'] == 'inbound':
        return True
    if entry['kind'] not in OUTBOUND:
        return False
    attempt = next((a for a in state['attempts'] if a['id'] == entry.get('attemptId')), None)
    status = attempt['status'] if attempt else entry.get('status')
    return status != 'failed_no_send'


def same(a, b):
    return all(a.get(k) == b.get(k) for k in ('platform', 'account', 'threadKey'))


def event(state, kind, target, **fields):
    row = {'id': uid('event'), 'at': stamp(), 'ts': now(), 'kind': kind, **target, **fields}
    state['events'].append(row)
    return row


def event_order(row):
    return row.get('ts', 0), row.get('order', 0)


def import_history(state, run, req, target):
    require(run['skill'] == 'followup', 'INVALID_EVENT', '请在 followup 任务中导入历史消息')
    evidence = text(req.get('evidence'), '历史消息的页面核对依据')
    messages = req.get('messages')
    require(isinstance(messages, list) and messages, 'INVALID_INPUT', '需要非空的历史消息列表')
    history = [e for e in state['events'] if same(e, target) and e['kind'] in MESSAGES]
    by_id = {e['id']: e for e in history}
    by_key = {e['messageKey']: e for e in history if e.get('messageKey')}
    occupied_orders = {event_order(e) for e in history if e.get('importedAt')}
    imported = updated = unchanged = 0
    checked_at = now()

    for message in messages:
        require(isinstance(message, dict), 'INVALID_INPUT', '历史消息需要对象')
        kind = text(message.get('kind'), '历史消息类型', limit=20)
        require(kind in MESSAGES, 'INVALID_EVENT', '历史消息类型无效')
        key = text(message.get('messageKey'), '页面原始消息标识', limit=2000)
        content = text(message.get('text'), '历史消息内容')
        at = text(message.get('at'), '历史消息时间', limit=50)
        try:
            original = datetime.fromisoformat(at[:-1] + '+00:00' if at.endswith('Z') else at)
            require(original.tzinfo is not None, 'INVALID_MESSAGE_TIME', '历史消息时间需要明确时区')
            original = original.astimezone(timezone.utc)
            ts = original.timestamp()
        except (ValueError, OverflowError):
            raise Problem('INVALID_MESSAGE_TIME', '历史消息时间需要有效的 ISO 8601 日期、时间和时区') from None
        require(0 < ts <= checked_at, 'INVALID_MESSAGE_TIME', '历史消息时间无效或晚于当前时间')
        order = integer(message.get('order', 0), 0, 1000000, '同一时间的页面消息顺序')

        previous = by_key.get(key)
        if 'eventId' in message:
            matched = by_id.get(text(message['eventId'], '已有事件 ID', limit=1000))
            require(matched and (previous is None or matched is previous)
                    and matched.get('messageKey', key) == key, 'HISTORY_CONFLICT', '已有事件与页面消息标识不匹配')
            previous = matched
        if previous:
            require(previous['kind'] == kind and (kind == 'inbound' or previous.get('status') == 'sent'),
                    'HISTORY_CONFLICT', '已有事件与历史消息的类型或送达状态冲突')
            if previous.get('importedAt'):
                require(event_order(previous) == (ts, order) and previous['text'] == message['text'],
                        'HISTORY_CONFLICT', '同一页面消息的时间、顺序或内容冲突')
                unchanged += 1
                continue
            if kind in OUTBOUND and kind != 'resume':
                require(previous.get('text', '').strip() == content, 'HISTORY_CONFLICT', '已发送事件与历史消息的原文不符')
        require((ts, order) not in occupied_orders, 'HISTORY_CONFLICT', '同一时间的消息需要不同的页面顺序')
        fields = {'messageKey': key, 'text': message['text'], 'at': original.isoformat().replace('+00:00', 'Z'),
                  'ts': ts, 'order': order, 'importedAt': stamp(checked_at), 'historyEvidence': evidence}
        if kind in OUTBOUND:
            fields['status'] = 'sent'
        if previous:
            previous.update(fields)
            row = previous
            updated += 1
        else:
            row = event(state, kind, target, runId=run['id'], **fields)
            imported += 1
        by_key[key] = row
        occupied_orders.add((ts, order))
    return {'imported': imported, 'updated': updated, 'unchanged': unchanged}


def check_nudge(history):
    messages = (e for e in history if e['kind'] == 'inbound' or
                (e['kind'] in OUTBOUND and e.get('status') == 'sent'))
    last = max(messages, key=event_order, default=None)
    require(last and last['kind'] in OUTBOUND, 'NOT_WAITING', '最近一条须为我方已发送消息；有来信应回复')


def decision(state, target, question, key=None, update=False):
    for d in state['decisions']:
        if key and d.get('key') == key and d['status'] == 'open':
            if update:
                d['question'] = question
            return d
    d = {'id': uid('decision'), 'at': stamp(), 'target': target, 'question': question, 'status': 'open', 'key': key}
    state['decisions'].append(d)
    return d


def active(state, req):
    run = state['run']
    require(run and req.get('runId') == run['id'], 'RUN_MISMATCH', '任务已结束或不是本轮任务')
    return run


def expected(state, req):
    require(type(req.get('revision')) is int and req['revision'] == state['revision'], 'STALE_REVISION', '资料已变化，请重读并核对，不要盲目重试')


def recent_visits(state, current):
    run = state.get('run') or {}
    return [v for v in state.get('searchVisits', [])
            if v['runId'] == run.get('id') or v['ts'] > current - VISIT_HISTORY_SECONDS]


def last_page_time(state):
    page = state.get('pageAction')
    if page:
        return max(page['ts'], page.get('finishedTs', page['ts']))
    # Earlier workspaces store reservations and outgoing attempts without page-action IDs.
    times = [v.get('finishedTs', v['ts']) for v in state.get('searchVisits', [])]
    times.extend(a.get('finishedTs', a['ts']) for a in state['attempts'] if a.get('guarded'))
    return max(times, default=None)


def page_time_label(timestamp):
    seconds, millis = divmod(math.ceil(timestamp * 1000), 1000)
    return f'{stamp(seconds)[:-1]}.{millis:03d}Z'


def page_schedule(state, current):
    last = last_page_time(state)
    pending = pending_page(state)
    return {key: page_time_label(last + interval) if last is not None and not pending and last + interval > current else None
            for key, interval in (('nextVisitAt', BROWSE_INTERVAL_SECONDS),
                                  ('nextOutboundAt', OUTBOUND_INTERVAL_SECONDS))}


def search_progress(state, run):
    run_id = run['id']
    visits = [v for v in state.get('searchVisits', []) if v['runId'] == run_id]
    screens = {e['threadKey']: e for e in state['events']
               if e['kind'] == 'screen' and e.get('runId') == run_id}
    sent = [a for a in state['attempts'] if a['runId'] == run_id and a['status'] == 'sent']
    return {
        'runId': run_id,
        'visits': {kind: {'attempted': sum(v['kind'] == kind for v in visits),
                          'loaded': sum(v['kind'] == kind and v.get('status') == 'loaded' for v in visits)}
                   for kind in SEARCH_VISIT_KINDS},
        'candidates': len(screens),
        'qualified': sum(e['result'] == 'qualified' for e in screens.values()),
        'pending': [{k: e[k] for k in ('threadKey', 'company', 'title', 'reasons')}
                    for e in screens.values() if e['result'] == 'pending'],
        'sent': sum(a['kind'] == 'greet' for a in sent),
        'resumeSent': sum(a['kind'] == 'resume' for a in sent),
        'checkpoint': state.get('searchCheckpoint'),
    }


def search_configured(state):
    p = state.get('profile')
    return bool(p and p.get('targetRoles') and p.get('locations'))


def summary(state, root, compact=False):
    rows = {}
    for e in sorted(state['events'], key=event_order):
        key = (e.get('platform'), e.get('account'), e.get('threadKey'))
        if not all(key):
            continue
        row = rows.setdefault(key, {k: e.get(k) for k in ('platform', 'account', 'threadKey', 'company', 'title')})
        row.setdefault('history', []).append(e)
        row['at'] = e.get('at')
        row['text'] = e.get('text', e.get('note', ''))
        old = row.get('status')
        if e['kind'] in OUTBOUND:
            row['status'] = 'uncertain' if e.get('status') not in ('sent', 'failed_no_send') else ('waiting' if e['status'] == 'sent' else 'failed_no_send')
        elif e['kind'] == 'screen' and old not in ('waiting', 'uncertain', 'replied', 'interview', 'closed'):
            row['status'] = e['result']
        elif e['kind'] == 'inbound':
            row['status'] = 'replied'
        elif e['kind'] == 'observe':
            if e['observed'] in TERMINAL:
                row['status'] = 'closed'
            elif e['observed'] in ('interview_invited', 'interview_decided'):
                row['status'] = 'interview'
        if old == 'closed':
            row['status'] = 'closed'
        elif old == 'interview' and row.get('status') not in ('closed', 'uncertain'):
            row['status'] = 'interview'
        row.setdefault('status', 'pending')
    # An unresolved attempt always wins over a later observation or screen.
    for a in state['attempts']:
        key = tuple(a['target'][k] for k in ('platform', 'account', 'threadKey'))
        if a['status'] in ('prepared', 'uncertain') and key in rows:
            rows[key]['status'] = 'uncertain'
    records = sorted(rows.values(), key=lambda r: r['history'][-1].get('ts', 0), reverse=True)
    statuses = SCREEN_RESULTS + ('waiting', 'replied', 'interview', 'closed', 'failed_no_send', 'uncertain')
    counts = {k: sum(r['status'] == k for r in records) for k in statuses}
    current = now()
    run = state.get('run')
    visits = recent_visits(state, current)
    result = {**state, 'workspace': str(root), 'platform': workspace_platform(state),
              'configured': search_configured(state), 'records': records,
              'accessRestriction': state.get('accessRestriction'), 'searchVisits': state.get('searchVisits', []),
              'pageAction': state.get('pageAction'), 'lastSearch': state.get('lastSearch'),
              'pagePace': page_schedule(state, current),
              'searchProgress': search_progress(state, run) if run and run['skill'] == 'apply' else None,
              'counts': {**counts, 'total': len(records), 'decisions': sum(d['status'] == 'open' for d in state['decisions'])}}
    if not compact:
        return result
    compact_records = []
    for r in records:
        item = {k: v for k, v in r.items() if k != 'history'}
        item['historyCount'] = len(r['history'])
        if r['status'] not in ('excluded', 'closed'):
            item['history'] = r['history'][-5:]
        compact_records.append(item)
    resume = state.get('resume')
    if resume:
        resume = {k: v for k, v in resume.items() if k != 'extractedText'} | {'hasExtractedText': bool(resume.get('extractedText'))}
    result.pop('events', None)
    result['compact'] = True
    result['resume'] = resume
    result['attempts'] = [a for a in state['attempts'] if a['status'] in ('prepared', 'uncertain')]
    result['decisions'] = [d for d in state['decisions'] if d['status'] != 'resolved']
    result['searchVisits'] = visits
    result['records'] = compact_records
    return result


def check_access(state):
    restriction = state.get('accessRestriction')
    if restriction:
        raise Problem('PLATFORM_RESTRICTED', restriction['notice'])
    require(not state['paused'], 'PAUSED', '已暂停，停止页面操作')


def page_window_ended(run, current):
    deadline = run.get('pageUntil')
    return deadline is not None and current >= datetime.fromisoformat(deadline).timestamp()


def check_page_window(run, current):
    require(not page_window_ended(run, current), 'PAGE_WINDOW_ENDED', '已到本人指定的页面操作截止时间')


def pending_page(state):
    page = state.get('pageAction')
    return page if page and page['status'] == 'pending' else None


def page_pace(state, run, current, interval, error):
    check_page_window(run, current)
    require(not pending_page(state), 'PAGE_IN_PROGRESS', '请先核对并登记上一次页面操作的结果')
    last = last_page_time(state)
    if last is not None and current < last + interval:
        raise Problem(error, '请先处理已有资料，下次最早操作时间 ' + page_time_label(last + interval))


def start_page(state, run, kind, current, **details):
    page = {'id': uid('page'), 'runId': run['id'], 'kind': kind, 'ts': current, 'status': 'pending', **details}
    state['pageAction'] = page
    return page


def settle_page(state, page, status, evidence):
    outcome = {'status': status, 'finishedTs': now(), 'evidence': evidence}
    page.update(outcome)
    if page['kind'] in SEARCH_VISIT_KINDS:
        visit = next(v for v in state['searchVisits'] if v.get('id') == page['id'])
        visit.update(outcome)
        if page.get('checkpoint'):
            visit['checkpoint'] = page['checkpoint']
            state['searchCheckpoint'] = page['checkpoint']


def restrict_access(state, req):
    notice = text(req.get('notice'), '平台限制原文', limit=2000)
    # Keep the hold even if the displayed time cannot be interpreted.
    raw = req.get('resumeAt')
    deadline = None
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw[:-1] + '+00:00' if raw.endswith('Z') else raw)
            if parsed.tzinfo is not None:
                deadline = parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            pass
    previous = state.get('accessRestriction') or {}
    deadlines = [at for at in (previous.get('resumeAt'), deadline) if at is not None]
    needs_confirmation = (deadline is None or req.get('verificationRequired', False) is not False
                          or previous.get('needsConfirmation', False))
    restriction = {'notice': notice, 'resumeAt': max(deadlines, key=datetime.fromisoformat, default=None),
                   'needsConfirmation': needs_confirmation}
    state['accessRestriction'] = restriction
    return restriction


def reserve_visit(state, run, req):
    check_access(state)
    kind = req.get('kind')
    require(kind in SEARCH_VISIT_KINDS + ('browse',), 'INVALID_INPUT', '访问类型需要 list、detail 或 browse')
    require(kind == 'browse' or run['skill'] == 'apply', 'OUT_OF_SCOPE', '仅搜索阶段登记列表或职位详情访问')
    current = now()
    page_pace(state, run, current, BROWSE_INTERVAL_SECONDS, 'VISIT_TOO_SOON')
    if kind == 'browse':
        return start_page(state, run, kind, current)
    details = {}
    if kind == 'detail':
        needs_target = run.get('platform', 'boss') == 'boss' or bool(run['targets'])
        if needs_target or 'target' in req:
            details['threadKey'] = scoped_target(run, req)['threadKey']
    visit = start_page(state, run, kind, current, **details)
    state['searchVisits'] = recent_visits(state, current) + [dict(visit)]
    return visit


def finish_page(state, req):
    page = pending_page(state)
    require(page and page['id'] == req.get('pageActionId') and page['runId'] == req['runId'],
            'PAGE_ACTION_MISMATCH', '找不到本阶段未核对的页面操作')
    status = req.get('status')
    allowed = {'entry': ('no_send',), 'send': ()}.get(page['kind'], ('loaded', 'failed'))
    require(status in allowed, 'INVALID_INPUT', '页面结果类型与操作不符，外发结果由 finish 登记')
    evidence = text(req.get('evidence'), '页面已稳定的依据')
    if 'checkpoint' in req:
        checkpoint = req['checkpoint']
        require(page['kind'] == 'list' and status == 'loaded' and isinstance(checkpoint, dict),
                'INVALID_INPUT', '仅已加载的列表可保存搜索断点')
        page['checkpoint'] = {k: text(checkpoint.get(k), k, limit=1000)
                              for k in ('location', 'query', 'position')}
    if status == 'no_send':
        attempt = next(a for a in state['attempts'] if a['id'] == page['attemptId'])
        attempt['guarded'] = False
    settle_page(state, page, status, evidence)
    return {**page, **page_schedule(state, page['finishedTs'])}


def finish_run(state, run, req, recovering=False):
    restricted = state.get('accessRestriction')
    page = pending_page(state)
    if page:
        require(recovering or restricted, 'PAGE_IN_PROGRESS', '先核对页面操作，或确认执行器已停止后恢复任务')
        evidence = restricted['notice'] if restricted else req['evidence']
        settle_page(state, page, 'interrupted', evidence)
    for attempt in state['attempts']:
        if attempt['runId'] == run['id'] and attempt['status'] == 'prepared':
            attempt['status'] = 'uncertain'
            target = attempt['target']
            event(state, attempt['kind'], target, status='uncertain', text=attempt['text'], attemptId=attempt['id'])
            decision(state, target, '结果不明时不能重发，请核对该会话是否实际送达。', attempt['id'])
    result = {'recovered': True} if recovering else {'ended': True}
    if run['skill'] == 'apply':
        reason = req.get('stopReason')
        require(reason is None or (isinstance(reason, str) and reason in STOP_REASONS), 'INVALID_INPUT', '搜索停止原因无效')
        if restricted:
            reason = 'platform'
        elif recovering:
            reason = 'interrupted'
        elif reason is None and page_window_ended(run, now()):
            reason = 'user_limit'
        progress = search_progress(state, run)
        progress['stopReason'] = reason
        progress['stopDetail'] = (restricted['notice'] if restricted else
                                  text(req.get('stopDetail', ''), '停止详情', required=False, limit=2000))
        state['lastSearch'] = progress
        result['searchProgress'] = progress
    state['run'] = None
    return result


def check_apply_target(state, run, kind, history):
    screens = [e for e in history if e['kind'] == 'screen' and e.get('runId') == run['id']]
    require(screens and screens[-1]['result'] == 'qualified', 'SCREEN_REQUIRED', '本轮需先确认职位合格并记录依据')
    if kind == 'greet':
        facts = screens[-1].get('facts', {})
        activity, basis = facts.get('activity'), facts.get('activityBasis')
        has_basis = isinstance(basis, str) and bool(basis.strip())
        require(facts.get('source') in ('list', 'detail') and isinstance(activity, str) and activity.strip()
                and (activity.strip() in DEFAULT_ACTIVITY or has_basis),
                'ACTIVITY_REQUIRED', '请记录页面活跃标签和适用的判断依据')
        require(not any(contacted(state, e) for e in history), 'ALREADY_CONTACTED', '该岗位会话已有联系记录，请继续既有会话')


def guard(state, run, attempt=None):
    check_access(state)
    require(not run['noSend'], 'NO_SEND', '本轮只看，不允许外发')
    unresolved = [a for a in state['attempts'] if a['status'] in ('prepared', 'uncertain') and (attempt is None or a['id'] != attempt['id'])]
    require(not unresolved, 'UNRESOLVED_SEND', '存在未核对的外发，先核对页面结果')
    if attempt:
        require(attempt['status'] == 'prepared' and attempt['runId'] == run['id'], 'ATTEMPT_CLOSED', '本次尝试已结束，不能再次发送')
        require(now() - attempt['ts'] <= 600, 'ATTEMPT_EXPIRED', '准备已超过十分钟，停止并核对是否发送')
        require(attempt['kind'] in run['actions'], 'NOT_AUTHORIZED', '本轮未授权此动作')
        if attempt['decisionId']:
            d = next(d for d in state['decisions'] if d['id'] == attempt['decisionId'])
            require(d['status'] == 'answered' and d.get('approvedText') == attempt['text'] and d.get('revision') == attempt.get('decisionRevision'), 'DECISION_CHANGED', '决定已改变')
    return {'allowed': True}


def stage(state, req, root):
    require(not state['run'], 'RUN_ACTIVE', '任务运行中，先收尾再更新简历')
    source = Path(text(req.get('source'), '用户提供的简历路径')).expanduser().resolve()
    require(source.is_file() and source.stat().st_size <= MAX_RESUME, 'INVALID_RESUME', '简历不存在或超过 5 MB')
    suffix = source.suffix.lower()
    require(suffix in ('.pdf', '.docx', '.html', '.htm', '.txt', '.md', '.rtf'), 'INVALID_RESUME', '请提供 PDF、DOCX、HTML、TXT、Markdown 或 RTF')
    data = source.read_bytes()
    require(0 < len(data) <= MAX_RESUME, 'INVALID_RESUME', '简历为空或过大')
    digest = hashlib.sha256(data).hexdigest()
    dest = root / 'resumes' / (digest + suffix)
    require(not dest.parent.is_symlink() and not dest.is_symlink(), 'UNSAFE_PATH', '简历目录包含符号链接')
    dest.parent.mkdir(mode=0o700, exist_ok=True)
    if dest.exists():
        require(hashlib.sha256(dest.read_bytes()).hexdigest() == digest, 'RESUME_CHANGED', '已存简历损坏')
    else:
        with dest.open('xb') as out:
            out.write(data)
        os.chmod(dest, 0o600)
    resume = {'name': source.name, 'path': str(dest), 'sha256': digest, 'at': stamp(),
              'extractedText': text(req.get('extractedText', ''), '提取文本', required=False)}
    state['resume'] = resume
    # Keep current facts and authorization until configure reviews the resume.
    state['resumeNeedsReview'] = True
    return resume


def dispatch(state, req, root):
    op = req['op']
    if op == 'stage_resume':
        return stage(state, req, root)
    if op == 'configure':
        expected(state, req)
        require(not state['run'], 'RUN_ACTIVE', '先结束当前任务，再修改资料')
        state['profile'] = profile(req.get('profile'))
        state['resumeNeedsReview'] = False
        return {'configured': True}
    if op == 'begin':
        expected(state, req)
        platform = req.get('platform', 'boss')
        check_workspace_platform(state, platform)
        check_access(state)
        require(req.get('skill') == 'followup' or (search_configured(state) and not state.get('resumeNeedsReview')), 'ONBOARDING_REQUIRED', '搜索前保存目标职位与城市；新简历需要先更新事实')
        require(not state['run'], 'RUN_ACTIVE', '已有任务未收尾；不自动接管')
        skill = req.get('skill')
        require(skill in ('apply', 'followup'), 'INVALID_INPUT', 'skill 必须是 apply/followup')
        account = text(req.get('account'), '页面账号', limit=1000)
        text(req.get('accountEvidence'), '页面账号核对依据', limit=2000)
        require(state['account'] in (None, account), 'ACCOUNT_MISMATCH', '账号与工作区不同，请使用另一个工作区')
        actions = strings(req.get('actions', []), '本轮发送范围')
        allowed_actions = {'greet', 'resume'} if skill == 'apply' else ACTIONS - {'greet'}
        no_send = boolean(req.get('noSend', False), 'noSend')
        if platform == '51job':
            require(skill == 'apply' or no_send, 'OUT_OF_SCOPE', '前程无忧的跟进阶段只读核对投递进度')
            allowed_actions = {'resume'} if skill == 'apply' else set()
        require(set(actions) <= allowed_actions, 'INVALID_INPUT', '动作超出本轮平台和阶段')
        reason = text(req.get('authorizationEvidence', ''), '本人授权依据', required=False, limit=10000)
        if 'resume' in actions and not no_send:
            require(reason or 'resume' in (state['profile'] or {}).get('authorization', []), 'NOT_AUTHORIZED', '发送简历需本人许可')
        if skill == 'apply' and not no_send and 'resume' in actions:
            require(reason, 'NOT_AUTHORIZED', '主动投递需要本人本轮明确授权')
        maximum = req.get('maxActions')
        if maximum is not None:
            require(type(maximum) is int and maximum >= 0, 'INVALID_INPUT', '发送上限需要非负整数')
        targets = strings(req.get('targets', []), '指定会话范围')
        run = {'id': uid('run'), 'skill': skill, 'platform': platform, 'account': account, 'startedTs': now(), 'at': stamp(),
               'actions': [] if no_send else actions, 'noSend': no_send, 'maxActions': maximum,
               'targets': targets, 'authorizationEvidence': reason, 'accountEvidence': req['accountEvidence']}
        if 'pageUntil' in req:
            raw = text(req['pageUntil'], '页面操作截止时间', limit=100)
            try:
                deadline = datetime.fromisoformat(raw[:-1] + '+00:00' if raw.endswith('Z') else raw)
                require(deadline.tzinfo is not None, 'INVALID_INPUT', '页面操作截止时间需要时区')
                run['pageUntil'] = deadline.astimezone(timezone.utc).isoformat()
            except (ValueError, OverflowError):
                raise Problem('INVALID_INPUT', '页面操作截止时间需要带时区的 ISO 8601')
            check_page_window(run, now())
        state.update(platform=platform, account=account)
        state['run'] = run
        return run
    if op == 'pause':
        state['paused'] = boolean(req.get('paused'), 'paused')
        return {'paused': state['paused']}
    if op == 'restrict_access':
        platform = req.get('platform', workspace_platform(state) or 'boss')
        check_workspace_platform(state, platform)
        restriction = restrict_access(state, req)
        state['platform'] = platform
        return restriction
    if op == 'resume_access':
        expected(state, req)
        require(not state['run'], 'RUN_ACTIVE', '请先收尾受限时的任务')
        restriction = state.get('accessRestriction')
        require(restriction, 'NOT_RESTRICTED', '没有已登记的平台限制')
        deadline = restriction['resumeAt']
        require(deadline is None or now() >= datetime.fromisoformat(deadline).timestamp(),
                'PLATFORM_RESTRICTED', '尚未到平台提示的最早恢复时间')
        label = '本人确认已恢复访问的依据' if restriction['needsConfirmation'] else '本人本次要求继续的依据'
        text(req.get('recoveryEvidence'), label, limit=2000)
        state['accessRestriction'] = None
        return {'resumed': True}
    if op == 'recover_run':
        text(req.get('evidence'), '已确认执行器停止的依据', limit=10000)
        return finish_run(state, active(state, req), req, recovering=True)
    if op == 'answer':
        expected(state, req)
        d = next((d for d in state['decisions'] if d['id'] == req.get('decisionId')), None)
        require(d and d['status'] in ('open', 'answered'), 'DECISION_CLOSED', '事项不存在或已经发送/处理')
        if d['status'] == 'answered':
            d.setdefault('previousAnswers', []).append({k: d.get(k) for k in ('answer', 'approvedText', 'revision')})
        d['revision'] = d.get('revision', 0) + 1
        d['answer'] = text(req.get('answer'), '本人回答')
        d['approvedText'] = text(req.get('approvedText', ''), '批准的外发原文', required=False)
        d['status'] = 'answered'
        return d
    if op == 'reconcile':
        require(not state['run'], 'RUN_ACTIVE', '先结束当前任务，再核对发送结果')
        a = next((a for a in state['attempts'] if a['id'] == req.get('attemptId')), None)
        require(a and a['status'] in ('uncertain', 'prepared'), 'ATTEMPT_CLOSED', '没有待核对的尝试')
        status = req.get('status')
        require(status in ('sent', 'failed_no_send'), 'INVALID_INPUT', '只有明确送达或明确未发才能解除不明状态')
        evidence = text(req.get('evidence'), '页面核对证据')
        a.update(status=status, evidence=evidence, resolvedAt=stamp())
        actual = text(req.get('actualText', a.get('actualText', a['text'])), '实际发送文字')
        require(a['kind'] != 'resume' or actual == a['text'], 'RESUME_MISMATCH', '简历内容不能替换')
        a['actualText'] = actual
        event(state, a['kind'], a['target'], status=status, text=actual, plannedText=a['text'], evidence=evidence, attemptId=a['id'])
        last_search = state.get('lastSearch')
        if status == 'sent' and last_search and a['runId'] == last_search['runId']:
            key = {'greet': 'sent', 'resume': 'resumeSent'}.get(a['kind'])
            if key:
                last_search[key] = last_search.get(key, 0) + 1
        if status == 'sent' and a['decisionId']:
            next(d for d in state['decisions'] if d['id'] == a['decisionId'])['status'] = 'resolved'
        for d in state['decisions']:
            if d.get('key') == a['id']:
                d['status'] = 'resolved'
        return a
    run = active(state, req)
    if op == 'reserve_visit':
        return reserve_visit(state, run, req)
    if op == 'finish_page':
        return finish_page(state, req)
    if op == 'end':
        return finish_run(state, run, req)
    if op in ('record', 'import_history'):
        target = scoped_target(run, req)
        if op == 'import_history':
            return import_history(state, run, req, target)
        kind = req.get('kind')
        require(kind in ('screen', 'inbound', 'observe'), 'INVALID_EVENT', '外发必须经过 prepare/guard/finish')
        fields = {'text': text(req.get('text', ''), '内容摘要', required=False), 'note': text(req.get('note', ''), '备注', required=False), 'runId': run['id']}
        if kind == 'inbound':
            key = text(req.get('messageKey'), '页面原始消息标识（可见 ID 或时间与原文的稳定组合）', limit=2000)
            previous = next((e for e in state['events'] if e['kind'] in MESSAGES and same(e, target) and e.get('messageKey') == key), None)
            if previous:
                require(previous['kind'] == 'inbound', 'HISTORY_CONFLICT', '页面消息标识已用于外发记录')
                return previous
            fields['messageKey'] = key
        if kind == 'screen':
            require(req.get('result') in SCREEN_RESULTS, 'INVALID_EVENT', '筛选结论无效，可选: ' + ', '.join(SCREEN_RESULTS))
            fields.update(result=req['result'], reasons=strings(req.get('reasons'), '筛选依据', True), facts=req.get('facts', {}))
            require(isinstance(fields['facts'], dict), 'INVALID_EVENT', '职位事实需要对象')
        if kind == 'observe':
            require(req.get('observed') in OBSERVATIONS, 'INVALID_EVENT', '观察类型无效，可选: ' + ', '.join(sorted(OBSERVATIONS)))
            fields['observed'] = req['observed']
        result = event(state, kind, target, **fields)
        if kind == 'observe' and req['observed'] == 'interview_invited':
            decision(state, target, fields['note'] or '收到面试邀约，请本人决定时间及回复。', 'interview:' + target['threadKey'])
        return result
    if op == 'decide':
        target = scoped_target(run, req)
        return decision(state, target, text(req.get('question'), '待决定问题'), req.get('key'), update=True)
    if op == 'prepare':
        guard(state, run)
        check_page_window(run, now())
        target = scoped_target(run, req)
        kind = req.get('kind')
        require(kind in run['actions'], 'NOT_AUTHORIZED', '本轮未授权此动作')
        content = text(req.get('text'), '最终外发内容')
        attempts = state['attempts']
        sent = [a for a in attempts if a['runId'] == run['id'] and a['status'] == 'sent']
        if run['maxActions'] is not None:
            require(len(sent) < run['maxActions'], 'RUN_LIMIT', '已达到用户指定的发送上限')
        if kind == 'greet':
            require(sum(a['kind'] == 'greet' for a in sent) < 20, 'RUN_LIMIT', '本轮已发出 20 条新招呼')
        history = [e for e in state['events'] if same(e, target)]
        require(not any(e['kind'] == 'observe' and e.get('observed') in TERMINAL for e in history), 'THREAD_CLOSED', '会话已结束或被拒绝')
        if kind == 'greet' and 'maxChars' in req:
            max_chars = integer(req['maxChars'], 1, 10000, '招呼字数上限')
            require(len(content) <= max_chars, 'GREETING_TOO_LONG', '招呼超过字数上限，请精简草稿或核对本人指定的上限')
        if run['skill'] == 'apply':
            check_apply_target(state, run, kind, history)
        else:
            require(any(contacted(state, e) for e in history), 'HISTORY_REQUIRED', '先读取并记录既有会话')
        if kind == 'nudge':
            check_nudge(history)
        if kind == 'resume':
            resume_source = req.get('resumeSource', 'local')
            if target['platform'] in ('51job', 'liepin'):
                require(resume_source == 'platform', 'INVALID_RESUME_SOURCE', '该平台的简历发送须使用账号内简历')
            require(resume_source == 'local' or (resume_source == 'platform' and target['platform'] != 'boss'),
                    'INVALID_RESUME_SOURCE', '请使用该平台支持的简历来源')
            if resume_source == 'local':
                require(state['resume'] and not state.get('resumeNeedsReview'), 'RESUME_REQUIRED', '需要核对当前简历')
                require(content == state['resume']['sha256'], 'RESUME_MISMATCH', '简历内容需绑定已确认原件的 SHA-256')
            requested = text(req.get('requestEvidence', ''), '对方索要简历的依据', required=False)
            if not requested or target['platform'] == '51job':
                already_sent = any(e['kind'] == 'resume' and e.get('status') == 'sent' for e in history)
                require(not already_sent, 'ALREADY_SENT', '已有简历发送记录，请核对平台进度')
                if run['skill'] == 'followup':
                    outbound_seen = replied = False
                    for message in sorted(history, key=event_order):
                        if message['kind'] in OUTBOUND - {'resume'} and message.get('status') == 'sent':
                            outbound_seen = True
                        elif message['kind'] == 'inbound' and outbound_seen:
                            replied = True
                    require(replied, 'REPLY_REQUIRED', '主动发送简历需招聘者已回复我方消息，或提供对方索要依据')
        did = req.get('decisionId')
        if req.get('commitment'):
            require(did, 'DECISION_REQUIRED', '承诺事项需要本人批准原话')
        if did:
            d = next((d for d in state['decisions'] if d['id'] == did), None)
            require(d and d['status'] == 'answered' and same(d['target'], target) and d.get('approvedText') == content, 'DECISION_REQUIRED', '需要本人对该目标批准的逐字原文')
        a = {'id': uid('attempt'), 'ts': now(), 'at': stamp(), 'runId': run['id'], 'target': target,
             'kind': kind, 'text': content, 'status': 'prepared', 'decisionId': did, 'decisionRevision': d.get('revision') if did else None, 'guarded': False}
        if kind == 'greet' and 'maxChars' in req:
            a['maxChars'] = max_chars
        if kind == 'resume':
            if resume_source == 'platform':
                a['resumeSource'] = resume_source
            if requested:
                a['requestEvidence'] = requested
        attempts.append(a)
        return a
    if op in ('guard', 'finish'):
        a = next((a for a in state['attempts'] if a['id'] == req.get('attemptId')), None)
        require(a and a['runId'] == run['id'], 'ATTEMPT_MISMATCH', '外发尝试不属于本轮')
        if op == 'guard':
            require(identity(req.get('target'), run) == a['target'], 'TARGET_CHANGED', '当前页面目标改变')
            require(req.get('text') == a['text'], 'CONTENT_CHANGED', '最终内容改变，不能发送')
            if a['kind'] == 'resume':
                require(req.get('resumeSource', 'local') == a.get('resumeSource', 'local'),
                        'RESUME_MISMATCH', '当前简历来源与准备时不同')
            result = guard(state, run, a)
            history = [e for e in state['events'] if same(e, a['target'])]
            require(not any(e['kind'] == 'observe' and e.get('observed') in TERMINAL for e in history),
                    'THREAD_CLOSED', '会话已结束或被拒绝')
            if run['skill'] == 'apply':
                check_apply_target(state, run, a['kind'], history)
            if a['kind'] == 'nudge':
                check_nudge(history)
            entry = boolean(req.get('entry', False), 'entry')
            require(not entry or a['kind'] == 'greet' or a.get('resumeSource') == 'platform',
                    'OUT_OF_SCOPE', '只能为首次沟通或账号内简历登记可能直接外发的入口')
            current = now()
            page_pace(state, run, current, OUTBOUND_INTERVAL_SECONDS, 'OUTBOUND_TOO_SOON')
            page = start_page(state, run, 'entry' if entry else 'send', current, attemptId=a['id'])
            a['guarded'] = True
            return {**result, 'id': page['id']}
        require(a['status'] == 'prepared', 'ATTEMPT_CLOSED', '已记录结果，不能重复完成')
        require(req.get('status') in RESULTS, 'INVALID_INPUT', '发送结果无效')
        require(req['status'] != 'sent' or a['guarded'], 'GUARD_REQUIRED', '没有发送前核对，不能记录送达')
        evidence = text(req.get('evidence'), '页面结果依据')
        actual = text(req.get('actualText', a['text']), '实际发送文字')
        require(a['kind'] != 'resume' or actual == a['text'], 'RESUME_MISMATCH', '简历内容不能替换')
        page = pending_page(state)
        if page and page.get('attemptId') == a['id']:
            settle_page(state, page, req['status'], evidence)
        a.update(status=req['status'], evidence=evidence, actualText=actual, finishedTs=now())
        event(state, a['kind'], a['target'], status=a['status'], text=actual, plannedText=a['text'], evidence=evidence, attemptId=a['id'])
        if a['status'] == 'uncertain':
            decision(state, a['target'], '发送结果不明，请核对真实会话；不能重发。', a['id'])
        elif a['status'] == 'sent' and a['decisionId']:
            next(d for d in state['decisions'] if d['id'] == a['decisionId'])['status'] = 'resolved'
        return a
    raise Problem('UNKNOWN_OP', '未知操作')


READ_OPS = {'snapshot', 'check_access'}
OPS = READ_OPS | {'stage_resume', 'configure', 'begin', 'pause', 'restrict_access', 'resume_access',
       'recover_run', 'answer', 'reconcile', 'end', 'reserve_visit', 'finish_page', 'record', 'import_history',
       'decide', 'prepare', 'guard', 'finish'}


def read_workspace(state, req, root):
    if req['op'] == 'snapshot':
        return summary(state, root, compact=boolean(req.get('compact', False), 'compact'))
    check_access(state)
    if state['run']:
        check_page_window(state['run'], now())
    return {'result': {'allowed': True}, 'revision': state['revision']}


def execute(root, req):
    require(isinstance(req, dict) and req.get('op') in OPS, 'UNKNOWN_OP', '需要合法 op')
    root = Path(root).expanduser().absolute()
    require(root != Path(root.anchor) and root.resolve() != Path.home().resolve(), 'UNSAFE_PATH', '不能在系统根目录或用户主目录根部创建工作区')
    dbfile = root / 'job-mate.sqlite3'
    require(not root.is_symlink() and not dbfile.is_symlink(), 'UNSAFE_PATH', '工作区或数据库不能是符号链接')
    read_only = req['op'] in READ_OPS
    can_initialize = req['op'] in ('stage_resume', 'configure', 'restrict_access') or (req['op'] == 'begin' and req.get('skill') == 'followup')
    if not dbfile.exists():
        if read_only:
            return read_workspace(fresh(), req, root)
        require(can_initialize, 'ONBOARDING_REQUIRED', '搜索前先保存目标职位与城市')
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    connection = sqlite3.connect(str(dbfile), timeout=5, isolation_level=None)
    try:
        connection.execute('PRAGMA busy_timeout=5000')
        connection.execute('BEGIN' if read_only else 'BEGIN IMMEDIATE')
        exists = connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='workspace'").fetchone()
        if not exists:
            require(can_initialize, 'INVALID_WORKSPACE', '工作区结构不完整，请保留文件并恢复')
            connection.execute('CREATE TABLE workspace (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)')
            state = fresh()
            connection.execute('INSERT INTO workspace VALUES (1, ?)', (json.dumps(state),))
        else:
            row = connection.execute('SELECT data FROM workspace WHERE id=1').fetchone()
            require(row, 'INVALID_WORKSPACE', '缺少工作区数据')
            state = json.loads(row[0])
        require(state.get('schemaVersion') == SCHEMA, 'VERSION_MISMATCH', '工作区格式不符；请检查路径，原文件保持不变')
        if read_only:
            result = read_workspace(state, req, root)
        else:
            result = dispatch(state, req, root)
            if req['op'] != 'import_history' or result['imported'] or result['updated']:
                state['revision'] += 1
                state['updatedAt'] = stamp()
                connection.execute('UPDATE workspace SET data=? WHERE id=1', (json.dumps(state, ensure_ascii=False, allow_nan=False),))
            result = {'result': result, 'revision': state['revision']}
        connection.commit()
        if not read_only:
            os.chmod(dbfile, 0o600)
        return result
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def resolve_workspace(workspace=None, project_dir=None):
    explicit = workspace or os.environ.get('JOB_MATE_HOME')
    if explicit:
        return Path(explicit).expanduser().absolute()
    if project_dir:
        project = Path(project_dir).expanduser()
        require(project.is_absolute() and project.is_dir(), 'INVALID_PROJECT', '项目目录必须是已存在的绝对路径')
        return project / 'job-mate'
    return Path.home() / '.job-mate'


def main():
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', help='Explicit data workspace; overrides JOB_MATE_HOME and project default')
    parser.add_argument('--project-dir', help='Chat project root (absolute path); defaults data to <project>/job-mate')
    parser.add_argument('--request', help='JSON request file; otherwise read stdin')
    args = parser.parse_args()
    try:
        raw = Path(args.request).read_text(encoding='utf-8') if args.request else sys.stdin.read(2 * 1024 * 1024 + 1)
        require(len(raw) <= 2 * 1024 * 1024, 'REQUEST_TOO_LARGE', '请求过大')
        req = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('non-finite JSON')))
        result = {'ok': True, **execute(resolve_workspace(args.workspace, args.project_dir), req)}
    except Problem as e:
        result = {'ok': False, 'error': {'code': e.code, 'message': str(e)}}
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
        result = {'ok': False, 'error': {'code': 'WORKSPACE_ERROR', 'message': '无法读取或修改工作区，请保留原文件并检查权限、格式与版本（' + type(e).__name__ + '）'}}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0 if result['ok'] else 2


if __name__ == '__main__':
    sys.exit(main())
