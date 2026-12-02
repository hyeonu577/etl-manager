"""
NAS에 강의 파일을 둘 경로를 정하는 규칙. 네트워크나 파일 시스템에는 접근하지 않는다.
"""
import os
import re
import unicodedata
from typing import Iterable


NAS_ROOT = '/home/Drive/서울대/대학원'

SEMESTER_LABELS = {'1': '1학기', '2': '2학기', '3': '여름', '4': '겨울'}

# '2026-2 응용전산물리 (001)' (학기 코드 3은 여름, 4는 겨울학기)
TERM_CODE_PATTERN = re.compile(r'^(\d{4})-([1-4]) (.+?)(?: \(\d+\))?$')
# '2026학년도 1학기 안전환경교육(정기교육)_저위험연구실'
ACADEMIC_YEAR_PATTERN = re.compile(r'^(\d{4})학년도 ([12])학기 (.+?)(?: \(\d+\))?$')


def parse_course_name(course_name: str) -> tuple[str, str] | None:
    """
    eTL 강의명에서 (학기 폴더 이름, 강의 이름)을 읽는다. 학기를 알 수 없으면 None.
    """
    match = TERM_CODE_PATTERN.match(course_name)
    if match:
        year, code, title = match.groups()
        semester = f'{year}년 {SEMESTER_LABELS[code]}'
    else:
        match = ACADEMIC_YEAR_PATTERN.match(course_name)
        if not match:
            return None
        year, number, title = match.groups()
        semester = f'{year}년 {number}학기'
    # 강의 이름은 폴더 이름이 되므로 경로를 바꾸는 이름은 쓰지 않는다.
    title = safe_file_name(title)
    if title in ('.', '..'):
        return None
    return semester, title


def _nfc(name: str) -> str:
    return unicodedata.normalize('NFC', name)


def _folder_key(name: str) -> str:
    # 폴더 이름은 사용자가 직접 지어 띄어쓰기가 eTL 강의명과 다를 수 있다.
    return re.sub(r'\s', '', _nfc(name))


def match_folder(existing_dirs: Iterable[str], wanted: str) -> str:
    """
    기존 폴더 중 wanted에 해당하는 것을 NAS에 있는 이름 그대로 돌려준다.
    정확히 같은 이름을 먼저 찾고, 없으면 공백과 유니코드 정규화를 무시해 찾는다.
    하나도 없으면 wanted를 돌려준다.
    """
    existing = sorted(existing_dirs)
    for name in existing:
        if _nfc(name) == _nfc(wanted):
            return name
    for name in existing:
        if _folder_key(name) == _folder_key(wanted):
            return name
    return wanted


def is_same_name_candidate(name: str, file_name: str) -> bool:
    """
    name이 file_name 자체이거나 그 번호 붙은 사본('이름 (N).확장자')인지 확인한다.
    """
    stem, ext = os.path.splitext(_nfc(file_name))
    pattern = re.escape(stem) + r'(?: \(\d+\))?' + re.escape(ext)
    return re.fullmatch(pattern, _nfc(name)) is not None


def next_free_name(existing_names: Iterable[str], file_name: str) -> str:
    """
    기존 이름과 겹치지 않는 이름을 돌려준다. 겹치면 '이름 (2).확장자'부터 번호를 붙인다.
    """
    taken = {_nfc(name) for name in existing_names}
    if _nfc(file_name) not in taken:
        return file_name
    stem, ext = os.path.splitext(file_name)
    number = 2
    while _nfc(f'{stem} ({number}){ext}') in taken:
        number += 1
    return f'{stem} ({number}){ext}'


def safe_file_name(display_name: str) -> str:
    return display_name.replace('/', '_')
