"""Presentation only; preserve original metadata for audit records."""
import re
from datetime import datetime


def package_number(group):
    # Ignore upload indexes and date-prefixed aggregate archive names.
    docs=([group['letter']] if group.get('letter') else [])+group['documents']
    for doc in docs:
        for part in doc.get('scope', ())[1:]:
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
