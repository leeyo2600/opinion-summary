"""Presentation only; preserve original metadata for audit records."""
import re
from datetime import datetime


def package_number(group):
    """묶음(공문+법안)이 공통으로 속한 ZIP·폴더 경로 중 가장 안쪽 이름의 앞 번호를 연번으로 쓴다.

    '1. 의견조회_자료.zip' 안에 '12. …의견조회.zip'이 든 통합 ZIP이면 바깥의 1이 아니라 12를 쓴다.
    첫 칸(업로드 순서 또는 'loose')은 번호로 보지 않는다.
    """
    docs=([group['letter']] if group.get('letter') else [])+group['documents']
    scopes=[tuple(doc.get('scope', ()))[1:] for doc in docs]
    common=[]
    for parts in zip(*scopes):
        if len(set(parts))!=1: break
        common.append(parts[0])
    # 묶음 ZIP 안의 '1. 법률안' 같은 하위 폴더 번호보다 ZIP 이름의 번호를 먼저 본다.
    ordered=[part for part in reversed(common) if part.lower().endswith('.zip')]
    ordered+=[part for part in reversed(common) if not part.lower().endswith('.zip')]
    for part in ordered:
        match=re.match(r'^\s*(\d{1,3}(?:-\d{1,3})?)(?:[._)\s]|-(?!\d)|$)',part,re.I)
        if match:
            return '-'.join(str(int(number)) for number in match.group(1).split('-'))
    return ''


def law_label(law,member,number=''):
    # 연번은 별도 칼럼으로 분리하고, 의원 발의안은 법령명 뒤에 의원명을 붙인다.
    return law+(f'({member}의원)' if member else '')


def unit_labels(units,number):
    """Return (연번, 법령명) per summary unit; number units within a package."""
    labels=[]
    for branch,unit in enumerate(units,1):
        display_number=number
        if number and len(units)>1:
            display_number=f'{number}-{branch}'
        labels.append((display_number,law_label(unit['law'],unit.get('representative',''))))
    return labels


def organization_label(agency,department):
    return '\n'.join(str(value).strip() for value in (agency,department) if value and str(value).strip())


def deadline_label(value):
    if not value:
        return ''
    try:
        parsed=datetime.fromisoformat(value)
    except ValueError:
        raise ValueError('제출기한 형식 확인 필요') from None
    return f'{parsed.year}.{parsed.month}.{parsed.day}({"월화수목금토일"[parsed.weekday()]})'
