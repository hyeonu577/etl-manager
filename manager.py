import dataclasses
import datetime
import os
import sqlite3
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import openai
import requests
import xxhash
from dotenv import load_dotenv
from html2text import html2text
from canvasapi.exceptions import Forbidden, ResourceDoesNotExist, Unauthorized
from todoist_api_python.api import TodoistAPI

from trash_etl import (
    LearningXError,
    get_announcements,
    get_assignments,
    get_courses,
    get_files,
    get_items,
    get_lectures,
    is_available,
    iter_file_content,
)
from nas import NasUploadError, SaveResult, save_file, close as close_nas
from nas_path import parse_course_name, safe_file_name
from true_calendar import true_calendar
from true_email import true_email
from true_line import true_line


load_dotenv()

# 이보다 큰 파일은 NAS에 자동 저장하지 않고 직접 받도록 안내한다.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
# NAS 저장이 이 횟수만큼 연속으로 실패하면 직접 받도록 안내하고 헬스체크에 실패로 보고한다.
MAX_UPLOAD_ATTEMPTS = 3


def add_todolist(name, description, due_date, priority):
    api_token = os.getenv('TODOIST_API_TOKEN')
    api = TodoistAPI(api_token)
    max_retries = 5
    for attempt in range(1, max_retries + 1):
        try:
            task = api.add_task(
                content=name,
                description=description,
                due_string=due_date,
                priority=priority,
                labels=['eTL']
            )
            print(f"작업 생성 성공: {task.content} (ID: {task.id})")
            return
        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            # 5xx(서버 일시 오류)와 네트워크 오류만 재시도하고,
            # 4xx(잘못된 토큰 등 영구 오류)는 즉시 전파한다.
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            if status is not None and status < 500:
                raise
            print(f"Todoist 작업 생성 실패 (시도 {attempt}/{max_retries}): {e}")
            if attempt < max_retries:
                time.sleep(attempt)
    raise RuntimeError(f"Todoist 작업 생성 재시도 모두 실패: {name}")


def get_db_path():
    DB_FILENAME = 'checked_items.db'
    return Path(__file__).parent / DB_FILENAME


def init_db():
    db_path = get_db_path()
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS checked_items (
                hash_value TEXT PRIMARY KEY,
                title TEXT,
                created_at TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS uploaded_files (
                file_id INTEGER PRIMARY KEY,
                remote_path TEXT,
                outcome TEXT,
                content_hash TEXT,
                uploaded_at TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS upload_failures (
                file_id INTEGER PRIMARY KEY,
                count INTEGER,
                last_error TEXT,
                updated_at TEXT,
                gave_up_message TEXT,
                reported INTEGER NOT NULL DEFAULT 0
            )
        ''')
        conn.commit()


def update_checked_item_list(hash_value, title):
    current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db_path = get_db_path()

    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute('''
                INSERT OR IGNORE INTO checked_items (hash_value, title, created_at)
                VALUES (?, ?, ?)
            ''', (hash_value, title, current_time))
            conn.commit()
        except sqlite3.Error as e:
            print(f"데이터베이스 에러 발생: {e}")
            raise


def is_checked(hash_value):
    db_path = get_db_path()

    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT 1 FROM checked_items WHERE hash_value = ?', (hash_value,))
        result = cursor.fetchone()

    return result is not None


def current_time_text():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_upload_record(file_id):
    """
    NAS 저장이 끝난 파일의 기록(SaveResult)을 돌려준다. 없거나 아직 진행 중(pending)이면 None.
    """
    with sqlite3.connect(get_db_path()) as conn:
        row = conn.execute(
            'SELECT outcome, remote_path, content_hash FROM uploaded_files WHERE file_id = ?', (file_id,)
        ).fetchone()
    if row is None or row[0] == 'pending':
        return None
    return SaveResult(*row)


def save_upload_record(file_id, result):
    with sqlite3.connect(get_db_path()) as conn:
        conn.execute(
            'INSERT OR REPLACE INTO uploaded_files (file_id, remote_path, outcome, content_hash, uploaded_at) '
            'VALUES (?, ?, ?, ?, ?)',
            (file_id, result.remote_path, result.outcome, result.content_hash, current_time_text()),
        )
        conn.commit()


def mark_upload_pending(file_id):
    """
    업로드를 시작한다고 기록하고, 이전 시도가 기록 없이 끝났는지(pending이 남아 있었는지) 돌려준다.
    pending은 save_upload_record가 덮어쓰기 전에는 지우지 않는다. 옮기기는 성공했는데
    응답이 끊겨 실패로 보인 경우에도 그 파일을 이 자동화가 만든 것으로 알아보기 위해서다.
    """
    with sqlite3.connect(get_db_path()) as conn:
        row = conn.execute('SELECT outcome FROM uploaded_files WHERE file_id = ?', (file_id,)).fetchone()
        if row is None:
            conn.execute(
                'INSERT INTO uploaded_files (file_id, outcome, uploaded_at) VALUES (?, ?, ?)',
                (file_id, 'pending', current_time_text()),
            )
            conn.commit()
    return row is not None and row[0] == 'pending'


def get_upload_failure(file_id):
    """(연속 실패 횟수, 마지막 오류)를 돌려준다. 실패 기록이 없으면 None."""
    with sqlite3.connect(get_db_path()) as conn:
        return conn.execute(
            'SELECT count, last_error FROM upload_failures WHERE file_id = ?', (file_id,)
        ).fetchone()


def record_upload_failure(file_id, error):
    """연속 실패 횟수를 1 올리고 늘어난 횟수를 돌려준다."""
    with sqlite3.connect(get_db_path()) as conn:
        conn.execute(
            'INSERT INTO upload_failures (file_id, count, last_error, updated_at) VALUES (?, 1, ?, ?) '
            'ON CONFLICT(file_id) DO UPDATE SET count = count + 1, '
            'last_error = excluded.last_error, updated_at = excluded.updated_at',
            (file_id, error, current_time_text()),
        )
        conn.commit()
        return conn.execute('SELECT count FROM upload_failures WHERE file_id = ?', (file_id,)).fetchone()[0]


def clear_upload_failure(file_id):
    with sqlite3.connect(get_db_path()) as conn:
        conn.execute('DELETE FROM upload_failures WHERE file_id = ?', (file_id,))
        conn.commit()


def mark_gave_up(file_id, message):
    """
    수동 안내로 넘긴 파일을 헬스체크 보고 대기로 표시한다. 이미 표시한 파일은 다시 보고하지 않는다.
    행은 보고한 뒤에도 남겨 두어, 그 파일을 다시 만나도 업로드하지 않는다.
    """
    with sqlite3.connect(get_db_path()) as conn:
        conn.execute(
            'UPDATE upload_failures SET gave_up_message = ? WHERE file_id = ? AND gave_up_message IS NULL',
            (message, file_id),
        )
        conn.commit()


def list_unreported_give_ups():
    with sqlite3.connect(get_db_path()) as conn:
        return conn.execute(
            'SELECT file_id, gave_up_message FROM upload_failures '
            'WHERE gave_up_message IS NOT NULL AND reported = 0 ORDER BY file_id'
        ).fetchall()


def mark_give_ups_reported(file_ids):
    with sqlite3.connect(get_db_path()) as conn:
        conn.executemany('UPDATE upload_failures SET reported = 1 WHERE file_id = ?',
                         [(file_id,) for file_id in file_ids])
        conn.commit()


def send_once(step_key, title, send):
    """
    성공으로 기록된 알림 단계는 다시 보내지 않는다. 보낸 직후 기록 전에 멈추면 중복될 수 있다.
    """
    if is_checked(step_key):
        return
    send()
    update_checked_item_list(step_key, title)


def get_checked_item_list():
    """
    저장된 모든 아이템 리스트를 반환합니다 (디버깅/확인용).
    """
    db_path = get_db_path()

    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT hash_value, title, created_at FROM checked_items')
        rows = cursor.fetchall()

    return rows


def convert_item_type_into_korean(item_):
    type_dict = {
        'File': '파일',
        'Assignment': '과제',
        'ExternalTool': '줌/녹강',
        'Quiz': '퀴즈',
    }
    return type_dict.get(item_.type, item_.type)


def summarize_announcement(announcement_body):
    summarize_api_key = os.getenv('OPENAI_API_KEY_ETL')
    system_message = '''당신은 주어진 공지사항을 3문장 이하로 요약하는 전문가입니다. 각 문장을 번호를 붙여서 요약하십시오.
요약은 한국어로 작성해야 합니다. 단, 전문용어는 영어로 작성할 수 있습니다.

# Steps

1. 공지사항의 핵심 내용을 파악하십시오.
2. 불필요한 세부사항을 제거하고 중요한 정보만을 남기십시오.
3. 요약된 정보를 3문장 이하로 구성하십시오.
4. 각 문장에 번호를 붙여 나열하십시오.

# Output Format

- 최대 3문장으로 요약된 내용
- 각 문장의 앞에 넘버링 (1, 2, 3) 추가
- 한국어로 작성

# Examples

**Input**:
"[공지사항 내용]"

**Output**:
1. [첫 번째 문장]
2. [두 번째 문장]
3. [세 번째 문장]

# Notes

- 문장 수가 3 이하로 적절히 필수적인 정보를 함축해야 합니다.
- 모든 문장에 넘버링이 있어야 합니다.
- 전문 용어는 영어를 사용할 수 있으니 적절히 활용하세요.
    '''
    message = f"공지사항: {announcement_body}\n요약:"
    try:
        client = openai.OpenAI(api_key=summarize_api_key)
        chat_completion = client.chat.completions.create(
            messages=[
                {"role": "system", "content": system_message},
                {"role": "user", "content": message}
            ],
            max_tokens=500,
            temperature=0.3,
            model="gpt-4o-mini",
        )
        return chat_completion.choices[0].message.content
    except Exception as e:
        print(f"요약 중 에러 발생: {e}")
        return f"요약 중 에러 발생: {e}"


def format_size(num_bytes):
    if num_bytes < 1024:
        return f'{num_bytes} B'
    size = float(num_bytes)
    for unit in ('KB', 'MB', 'GB'):
        size /= 1024
        if size < 1024 or unit == 'GB':
            return f'{size:.1f} {unit}'


def get_xxh3_128(string):
    """
    문자열을 입력받아 XXH3 128비트 해시값(Hex)을 반환하는 함수
    """
    byte_string = string.encode('utf-8')
    hash_object = xxhash.xxh3_128(byte_string)
    hash_value = hash_object.hexdigest()

    return hash_value


def ping_test(url, message=None):
    max_retries = 5
    for attempt in range(1, max_retries + 1):
        try:
            if message:
                response = requests.post(url, data=message.encode('utf-8'), timeout=10)
            else:
                response = requests.get(url, timeout=10)
            # 헬스체크가 거절한 보고(5xx 등)는 성공으로 보지 않는다.
            response.raise_for_status()
            return True
        except requests.RequestException as e:
            print(f"Ping failed (attempt {attempt}/{max_retries}): {e}")
            if attempt < max_retries:
                time.sleep(attempt)
    print("All retry attempts exhausted")
    return False


def parse_due_date(due_at, kst):
    if due_at is None:
        return None
    if 'Z' in due_at:
        due_date = datetime.datetime.strptime(due_at, '%Y-%m-%dT%H:%M:%SZ')
        return due_date.replace(tzinfo=datetime.timezone.utc).astimezone(kst)
    due_date = datetime.datetime.strptime(due_at, '%Y-%m-%dT%H:%M:%S')
    return due_date.replace(tzinfo=kst)


def notify_deadline(text, item_type, due_date, url, kst):
    """
    마감이 있는 항목(과제, 강의영상)을 메일로 알리고 마감 시각을 캘린더에 등록합니다.
    """
    title = f'[etl] {text}'
    body = f'{text}\n'
    body += f'\n타입: {item_type}\n'
    body += f'\n마감: {due_date}\n'
    body += f'\n링크: {url}'
    body_hash = get_xxh3_128(body)
    print(text)
    if is_checked(body_hash):
        print('pass')
        return
    true_email.self_email(title, body)
    start_time = due_date if due_date is not None else datetime.datetime.now(kst)
    true_calendar.add_event(
        title=text,
        description=f'링크: {url}',
        calendar_name='과제, 강의',
        start_time=start_time,
        duration=datetime.timedelta(hours=0),
        notify_times=[datetime.timedelta(days=-2), datetime.timedelta(days=-1)]
    )
    add_todolist(
        name=f'{text} 일정 검토',
        description=f'{start_time}에 시작하는 {text} 일정을 캘린더에 추가했습니다.\n링크: {url}',
        due_date='today',
        priority=3
    )
    update_checked_item_list(body_hash, text)


def process_assignments(course, kst):
    assignments = get_assignments(course)
    for assignment in assignments:
        due_date = parse_due_date(assignment.due_at, kst)
        if due_date is not None and due_date < datetime.datetime.now(kst):
            continue
        notify_deadline(f'{course.name} {assignment.name}', '과제', due_date, assignment.html_url, kst)


def get_open_lectures(course, kst):
    """
    학습인정기간 마감이 남아 있고 아직 시청하지 않은 강의영상을 반환합니다.
    """
    now = datetime.datetime.now(kst)
    return [lecture for lecture in get_lectures(course)
            if lecture['due_at'] is not None and lecture['due_at'] >= now and not lecture['completed']]


def process_lectures(course, kst):
    for lecture in get_open_lectures(course, kst):
        due_date = lecture['due_at'].astimezone(kst)
        notify_deadline(f'{course.name} {lecture["title"]}', '강의영상', due_date, lecture['html_url'], kst)


def process_announcements(course, kst):
    announcements = get_announcements(course)
    for announcement in announcements:
        body_hash = f'{announcement.title} separate {html2text(announcement.message)}'
        body_hash = get_xxh3_128(body_hash)
        print(announcement.title)
        if is_checked(body_hash):
            print('pass')
            continue
        text = f'{course.name} {announcement.title}'
        title = f'[etl] {text}'
        body = f'{text}\n'
        body += f'\n타입: 공지\n'
        summary = summarize_announcement(html2text(announcement.message))
        body += f'\n요약\n{summary}\n'
        body += f'\n본문\n{html2text(announcement.message)}\n'
        body += f'\n링크: {announcement.html_url}'
        true_email.self_email(title, body)
        short_body = f'{text}\n\n{summary}'
        true_line.send_text(short_body)
        add_todolist(
            name=text,
            description=f'{summary}\n\n링크: {announcement.html_url}',
            due_date='today',
            priority=3
        )
        update_checked_item_list(body_hash, text)


def notify_file(text, body, body_hash, email_extra, task_name=None, task_description=None):
    """
    파일 알림을 단계마다 한 번만 보낸다. task_name이 없으면 Todoist 작업은 만들지 않는다.
    """
    send_once(f'{body_hash}:email', text,
              lambda: true_email.self_email(f'[etl] {text}', f'{body}\n\n{email_extra}'))
    if task_name is not None:
        send_once(f'{body_hash}:todoist', text,
                  lambda: add_todolist(name=task_name, description=task_description,
                                       due_date='today', priority=3))


def notify_manual_download(text, body, body_hash, file_, reason):
    """
    NAS에 자동 저장하지 않은 파일을 직접 받도록 알린다. 해시 기록은 호출한 쪽이 한다.
    """
    notify_file(
        text, body, body_hash,
        email_extra=f'{reason} — 수동 다운로드 필요',
        task_name=f'{text} 수동 다운로드',
        task_description=f'{reason}\n크기: {format_size(file_.size)}\neTL 링크: {file_.url}',
    )


def notify_saved_file(text, body, body_hash, file_, result):
    size = format_size(file_.size)
    if result.outcome == 'already_present':
        # 같은 내용의 파일이 이미 NAS에 있으므로 새로 검토할 것이 없다.
        notify_file(text, body, body_hash, email_extra=f'NAS에 이미 있음: {result.remote_path}\n\n크기: {size}')
        return
    notify_file(
        text, body, body_hash,
        email_extra=f'NAS 경로: {result.remote_path}\n\n크기: {size}',
        task_name=f'{text} 저장 확인',
        task_description=f'NAS 경로: {result.remote_path}\n크기: {size}\neTL 링크: {file_.url}',
    )


def give_up_upload(text, body, body_hash, file_, error):
    """
    NAS 저장을 포기하고 직접 받도록 안내한다. 헬스체크 보고는 main이 DB에서 모아 한다.
    """
    reason = f'NAS 저장 {MAX_UPLOAD_ATTEMPTS}회 연속 실패: {error}'
    notify_manual_download(text, body, body_hash, file_, reason)
    # 해시보다 먼저 남겨야 그 사이에 멈춰도 다음 실행이 포기 처리를 마치고 보고한다.
    mark_gave_up(file_.id, f'{text} {reason}')
    update_checked_item_list(body_hash, text)


def upload_file(file_, semester_dir, course_title):
    """
    파일을 NAS에 저장하고 결과를 기록한다. 이미 저장한 기록이 있으면 다시 올리지 않는다.
    """
    result = get_upload_record(file_.id)
    if result is not None:
        return result
    interrupted = mark_upload_pending(file_.id)
    result = save_file(semester_dir, course_title, safe_file_name(file_.display_name),
                       file_.id, file_.size, iter_file_content(file_))
    if interrupted and result.outcome == 'already_present':
        # 이전 시도가 옮긴 뒤 기록하지 못했을 수 있다. 검토 작업이 빠지는 것보다 남는 편이 낫다.
        result = dataclasses.replace(result, outcome='saved')
    save_upload_record(file_.id, result)
    return result


def process_files(course, kst):
    files = get_files(course)
    for file in files:
        if file.locked_for_user:
            continue
        text = f'{course.name} {file.display_name}'
        # 이전 버전과 같은 문자열로 해시해야 이미 알린 파일을 다시 처리하지 않는다.
        body = f'{text}\n\n타입: 파일\n\n파일명: {file.filename}\n\n링크: {file.url}'
        body_hash = get_xxh3_128(body)
        print(text)
        if is_checked(body_hash):
            print('pass')
            continue
        parsed = parse_course_name(course.name)
        if parsed is None:
            notify_manual_download(text, body, body_hash, file, 'NAS 자동 저장 안 함: 학기를 알 수 없는 강의')
            update_checked_item_list(body_hash, text)
            continue
        if file.size > MAX_UPLOAD_BYTES:
            reason = f'NAS 자동 저장 안 함: 용량 {format_size(file.size)} ({format_size(MAX_UPLOAD_BYTES)} 초과)'
            notify_manual_download(text, body, body_hash, file, reason)
            update_checked_item_list(body_hash, text)
            continue
        failure = get_upload_failure(file.id)
        if failure is not None and failure[0] >= MAX_UPLOAD_ATTEMPTS:
            # 지난 실행의 수동 안내가 도중에 멈췄다. 업로드는 다시 하지 않고 안내만 마저 보낸다.
            give_up_upload(text, body, body_hash, file, failure[1])
            continue
        semester_dir, course_title = parsed
        try:
            result = upload_file(file, semester_dir, course_title)
        except NasUploadError as e:
            count = record_upload_failure(file.id, str(e))
            if count < MAX_UPLOAD_ATTEMPTS:
                print(f'{text} NAS 저장 실패 ({count}/{MAX_UPLOAD_ATTEMPTS}): {e}')
                continue
            give_up_upload(text, body, body_hash, file, str(e))
            continue
        clear_upload_failure(file.id)
        notify_saved_file(text, body, body_hash, file, result)
        update_checked_item_list(body_hash, text)


def process_items(course, kst):
    items = get_items(course)
    try:
        open_lecture_ids = {lecture['module_item_id'] for lecture in get_open_lectures(course, kst)}
    except LearningXError:
        # main이 process_lectures를 먼저 실행하므로 이 실패는 거기서 보고된다.
        # 여기서는 강의영상도 다른 모듈 항목처럼 알린다.
        open_lecture_ids = set()
    for item in items:
        if not is_available(item):
            continue
        text = f'{course.name} {item.title}'
        item_type = convert_item_type_into_korean(item)
        if item_type in ['과제', '파일']:
            continue
        title = f'[etl] {text}'
        try:
            body = f'{text}\n\n타입: {item_type}\n\n링크: {item.html_url}'
        except AttributeError:
            body = f'{text}\n\n타입: {item_type}'
        body_hash = get_xxh3_128(body)
        if item.id in open_lecture_ids:
            # 마감은 process_lectures가 알린다. 마감이 지나거나 LearningX 조회가 실패한 실행에서
            # 모듈 항목으로 다시 알리지 않도록 확인한 항목으로 남겨 둔다.
            # Relies on main() running process_lectures first and a failed send aborting the run before this.
            update_checked_item_list(body_hash, text)
            continue
        print(text)
        if is_checked(body_hash):
            print('pass')
            continue
        true_email.self_email(title, body)
        add_todolist(
            name=text,
            description=f'{item.html_url}' if hasattr(item, 'html_url') else '',
            due_date='today',
            priority=3
        )
        update_checked_item_list(body_hash, text)


def main():
    ping_test(os.getenv('HEALTHCHECK_ETL_MANAGER') + '/start')

    init_db()

    kst = ZoneInfo('Asia/Seoul')
    failures = []
    try:
        courses = get_courses()
        for course in courses:
            try:
                if course.access_restricted_by_date:
                    continue
            except AttributeError:
                pass

            for process in (process_assignments, process_lectures, process_announcements,
                            process_files, process_items):
                try:
                    process(course, kst)
                except (Unauthorized, Forbidden, ResourceDoesNotExist) as e:
                    print(f'{course.name} {process.__name__} 건너뜀: {e}')
                    continue
                except LearningXError as e:
                    # 강의영상 마감만 놓치고 나머지 알림은 계속 보낸 뒤, 실행을 실패로 보고한다.
                    failure = f'{course.name} {process.__name__} 실패: {e}'
                    print(failure)
                    failures.append(failure)

        # NAS 저장을 포기한 파일은 DB에 남겨 두었다가 보고한다. 이번 실행의 뒤쪽 처리가
        # 건너뛰어졌거나 지난 실행이 도중에 멈췄어도 보고가 사라지지 않는다.
        give_ups = list_unreported_give_ups()
        failures.extend(message for _, message in give_ups)
        if failures:
            reported = ping_test(os.getenv('HEALTHCHECK_ETL_MANAGER') + '/fail', '\n'.join(failures))
            if reported:
                mark_give_ups_reported(file_id for file_id, _ in give_ups)
        else:
            ping_test(os.getenv('HEALTHCHECK_ETL_MANAGER'))
    finally:
        close_nas()


if __name__ == '__main__':
    main()
