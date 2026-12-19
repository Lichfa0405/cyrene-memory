import sqlite3, sys
from pathlib import Path
import pytest
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / 'experiments' / 'everos_adapter'))
from adapter import AdapterConfig, EverOSAdapter, SourceMap  # noqa: E402


class FakeClient:
    def __init__(self):
        self.docs = {}
        self.uploads = 0
        self.calls = 0
    def request(self, method, path, payload=None, multipart=None):
        self.calls += 1
        if method == 'POST' and path == '/api/v2/knowledge/documents':
            self.uploads += 1
            did = f'd_{self.uploads}'
            self.docs[did] = {'title': multipart.get('title'), 'project_id': multipart.get('project_id')}
            return 201, {'data': {'doc_id': did}}
        if method == 'GET' and path.startswith('/api/v2/knowledge/documents/'):
            did = path.split('?', 1)[0].rsplit('/', 1)[-1]
            return (200, {'data': self.docs[did]}) if did in self.docs else (404, {})
        if method == 'POST' and path in ('/api/v2/knowledge/search', '/api/v2/memory/search'):
            return 200, {'data': {'hits': [], 'episodes': []}}
        if method == 'GET' and path.startswith('/api/v2/knowledge/documents?'):
            from urllib.parse import urlparse, parse_qs
            proj = parse_qs(urlparse(path).query).get('project_id', [''])[0]
            items = [{'doc_id': k, **v} for k, v in self.docs.items() if v['project_id'] == proj]
            return 200, {'data': {'items': items}}
        return 404, {}


def _adapter(tmp_path, **kw):
    opts = dict(enabled=True, writes_enabled=True, base_url='http://unused',
                source_map_path=str(tmp_path / 'map.json'),
                project_scopes={'course_requirement': 'course-req',
                                'course_requirement_alt': 'course-req-2'})
    opts.update(kw)
    cfg = AdapterConfig(**opts)
    ad = EverOSAdapter(cfg)
    ad.client = FakeClient()
    return ad


def test_default_off_and_normal_session_zero_calls(tmp_path):
    assert AdapterConfig().enabled is False
    ad = _adapter(tmp_path, enabled=False, writes_enabled=True)
    assert ad.should_handle('everos-test-a') is False
    r = ad.answer_context('everos-test-a', '课程要求是什么？')
    assert (r['enabled'], r['route'], r['everos_calls'], r['injection_chars'], r['writes']) == (False, 'disabled', 0, 0, 0)
    assert ad.client.calls == 0
    ad2 = _adapter(tmp_path / 'normal', enabled=True)
    assert ad2.should_handle('prod-chat-001') is False
    r2 = ad2.answer_context('prod-chat-001', '课程要求是什么？')
    assert r2['enabled'] is False and r2['everos_calls'] == 0 and ad2.client.calls == 0


def test_same_name_files_in_two_courses_do_not_collide(tmp_path):
    a = tmp_path / 'course_a' / '00_要求.txt'; b = tmp_path / 'course_b' / '00_要求.txt'
    a.parent.mkdir(); b.parent.mkdir(); a.write_text('课程甲的要求', encoding='utf-8'); b.write_text('课程乙的要求', encoding='utf-8')
    ad = _adapter(tmp_path)
    r1 = ad.ensure_document('course_requirement', '00_要求', a, '00_要求', 'course_requirement')
    r2 = ad.ensure_document('course_requirement', '00_要求', b, '00_要求', 'course_requirement_alt')
    r1b = ad.ensure_document('course_requirement', '00_要求', a, '00_要求', 'course_requirement')
    r2b = ad.ensure_document('course_requirement', '00_要求', b, '00_要求', 'course_requirement_alt')
    assert r1['action'] == 'uploaded' and r2['action'] == 'uploaded'
    assert r1['doc_id'] != r2['doc_id'] and ad.client.uploads == 2
    assert r1b['action'] == 'reused' and r1b['doc_id'] == r1['doc_id']
    assert r2b['action'] == 'reused' and r2b['doc_id'] == r2['doc_id']
    assert len(ad.source_map.data['docs']) == 2


def test_ambiguous_update_clarifies_with_zero_writes(tmp_path):
    db = tmp_path / 'cyrene.db'
    conn = sqlite3.connect(db)
    conn.execute('create table tasks (id integer primary key, title text)')
    conn.executemany('insert into tasks(id,title) values (?,?)', [(1, '示例任务一'), (2, '示例任务二')])
    conn.commit(); conn.close()
    before = db.read_bytes()
    ad = _adapter(tmp_path, cyrene_db=str(db))
    r = ad.answer_context('everos-test-unbound', '帮我把示例任务的进度更新一下')
    assert r['route'] == 'ambiguous_update' and r['enabled'] is True
    assert r['clarify'] and [c['id'] for c in r['meta']['candidates']] == [1, 2]
    assert (r['everos_calls'], r['injection_chars'], r['writes']) == (0, 0, 0)
    assert ad.client.calls == 0 and db.read_bytes() == before


def test_session_route_binding_is_per_session_and_default_deny(tmp_path):
    req = tmp_path / 'req.txt'; req.write_text('课程要求：示例课程说明。', encoding='utf-8')
    A = 'e0ea1000000000000000000000000001'
    B = 'e0eb2000000000000000000000000002'
    C = 'e0ec0000000000000000000000000000'
    ad = _adapter(tmp_path, session_routes={A: ['course_requirement'], B: ['experience']},
                  allowed_prefixes=('e0e',),
                  requirement_path=str(req),
                  course_aliases={'课程甲': {'course_id': 'course-demo',
                                                  'project_id': 'course-req',
                                                  'requirement_path': str(req)}})
    # A may only ask course_requirement.
    a_ok = ad.answer_context(A, '课程「课程甲」的课程要求是什么？')
    assert a_ok['enabled'] is True and a_ok['route'] == 'course_requirement'
    assert a_ok['everos_calls'] == 1 and a_ok['writes'] == 0
    seen = ad.client.calls
    a_cross = ad.answer_context(A, '示例案例最后怎么处理的？')
    assert a_cross['enabled'] is False and a_cross['reason'] == 'route_not_allowed'
    assert (a_cross['everos_calls'], a_cross['injection_chars'], a_cross['writes']) == (0, 0, 0)
    assert ad.client.calls == seen
    # B may only ask experience.
    b_ok = ad.answer_context(B, '示例案例最后怎么处理的？')
    assert b_ok['enabled'] is True and b_ok['route'] == 'experience'
    assert b_ok['everos_calls'] == 1 and b_ok['writes'] == 0
    seen = ad.client.calls
    b_cross = ad.answer_context(B, '课程「课程甲」的课程要求是什么？')
    assert b_cross['enabled'] is False and b_cross['reason'] == 'route_not_allowed'
    assert (b_cross['everos_calls'], b_cross['injection_chars'], b_cross['writes']) == (0, 0, 0)
    assert ad.client.calls == seen
    # Other sessions never enter the adapter, even though they share the old prefix.
    assert ad.should_handle(C) is False
    for q in ('课程「课程甲」的课程要求是什么？', '示例案例最后怎么处理的？'):
        r = ad.answer_context(C, q)
        assert r['enabled'] is False and r['everos_calls'] == 0 and r['writes'] == 0
    assert ad.client.calls == seen
