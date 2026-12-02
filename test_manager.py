import contextlib
import datetime
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import requests
import xxhash
from canvasapi.exceptions import Forbidden

import manager
from nas import NasUploadError, SaveResult
from trash_etl import LearningXError


KST = ZoneInfo('Asia/Seoul')
UTC = datetime.timezone.utc
COURSE = SimpleNamespace(id=305087, name='2026-2 응용전산물리 (001)')
OTHER_COURSE = SimpleNamespace(id=305127, name='2026-2 기본물리수학 (001)')
OPEN_DEADLINE = datetime.datetime(2099, 10, 16, 4, 59, 59, tzinfo=UTC)
PASSED_DEADLINE = datetime.datetime(2020, 10, 16, 4, 59, 59, tzinfo=UTC)
LECTURE_URL = 'https://etl.example/courses/305087/modules/items/1666105'
ASSIGNMENT_URL = 'https://etl.example/courses/305087/assignments/374664'


def lecture(**overrides):
    """trash_etl.get_lectures가 돌려주는 강의영상"""
    values = {
        'module_item_id': 1666105,
        'title': 'ch06',
        'due_at': OPEN_DEADLINE,
        'completed': False,
        'html_url': LECTURE_URL,
    }
    values.update(overrides)
    return values


def assignment(**overrides):
    values = {
        'name': 'homework05',
        'due_at': '2099-10-09T04:59:59Z',
        'html_url': ASSIGNMENT_URL,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def lecture_module_item(**overrides):
    """Canvas 모듈 항목으로 보이는 강의영상"""
    values = {
        'id': 1666105,
        'title': 'ch06',
        'type': 'ExternalTool',
        'html_url': LECTURE_URL,
        'content_details': {'locked_for_user': False},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class ManagerTestCase(unittest.TestCase):
    def setUp(self):
        self.enter(contextlib.redirect_stdout(io.StringIO()))
        tmp = self.enter(tempfile.TemporaryDirectory())
        self.patch(manager, 'get_db_path', return_value=Path(tmp) / 'checked_items.db')
        manager.init_db()
        self.self_email = self.patch(manager.true_email, 'self_email')
        self.add_event = self.patch(manager.true_calendar, 'add_event')
        self.send_text = self.patch(manager.true_line, 'send_text')
        self.add_todolist = self.patch(manager, 'add_todolist')

    def enter(self, context_manager):
        value = context_manager.__enter__()
        self.addCleanup(context_manager.__exit__, None, None, None)
        return value

    def patch(self, target, name, **kwargs):
        return self.enter(mock.patch.object(target, name, **kwargs))


class ProcessAssignmentsTest(ManagerTestCase):
    def setUp(self):
        super().setUp()
        self.get_assignments = self.patch(manager, 'get_assignments', return_value=[assignment()])

    def test_new_assignment_is_registered_in_calendar_at_its_due_date(self):
        manager.process_assignments(COURSE, KST)

        self.add_event.assert_called_once_with(
            title='2026-2 응용전산물리 (001) homework05',
            description=f'링크: {ASSIGNMENT_URL}',
            calendar_name='과제, 강의',
            start_time=datetime.datetime(2099, 10, 9, 13, 59, 59, tzinfo=KST),
            duration=datetime.timedelta(hours=0),
            notify_times=[datetime.timedelta(days=-2), datetime.timedelta(days=-1)],
        )

    def test_assignment_announced_by_an_earlier_version_is_not_announced_again(self):
        # 이전 버전이 기록해 둔 본문 형식. 형식이 달라지면 기존 과제가 전부 다시 알림된다.
        old_body = ('2026-2 응용전산물리 (001) homework05\n'
                    '\n타입: 과제\n'
                    '\n마감: 2099-10-09 13:59:59+09:00\n'
                    f'\n링크: {ASSIGNMENT_URL}')
        old_hash = xxhash.xxh3_128(old_body.encode('utf-8')).hexdigest()
        manager.update_checked_item_list(old_hash, '2026-2 응용전산물리 (001) homework05')

        manager.process_assignments(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_event.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_due_date_without_utc_marker_is_read_as_korean_time(self):
        self.get_assignments.return_value = [assignment(due_at='2099-10-09T13:59:59')]

        manager.process_assignments(COURSE, KST)

        self.assertEqual(self.add_event.call_args.kwargs['start_time'],
                         datetime.datetime(2099, 10, 9, 13, 59, 59, tzinfo=KST))

    def test_assignment_past_its_due_date_is_ignored(self):
        self.get_assignments.return_value = [assignment(due_at='2020-10-09T04:59:59Z')]

        manager.process_assignments(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_event.assert_not_called()

    def test_assignment_without_due_date_is_registered_at_the_current_time(self):
        self.get_assignments.return_value = [assignment(due_at=None)]
        before = datetime.datetime.now(KST)

        manager.process_assignments(COURSE, KST)

        after = datetime.datetime.now(KST)
        self.assertLessEqual(before, self.add_event.call_args.kwargs['start_time'])
        self.assertLessEqual(self.add_event.call_args.kwargs['start_time'], after)
        self.assertIn('\n마감: None\n', self.self_email.call_args.args[1])


class ProcessLecturesTest(ManagerTestCase):
    def setUp(self):
        super().setUp()
        self.get_lectures = self.patch(manager, 'get_lectures', return_value=[lecture()])

    def test_open_lecture_is_registered_in_calendar_at_its_attendance_deadline(self):
        manager.process_lectures(COURSE, KST)

        self.add_event.assert_called_once_with(
            title='2026-2 응용전산물리 (001) ch06',
            description=f'링크: {LECTURE_URL}',
            calendar_name='과제, 강의',
            start_time=datetime.datetime(2099, 10, 16, 13, 59, 59, tzinfo=KST),
            duration=datetime.timedelta(hours=0),
            notify_times=[datetime.timedelta(days=-2), datetime.timedelta(days=-1)],
        )

    def test_open_lecture_is_emailed_with_its_deadline(self):
        manager.process_lectures(COURSE, KST)

        self.self_email.assert_called_once_with(
            '[etl] 2026-2 응용전산물리 (001) ch06',
            '2026-2 응용전산물리 (001) ch06\n'
            '\n타입: 강의영상\n'
            '\n마감: 2099-10-16 13:59:59+09:00\n'
            f'\n링크: {LECTURE_URL}',
        )

    def test_open_lecture_adds_a_calendar_review_task(self):
        manager.process_lectures(COURSE, KST)

        self.add_todolist.assert_called_once_with(
            name='2026-2 응용전산물리 (001) ch06 일정 검토',
            description='2099-10-16 13:59:59+09:00에 시작하는 2026-2 응용전산물리 (001) ch06 '
                        f'일정을 캘린더에 추가했습니다.\n링크: {LECTURE_URL}',
            due_date='today',
            priority=3,
        )

    def test_lecture_past_its_deadline_is_ignored(self):
        self.get_lectures.return_value = [lecture(due_at=PASSED_DEADLINE)]

        manager.process_lectures(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_event.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_watched_lecture_is_ignored(self):
        self.get_lectures.return_value = [lecture(completed=True)]

        manager.process_lectures(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_event.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_lecture_without_deadline_is_ignored(self):
        self.get_lectures.return_value = [lecture(due_at=None)]

        manager.process_lectures(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_event.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_lecture_is_announced_only_once(self):
        manager.process_lectures(COURSE, KST)
        manager.process_lectures(COURSE, KST)

        self.assertEqual(self.self_email.call_count, 1)
        self.assertEqual(self.add_event.call_count, 1)
        self.assertEqual(self.add_todolist.call_count, 1)

    def test_changed_deadline_is_registered_again(self):
        manager.process_lectures(COURSE, KST)
        self.get_lectures.return_value = [lecture(due_at=datetime.datetime(2099, 10, 23, 4, 59, 59, tzinfo=UTC))]

        manager.process_lectures(COURSE, KST)

        self.assertEqual(
            [call.kwargs['start_time'] for call in self.add_event.call_args_list],
            [datetime.datetime(2099, 10, 16, 13, 59, 59, tzinfo=KST),
             datetime.datetime(2099, 10, 23, 13, 59, 59, tzinfo=KST)],
        )


class ProcessItemsTest(ManagerTestCase):
    MODULE_ITEM_EMAIL = (
        '[etl] 2026-2 응용전산물리 (001) ch06',
        f'2026-2 응용전산물리 (001) ch06\n\n타입: 줌/녹강\n\n링크: {LECTURE_URL}',
    )

    def setUp(self):
        super().setUp()
        self.patch(manager, 'get_items', return_value=[lecture_module_item()])
        self.get_lectures = self.patch(manager, 'get_lectures', return_value=[lecture()])

    def test_open_lecture_is_not_announced_as_a_module_item(self):
        manager.process_items(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_lecture_is_not_announced_as_a_module_item_after_its_deadline_passes(self):
        manager.process_items(COURSE, KST)
        self.get_lectures.return_value = [lecture(due_at=PASSED_DEADLINE)]

        manager.process_items(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_lecture_is_not_announced_as_a_module_item_after_it_is_watched(self):
        manager.process_items(COURSE, KST)
        self.get_lectures.return_value = [lecture(completed=True)]

        manager.process_items(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_lecture_seen_while_open_is_not_announced_when_learningx_fails_later(self):
        manager.process_items(COURSE, KST)
        self.get_lectures.side_effect = LearningXError('LearningX 응답 오류: 500')

        manager.process_items(COURSE, KST)

        self.self_email.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_lecture_first_seen_after_its_deadline_is_announced_as_a_module_item(self):
        self.get_lectures.return_value = [lecture(due_at=PASSED_DEADLINE)]

        manager.process_items(COURSE, KST)

        self.self_email.assert_called_once_with(*self.MODULE_ITEM_EMAIL)

    def test_lecture_without_deadline_is_announced_as_a_module_item(self):
        self.get_lectures.return_value = [lecture(due_at=None)]

        manager.process_items(COURSE, KST)

        self.self_email.assert_called_once_with(*self.MODULE_ITEM_EMAIL)
        self.add_todolist.assert_called_once_with(
            name='2026-2 응용전산물리 (001) ch06',
            description=LECTURE_URL,
            due_date='today',
            priority=3,
        )

    def test_lecture_never_seen_before_is_announced_as_a_module_item_when_learningx_fails(self):
        self.get_lectures.side_effect = LearningXError('LearningX 응답 오류: 500')

        manager.process_items(COURSE, KST)

        self.self_email.assert_called_once_with(*self.MODULE_ITEM_EMAIL)


NAS_PATH = '/home/Drive/서울대/대학원/2026년 2학기/응용전산물리/Ch05 근구하기.pdf'
FILE_URL = 'https://etl.example/files/9001/download?verifier=v'
FILE_TEXT = '2026-2 응용전산물리 (001) Ch05 근구하기.pdf'
# 이전 버전이 같은 파일을 알렸을 때 해시한 본문. 이 문자열이 바뀌면 기존 기록이 모두 새 파일로 보인다.
OLD_BODY = f'{FILE_TEXT}\n\n타입: 파일\n\n파일명: Ch05.pdf\n\n링크: {FILE_URL}'


def canvas_file(**overrides):
    values = {'id': 9001, 'display_name': 'Ch05 근구하기.pdf', 'filename': 'Ch05.pdf',
              'url': FILE_URL, 'size': 1234, 'locked_for_user': False}
    values.update(overrides)
    return SimpleNamespace(**values)


class ProcessFilesTestCase(ManagerTestCase):
    def setUp(self):
        super().setUp()
        self.get_files = self.patch(manager, 'get_files', return_value=[canvas_file()])
        self.patch(manager, 'iter_file_content', return_value=[b'x'])
        self.save_file = self.patch(manager, 'save_file', return_value=SaveResult('saved', NAS_PATH, 'h'))

    def process_once(self, course=COURSE):
        manager.process_files(course, KST)

    def email_body(self):
        return self.self_email.call_args.args[1]


class ProcessFilesTest(ProcessFilesTestCase):
    def test_new_file_is_saved_to_its_course_folder(self):
        self.process_once()

        self.assertEqual(self.save_file.call_args.args[:5],
                         ('2026년 2학기', '응용전산물리', 'Ch05 근구하기.pdf', 9001, 1234))

    def test_saved_file_is_emailed_with_its_nas_path_and_size(self):
        self.process_once()

        self.self_email.assert_called_once_with(
            f'[etl] {FILE_TEXT}', f'{OLD_BODY}\n\nNAS 경로: {NAS_PATH}\n\n크기: 1.2 KB')

    def test_saved_file_adds_a_review_task_due_today(self):
        self.process_once()

        self.add_todolist.assert_called_once_with(
            name=f'{FILE_TEXT} 저장 확인',
            description=f'NAS 경로: {NAS_PATH}\n크기: 1.2 KB\neTL 링크: {FILE_URL}',
            due_date='today',
            priority=3,
        )

    def test_file_already_on_the_nas_is_emailed_without_a_task(self):
        self.save_file.return_value = SaveResult('already_present', NAS_PATH, 'h')

        self.process_once()

        self.assertEqual(self.email_body(), f'{OLD_BODY}\n\nNAS에 이미 있음: {NAS_PATH}\n\n크기: 1.2 KB')
        self.add_todolist.assert_not_called()

    def test_file_announced_by_an_earlier_version_is_not_saved(self):
        manager.update_checked_item_list(manager.get_xxh3_128(OLD_BODY), 't')

        self.process_once()

        self.save_file.assert_not_called()
        self.self_email.assert_not_called()

    def test_file_is_handled_only_once(self):
        self.process_once()
        self.process_once()

        self.assertEqual(self.save_file.call_count, 1)
        self.assertEqual(self.self_email.call_count, 1)

    def test_file_saved_before_a_failed_notification_is_not_uploaded_again(self):
        self.self_email.side_effect = [RuntimeError('smtp'), None]
        with self.assertRaises(RuntimeError):
            self.process_once()

        self.process_once()

        self.assertEqual(self.save_file.call_count, 1)
        self.assertEqual(self.add_todolist.call_args.kwargs['name'], f'{FILE_TEXT} 저장 확인')

    def test_task_failure_does_not_resend_the_email(self):
        self.add_todolist.side_effect = [RuntimeError('todoist'), None]
        with self.assertRaises(RuntimeError):
            self.process_once()

        self.process_once()

        self.assertEqual(self.self_email.call_count, 1)
        self.assertEqual(self.add_todolist.call_count, 2)
        self.assertEqual(self.save_file.call_count, 1)

    def test_file_saved_by_an_interrupted_run_still_gets_a_review_task(self):
        # 지난 실행이 NAS로 옮긴 뒤 기록하기 전에 멈췄다.
        manager.mark_upload_pending(9001)
        self.save_file.return_value = SaveResult('already_present', NAS_PATH, 'h')

        self.process_once()

        self.assertEqual(self.add_todolist.call_args.kwargs['name'], f'{FILE_TEXT} 저장 확인')
        self.assertIn('NAS 경로: ', self.email_body())

    def test_file_of_exactly_200_mb_is_saved(self):
        self.get_files.return_value = [canvas_file(size=200 * 1024 * 1024)]

        self.process_once()

        self.save_file.assert_called_once()

    def test_file_larger_than_200_mb_is_left_for_manual_download(self):
        self.get_files.return_value = [canvas_file(size=int(1.2 * 1024 ** 3))]

        self.process_once()

        self.save_file.assert_not_called()
        self.assertTrue(self.email_body().endswith(
            '\n\nNAS 자동 저장 안 함: 용량 1.2 GB (200.0 MB 초과) — 수동 다운로드 필요'))
        self.add_todolist.assert_called_once_with(
            name=f'{FILE_TEXT} 수동 다운로드',
            description=f'NAS 자동 저장 안 함: 용량 1.2 GB (200.0 MB 초과)\n크기: 1.2 GB\neTL 링크: {FILE_URL}',
            due_date='today',
            priority=3,
        )

        self.process_once()

        self.assertEqual(self.self_email.call_count, 1)
        self.assertEqual(self.add_todolist.call_count, 1)

    def test_file_in_course_with_unknown_semester_is_left_for_manual_download(self):
        self.process_once(SimpleNamespace(id=1, name='Canvas 사용 안내'))

        self.assertTrue(self.email_body().endswith(
            'NAS 자동 저장 안 함: 학기를 알 수 없는 강의 — 수동 다운로드 필요'))
        self.save_file.assert_not_called()

    def test_locked_file_is_ignored(self):
        self.get_files.return_value = [canvas_file(locked_for_user=True)]

        self.process_once()

        self.save_file.assert_not_called()
        self.self_email.assert_not_called()


UPLOAD_ERROR = NasUploadError('NAS 접속 실패: TimeoutError')


class UploadFailureTest(ProcessFilesTestCase):
    def setUp(self):
        super().setUp()
        self.save_file.side_effect = UPLOAD_ERROR

    def test_first_failure_sends_nothing_and_is_retried(self):
        self.process_once()

        self.self_email.assert_not_called()
        self.add_todolist.assert_not_called()

        self.save_file.side_effect = None
        self.process_once()

        self.assertEqual(self.add_todolist.call_args.kwargs['name'], f'{FILE_TEXT} 저장 확인')

    def test_second_failure_does_not_fail_the_run(self):
        self.process_once()
        self.process_once()

        self.self_email.assert_not_called()
        self.add_todolist.assert_not_called()

    def test_third_consecutive_failure_switches_to_manual_download(self):
        for _ in range(3):
            self.process_once()

        self.assertEqual(manager.list_unreported_give_ups(),
                         [(9001, f'{FILE_TEXT} NAS 저장 3회 연속 실패: NAS 접속 실패: TimeoutError')])
        self.assertTrue(self.email_body().endswith(
            '\n\nNAS 저장 3회 연속 실패: NAS 접속 실패: TimeoutError — 수동 다운로드 필요'))
        self.assertEqual(self.add_todolist.call_args.kwargs['name'], f'{FILE_TEXT} 수동 다운로드')

        self.process_once()

        self.assertEqual(self.save_file.call_count, 3)

    def test_failure_count_at_the_limit_switches_to_manual_download_without_uploading(self):
        for _ in range(3):
            manager.record_upload_failure(9001, 'NAS 저장 실패: OSError')

        self.process_once()

        self.save_file.assert_not_called()
        self.assertIn(9001, [file_id for file_id, _ in manager.list_unreported_give_ups()])
        self.assertTrue(self.email_body().endswith(
            '\n\nNAS 저장 3회 연속 실패: NAS 저장 실패: OSError — 수동 다운로드 필요'))

    def test_crash_during_the_manual_notice_is_finished_next_run_without_uploading(self):
        self.process_once()
        self.process_once()
        self.add_todolist.side_effect = RuntimeError('todoist')
        with self.assertRaises(RuntimeError):
            self.process_once()

        self.add_todolist.side_effect = None
        self.process_once()

        self.assertIn(9001, [file_id for file_id, _ in manager.list_unreported_give_ups()])
        self.assertEqual(self.save_file.call_count, 3)
        self.assertEqual(self.self_email.call_count, 1)
        self.assertEqual(self.add_todolist.call_args.kwargs['name'], f'{FILE_TEXT} 수동 다운로드')

    def test_file_saved_before_a_lost_response_still_gets_a_review_task(self):
        # NAS로 옮기기는 성공했는데 응답이 끊겨 실패로 보였다.
        self.process_once()

        self.save_file.side_effect = None
        self.save_file.return_value = SaveResult('already_present', NAS_PATH, 'h')
        self.process_once()

        self.assertEqual(self.add_todolist.call_args.kwargs['name'], f'{FILE_TEXT} 저장 확인')

    def test_interrupted_save_survives_a_failed_retry(self):
        # 옮긴 뒤 기록하기 전에 멈춘 실행 다음에, 재시도도 실패했다.
        manager.mark_upload_pending(9001)
        self.process_once()

        self.save_file.side_effect = None
        self.save_file.return_value = SaveResult('already_present', NAS_PATH, 'h')
        self.process_once()

        self.assertEqual(self.add_todolist.call_args.kwargs['name'], f'{FILE_TEXT} 저장 확인')

    def test_success_resets_the_failure_count(self):
        self.process_once()
        self.process_once()
        self.save_file.side_effect = None
        self.process_once()

        self.assertEqual(manager.record_upload_failure(9001, 'x'), 1)

    def test_other_files_are_still_saved_after_one_fails(self):
        self.get_files.return_value = [canvas_file(), canvas_file(id=9002, display_name='Ch06.pdf', filename='Ch06.pdf')]
        self.save_file.side_effect = [UPLOAD_ERROR, SaveResult('saved', NAS_PATH, 'h')]

        self.process_once()

        self.add_todolist.assert_called_once()
        self.assertEqual(self.add_todolist.call_args.kwargs['name'], '2026-2 응용전산물리 (001) Ch06.pdf 저장 확인')


class PingTestTest(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch.object(manager.time, 'sleep'), contextlib.redirect_stdout(io.StringIO())):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def test_http_error_response_is_not_a_successful_ping(self):
        # /fail 보고가 503으로 거절됐는데 성공으로 보면 보고 대기 기록이 지워진다.
        response = mock.Mock()
        response.raise_for_status.side_effect = requests.HTTPError('503')
        with mock.patch.object(manager.requests, 'post', return_value=response):
            self.assertFalse(manager.ping_test('https://hc.example/abc/fail', 'message'))

    def test_successful_response_is_a_successful_ping(self):
        with mock.patch.object(manager.requests, 'get', return_value=mock.Mock()):
            self.assertTrue(manager.ping_test('https://hc.example/abc'))


class FormatSizeTest(unittest.TestCase):
    def test_sizes_are_shown_in_binary_units(self):
        self.assertEqual(manager.format_size(512), '512 B')
        self.assertEqual(manager.format_size(1234), '1.2 KB')
        self.assertEqual(manager.format_size(350 * 1024 * 1024), '350.0 MB')
        self.assertEqual(manager.format_size(int(1.2 * 1024 ** 3)), '1.2 GB')


class InitDbTest(unittest.TestCase):
    def test_init_db_adds_upload_tables_to_an_existing_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'checked_items.db'
            with sqlite3.connect(db_path) as conn:
                conn.execute('CREATE TABLE checked_items (hash_value TEXT PRIMARY KEY, title TEXT, created_at TEXT)')
                conn.execute("INSERT INTO checked_items VALUES ('abc', 'old', '2026-01-01 00:00:00')")
            with mock.patch.object(manager, 'get_db_path', return_value=db_path):
                manager.init_db()
            with sqlite3.connect(db_path) as conn:
                rows = conn.execute('SELECT hash_value FROM checked_items').fetchall()
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

        self.assertEqual(rows, [('abc',)])
        self.assertTrue({'uploaded_files', 'upload_failures'} <= tables)


class MainTest(ManagerTestCase):
    def setUp(self):
        super().setUp()
        self.enter(mock.patch.dict(os.environ, {
            'HEALTHCHECK_ETL_MANAGER': 'https://hc.example/abc',
        }))
        self.ping_test = self.patch(manager, 'ping_test')
        self.get_courses = self.patch(manager, 'get_courses', return_value=[COURSE])
        self.patch(manager, 'get_assignments', return_value=[])
        self.patch(manager, 'get_announcements', return_value=[])
        self.get_files = self.patch(manager, 'get_files', return_value=[])
        self.get_items = self.patch(manager, 'get_items', return_value=[])
        self.get_lectures = self.patch(manager, 'get_lectures', return_value=[lecture()])
        # 실제 NAS에 접속하지 않게 한다.
        self.patch(manager, 'iter_file_content', return_value=[b'x'])
        self.save_file = self.patch(manager, 'save_file', return_value=SaveResult('saved', NAS_PATH, 'h'))
        self.close_nas = self.patch(manager, 'close_nas')

    def give_up_on_next_upload(self):
        """파일 하나가 이미 두 번 실패했고, 이번 실행의 업로드도 실패한다."""
        self.get_lectures.return_value = []
        self.get_files.return_value = [canvas_file()]
        self.save_file.side_effect = UPLOAD_ERROR
        manager.record_upload_failure(9001, str(UPLOAD_ERROR))
        manager.record_upload_failure(9001, str(UPLOAD_ERROR))

    def pinged_urls(self):
        return [call.args[0] for call in self.ping_test.call_args_list]

    def test_nas_failure_below_the_limit_does_not_fail_the_run(self):
        self.get_files.return_value = [canvas_file()]
        self.save_file.side_effect = UPLOAD_ERROR

        manager.main()

        self.assertEqual(self.pinged_urls(), ['https://hc.example/abc/start', 'https://hc.example/abc'])

    def test_file_given_up_after_three_failures_is_reported_as_a_failed_run(self):
        self.give_up_on_next_upload()

        manager.main()

        self.assertEqual(self.pinged_urls()[-1], 'https://hc.example/abc/fail')
        failure_message = self.ping_test.call_args.args[1]
        self.assertIn('2026-2 응용전산물리 (001)', failure_message)
        self.assertIn('Ch05 근구하기.pdf', failure_message)
        self.assertIn('NAS 저장 3회 연속 실패', failure_message)

    def test_give_up_is_reported_only_once(self):
        self.give_up_on_next_upload()
        manager.main()

        manager.main()

        self.assertEqual(self.pinged_urls()[-1], 'https://hc.example/abc')

    def test_give_up_is_still_reported_when_a_later_file_request_is_forbidden(self):
        self.give_up_on_next_upload()

        def files_then_forbidden(course):
            yield canvas_file()
            raise Forbidden('forbidden')
        self.get_files.side_effect = files_then_forbidden

        manager.main()

        self.assertEqual(self.pinged_urls()[-1], 'https://hc.example/abc/fail')
        self.assertIn('NAS 저장 3회 연속 실패', self.ping_test.call_args.args[1])

    def test_give_up_left_by_a_crashed_run_is_reported_next_run(self):
        self.give_up_on_next_upload()
        self.add_todolist.side_effect = RuntimeError('todoist')
        with self.assertRaises(RuntimeError):
            manager.main()

        self.add_todolist.side_effect = None
        manager.main()

        self.assertEqual(self.pinged_urls()[-1], 'https://hc.example/abc/fail')
        self.assertEqual(self.save_file.call_count, 1)

    def test_give_up_report_is_kept_when_the_fail_ping_fails(self):
        self.give_up_on_next_upload()
        self.ping_test.return_value = False

        manager.main()

        self.assertNotEqual(manager.list_unreported_give_ups(), [])

    def test_give_up_whose_notice_was_interrupted_is_not_uploaded_after_it_is_reported(self):
        # 수동 안내와 보고 대기 표시는 남았지만 해시를 기록하기 전에 멈췄고,
        # 다음 실행에서는 그 파일이 보이지 않아 보고만 됐다.
        for _ in range(3):
            manager.record_upload_failure(9001, str(UPLOAD_ERROR))
        manager.mark_gave_up(9001, f'{FILE_TEXT} NAS 저장 3회 연속 실패: {UPLOAD_ERROR}')
        self.get_lectures.return_value = []
        manager.main()
        self.assertEqual(self.pinged_urls()[-1], 'https://hc.example/abc/fail')

        self.get_files.return_value = [canvas_file()]
        manager.main()

        self.save_file.assert_not_called()
        self.assertEqual(self.pinged_urls()[-1], 'https://hc.example/abc')

    def test_nas_connection_is_closed_at_the_end_of_the_run(self):
        manager.main()

        self.close_nas.assert_called_once()

    def test_nas_connection_is_closed_even_when_the_run_crashes(self):
        self.self_email.side_effect = RuntimeError

        with self.assertRaises(RuntimeError):
            manager.main()

        self.close_nas.assert_called_once()

    def test_run_registers_open_lectures_and_reports_success(self):
        manager.main()

        self.assertEqual(self.add_event.call_args.kwargs['title'], '2026-2 응용전산물리 (001) ch06')
        self.assertEqual(self.ping_test.call_args_list, [
            mock.call('https://hc.example/abc/start'),
            mock.call('https://hc.example/abc'),
        ])

    def test_learningx_failure_is_reported_as_a_failed_run(self):
        self.get_lectures.side_effect = LearningXError('LearningX 응답 오류: 500')

        manager.main()

        pinged_urls = [call.args[0] for call in self.ping_test.call_args_list]
        self.assertEqual(pinged_urls, ['https://hc.example/abc/start', 'https://hc.example/abc/fail'])
        failure_message = self.ping_test.call_args.args[1]
        self.assertIn('2026-2 응용전산물리 (001)', failure_message)
        self.assertIn('LearningX 응답 오류: 500', failure_message)

    def test_later_courses_are_still_processed_after_a_learningx_failure(self):
        self.get_courses.return_value = [COURSE, OTHER_COURSE]
        self.get_lectures.side_effect = self.lectures_or_error({
            COURSE.id: LearningXError('LearningX 응답 오류: 500'),
            OTHER_COURSE.id: [lecture(title='Lecture6-2')],
        })

        manager.main()

        self.assertEqual([call.kwargs['title'] for call in self.add_event.call_args_list],
                         ['2026-2 기본물리수학 (001) Lecture6-2'])
        failure_message = self.ping_test.call_args.args[1]
        self.assertIn('2026-2 응용전산물리 (001)', failure_message)
        self.assertNotIn('2026-2 기본물리수학 (001)', failure_message)

    @staticmethod
    def lectures_or_error(outcomes):
        def get_lectures(course):
            outcome = outcomes[course.id]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return get_lectures

    def test_other_items_are_still_announced_when_learningx_fails(self):
        self.get_lectures.side_effect = LearningXError('LearningX 응답 오류: 500')
        self.get_items.return_value = [lecture_module_item()]

        manager.main()

        self.self_email.assert_called_once_with(
            '[etl] 2026-2 응용전산물리 (001) ch06',
            f'2026-2 응용전산물리 (001) ch06\n\n타입: 줌/녹강\n\n링크: {LECTURE_URL}',
        )


if __name__ == '__main__':
    unittest.main()
