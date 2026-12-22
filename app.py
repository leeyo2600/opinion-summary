"""law_summary 웹판(Vercel). 화면은 PC용과 같은 파일을 쓰고, 암호를 통과해야 접근할 수 있다.

서버에 작업 상태를 두지 않는다. 브라우저(web-shim.js)가 문서·법령을 하나씩 보내고 결과를 모은다.
문서는 요청 처리에만 쓰고 저장하거나 기록하지 않는다. API 키는 Vercel 환경변수에서만 읽는다.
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
from webapp.display import deadline_label, organization_label, package_number, unit_labels
from webapp.jobs import EXCEL_HEADERS, EXCEL_WIDTHS, build_units
from webapp.llm_connection import resolve_connection
from webapp.packages import UNSUPPORTED_PDF, document_order, group_documents, read_document
from webapp.related_departments import NONE, Kure, parse_departments, recommend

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
DEPARTMENTS = parse_departments((ROOT / 'data' / 'departments.csv').read_bytes())
CONFIG = {'converter_jar': 'tools/converter/target/hwp-converter.jar'}
CHUNK = 5
JSON_LIMIT = 60 * 1024 * 1024
DOCUMENT_LIMIT = 100 * 1024 * 1024  # PC용 업로드 한도와 같다.
# 암호를 바꾸면 이전 로그인이 모두 무효가 된다.
ACCESS = hmac.new(SECRET.encode(), PASSWORD.encode(), hashlib.sha256).hexdigest()

app = Flask(__name__, static_folder='assets', static_url_path='/assets')
# 화면 파일 주소에 내용 해시를 붙여, 배포 후 브라우저가 예전 스크립트를 캐시에서 쓰지 않게 한다.
ASSET_VERSION = hashlib.sha256(b''.join(
    (ROOT / 'assets' / name).read_bytes() for name in ('html.css', 'html.js', 'web-shim.js'))).hexdigest()[:12]
app.jinja_env.globals['asset_version'] = ASSET_VERSION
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


def key(env, label):
    """API 키는 Vercel 환경변수에서만 읽는다. 값은 응답에 내보내지 않는다."""
    value = os.environ.get(env, '').strip()
    if not value or len(value) > 4096 or any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise ValueError(f'서버에 {label}가 설정되지 않았습니다. 관리자에게 문의해주세요.')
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
                'units': [{'law': unit['law'], 'serial': serial, 'label': label,
                           'documents': [doc['number'] for doc in unit['documents']],
                           'main': '\n'.join(dict.fromkeys(unit['sections']))}
                          for unit, (serial, label) in zip(units, unit_labels(units, package_number(item)))]})
        except Exception as error:
            groups.append({'name': item['name'], 'units': [], 'error': str(error) if isinstance(error, ValueError)
                           else '문서 처리 실패: ' + type(error).__name__})
    return jsonify(groups=groups, issues=issues)


@app.post('/web/summarize')
def summarize():
    data = body()
    api_key = key('BIZROUTER_API_KEY', 'BizRouter API 키')
    if data.get('consent') is not True:
        raise ValueError('외부 전송 동의를 확인해주세요.')
    if not all(isinstance(data.get(name), str) for name in ('law', 'main', 'text')):
        raise ValueError('요약할 자료 형식을 확인해주세요.')
    connection = resolve_connection()
    engine = ApiSummarizer(connection.base_url, api_key, connection.model, CONTEXT, OUTPUT, connection.token_field)
    return jsonify(items=engine.summarize_document(data['text'], data['law'], data['main']))


@app.post('/web/department')
def department():
    """소관부서 추천: KURE 1차 추천(임베딩+재순위) 후 LLM이 후보 안에서 최대 2개를 확정한다."""
    data = body()
    api_key = key('BIZROUTER_API_KEY', 'BizRouter API 키')
    kure_key = key('KURE_API_KEY', 'KURE API 키')
    if (data.get('consent') is not True or not all(isinstance(data.get(name), str) for name in ('law', 'agency'))
            or not strings(data.get('items'))):
        raise ValueError('요약 자료 형식을 확인해주세요.')
    if not data['items']:
        raise ValueError('부서 추천에 사용할 주요내용이 없습니다.')
    law = {'row': 0, '법령명': data['law'], '소관기관': data['agency'],
           '주요내용': '\n'.join(f'- {item}' for item in data['items'])}
    _, values, error = next(recommend([law], DEPARTMENTS, Kure(kure_key), api_key, resolve_connection()))
    if error:
        raise ValueError(error)
    # law_summary와 같은 표기: 관련부서가 없으면 '없음', 여러 부서는 줄을 바꿔 적는다.
    final = values[0]
    return jsonify(department='\n'.join(final.split(', ')) if final and final != NONE else '없음')


def excel(stream):
    stream.seek(0)
    return send_file(stream, as_attachment=True, download_name='result.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.post('/web/summary-export')
def summary_export():
    rows = body().get('rows')
    if not isinstance(rows, list) or not rows or not all(strings(row) and len(row) == len(EXCEL_HEADERS) for row in rows):
        raise ValueError('결과 형식을 확인해주세요.')
    stream = BytesIO()
    write_excel(rows, stream, headers=EXCEL_HEADERS, widths=EXCEL_WIDTHS, center_columns=(1,))
    return excel(stream)
