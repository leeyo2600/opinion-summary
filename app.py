"""law_summary 웹판(Vercel). 화면은 PC용과 같은 파일을 쓰고, 암호를 통과해야 접근할 수 있다.

서버에 작업 상태를 두지 않는다. 브라우저(web-shim.js)가 문서·법령을 하나씩 보내고 결과를 모은다.
문서와 사용자가 입력한 키는 요청 처리에만 쓰고 저장하거나 기록하지 않는다.
"""
from io import BytesIO
from pathlib import Path
import gzip
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
import zlib

import certifi
from flask import Flask, jsonify, redirect, render_template, request, send_file, session

from lawtool import write_excel
from webapp.api import CONTEXT, OUTPUT, SSL_CONTEXT, ApiSummarizer
from webapp.departments import fetch_duties
from webapp.display import deadline_label, organization_label, package_number, unit_labels
from webapp.gpt_departments import GptDepartmentMatcher
from webapp.jobs import build_units
from webapp.llm_connection import resolve_connection
from webapp.packages import UNSUPPORTED_PDF, document_order, group_documents, read_document
from webapp.related_departments import Kure, parse_departments, read_laws, recommend, write_columns

try:  # Vercel에는 Java가 없어 패키지로 설치한 실행환경을 쓴다.
    from jdk4py import JAVA_HOME
    os.environ['PATH'] = str(Path(JAVA_HOME) / 'bin') + os.pathsep + os.environ.get('PATH', '')
except ImportError:
    pass

SSL_CONTEXT.load_verify_locations(certifi.where())
PASSWORD = os.environ.get('ACCESS_PASSWORD', '')
SECRET = os.environ.get('SESSION_SECRET', '')
if not PASSWORD or len(SECRET) < 32:
    raise RuntimeError('ACCESS_PASSWORD and SESSION_SECRET must be set')
ROOT = Path(__file__).resolve().parent
DEPARTMENTS = (ROOT / 'data' / 'departments.csv').read_bytes()
CONFIG = {'converter_jar': 'tools/converter/target/hwp-converter.jar'}
CHUNK = 5
JSON_LIMIT = 60 * 1024 * 1024
DOCUMENT_LIMIT = 100 * 1024 * 1024  # PC용 업로드 한도와 같다.
DUTIES = {}  # 공개 법령인 직제 업무분장만 잠시 재사용한다.
# 암호를 바꾸면 이전 로그인이 모두 무효가 된다.
ACCESS = hmac.new(SECRET.encode(), PASSWORD.encode(), hashlib.sha256).hexdigest()

app = Flask(__name__, static_folder='assets', static_url_path='/assets')
app.config.update(SECRET_KEY=SECRET, MAX_CONTENT_LENGTH=4_500_000, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE='Strict', SESSION_COOKIE_SECURE=bool(os.environ.get('VERCEL')))


def allowed():
    return hmac.compare_digest(str(session.get('access', '')), ACCESS)


@app.before_request
def gate():
    # 로그인 화면에 필요한 스타일과 글꼴만 예외로 둔다.
    if request.path in ('/login', '/assets/html.css') or (
            request.path.startswith('/assets/fonts/') and '..' not in request.path):
        return None
    if not allowed():
        if request.path.startswith('/web/'):
            return jsonify(error='접속 시간이 지났습니다. 새로고침한 뒤 암호를 다시 입력해주세요.'), 401
        return redirect('/login')
    if request.method == 'POST' and not hmac.compare_digest(
            str(session.get('csrf', '')).encode(), request.headers.get('X-CSRF-Token', '').encode()):
        return jsonify(error='화면을 새로고침한 뒤 다시 시도해주세요.'), 403


@app.after_request
def response_headers(response):
    if not request.path.startswith('/assets/'):
        response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Content-Security-Policy'] = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    return response


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error='한 번에 보낼 수 있는 용량(4MB)을 넘었습니다.'), 413


@app.errorhandler(ValueError)
def invalid(error):
    # 이 앱의 ValueError 문구는 키와 원문을 담지 않는 사용자 안내다.
    return jsonify(error=str(error)), 400


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET':
        return redirect('/') if allowed() else render_template('login.html', error='')
    if hmac.compare_digest(request.form.get('password', '').strip().encode(), PASSWORD.encode()):
        session.clear()
        session.update(access=ACCESS, csrf=secrets.token_urlsafe(32))
        return redirect('/', 303)
    time.sleep(1)
    return render_template('login.html', error='암호가 맞지 않습니다.'), 401


@app.get('/')
def index():
    return render_template('index.html', csrf=session['csrf'])


@app.get('/departments')
def departments_page():
    return render_template('departments.html', csrf=session['csrf'])


def unpacked(data, limit):
    """gzip을 크기 제한 안에서 푼다."""
    with gzip.GzipFile(fileobj=BytesIO(data)) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError
    return raw


def body():
    """브라우저가 gzip으로 줄여 보낸 JSON을 크기 제한 안에서 읽는다."""
    try:
        data = json.loads(unpacked(request.get_data(), JSON_LIMIT))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, EOFError, zlib.error, ValueError):
        raise ValueError('요청 형식을 확인해주세요.') from None


def key(data, name, env, label):
    """입력한 키가 없으면 서버의 기본 키를 쓴다. 값은 응답에 내보내지 않는다."""
    value = data.get(name)
    value = (value if isinstance(value, str) else '').strip() or os.environ.get(env, '').strip()
    if not value or len(value) > 4096 or any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise ValueError(f'{label}를 공백 없이 입력해주세요.')
    return value


def strings(values):
    return isinstance(values, list) and all(isinstance(value, str) for value in values)


@app.post('/web/document')
def document():
    upload = request.files.get('file')
    name = request.form.get('name', '')
    if not upload or Path(name).suffix.lower() not in ('.pdf', '.hwp', '.hwpx'):
        raise ValueError('문서 파일을 확인해주세요.')
    data = upload.read()
    if request.form.get('packed') == 'gzip':  # 4MB가 넘는 문서는 그림을 비우고 압축해 보낸다(web-shim.js).
        try:
            data = unpacked(data, DOCUMENT_LIMIT)
        except (OSError, EOFError, zlib.error, ValueError):
            raise ValueError('문서 파일을 확인해주세요.') from None
    doc = {'name': name, 'data': data}
    try:
        with tempfile.TemporaryDirectory(prefix='law_web_') as folder:
            kind = read_document(doc, 0, Path(folder), CONFIG)
    except Exception as error:
        return jsonify(issue=type(error).__name__ + ': ' + str(error)[:500])
    if kind == 'unsupported':
        return jsonify(issue=UNSUPPORTED_PDF, unsupported=True)
    # 공문 원문은 이후 단계에 필요하지 않아 메타정보만 돌려준다.
    return jsonify(kind=kind, doc={field: value for field, value in doc.items() if field not in ('data', 'text', 'name')})


@app.post('/web/group')
def group():
    data = body()
    issues, docs, groups = [], [], []
    try:
        for number, item in enumerate(data['docs']):
            if not strings(item['scope']) or not isinstance(item['name'], str):
                raise ValueError('문서 정보 형식을 확인해주세요.')
            docs.append({**item['doc'], 'kind': item['kind'], 'name': item['name'], 'scope': tuple(item['scope']),
                         'source': ' / '.join((*item['scope'], item['name'])), 'number': number})
        docs.sort(key=document_order)
        failed = [tuple(scope) for scope in data['failed_scopes']]
        ordered = group_documents([doc for doc in docs if doc['kind'] == 'letter'],
                                  [doc for doc in docs if doc['kind'] == 'bill'], failed, issues)
    except (KeyError, TypeError):
        raise ValueError('문서 정보 형식을 확인해주세요.') from None
    for item in ordered:
        try:
            units, warnings = build_units(item)
            issues.extend(warnings)
            letter = item['letter']
            groups.append({
                'name': item['name'],
                'agency': organization_label(letter['agency'], letter['department']) if letter else '',
                'deadline': deadline_label(letter['deadline']) if letter else '',
                'units': [{'law': unit['law'], 'label': label, 'documents': [doc['number'] for doc in unit['documents']],
                           'main': '\n'.join(dict.fromkeys(unit['sections']))}
                          for unit, label in zip(units, unit_labels(units, package_number(item)))]})
        except Exception as error:
            groups.append({'name': item['name'], 'units': [], 'error': str(error) if isinstance(error, ValueError)
                           else '문서 처리 실패: ' + type(error).__name__})
    return jsonify(groups=groups, issues=issues)


@app.post('/web/summarize')
def summarize():
    data = body()
    api_key = key(data, 'api_key', 'BIZROUTER_API_KEY', 'BizRouter API 키')
    if data.get('consent') is not True:
        raise ValueError('외부 전송 동의를 확인해주세요.')
    if not all(isinstance(data.get(name), str) for name in ('law', 'main', 'text')):
        raise ValueError('요약할 자료 형식을 확인해주세요.')
    connection = resolve_connection()
    engine = ApiSummarizer(connection.base_url, api_key, connection.model, CONTEXT, OUTPUT, connection.token_field)
    return jsonify(items=engine.summarize_document(data['text'], data['law'], data['main']))


@app.post('/web/department')
def department():
    data = body()
    api_key = key(data, 'api_key', 'BIZROUTER_API_KEY', 'BizRouter API 키')
    law_oc = key(data, 'law_oc', 'LAW_API_KEY', '국가법령정보 API 키')
    if data.get('consent') is not True or not isinstance(data.get('law'), str) or not strings(data.get('items')):
        raise ValueError('요약 자료 형식을 확인해주세요.')
    connection = resolve_connection()
    engine = ApiSummarizer(connection.base_url, api_key, connection.department_model, CONTEXT, OUTPUT, connection.token_field)
    if time.time() - DUTIES.get('time', 0) > 3600 or DUTIES.get('oc') != law_oc:
        DUTIES.update(data=fetch_duties(law_oc), oc=law_oc, time=time.time())
    matcher = GptDepartmentMatcher(law_oc, engine, law_data=DUTIES['data'])
    return jsonify(department=matcher.match(data['law'], data['items'])[0])


def excel(stream):
    stream.seek(0)
    return send_file(stream, as_attachment=True, download_name='result.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.post('/web/summary-export')
def summary_export():
    rows = body().get('rows')
    if not isinstance(rows, list) or not rows or not all(strings(row) and len(row) == 5 for row in rows):
        raise ValueError('결과 형식을 확인해주세요.')
    stream = BytesIO()
    write_excel(rows, stream, headers=['법령명', '주요내용', '소관기관', '제출기한', '비고(소관부서)'])
    return excel(stream)


def workbook_upload():
    upload = request.files.get('workbook')
    if not upload:
        raise ValueError('법령 요약 엑셀(.xlsx) 파일을 선택해주세요.')
    return read_laws(upload.read())


@app.post('/web/laws')
def laws():
    table = request.files.get('departments')
    count = len(parse_departments(table.read() if table else DEPARTMENTS))
    return jsonify(laws=workbook_upload()[2], chunk=CHUNK, department_count=count)


@app.post('/web/recommend')
def recommend_chunk():
    data = body()
    api_key = key(data, 'api_key', 'BIZROUTER_API_KEY', 'BizRouter API 키')
    kure_key = key(data, 'kure_key', 'KURE_API_KEY', 'KURE API 키')
    if data.get('consent') is not True:
        raise ValueError('외부 전송 동의를 확인해주세요.')
    items, table = data.get('laws'), data.get('departments')
    if (not isinstance(items, list) or not 1 <= len(items) <= CHUNK or not all(
            isinstance(law, dict) and type(law.get('row')) is int
            and all(isinstance(law.get(name), str) for name in ('법령명', '소관기관', '주요내용')) for law in items)):
        raise ValueError('법령 자료 형식을 확인해주세요.')
    departments = parse_departments(table.encode() if isinstance(table, str) and table else DEPARTMENTS)
    return jsonify(results=[{'row': law['row'], 'values': values, 'error': error} for law, values, error in
                            recommend(items, departments, Kure(kure_key), api_key, resolve_connection())])


@app.post('/web/departments-export')
def departments_export():
    book, sheet, items = workbook_upload()
    try:
        results = {entry['row']: entry['values'] for entry in json.loads(request.form.get('results', ''))}
        valid = results and set(results) <= {law['row'] for law in items} and all(
            strings(values) and len(values) == 5 for values in results.values())
    except (KeyError, TypeError, json.JSONDecodeError):
        valid = False
    if not valid:
        raise ValueError('결과 형식을 확인해주세요.')
    write_columns(sheet, results)
    stream = BytesIO()
    book.save(stream)
    return excel(stream)
