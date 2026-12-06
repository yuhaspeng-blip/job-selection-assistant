"""Command line interface for the job selection skill."""

import argparse
from collections import Counter, deque
from contextlib import ExitStack, closing
from datetime import date, datetime, timedelta, timezone
import gzip
import json
import math
from pathlib import Path
import re
import os
import sqlite3
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
DATA_ROOT = ROOT / 'data'
sys.path.insert(0, str(ROOT))

from public_jobs import (
    Blocked, DETAIL_PATH, Gap, PublicBrowser, PublicHTTP, channel, clean_url, digest,
    parse_detail, parse_listing, scope_filters, split_combined,
)


class Lock:
    """跨平台的非阻塞文件锁，取代对外部 jobs 包的依赖。"""

    def __init__(self, path):
        self.path = Path(path)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open('a+b')
        if self.path.stat().st_size == 0:
            self.file.write(b'0')
            self.file.flush()
        self.file.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return self

    def __exit__(self, *exc):
        self.file.close()


LOCAL_TZ = timezone(timedelta(hours=8))
ANALYSABLE = {'complete', 'detail_partial', 'detail_failed', 'list_only', 'needs_review'}
MAX_STEPS = 5000


def now():
    return datetime.now(timezone.utc).isoformat()


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def date_value(value):
    try:
        if isinstance(value, (float, int)) or (isinstance(value, str) and value.isdecimal()):
            stamp = float(value)
            return datetime.fromtimestamp(stamp / (1000 if stamp > 1e11 else 1), LOCAL_TZ).date().isoformat()
        if not value:
            return None
        stamp = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
        return (stamp.astimezone(LOCAL_TZ) if stamp.tzinfo else stamp).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write_atomic(path, lines):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     delete=False, newline='\n') as file:
        temp = Path(file.name)
        try:
            for line in lines:
                file.write(line)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def publish(folder, rows, report, data_root=None):
    path = folder / 'jobs.jsonl'
    report_path = folder / 'coverage.json'
    write_atomic(path, (json.dumps(row, ensure_ascii=False) + '\n' for row in rows))
    data_root = Path(data_root) if data_root is not None else folder
    report.update(snapshot=path.name,
                  snapshot_sha256=digest(path.read_text(encoding='utf-8')),
                  coverage_report=str(report_path.relative_to(data_root)),
                  snapshot_generated_at=now())
    write_atomic(report_path, [json.dumps(report, ensure_ascii=False, indent=2) + '\n'])
    return report


def open_checkpoint(folder):
    db = sqlite3.connect(folder / 'checkpoint.sqlite3')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS jobs(key TEXT PRIMARY KEY, document TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    ''')
    return db


def load_setting(db, key, default=None):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def setting(db, key, value):
    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, json.dumps(value, ensure_ascii=False)))


def save_job(db, key, row):
    db.execute('INSERT OR REPLACE INTO jobs VALUES (?,?)', (key, json.dumps(row, ensure_ascii=False)))


def evidence_file(folder, text):
    fingerprint = digest(text)
    path = folder / 'raw' / f'{fingerprint}.gz'
    path.parent.mkdir(exist_ok=True)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            try:
                file.write(gzip.compress(text.encode(), mtime=0))
                file.close()
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
    return str(Path('raw') / f'{fingerprint}.gz'), fingerprint


def save_page(db, source, listed_url, jobs, original):
    for job in jobs:
        key = job['source_id'] or job['url']
        existing = db.execute('SELECT document FROM jobs WHERE key=?', (key,)).fetchone()
        if existing:
            row = json.loads(existing[0])
            for field, value in job.items():
                if value and not row.get(field):
                    row[field] = value
        else:
            row = dict(job, source_entry=source, source_channel=channel(source), state='list_only',
                       company=job['company'] or urlsplit(source).hostname, publish_date=date_value(job['publish_time']),
                       evidence={'listing_url': listed_url, 'listing_file': original[0], 'listing_sha256': original[1],
                                 'detail_url': None, 'detail_sha256': None})
        split_combined(row)
        save_job(db, key, row)


def page_compatible(entry, url, *, same_path=True):
    first, target = urlsplit(entry), urlsplit(url)
    if first.netloc != target.netloc or (first.scheme == 'https' and target.scheme != 'https'):
        return False
    if not scope_filters(entry) <= scope_filters(url):
        return False
    if first.fragment and first.fragment != target.fragment:
        return False
    if same_path and (urlsplit(clean_url(entry, entry=True)).path.rstrip('/')
                      != urlsplit(clean_url(url, entry=True)).path.rstrip('/')):
        return False
    return not channel(entry) or channel(entry) == channel(url)


def enumerate_pass(source, reader, db, folder, *, browser=False):
    queue = deque([source])
    seen_urls, signatures, ids, totals = set(), set(), set(), set()
    issues = []
    end = empty = strong_terminal = False
    first_url = None
    steps = 0
    blocked = False
    while queue and steps < MAX_STEPS:
        url = queue.popleft()
        if url in seen_urls:
            continue
        seen_urls.add(url)
        try:
            actual, body = reader.read(url)
            actual = clean_url(actual) if not urlsplit(actual).fragment else actual
            listing = parse_listing(actual, body)
        except Gap as exc:
            issues.append(str(exc))
            blocked = isinstance(exc, Blocked)
            if blocked:
                break
            continue
        if first_url is None:
            if (not scope_filters(source) <= scope_filters(actual)
                    or (channel(source) and channel(source) != channel(actual))
                    or (urlsplit(source).fragment and urlsplit(source).fragment != urlsplit(actual).fragment)):
                return {'ids': set(), 'totals': set(), 'steps': 1, 'eligible': False,
                        'issues': ['入口跳转后改变了原有筛选、频道或页面路由']}
            linked_api = {clean_url(candidate) for candidate in listing.alternate_json
                          if page_compatible(actual, candidate, same_path=False)}
            if not browser and not listing.jobs and len(linked_api) == 1:
                api_url = linked_api.pop()
                if api_url not in seen_urls:
                    queue.appendleft(api_url)
                    continue
            first_url = actual
            if listing.detail_page or (DETAIL_PATH.search(urlsplit(actual).path) and not listing.jobs and not listing.empty_known):
                back = [candidate for candidate in listing.back_urls
                        if candidate not in seen_urls and page_compatible(actual, candidate, same_path=False)]
                if len(set(back)) != 1:
                    raise Gap('这是岗位详情，无法唯一确定同频道列表，请提供官网岗位列表链接')
                first_url = None
                queue.append(back[0])
                continue
        elif not page_compatible(first_url, actual):
            issues.append('分页发生了跨范围跳转')
            continue

        while steps < MAX_STEPS:
            steps += 1
            page_ids = {job['source_id'] or job['url'] for job in listing.jobs}
            signature = frozenset(page_ids)
            if signature and signature in signatures:
                issues.append('重复页或分页未推进')
                break
            signatures.add(signature)
            ids.update(page_ids)
            totals.update(listing.totals)
            empty |= listing.empty_known
            end |= listing.explicit_end
            with db:
                if listing.jobs:
                    save_page(db, source, actual, listing.jobs, evidence_file(folder, body))

            if not listing.jobs and not listing.empty_known and not listing.explicit_end and len(seen_urls) > 1:
                issues.append('分页返回无可识别的列表，无法确认边界')
            for href in listing.next_urls:
                try:
                    target = clean_url(href)
                except (Gap, ValueError):
                    issues.append('发现不可用的分页链接')
                    continue
                if not page_compatible(first_url, target):
                    issues.append('分页链接跳出了原入口范围')
                elif target in seen_urls and href in listing.forward_urls:
                    issues.append('下一页链接循环')
                elif target not in seen_urls:
                    queue.append(target)
            if listing.unknown_paging and not listing.next_urls and not listing.dynamic:
                issues.append('来源显示仍有下一页，但未提供可用的分页链接')
            if listing.next_urls or listing.explicit_end or (totals == {len(ids)} and not listing.dynamic):
                strong_terminal |= listing.explicit_end and not listing.next_urls and not listing.dynamic
                break
            if not browser:
                if listing.dynamic:
                    issues.append('页面需要浏览器操作继续加载')
                break
            previous_dynamic = listing.dynamic
            try:
                next_url, next_body = reader.advance()
                if not page_compatible(first_url, next_url):
                    raise Gap('动态分页离开了原入口范围')
                next_list = parse_listing(next_url, next_body)
            except Gap as exc:
                issues.append(str(exc))
                blocked = isinstance(exc, Blocked)
                if blocked:
                    queue.clear()
                break
            next_ids = {job['source_id'] or job['url'] for job in next_list.jobs}
            if next_ids == page_ids and not next_list.next_urls and not next_list.explicit_end:
                if previous_dynamic:
                    issues.append('动态控件操作后岗位列表未推进')
                break
            if next_ids == page_ids and next_list.explicit_end:
                end = strong_terminal = True
                break
            if previous_dynamic and not next_list.dynamic and not next_list.next_urls:
                end = strong_terminal = True
            actual, body, listing = next_url, next_body, next_list
    if steps >= MAX_STEPS:
        issues.append(f'达到单轮 {MAX_STEPS} 步上限')
    if len(totals) > 1 or (totals and totals != {len(ids)}):
        issues.append('站点报告数变化或与唯一岗位数不符，存在截断或漏采风险')
    if not ids and not empty:
        issues.append('未发现可识别的岗位列表')
    has_boundary = totals == {len(ids)} or strong_terminal or end or empty
    if not has_boundary:
        issues.append('缺少可信的总数或明确的分页终点')
    return {'ids': ids, 'totals': totals, 'steps': steps, 'eligible': not issues, 'blocked': blocked,
            'issues': sorted(set(issues)), 'resolved_list_url': first_url}


def verify_listing(source, reader, db, folder, *, browser=False):
    first = enumerate_pass(source, reader, db, folder, browser=browser)
    if not first['eligible']:
        return first
    second = enumerate_pass(source, reader, db, folder, browser=browser)
    second['steps'] += first['steps']
    second['totals'] |= first['totals']
    if first['ids'] != second['ids'] or len(second['totals']) > 1:
        second['eligible'] = False
        second['issues'].append('两轮独立枚举的岗位 ID 集合或站点总数不一致')
    return second


def hydrate_details(db, keys, primary, browser_factory, folder):
    completed = 0
    with ExitStack() as stack:
        browser = None
        for key, data in db.execute('SELECT key,document FROM jobs ORDER BY key').fetchall():
            if key not in keys:
                continue
            row = json.loads(data)
            if row['state'] == 'complete':
                continue
            try:
                actual, text = primary.read(row['url'])
                detail = parse_detail(actual, text)
                if not (detail.get('description') and detail.get('requirement')) and browser_factory:
                    try:
                        if browser is None:
                            browser = stack.enter_context(browser_factory())
                        candidate_url, candidate_text = browser.read(row['url'])
                        candidate = parse_detail(candidate_url, candidate_text)
                        if sum(bool(candidate.get(k)) for k in ('description', 'requirement')) > sum(
                                bool(detail.get(k)) for k in ('description', 'requirement')):
                            actual, text, detail = candidate_url, candidate_text, candidate
                    except Blocked:
                        raise
                    except Exception:
                        # A usable static detail remains usable when rendering is unavailable.
                        pass
                expected = clean_url(row['url'])
                if clean_url(actual) != expected and (
                        not row['source_id'] or detail.get('source_id') != row['source_id']):
                    raise Gap('详情跳转后无法确认是同一个岗位')
                if (row['source_id'] and detail.get('source_id')
                        and row['source_id'] != detail['source_id']):
                    raise Gap('详情岗位 ID 与列表记录不一致')
                if not any(detail.get(field) for field in ('description', 'requirement')):
                    raise Gap('未找到可识别的职责或要求正文')
                for field in ('title', 'locations', 'category', 'publish_time', 'description', 'requirement', 'company'):
                    if detail.get(field):
                        row[field] = detail[field]
                row['publish_date'] = date_value(row['publish_time'])
                origin, fingerprint = evidence_file(folder, text)
                row['evidence'].update(detail_url=actual, detail_sha256=fingerprint, detail_file=origin)
                row['state'] = 'complete' if detail.get('description') and detail.get('requirement') else 'detail_partial'
                row['detail_error'] = None if row['state'] == 'complete' else '详情未单独提供职责及要求'
            except Gap as exc:
                row['state'], row['detail_error'] = 'detail_failed', str(exc)
                if isinstance(exc, Blocked):
                    with db:
                        save_job(db, key, row)
                    raise
            with db:
                save_job(db, key, row)
            completed += 1
            if completed % 100 == 0:
                print(f'已尝试核验 {completed} 个详情', file=sys.stderr, flush=True)


def generic(source, folder, *, reader=None, browser_factory=PublicBrowser, details=True, data_root=None):
    primary = reader or PublicHTTP()
    with closing(open_checkpoint(folder)) as db:
        started = load_setting(db, 'started', now())
        with db:
            setting(db, 'started', started)
        proof = load_setting(db, 'listing')
        stop = None
        try:
            if not proof or not proof['eligible']:
                if urlsplit(source).fragment:
                    result = {'ids': set(), 'totals': set(), 'eligible': False,
                              'issues': ['该入口通过浏览器片段定位列表，须核验渲染后的页面范围']}
                else:
                    result = verify_listing(source, primary, db, folder)
                if not result['eligible'] and not result.get('blocked') and browser_factory:
                    try:
                        with browser_factory() as browser:
                            rendered = verify_listing(source, browser, db, folder, browser=True)
                        result = (rendered if rendered.get('blocked') or rendered['eligible']
                                  or len(rendered['ids']) >= len(result['ids']) else result)
                    except Blocked:
                        raise
                    except Exception as exc:
                        result['issues'].append(f'浏览器采集未完成（{type(exc).__name__}）')
                proof = dict(result, ids=sorted(result['ids']), totals=sorted(result['totals']))
                with db:
                    setting(db, 'listing', proof)
                if len(proof['ids']) >= 100:
                    label = '已核验列表' if proof['eligible'] else '列表覆盖尚未核验'
                    print(f'本轮发现 {len(proof["ids"])} 个岗位，{label}。续跑 ID {folder.name}',
                          file=sys.stderr, flush=True)
            if details and not proof.get('blocked'):
                all_keys = {row[0] for row in db.execute('SELECT key FROM jobs')}
                hydrate_details(db, set(proof['ids']) if proof['eligible'] else all_keys,
                                primary, browser_factory, folder)
        except (Gap, KeyboardInterrupt) as exc:
            stop = str(exc) if isinstance(exc, Gap) else '采集中断，可在同一轮续跑'
        keys = set(proof['ids']) if proof and proof['eligible'] else None
        rows = [json.loads(data) for key, data in db.execute('SELECT key,document FROM jobs ORDER BY key')
                if keys is None or key in keys]
    states = dict(Counter(row['state'] for row in rows))
    issues = list(proof['issues']) if proof else []
    if stop:
        issues.append(stop)
    verified = bool(proof and proof['eligible'])
    detail_complete = verified and states.get('complete', 0) == len(rows)
    return publish(folder, rows, {
        'adapter': 'public', 'source_entry': source, 'channel': channel(source),
        'resolved_list_url': (proof or {}).get('resolved_list_url'),
        'started_at': started, 'checked_at': now(), 'site_reported_counts': (proof or {}).get('totals', []),
        'discovered_unique': len(rows), 'list_verified': verified, 'details_complete': detail_complete,
        'detail_states': states, 'issues': issues,
        'detail_gaps': [{'id': row['id'], 'reason': row.get('detail_error') or '尚未核验详情'}
                        for row in rows if row['state'] != 'complete'],
        'status': 'verified_public_snapshot' if detail_complete else 'partial',
        'run_id': folder.name,
    }, data_root=data_root)


def collect(args):
    source = clean_url(args.url, entry=True)
    key = digest(source)[:24]
    base = args.data.resolve() / key
    with Lock(base / 'collection.lock'):
        runs = base / 'runs'
        runs.mkdir(exist_ok=True)
        previous = sorted(folder for folder in runs.iterdir() if folder.is_dir())
        if args.resume:
            folder = runs / args.resume
            if not re.fullmatch(r'\d{8}T\d{12}Z', args.resume) or folder not in previous:
                raise Gap('找不到该入口下指定的续跑轮次')
        else:
            folder = None
            if not args.refresh:
                for earlier in reversed(previous):
                    coverage = earlier / 'coverage.json'
                    if coverage.exists():
                        report = read_json(coverage)
                        if (earlier / report['snapshot']).exists():
                            return report
                    else:
                        folder = earlier
                        break
            if folder is None:
                folder = runs / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        folder.mkdir(exist_ok=True)
        return generic(source, folder, browser_factory=None if args.static_only else PublicBrowser,
                       data_root=args.data.resolve())


def load_snapshot(value):
    path = Path(value)
    if not path.is_absolute():
        path = DATA_ROOT / path
    path = path.resolve()
    report_path = path / 'coverage.json' if path.is_dir() else path
    report = read_json(report_path)
    snapshot = Path(report['snapshot'])
    if not snapshot.is_absolute():
        snapshot = report_path.parent / snapshot
    text = snapshot.read_text(encoding='utf-8')
    if digest(text) != report['snapshot_sha256']:
        raise Gap('覆盖报告与岗位快照不一致，请待采集写入结束后重试')
    return report, [json.loads(line) for line in text.split('\n') if line]


def choose_rows(rows, args):
    for row in rows:
        if not args.include_offline and row['state'] not in ANALYSABLE:
            continue
        if args.city and not {city.casefold() for city in args.city} & {city.casefold() for city in row['locations']}:
            continue
        kinds = {(row.get(field) or '').casefold() for field in ('category', 'category_root')}
        if args.category and not kinds & {value.casefold() for value in args.category}:
            continue
        if args.since and (row['publish_date'] or '') < args.since:
            continue
        yield row


def count_fields(rows, field):
    counts = Counter()
    missing = 0
    for row in rows:
        if field == 'city':
            values = set(row['locations'])
        else:
            value = {'category': row.get('category_root') or row.get('category'),
                     'date': row['publish_date'], 'state': row['state']}[field]
            values = {value} if value else set()
        counts.update(values)
        missing += not values
    return {'field': field, 'denominator': len(rows), 'missing': missing,
            'counting': '每个岗位在每个所在地各计一次' if field == 'city' else '每个岗位至多计一次',
            'counts': dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))}


def terms(text):
    for token in re.findall(r'[a-z0-9][a-z0-9_+.#-]*|[\u3400-\u9fff]+', (text or '').casefold()):
        if re.fullmatch(r'[\u3400-\u9fff]+', token):
            if len(token) == 1:
                yield token
            else:
                yield from (token[i:i + 2] for i in range(len(token) - 1))
        else:
            yield token


def candidates(rows, queries, limit):
    query = set(terms(' '.join(queries)))
    if not query:
        raise Gap('请提供可用于召回岗位的产品、业务或技能词')
    hits, frequency, with_text = [], Counter(), 0
    for row in rows:
        title = set(terms(row['title']))
        text = ' '.join(row.get(field) or '' for field in ('description', 'requirement'))
        with_text += bool(text)
        body = set(terms(text))
        matching = query & (title | body)
        frequency.update(matching)
        if matching:
            hits.append((matching, title, row))

    def rank(item):
        matching, title, row = item
        score = sum(math.log1p(len(rows) / frequency[term]) * (2 if term in title else 1)
                    for term in sorted(matching))
        return -score, row['id']

    hits.sort(key=rank)
    return {'eligible_rows': len(rows), 'rows_with_jd': with_text, 'matched_candidates': len(hits),
            'candidates': [{'id': row['id'], 'title': row['title'], 'url': row['url'],
                            'locations': row['locations'], 'state': row['state'], 'matched_terms': sorted(matching)}
                           for matching, _, row in hits[:limit]]}


def context(report):
    return {key: report.get(key) for key in ('source_entry', 'resolved_list_url', 'run_id', 'started_at',
            'checked_at', 'status', 'list_verified', 'details_complete',
            'issues', 'coverage_report', 'discovered_unique', 'detail_states', 'snapshot_generated_at')}


def main():
    parser = argparse.ArgumentParser(description='从公开招聘入口采集、核验和检索岗位')
    commands = parser.add_subparsers(dest='command', required=True)
    scan = commands.add_parser('collect')
    scan.add_argument('url')
    scan.add_argument('--data', type=Path, default=DATA_ROOT)
    run = scan.add_mutually_exclusive_group()
    run.add_argument('--resume', metavar='COLLECTION_ID')
    run.add_argument('--refresh', action='store_true')
    scan.add_argument('--static-only', action='store_true')

    for name in ('stats', 'search', 'show'):
        cmd = commands.add_parser(name)
        cmd.add_argument('snapshot', type=Path, help='采集目录或 coverage.json')
        if name == 'show':
            cmd.add_argument('ids', nargs='+')
            continue
        cmd.add_argument('--city', action='append')
        cmd.add_argument('--category', action='append')
        cmd.add_argument('--since', type=lambda value: date.fromisoformat(value).isoformat())
        cmd.add_argument('--include-offline', action='store_true')
        if name == 'stats':
            cmd.add_argument('--group', choices=('city', 'category', 'date', 'state'), required=True)
        else:
            cmd.add_argument('--query', action='append', required=True)
            cmd.add_argument('--limit', type=int, default=30)
    args = parser.parse_args()
    try:
        if args.command == 'collect':
            report = collect(args)
            emit({key: value for key, value in report.items() if key != 'detail_gaps'})
            return 0
        report, rows = load_snapshot(args.snapshot)
        if args.command == 'show':
            by_id = {row['id']: row for row in rows}
            emit({'coverage': context(report), 'jobs': [by_id[key] for key in args.ids if key in by_id],
                  'missing_ids': [key for key in args.ids if key not in by_id]})
            return 0
        selected = list(choose_rows(rows, args))
        if args.command == 'stats':
            payload = count_fields(selected, args.group)
        else:
            if not 1 <= args.limit <= 500:
                raise Gap('召回条数必须是 1–500')
            payload = candidates(selected, args.query, args.limit)
        emit({'coverage': context(report), 'filters': {'cities': args.city, 'categories': args.category,
              'since': args.since, 'include_offline': args.include_offline}, **payload})
        return 0
    except (Gap, OSError, sqlite3.Error, ValueError) as exc:
        print(f'选岗工具未完成：{exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
