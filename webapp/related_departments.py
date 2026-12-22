"""소관부서 추천: KURE 1차 추천(임베딩+재순위) 후 LLM이 후보 안에서 최대 2개를 확정한다.

바탕화면 '관련부서찾기'의 fill_departments.py / llm_review.py 방식을 옮긴 것이다.
내장 실행환경에 맞춰 numpy·pandas 없이 동작하고, LLM은 앱의 BizRouter 연결을 사용한다.
"""
import csv
import hashlib
import json
import re
import time
from io import StringIO
from math import sumprod

import httpx

from webapp.api import OUTPUT, SSL_CONTEXT
from webapp.api_errors import http_error_message

KURE_URL = 'https://kure.kullm.ai/api/v1'
DENSE_MODEL = 'kure-v3-20261016'
SPARSE_MODEL = 'kure-sparse-base-20261016'
RERANK_MODEL = 'kure-reranker-nano-20261016'
DEFAULT_TPM = 200000  # 원문 저장에 동의하지 않은 계정의 기본 한도
TOPK, TOP_N, CANDIDATES = 15, 2, 10
NONE = '해당없음'

SYSTEM = """당신은 행정안전부 법령 협의 담당자입니다.
다른 부처(또는 행안부)가 제·개정하는 법령의 주요내용을 보고, 행정안전부 안에서 의견을 내거나 검토해야 할 관련부서를 고릅니다.

판단 기준
- 법령 내용이 해당 부서의 '업무기능'에 실제로 영향을 주거나, 그 부서가 소관하는 제도·사무와 직접 연결될 때만 관련부서로 봅니다.
- 단어가 겹친다는 이유만으로 고르지 않습니다(예: '보상금'이라는 단어만으로 상훈 업무와 연결하지 않음).
- 관련도가 높은 순서로 최대 2개를 고릅니다. 1개만 명확하면 1개만, 행안부에 관련부서가 없으면 빈 목록과 해당없음=true로 답합니다.
- 반드시 제시된 후보 중에서만 고릅니다.
- 이유는 법령 내용과 부서 업무기능을 연결해 한두 문장으로 씁니다."""


def parse_departments(data):
    """부서 CSV(관련부서, 업무기능)를 읽는다."""
    for encoding in ('utf-8-sig', 'cp949'):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError('부서 CSV의 글자 인코딩을 확인해주세요. (UTF-8 또는 CP949)')
    try:
        reader = csv.DictReader(StringIO(text, newline=''))
        if not {'관련부서', '업무기능'} <= set(reader.fieldnames or []):
            raise ValueError("부서 CSV에 '관련부서'와 '업무기능' 열이 필요합니다.")
        rows = [((row['관련부서'] or '').strip(), (row['업무기능'] or '').strip()) for row in reader]
    except csv.Error:
        raise ValueError('부서 CSV 형식을 확인해주세요.') from None
    rows = [row for row in rows if any(row)]
    if not rows or not all(name and duty for name, duty in rows):
        raise ValueError('부서 CSV에 부서명 또는 업무기능이 빈 행이 있습니다.')
    if len({name for name, _ in rows}) != len(rows):
        raise ValueError('부서 CSV에 같은 부서명이 두 번 이상 있습니다.')
    return rows


def law_query(name, content):
    name = re.sub(r'\([^)]*의원\)', '', name).strip()
    body = re.sub(r'^\s*-\s*', '', content, flags=re.M).replace('\n', ' ')
    return f'{name}: {body}'


def post(url, key, payload, *, service, attempts=6, check=None, timeout=120):
    """429·5xx만 재시도한다. 예외 문구에 키나 문서 내용을 담지 않는다."""
    for attempt in range(attempts):
        try:
            response = httpx.post(url, json=payload, headers={'Authorization': 'Bearer ' + key},
                                  timeout=timeout, follow_redirects=False, verify=SSL_CONTEXT)
        except httpx.TimeoutException:
            raise ValueError(f'{service} 응답 시간 초과: 네트워크 상태를 확인하고 다시 시도하세요.') from None
        except httpx.HTTPError:
            raise ValueError(f'{service} 연결 실패: 인터넷·방화벽·프록시 설정을 확인하세요.') from None
        if check:
            check(response)
        if (response.status_code == 429 or response.status_code >= 500) and attempt < attempts - 1:
            try:
                wait = float(response.headers.get('retry-after', ''))
            except ValueError:
                wait = 2 ** attempt * 2
            time.sleep(min(max(wait, 0), 90))
            continue
        return response


class Kure:
    pause = 1.0  # 분당 60회 한도
    _departments = {}  # 부서표 벡터만 실행 중 재사용한다. 법령 내용은 보관하지 않는다.

    def __init__(self, key):
        self.key = key
        self.tokens = 0

    @staticmethod
    def _check_no_store(response):
        limit = response.headers.get('x-ratelimit-limit-tokens', '')
        if limit.isdigit() and int(limit) > DEFAULT_TPM:
            raise ValueError("KURE 계정이 '원문 저장 동의' 상태로 보여 중단했습니다. KURE 대시보드에서 동의를 해제한 뒤 다시 실행하세요.")

    def _post(self, path, payload):
        response = post(KURE_URL + path, self.key, payload, service='KURE API', check=self._check_no_store)
        if response.status_code in (401, 403):
            raise ValueError('KURE API 키 또는 사용 권한을 확인해주세요.')
        if response.status_code != 200:
            raise ValueError(f'KURE API 오류(HTTP {response.status_code}): 잠시 후 다시 시도해주세요.')
        try:
            data = response.json()
            self.tokens += data.get('usage', {}).get('total_tokens', 0)
        except (ValueError, AttributeError, TypeError):
            raise ValueError('KURE API 응답 형식 오류') from None
        time.sleep(self.pause)
        return data

    def _batched(self, path, texts, payload, read):
        found = []
        for start in range(0, len(texts), 8):  # 요청당 최대 8개
            part = texts[start:start + 8]
            data = self._post(path, {**payload, 'input': part})
            try:
                rows = [read(entry) for entry in sorted(data['data'], key=lambda entry: entry['index'])]
            except (KeyError, TypeError):
                raise ValueError('KURE API 응답 형식 오류') from None
            if len(rows) != len(part):
                raise ValueError('KURE API 응답 개수 오류')
            found += rows
        return found

    def embed(self, texts, kind):
        return self._batched('/embeddings', texts, {'model': DENSE_MODEL, 'input_type': kind, 'dimensions': 2048},
                             lambda entry: entry['embedding'])

    def sparse(self, texts, kind):
        return self._batched('/sparse-embeddings', texts, {'model': SPARSE_MODEL, 'input_type': kind},
                             lambda entry: dict(zip(entry['indices'], entry['values'])))

    def departments(self, documents):
        digest = hashlib.sha256(json.dumps(documents, ensure_ascii=False).encode()).hexdigest()
        if digest not in self._departments:
            vectors = self.embed(documents, 'document'), self.sparse(documents, 'document')
            self._departments.clear()
            self._departments[digest] = vectors
        return self._departments[digest]

    def rerank(self, query, documents):
        data = self._post('/rerank', {'model': RERANK_MODEL, 'query': query, 'documents': documents})
        try:
            scores = {result['index']: result['relevance_score'] for result in data['results']}
            return [scores[index] for index in range(len(documents))]
        except (KeyError, TypeError):
            raise ValueError('KURE 재순위 응답 형식 오류') from None


def order(scores):
    return sorted(range(len(scores)), key=lambda index: -scores[index])


def ranks(scores):
    result = [0] * len(scores)
    for rank, index in enumerate(order(scores), 1):
        result[index] = rank
    return result


def first_pass(dense, sparse, rerank):
    """dense 상위 15 ∪ sparse 상위 15를 재정렬하고, dense 순위와 RRF로 합친다."""
    pool = sorted(set(order(dense)[:TOPK]) | set(order(sparse)[:TOPK]))
    scores = [-1.0] * len(dense)
    for index, score in zip(pool, rerank(pool)):
        scores[index] = score
    fused = [1 / (60 + a) + 1 / (60 + b) for a, b in zip(ranks(dense), ranks(scores))]
    best = max(dense)
    confidence = '높음' if best >= 0.12 else '보통' if best >= 0.08 else '낮음(검토필요)'
    return order(fused), scores, confidence


def review_schema(names):
    pick = {'type': 'object', 'additionalProperties': False, 'required': ['부서', '이유'],
            'properties': {'부서': {'type': 'string', 'enum': names}, '이유': {'type': 'string'}}}
    return {'type': 'json_schema', 'json_schema': {'name': 'dept_review', 'strict': True, 'schema': {
        'type': 'object', 'additionalProperties': False, 'required': ['관련부서', '해당없음', '신뢰도', '검토의견'],
        'properties': {'관련부서': {'type': 'array', 'maxItems': 2, 'items': pick}, '해당없음': {'type': 'boolean'},
                       '신뢰도': {'type': 'string', 'enum': ['높음', '보통', '낮음']}, '검토의견': {'type': 'string'}}}}}


def review_message(law, top, confidence, candidates):
    listed = '\n'.join(f'{number}. {name}: {duty}' for number, (name, duty) in enumerate(candidates, 1))
    return (f"[법령명] {law['법령명']}\n[소관기관] {law['소관기관']}\n[제안이유 및 주요내용]\n{law['주요내용']}\n\n"
            f"[1차 자동추천] {', '.join(top)} (신뢰도 {confidence})\n\n"
            f'[후보 부서와 업무기능]\n{listed}\n\n'
            '1차 자동추천이 맞는지 검토하고, 최종 관련부서를 JSON으로 답하세요.')


def review(connection, key, law, top, confidence, candidates):
    names = [name for name, _ in candidates]
    url = connection.base_url.rstrip('/') + '/chat/completions'
    payload = {'model': connection.department_model, 'response_format': review_schema(names),
               'messages': [{'role': 'system', 'content': SYSTEM},
                            {'role': 'user', 'content': review_message(law, top, confidence, candidates)}],
               connection.token_field: OUTPUT}
    response = post(url, key, payload, service='BizRouter API', attempts=4, timeout=180)
    if response.status_code != 200:
        raise ValueError(http_error_message(response, url, connection.department_model, key))
    try:
        choice = response.json()['choices'][0]
        if choice['finish_reason'] != 'stop':
            raise ValueError()
        answer = json.loads(choice['message']['content'])
        picks = {}
        for pick in answer['관련부서']:
            if pick['부서'] not in names:
                raise ValueError()
            picks.setdefault(pick['부서'], str(pick['이유']))
        # 빈 목록과 해당없음 표시가 어긋난 답은 판정으로 쓰지 않는다.
        if bool(picks) == bool(answer['해당없음']):
            raise ValueError()
        return list(picks.items())[:TOP_N], str(answer['신뢰도']), str(answer['검토의견'])
    except (ValueError, KeyError, IndexError, TypeError):
        raise ValueError('LLM 검토 응답 형식 오류: 1차 추천을 참고해 직접 확인해주세요.') from None


def change_label(final, top):
    if final == top:
        return '동일'
    if not final:
        return '해당없음 판정'
    if set(final) == set(top):
        return '순서변경'
    if set(final) <= set(top):
        return '1차 중 일부만 유지'
    return '일부 교체' if set(final) & set(top) else '전부 교체'


def recommend(laws, departments, kure, api_key, connection, notify=lambda number, message: None):
    """법령마다 (법령, 결과 열 5개, 오류 문구)를 차례로 반환한다. 한 법령의 오류는 다음 법령에 영향을 주지 않는다."""
    documents = [f'{name}: {duty}' for name, duty in departments]
    queries = [law_query(law['법령명'], law['주요내용']) for law in laws]
    notify(0, f'부서 {len(departments)}개 업무기능 분석 중')
    dense_documents, sparse_documents = kure.departments(documents)
    notify(0, '법령 주요내용 분석 중')
    dense_queries, sparse_queries = kure.embed(queries, 'query'), kure.sparse(queries, 'query')
    for number, law in enumerate(laws):
        notify(number, law['법령명'])
        final = first = changed = confidence = opinion = error_message = ''
        try:
            dense = [sumprod(dense_queries[number], vector) for vector in dense_documents]
            sparse = [sum(value * vector.get(key, 0.0) for key, value in sparse_queries[number].items())
                      for vector in sparse_documents]
            ranked, _, kure_confidence = first_pass(
                dense, sparse, lambda pool: kure.rerank(queries[number], [documents[index] for index in pool]))
            top = [departments[index][0] for index in ranked[:TOP_N]]
            first = f"{', '.join(top)} (신뢰도 {kure_confidence})"
            picks, confidence, comment = review(connection, api_key, law, top, kure_confidence,
                                                [departments[index] for index in ranked[:CANDIDATES]])
            names = [name for name, _ in picks]
            final = ', '.join(names) or NONE
            changed = change_label(names, top)
            opinion = ' | '.join(filter(None, (' / '.join(f'{name}: {why}' for name, why in picks), comment)))
        except Exception as error:
            error_message = str(error) if isinstance(error, ValueError) else '처리 실패: ' + type(error).__name__
            changed, opinion = '처리 오류', error_message
        yield law, (final, first, changed, confidence, opinion), error_message
