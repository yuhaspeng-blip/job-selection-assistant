import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest

from assistant import Lock, count_fields, generic, load_snapshot, candidates
from public_jobs import Blocked, Gap, PublicBrowser, clean_url, digest


BASE = 'https://career.example.com'
LIST = BASE + '/experienced/jobs?city=Shanghai'
PAGE2 = LIST + '&page=2'
ONE = BASE + '/experienced/jobs/1'
TWO = BASE + '/experienced/jobs/2'


def listing(ids, total=None, next_url=None, control='', numbered=''):
    count = f'<p>{total} open positions</p>' if total is not None else ''
    jobs = ''.join(f'<a href="/experienced/jobs/{i}">AI product {i}</a>' for i in ids)
    following = f'<a rel="next" href="{next_url}">Next</a>' if next_url else ''
    return count + jobs + following + control + numbered


def detail(title='AI product'):
    data = {'@type': 'JobPosting', 'title': title, 'jobLocation': [
        {'address': {'addressLocality': '上海'}}, {'address': {'addressLocality': '北京'}}],
        'datePosted': '2026-11-18', 'description': '<p>负责构建模型评估体系</p>',
        'qualifications': '<p>Experience in Python</p>'}
    return f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False)}</script>'


class Pages:
    def __init__(self, pages):
        self.pages = pages
        self.visits = []

    def read(self, url):
        self.visits.append(url)
        response = self.pages[url]
        if callable(response):
            response = response(self.visits.count(url))
        if isinstance(response, BaseException):
            raise response
        return url, response


class Rendered(Pages):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def advance(self):
        return LIST, listing([1, 2], control='<button disabled>Load more jobs</button>')


class AssistantTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name)

    def test_static_list_preserves_filters_and_deduplicates(self):
        reader = Pages({LIST: listing([1], 2, PAGE2), PAGE2: listing([1, 2], 2),
                        ONE: detail(), TWO: detail('AI product 2')})
        result = generic(LIST, self.folder, reader=reader, browser_factory=None)
        self.assertTrue(result['list_verified'])
        self.assertTrue(result['details_complete'])
        self.assertEqual(reader.visits, [LIST, PAGE2, LIST, PAGE2, ONE, TWO])
        _, jobs = load_snapshot(self.folder)
        self.assertEqual([job['id'] for job in jobs], [ONE, TWO])
        self.assertEqual(count_fields(jobs, 'city')['counts'], {'上海': 2, '北京': 2})
        self.assertEqual(count_fields(jobs, 'city')['denominator'], 2)
        self.assertEqual(candidates(jobs, ['模型评估', 'python'], 5)['matched_candidates'], 2)
        evidence = jobs[0]['evidence']
        with gzip.open(self.folder / evidence['detail_file'], 'rt', encoding='utf-8') as file:
            self.assertEqual(evidence['detail_sha256'], digest(file.read()))

    def test_dynamic_load_more_uses_browser_and_explicit_end(self):
        primary = Pages({LIST: '<div id="app"></div>', ONE: detail(), TWO: detail()})
        browser = Rendered({LIST: listing([1], control='<button>Load more jobs</button>')})
        result = generic(LIST, self.folder, reader=primary, browser_factory=lambda: browser)
        self.assertTrue(result['details_complete'])
        self.assertEqual(browser.visits, [LIST, LIST])

    def test_next_previous_boundary_without_reported_count(self):
        reader = Pages({LIST: listing([1], next_url=PAGE2),
                        PAGE2: listing([2], numbered=f'<link rel="prev" href="{LIST}">')})
        result = generic(LIST, self.folder, reader=reader, browser_factory=None, details=False)
        self.assertTrue(result['list_verified'])
        self.assertEqual(result['site_reported_counts'], [])
        self.assertEqual(result['discovered_unique'], 2)

    def test_linked_public_json(self):
        api = BASE + '/experienced/api/jobs?city=Shanghai'
        reader = Pages({LIST: f'<link rel="alternate" type="application/json" href="{api}">',
                        api: json.dumps({'total': 1, 'jobs': [{'id': 'A1', 'title': 'Engineer', 'url': ONE}],
                                         'next': None}), ONE: detail()})
        result = generic(LIST, self.folder, reader=reader, browser_factory=None)
        self.assertTrue(result['list_verified'])
        self.assertEqual(load_snapshot(self.folder)[1][0]['id'], 'A1')

    def test_different_channel_or_filter_is_not_followed(self):
        self.assertNotEqual(clean_url(LIST, entry=True), clean_url(LIST.replace('experienced', 'campus'), entry=True))
        self.assertEqual(clean_url(PAGE2, entry=True), LIST)
        for index, outside in enumerate((PAGE2.replace('experienced', 'campus'),
                                         PAGE2.replace('Shanghai', 'Beijing'),
                                         PAGE2.replace('/jobs', '/other/jobs'))):
            folder = self.folder / str(index)
            folder.mkdir()
            reader = Pages({LIST: listing([1], 2, outside), ONE: detail()})
            result = generic(LIST, folder, reader=reader, browser_factory=None)
            self.assertFalse(result['list_verified'])
            self.assertNotIn(outside, reader.visits)
            self.assertEqual(result['discovered_unique'], 1)

    def test_resume_skips_completed_details(self):
        reader = Pages({LIST: listing([1, 2], 2), ONE: detail(), TWO: KeyboardInterrupt()})
        first = generic(LIST, self.folder, reader=reader, browser_factory=None)
        self.assertTrue(first['list_verified'])
        self.assertFalse(first['details_complete'])
        self.assertEqual(first['detail_states'], {'complete': 1, 'list_only': 1})
        resumed = Pages({TWO: detail()})
        second = generic(LIST, self.folder, reader=resumed, browser_factory=None)
        self.assertEqual(resumed.visits, [TWO])
        self.assertTrue(second['details_complete'])
        self.assertEqual(second['started_at'], first['started_at'])

    def test_incomplete_or_blocked_detail_retains_jobs(self):
        for index, error in enumerate((Gap('HTTP 404'), Blocked('HTTP 429'))):
            folder = self.folder / str(index)
            folder.mkdir()
            reader = Pages({LIST: listing([1, 2], 2), ONE: error, TWO: detail()})
            result = generic(LIST, folder, reader=reader, browser_factory=None)
            self.assertTrue(result['list_verified'])
            self.assertFalse(result['details_complete'])
            self.assertEqual(result['discovered_unique'], 2)
            self.assertEqual(result['detail_gaps'][0]['reason'], str(error))
            self.assertEqual(TWO in reader.visits, index == 0)

    def test_truncation_repetition_changing_totals_and_restricted_pagination(self):
        cases = [
            ({LIST: listing([1], 100)}, '岗位数不符'),
            ({LIST: listing([1], 2, PAGE2), PAGE2: listing([1], 2, PAGE2)}, '重复页'),
            ({LIST: listing([1], 2, PAGE2), PAGE2: listing([2], 3)}, '站点报告数变化'),
            ({LIST: lambda n: listing([1] if n == 1 else [2], 1)}, '两轮独立'),
            ({LIST: listing([1], 2, PAGE2), PAGE2: Blocked('HTTP 403')}, 'HTTP 403'),
        ]
        for index, (pages, message) in enumerate(cases):
            folder = self.folder / str(index)
            folder.mkdir()
            result = generic(LIST, folder, reader=Pages(pages), browser_factory=None, details=False)
            self.assertFalse(result['list_verified'])
            self.assertGreaterEqual(result['discovered_unique'], 1)
            self.assertIn(message, '\n'.join(result['issues']))

    def test_detail_resolves_only_explicit_channel_list(self):
        entry_detail = detail() + f'<a href="{LIST}">Back to all jobs</a>'
        reader = Pages({ONE: entry_detail, LIST: listing([1], 1)})
        result = generic(ONE, self.folder, reader=reader, browser_factory=None, details=False)
        self.assertTrue(result['list_verified'])
        self.assertEqual(result['resolved_list_url'], LIST)
        reader = Pages({ONE: detail() + '<a href="/campus/jobs">Back to all jobs</a>'})
        second = self.folder / 'ambiguous'
        second.mkdir()
        result = generic(ONE, second, reader=reader, browser_factory=None, details=False)
        self.assertIn('请提供官网岗位列表', '\n'.join(result['issues']))

    @unittest.skipUnless(os.getenv('JOB_ASSISTANT_TEST_CHROME') == '1', 'requires local Chrome and Playwright')
    def test_actual_browser_load_more(self):
        html = listing([1], control='''<button onclick="
            this.insertAdjacentHTML('beforebegin', '<a href=/experienced/jobs/2>AI product 2</a>');
            this.disabled = true;
        ">Load more jobs</button>''')

        class FixtureBrowser(PublicBrowser):
            def read(self, url):
                # Serve an in-memory fixture via browser interception, with no HTTP requests.
                self.page.unroute('**/*')
                self.page.route('**/*', lambda route: route.fulfill(
                    status=200, content_type='text/html', body=html))
                self.page.goto(url)
                return self.current()

        primary = Pages({LIST: '<div id="app"></div>', ONE: detail(), TWO: detail()})
        result = generic(LIST, self.folder, reader=primary, browser_factory=FixtureBrowser)
        self.assertTrue(result['details_complete'], result['issues'])
        self.assertEqual(result['discovered_unique'], 2)

    def test_report_paths_are_relative_and_loadable(self):
        result = generic(LIST, self.folder, reader=Pages({LIST: listing([1], 1), ONE: detail()}),
                         browser_factory=None, data_root=self.folder)
        self.assertTrue(result['list_verified'])
        coverage = self.folder / 'coverage.json'
        report = json.loads(coverage.read_text(encoding='utf-8'))
        self.assertFalse(Path(report['snapshot']).is_absolute())
        self.assertEqual(Path(report['coverage_report']).parts, ('coverage.json',))
        self.assertEqual(load_snapshot(self.folder)[1][0]['url'], ONE)
        self.assertEqual(load_snapshot(coverage)[1][0]['url'], ONE)

    def test_lock_creates_parent(self):
        target = self.folder / 'nested' / 'collection.lock'
        with Lock(target):
            self.assertTrue(target.exists())


if __name__ == '__main__':
    unittest.main()
