"""문서 묶음을 요약 단위(법령·의원안별 한 행)로 나누고, 엑셀 열 형식을 정한다."""
import re
from lawtool import find_sections, TITLE, ReviewRequired, join_split_titles
from webapp.packages import representative, document_order

EXCEL_HEADERS=['연번','법령명','제안이유 및 주요내용','소관기관','제출기한','비고']
EXCEL_WIDTHS=[8,38,105,22,20,25]


def document_targets(lines):
    """Use sections for identifying laws only, never for limiting source content."""
    lines=join_split_titles(lines)
    try:
        return list(dict.fromkeys(section['law'] for section in find_sections(lines)))
    except ReviewRequired:
        titles=[]
        for line in lines:
            if re.match(r'^\s*[-*◦•·]',line): continue
            match=TITLE.fullmatch(line.replace('｢','「').replace('｣','」'))
            if match: titles.append(match.group('law').strip())
        titles=list(dict.fromkeys(titles))
        if len(titles)!=1:
            raise ReviewRequired('문서 전체의 요약 대상 법령을 확정하지 못했습니다. 원문 검토가 필요합니다.')
        return titles


def fallback_law(group):
    """본문의 제목이 법령명 형식(…법, …시행령, …고시 등)이 아닌 법안(예: …기준, …총정원령)의 이름.
    공문 제목의 「…」(첫 번째), 없으면 첨부 파일명의 「…」에서 가져온다."""
    letter=group.get('letter') or {}
    names=[letter.get('law','')]+[match for doc in group['documents']
                                  for match in re.findall(r'[「｢『]([^」｣』]+)[」｣』]',doc['name'])]
    for name in names:
        name=re.sub(r'\s+',' ',name or '').strip()
        name=re.sub(r'\s*\(안\)$','',name)
        name=re.sub(r'\s*(?:(?:일부|전부)\s*)?(?:개정|제정|폐지)\s*(?:법률|령|규칙|고시|훈령|예규)?\s*\(?안\)?$','',name).strip()
        if len(name)>=2: return name
    return ''


def build_units(group):
    """One row per law and distinct parliamentary bill; keep its source lineage."""
    units={}; unresolved=[]
    for doc in sorted(group['documents'],key=lambda d:(d.get('role')=='support',document_order(d))):
        try:
            sections=find_sections(doc['lines'])
        except ReviewRequired: sections=[]
        try: laws=document_targets(doc['lines'])
        except ReviewRequired:
            unresolved.append(doc); continue
        laws=[law for law in laws if not re.match(r'^\s*[-*◦•·]',law) and not re.fullmatch(r'(?:일부|전부)?(?:개정|제정)(?:법률|법|령|규칙)',law)]
        if not laws:
            unresolved.append(doc); continue
        member=''
        if len(laws)==1:
            # 본문에 없으면 ZIP/폴더/파일명(예: '16. 강승규의원 대표발의')에서 찾는다.
            member=representative(doc['lines']) or representative([' '.join(tuple(doc.get('scope',()))[1:]+(doc['name'],))])
        number=''
        if member:
            match=re.search(r'의안번호(\d{4,8})',re.sub(r'\s+','',''.join(doc['lines'][:35])))
            number=match.group(1) if match else doc['source']
        for law in laws:
            # Exclude generic heading fragments which are not real law names.
            if re.fullmatch(r'(?:일부|전부)?(?:개정|제정)(?:법률|법|령|규칙)',law): continue
            key=(law,number)
            existing=[k for k in units if k[0]==law]
            if not number and len(existing)==1: key=existing[0]
            unit=units.setdefault(key,{'law':law,'bill_number':number,'representative':member,'documents':[],'sections':[]})
            if doc not in unit['documents']: unit['documents'].append(doc)
            unit['sections'].extend(s['text'] for s in sections if s['law']==law)
    # 본문 제목을 법령명으로 알아보지 못하면 공문 제목·파일명의 이름으로 한 행을 만든다.
    if not units and unresolved and fallback_law(group):
        law=fallback_law(group)
        member=next((representative(doc['lines']) for doc in unresolved if representative(doc['lines'])),'')
        sections=[]
        for doc in unresolved:
            # 본문의 제목 줄(예: '전기통신사업용 무선설비의 기술기준')은 법령명 형식이 아니어서
            # 공문 제목의 이름을 제목으로 삼아 '주요내용' 부분을 찾는다.
            try: sections+=[s['text'] for s in find_sections(doc['lines'],default_title=law) if s['law']==law]
            except ReviewRequired: pass
        units[(law,'')]={'law':law,'bill_number':'','representative':member,'documents':unresolved,'sections':sections}
        unresolved=[]
    # Title-free annexes can join only an unambiguous unit; do not guess among bills.
    warnings=[]
    for doc in unresolved:
        candidates=[u for u in units.values() if re.sub(r'\s+','',u['law']) in re.sub(r'\s+','',doc['name'])]
        if len(candidates)!=1 and len(units)==1: candidates=list(units.values())
        if len(candidates)==1:
            unit=candidates[0]
            unit['documents'].append(doc)
            # 제목 줄을 못 알아본 첨부(예: '기준판매비율 고시개정 행정예고')도 주요내용은 반영한다.
            try: unit['sections']+=[s['text'] for s in find_sections(doc['lines'],default_title=unit['law']) if s['law']==unit['law']]
            except ReviewRequired: pass
        else: warnings.append({'file':doc['source'],'error':'첨부자료의 대상 법령 연결 확인 필요: 요약에서 제외했습니다.'})
    if not units: raise ReviewRequired('첨부 법안에서 법령명을 확정하지 못했습니다.')
    return list(units.values()),warnings
