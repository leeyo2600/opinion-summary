"""문서 읽기, 공문 메타정보 추출, 공문-법안 연결."""
import io
import re
from datetime import date
from pathlib import Path
from pypdf import PdfReader
from lawtool import read_hwpx, convert_hwp, ReviewRequired


def natural_key(value):
    """Compare digit runs numerically (2 before 10), preserving stable ties."""
    return tuple((1, int(part)) if part.isdecimal() else (0, part.casefold())
                 for part in re.split(r'(\d+)', value) if part)


def document_order(doc):
    # The first scope component is an upload index or 'loose', not a filename.
    # Keep real archive/folder hierarchy; never sort by the synthetic index.
    parts=tuple(doc.get('scope', ()))[1:]+(doc['name'],)
    return tuple(natural_key(part) for part in parts)


# 공문 상단에 기관명이 한 줄로 따로 추출되지 않는 경우(로고 이미지, 슬로건과 같은 줄 등)를 위한 보완.
KNOWN_AGENCIES=('금융위원회','공정거래위원회','국민권익위원회','개인정보보호위원회','원자력안전위원회',
                '방송통신위원회','방송미디어통신위원회','국가인권위원회','중앙선거관리위원회')


def agency_fallback(header,text):
    head=re.sub(r'\s+','',header)
    # 1) 상단(수신 이전)에 알려진 위원회명이 포함된 경우
    for name in KNOWN_AGENCIES:
        if name in head: return [name]
    # 2) 하단 발신명의: '금융위원회위원장', '○○부장관', '○○청장', '○○처장'
    signer=[]
    for line in text.splitlines():
        match=re.fullmatch(r'([가-힣\s]{2,30}?(?:위원회|부|청|처))\s*(?:위원장|장관|청장|처장)\s*',line.strip())
        if match: signer.append(re.sub(r'\s+','',match.group(1)))
    if signer: return [signer[-1]]
    return []


def metadata(text):
    compact=re.sub(r'\s+','',text)
    title=re.search(r'제목(.*?)(?:1\.|귀\s*기관)',text,re.S)
    laws=re.findall(r'[「｢]([^」｣]+)[」｣]',title.group(1) if title else '')
    laws=[re.sub(r'\s+',' ',x).strip() for x in laws]
    header=text.split('수신',1)[0]
    sender=[re.sub(r'\s+','',line) for line in header.splitlines() if re.fullmatch(r'[가-힣\s]+(?:부|청|처|원|위원회)\s*',line.strip())]
    if not sender:
        sender=agency_fallback(header,text)
    department=re.search(r'시행([가-힣A-Za-z0-9]+)-\d+',compact)
    suffix=r'(?:\([월화수목금토일]\))?(?:(\d{1,2}):(\d{2}))?까지'
    matches=re.findall(r'(?<!\d)(20\d{2}|\d{2})[.년](\d{1,2})[.월](\d{1,2})[.일]?'+suffix,compact)
    inferred=False
    if not matches:
        issued=re.search(r'시행[^()]+\((20\d{2})[.년]',compact)
        short=re.findall(r'(?<!\d)(\d{1,2})월(\d{1,2})일'+suffix,compact)
        if issued and short:
            matches=[(issued.group(1),m,d,h,minute) for m,d,h,minute in short]
            inferred=True
    dates=[]
    for y,m,d,h,minute in matches:
        try:
            value=date(int(y) if len(y)==4 else 2000+int(y),int(m),int(d)).isoformat()
            if h:
                if int(h)>23 or int(minute)>59: continue
                value+=f' {int(h):02d}:{int(minute):02d}'
            dates.append(value)
        except ValueError: pass
    dates=list(dict.fromkeys(dates))
    warnings=[] if len(dates)==1 else ['제출기한 확인 필요']
    if inferred: warnings.append('제출기한 연도는 공문 시행연도로 보완: 연말·연초 문서는 검토 필요')
    return {'law':laws[0] if laws else '', 'laws':laws,
            'agency':sender[-1] if sender else '',
            'department':department.group(1) if department else '',
            'deadline':dates[0] if len(dates)==1 else '',
            'warnings':warnings}


def read_document(doc,index,folder,cfg):
    """Read one document in place and return its kind: letter, bill or unsupported."""
    suffix=Path(doc['name']).suffix.lower()
    if b'DRM' in doc['data'][:128]:
        raise ReviewRequired('DRM 보호 문서입니다. 보호 해제된 원문이 필요하며 이 파일은 건너뜁니다.')
    if suffix=='.pdf':
        reader=PdfReader(io.BytesIO(doc['data']))
        text='\n'.join(page.extract_text() or '' for page in reader.pages)
        if not text.strip(): raise ReviewRequired('이미지 PDF는 OCR 필요')
        if '수신' in text and '제목' in text and '시행' in text:
            doc.update(metadata(text)); doc['text']=text
            return 'letter'
        lines=[line.strip() for line in text.splitlines() if line.strip()]
        # 국회 의안원문 PDF(제안이유 및 주요내용, 대표발의)는 법안 본문으로 읽는다.
        if re.search(r'제안\s*이유\s*및\s*주요\s*내용|의원\s*대표\s*발의|의\s*안\s*번\s*호','\n'.join(lines[:40])):
            doc['lines']=lines
            return 'bill'
        if re.search(r'입법\s*예고|행정\s*예고',text):
            doc['lines']=lines
            doc['role']='support'
            return 'bill'
        return 'unsupported'
    # 확장자와 실제 형식이 다른 파일(예: 이름은 .hwpx인데 구형 HWP)은 파일 내용으로 판단한다.
    if doc['data'][:4]==b'\xd0\xcf\x11\xe0': suffix='.hwp'
    elif doc['data'][:2]==b'PK': suffix='.hwpx'
    path=Path(folder)/f'source_{index}{suffix}'; path.write_bytes(doc['data'])
    target=convert_hwp(path,folder,cfg) if suffix=='.hwp' else path
    doc['lines']=read_hwpx(target)
    return 'bill'


UNSUPPORTED_PDF='지원하지 않는 PDF 자료입니다. 공문 및 입법·행정예고 PDF만 처리합니다.'


def group_documents(letters,bills,failed_scopes,issues):
    """Link each bill to its consultation letter by package scope."""
    groups={}
    for bill in bills:
        candidates=[letter for letter in letters if bill['scope'][:len(letter['scope'])]==letter['scope']]
        # Never attach a parent/other letter after a nearer letter failed to read.
        nearest_valid=max((len(x['scope']) for x in candidates),default=0)
        if any(bill['scope'][:len(scope)]==scope and len(scope)>=nearest_valid for scope in failed_scopes):
            candidates=[]
        if candidates:
            depth=max(len(x['scope']) for x in candidates)
            candidates=[x for x in candidates if len(x['scope'])==depth]
            if len(candidates)>1:
                compact=re.sub(r'\s+','','\n'.join(bill['lines'])+bill['name'])
                candidates=[x for x in candidates if x['law'] and re.sub(r'\s+','',x['law']) in compact]
            if len(candidates)!=1:
                issues.append({'file':bill['source'],'error':'공문-법안 연결 확인 필요: 이 문서는 건너뛰었습니다.'})
                continue
            letter=candidates[0]
            # A unique letter in the same package establishes metadata lineage;
            # actual law names come from the attached bill, not only the letter title.
            key=letter['source']
        else:
            letter=None; key=bill['source']
        group=groups.setdefault(key,{'name':key,'letter':letter,'documents':[]})
        group['documents'].append(bill)
    for letter in letters:
        if letter['source'] not in groups:
            issues.append({'file':letter['source'],'error':'공문에 연결된 읽을 수 있는 법안이 없습니다.'})
    ordered=sorted(groups.values(),key=lambda group: document_order(group['letter'])
                   if group['letter'] else min(document_order(doc) for doc in group['documents']))
    return ordered


def representative(lines):
    names=re.findall(r'([가-힣\u3400-\u9fff]{2,5})\s*의원\s*대표\s*발의','\n'.join(lines))
    names=list(dict.fromkeys(names))
    return names[0] if len(names)==1 else ''
