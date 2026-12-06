"""Read public recruitment lists and preserve the evidence used to enumerate them."""

import hashlib
import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from functools import lru_cache
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PAGING = {'page', 'p', 'pageno', 'page_no', 'pageindex', 'page_index', 'pagenumber', 'current', 'offset',
          'cursor', 'limit', 'pagesize', 'per_page'}
NEXT = re.compile(
    r'^(?:next(?: page)?(?: [›»→])?|go to (?:the )?next page|下一[页頁]|[›»→]|'
    r'(?:load|show) more(?: jobs| positions)?|加载更多(?:职位|岗位)?|查看更多(?:职位|岗位))$', re.I)
LIST_LABEL = re.compile(r'^(?:all jobs|back to (?:all )?(?:jobs|positions)|view all jobs|返回职位列表|全部(?:岗位|职位|職缺)|职位列表)$', re.I)
DETAIL_PATH = re.compile(
    r'/(?:jobs?|positions?|vacanc(?:y|ies)|postings?|job-detail|job_detail|jobdetail|jobview|requisition)/[^/]+(?:/detail)?/?$'
    r'|/job/[^/]+/[^/]+_[A-Z]*\d+/?$|/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}/?$', re.I)
TITLE = re.compile(r'职责|工作内容|responsibilit|what you.ll do|job description', re.I)
REQUIREMENTS = re.compile(r'要求|资格|條件|qualifications|requirements|what you.ll need|what you bring', re.I)
BLOCK = re.compile(r'access denied|verify you are human|unusual traffic|(?:输入|填写|完成)验证码|访问受限|请求过于频繁|安全验证|sign in to (?:continue|view jobs)', re.I)
COUNT = re.compile(r'(?:共(?:找到|有)?\s*([\d,]+)\s*个?\s*(?:岗位|职位|職缺)|\b([\d,]+)\s+(?:open jobs|open positions|jobs found|matching jobs|job openings)\b|\b(?:showing\s+)?\d+\s*[-–]\s*\d+\s+of\s+([\d,]+)\s+(?:jobs|positions)\b)', re.I)


class Gap(RuntimeError):
    pass


class Blocked(Gap):
    pass


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def clean_url(url, *, entry=False):
    parts = urlsplit(url.strip())
    if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password:
        raise Gap('需要无需凭据的公开 HTTP/HTTPS 链接')
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    pairs = [(k, v) for k, v in pairs if not k.lower().startswith('utm_')
             and k.lower() not in {'gclid', 'fbclid'} and (not entry or k.lower() not in PAGING)]
    path = parts.path or '/'
    if entry:
        path = re.sub(r'/page/\d+/?$', '/', path, flags=re.I)
    return urlunsplit((parts.scheme, parts.netloc.lower(), path, urlencode(pairs), parts.fragment if entry else ''))


def scope_filters(url):
    return {pair for pair in parse_qsl(urlsplit(url).query, keep_blank_values=True)
            if pair[0].lower() not in PAGING}


def channel(url):
    text = ' '.join((urlsplit(url).path, urlsplit(url).query)).lower()
    if re.search(r'campus|graduate|school|intern|校招|实习', text):
        return 'campus'
    if re.search(r'experienced|social|professional|lateral|社招', text):
        return 'experienced'
    return None


@lru_cache(maxsize=512)
def public_host(host, port):
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise Gap(f'无法解析公开来源 {host}') from exc
    if not addresses or any(not ipaddress.ip_address(addr[4][0].split('%')[0]).is_global for addr in addresses):
        raise Blocked('招聘来源必须使用公网地址')


def check_public(url):
    parts = urlsplit(clean_url(url))
    try:
        port = parts.port
    except ValueError as exc:
        raise Gap('链接端口无效') from exc
    public_host(parts.hostname, port or (443 if parts.scheme == 'https' else 80))


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class PublicHTTP:
    def __init__(self):
        self.opener = build_opener(PublicRedirect())
        self.last_request = 0.0

    def read(self, url):
        check_public(url)
        time.sleep(max(0, self.last_request + 1 - time.monotonic()))
        self.last_request = time.monotonic()
        request = Request(url, headers={'Accept': 'text/html,application/json;q=0.9,*/*;q=0.1',
                                        'User-Agent': 'PublicJobsReader/1.0'})
        try:
            with self.opener.open(request, timeout=30) as response:
                body = response.read(8_000_001)
                if len(body) > 8_000_000:
                    raise Gap('公开响应超过 8 MB，未解析截断数据')
                return response.url, body.decode(response.headers.get_content_charset() or 'utf-8', errors='replace')
        except HTTPError as exc:
            if exc.code in {401, 403, 405, 429, 451}:
                raise Blocked(f'HTTP {exc.code}，公开访问受限') from exc
            raise Gap(f'HTTP {exc.code}') from exc
        except OSError as exc:
            raise Gap(f'网络请求失败（{type(exc).__name__}）') from exc


def words(value):
    return re.sub(r'\s+', ' ', value or '').strip()


class Markup(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.scripts = []
        self.sections = {}
        self.text = []
        self.heading = None
        self.section = None
        self.link = None
        self.script = None
        self.hidden = None
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {'style', 'script', 'noscript'}:
            self.hidden = tag
            if tag == 'script' and attrs.get('type') in {'application/ld+json', 'application/json'}:
                self.script = []
            return
        if self.hidden:
            return
        if tag in {'a', 'button', 'link'}:
            if tag == 'link':
                self.links.append((attrs, ''))
            else:
                self.link = (attrs, [])
        if tag in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}:
            self.heading = (tag, [])
            self.section = None
        if tag in {'p', 'li', 'br', 'div'} and self.section:
            self.sections[self.section].append('\n')

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
            if self.script is not None:
                try:
                    self.scripts.append(json.loads(''.join(self.script)))
                except ValueError:
                    pass
                self.script = None
        if self.hidden:
            return
        if tag in {'a', 'button'} and self.link:
            attrs, parts = self.link
            self.links.append((attrs, words(' '.join(parts))))
            self.link = None
        if self.heading and tag == self.heading[0]:
            name = words(' '.join(self.heading[1]))
            self.sections.setdefault(name, [])
            self.section = name
            self.heading = None

    def handle_data(self, value):
        if self.hidden:
            if self.script is not None:
                self.script.append(value)
            return
        self.text.append(value)
        if self.link:
            self.link[1].append(value)
        if self.heading:
            self.heading[1].append(value)
        elif self.section:
            self.sections[self.section].append(value)


def plain(value):
    if not isinstance(value, str):
        return None
    if re.search(r'<[A-Za-z][^>]*>', value):
        value = '\n'.join(part.strip() for part in Markup(value).text if part.strip())
    return value.strip() or None


def locations(node):
    raw = node.get('jobLocation') or node.get('locations') or node.get('location') or []
    items = raw if isinstance(raw, list) else [raw]
    result = []
    for item in items:
        if isinstance(item, dict):
            address = item.get('address', item)
            item = (address.get('addressLocality') or address.get('addressRegion')
                    or address.get('addressCountry') or address.get('name')) if isinstance(address, dict) else address
        if isinstance(item, str) and item.strip() and item.strip() not in result:
            result.append(item.strip())
    return result


def first_text(node, *keys):
    return next((value for key in keys if (value := plain(node.get(key)))), None)


def job_record(node, source, *, allow_source=False):
    title = first_text(node, 'title', 'name', 'text')
    url = node.get('url') or node.get('absolute_url') or node.get('hostedUrl') or node.get('detailUrl')
    if not title or not (isinstance(url, str) or allow_source):
        return None
    try:
        url = clean_url(urljoin(source, url if isinstance(url, str) else source))
    except Gap:
        return None
    identifier = node.get('identifier') or node.get('id')
    if isinstance(identifier, dict):
        identifier = identifier.get('value')
    identifier = str(identifier) if isinstance(identifier, (str, int)) else None
    organization = node.get('hiringOrganization', {})
    return {'id': identifier or url, 'source_id': identifier, 'title': title, 'url': url,
            'locations': locations(node), 'category': first_text(node, 'occupationalCategory', 'category', 'department'),
            'publish_time': first_text(node, 'datePosted', 'publish_time', 'created_at'),
            'description': first_text(node, 'responsibilities', 'description', 'content'),
            'requirement': first_text(node, 'qualifications', 'requirements', 'requirement'),
            'company': first_text(organization, 'name') if isinstance(organization, dict) else None}


def typed(node, name):
    value = node.get('@type')
    types = value if isinstance(value, list) else [value]
    return any(isinstance(item, str) and item.rsplit('/', 1)[-1] == name for item in types)


def structured_nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from structured_nodes(item)
    elif isinstance(value, dict):
        yield value
        for key in ('@graph', 'itemListElement', 'item', 'jobs', 'postings', 'results', 'data'):
            if key in value:
                yield from structured_nodes(value[key])


@dataclass
class Listing:
    jobs: list = field(default_factory=list)
    next_urls: list = field(default_factory=list)
    forward_urls: list = field(default_factory=list)
    alternate_json: list = field(default_factory=list)
    totals: set = field(default_factory=set)
    explicit_end: bool = False
    has_previous: bool = False
    dynamic: bool = False
    detail_page: bool = False
    back_urls: list = field(default_factory=list)
    unknown_paging: bool = False
    empty_known: bool = False


def parse_listing(source, body):
    listing = Listing()
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    html = Markup(body) if payload is None else Markup('')
    visible = words(' '.join(html.text))
    potentially_blocked = BLOCK.search(visible[:800]) or re.search(r'<title[^>]*>[^<]*(?:just a moment|captcha|access denied)', body[:5000], re.I)
    payloads = [payload] if payload is not None else html.scripts
    for data in payloads:
        for node in structured_nodes(data):
            is_job = typed(node, 'JobPosting')
            if not is_job and not any(k in node for k in ('url', 'absolute_url', 'hostedUrl', 'detailUrl')):
                record = None
            else:
                record = job_record(node, source, allow_source=is_job)
            if record:
                if record['url'] == clean_url(source) and is_job:
                    listing.detail_page = True
                elif is_job or payload is not None or DETAIL_PATH.search(urlsplit(record['url']).path):
                    listing.jobs.append(record)
            members = ('jobs', 'postings', 'results', 'itemListElement')
            nested = node.get('data')
            is_collection = (any(isinstance(node.get(k), list) for k in members)
                             or isinstance(nested, dict) and any(isinstance(nested.get(k), list) for k in members))
            if not is_collection:
                continue
            for meta in (node, node.get('pagination'), node.get('meta'), node.get('links')):
                if not isinstance(meta, dict):
                    continue
                for key in ('total', 'totalCount', 'total_count', 'numberOfItems'):
                    if type(meta.get(key)) is int and meta[key] >= 0:
                        listing.totals.add(meta[key])
                for key in ('next', 'nextUrl', 'next_url', 'nextPage'):
                    if key not in meta:
                        continue
                    next_value = meta[key]
                    if isinstance(next_value, dict):
                        next_value = next_value.get('href') or next_value.get('url')
                    if isinstance(next_value, str) and next_value:
                        listing.next_urls.append(urljoin(source, next_value))
                        listing.forward_urls.append(urljoin(source, next_value))
                    elif next_value is None and meta[key] is None:
                        listing.explicit_end = True
                    else:
                        listing.unknown_paging = True
                listing.explicit_end |= meta.get('hasNextPage') is False or meta.get('has_more') is False
                listing.unknown_paging |= meta.get('hasNextPage') is True or meta.get('has_more') is True
    for m in COUNT.finditer(visible):
        listing.totals.add(int(next(x for x in m.groups() if x).replace(',', '')))
    listing.empty_known = listing.totals == {0} or bool(
        re.search(r'暂无(?:职位|岗位)|没有(?:找到|符合条件的)(?:职位|岗位)|no (?:matching |open )?(?:jobs|positions) (?:found|available)', visible, re.I))
    for attrs, label in html.links:
        href = attrs.get('href')
        rel = (attrs.get('rel') or '').lower().split()
        name = words(attrs.get('aria-label') or attrs.get('title') or label)
        if href and 'alternate' in rel and attrs.get('type') in {'application/json', 'application/ld+json'}:
            listing.alternate_json.append(urljoin(source, href))
        disabled = 'disabled' in attrs or attrs.get('aria-disabled') == 'true' or 'disabled' in (attrs.get('class') or '').split()
        if href and ('prev' in rel or re.fullmatch(r'(?:previous(?: page)?|上一[页頁])', name, re.I)):
            listing.has_previous |= not disabled
            continue
        if 'next' in rel or NEXT.fullmatch(name):
            if disabled:
                listing.explicit_end = True
            elif href and not href.startswith(('#', 'javascript:')):
                listing.next_urls.append(urljoin(source, href))
                listing.forward_urls.append(urljoin(source, href))
            else:
                listing.dynamic = True
            continue
        if not href or not label or href.startswith(('#', 'javascript:')):
            continue
        try:
            url = clean_url(urljoin(source, href))
        except Gap:
            continue
        if LIST_LABEL.fullmatch(name):
            listing.back_urls.append(url)
        if re.search(r'/detail/?$', urlsplit(url).path) and url == clean_url(source):
            continue
        if (DETAIL_PATH.search(urlsplit(url).path) or attrs.get('data-job-id')
                or attrs.get('data-automation-id') == 'jobTitle') and not LIST_LABEL.fullmatch(name) and url != clean_url(source):
            record = job_record({'name': label, 'url': url, 'id': attrs.get('data-job-id')}, source)
            if record:
                listing.jobs.append(record)
        elif (name.isdecimal() or re.match(r'^(?:第\s*\d+\s*页|page\s+\d+)$', name, re.I)) and (
                set(k.lower() for k, _ in parse_qsl(urlsplit(url).query)) & PAGING
                or re.search(r'/page/\d+/?$', urlsplit(url).path, re.I)):
            listing.next_urls.append(url)
    if potentially_blocked and not listing.detail_page and (not listing.jobs or 'captcha' in body[:2000].lower()):
        raise Blocked('页面要求登录或访问验证')
    unique = {}
    for job in listing.jobs:
        unique.setdefault(job['url'], job)
    listing.jobs = list(unique.values())
    listing.next_urls = list(dict.fromkeys(listing.next_urls))
    if listing.has_previous and listing.jobs and not listing.forward_urls and not listing.dynamic and not listing.unknown_paging:
        listing.explicit_end = True
    return listing


def split_combined(record):
    description = record.get('description')
    if not description or record.get('requirement'):
        return
    # Only split at a line that actually introduces a qualifications section.
    match = re.search(r'(?im)^\s*(?:任职要求|职位要求|岗位要求|任職資格|任职资格|qualifications|requirements)\s*[:：]?\s*$', description)
    if match:
        record['description'] = description[:match.start()].strip() or None
        record['requirement'] = description[match.end():].strip() or None


def parse_detail(source, body):
    parse_listing(source, body)  # Detect access interstitials for both HTML and JSON.
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    html = Markup(body) if payload is None else Markup('')
    for data in [payload] if payload is not None else html.scripts:
        for node in structured_nodes(data):
            if not typed(node, 'JobPosting') and payload is None:
                continue
            record = job_record(node, source, allow_source=True)
            if record and (record['description'] or record['requirement']):
                split_combined(record)
                return record
    description, requirement = [], []
    for name, lines in html.sections.items():
        content = '\n'.join(words(line) for line in ''.join(lines).splitlines() if words(line))
        if not content:
            continue
        if REQUIREMENTS.search(name):
            requirement.append(content)
        elif TITLE.search(name):
            description.append(content)
    return {'description': '\n'.join(description) or None, 'requirement': '\n'.join(requirement) or None}


class PublicBrowser:
    """Use the ordinary page controls when source HTML does not expose the listing."""

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        self.driver = sync_playwright().start()
        try:
            self.browser = self.driver.chromium.launch(channel='chrome', headless=True)
            self.context = self.browser.new_context(service_workers='block', accept_downloads=False)
            self.context.route('**/*', self.route)
            self.page = self.context.new_page()
        except BaseException:
            self.driver.stop()
            raise
        return self

    def __exit__(self, *_):
        self.driver.stop()

    @staticmethod
    def route(route):
        try:
            check_public(route.request.url)
        except Gap:
            route.abort()
            return
        if route.request.resource_type in {'image', 'media', 'font'}:
            route.abort()
        else:
            route.continue_()

    def read(self, url):
        check_public(url)
        response = self.page.goto(url, wait_until='domcontentloaded', timeout=30_000)
        if response and response.status in {401, 403, 405, 429, 451}:
            raise Blocked(f'HTTP {response.status}，浏览器访问受限')
        if response and response.status >= 400:
            raise Gap(f'HTTP {response.status}')
        self.page.wait_for_timeout(1200)
        return self.current()

    def current(self):
        return self.page.url, self.page.content()

    def advance(self):
        for role in ('button', 'link'):
            for button in self.page.get_by_role(role, name=NEXT).all():
                if button.is_visible() and button.is_enabled():
                    button.click(timeout=8_000)
                    break
            else:
                continue
            break
        else:
            self.page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
        previous = self.current()
        for tick in range(6):
            self.page.wait_for_timeout(500)
            current = self.current()
            if current != previous:
                previous = current
            elif current[1] and tick >= 3:
                break
        return previous
