import os
import posixpath
import stat
import threading
import time
import unicodedata
import unittest
from types import SimpleNamespace
from unittest import mock

import requests
import xxhash

import nas
from nas import NAS_STAGING_DIR, NasUploadError, SaveResult
from nas_path import NAS_ROOT


SEM = '2026년 1학기'
COURSE_DIR = f'{NAS_ROOT}/2026년 1학기/물리학1'


def h(data):
    return xxhash.xxh3_128(data).hexdigest()


class FakeRemoteFile:
    """FakeSftp.open이 돌려주는 열린 파일"""

    def __init__(self, sftp, path, mode):
        self.sftp = sftp
        self.path = path
        self.mode = mode
        self.position = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def write(self, data):
        self.sftp.check()
        stored = self.sftp.files[self.path] + data
        if self.sftp.max_stored_bytes is not None:
            # 파이프라인 쓰기의 실패 응답은 paramiko가 확인하지 않아 조용히 덜 쓰인다.
            stored = stored[:self.sftp.max_stored_bytes]
        self.sftp.files[self.path] = stored

    def read(self, size=-1):
        self.sftp.check()
        content = self.sftp.files[self.path]
        end = len(content) if size is None or size < 0 else self.position + size
        data = content[self.position:end]
        self.position += len(data)
        return data

    def set_pipelined(self, pipelined=True):
        pass

    def prefetch(self, file_size=None):
        pass

    def close(self):
        pass


class FakeSftp:
    """메모리 위에서 nas.py가 쓰는 SFTP 메서드만 흉내 낸다."""

    def __init__(self):
        self.files = {}
        self.dirs = {'/home', '/home/Drive', '/home/Drive/서울대', NAS_ROOT, f'{NAS_ROOT}/{SEM}', COURSE_DIR}
        self.fail_with = None
        self.operations = 0
        self.max_stored_bytes = None
        self.mtimes = {}
        self.opened_for_write = []

    def check(self):
        self.operations += 1
        if self.fail_with is not None:
            raise self.fail_with

    def exists(self, path):
        return path in self.files or path in self.dirs

    def files_under(self, prefix):
        return sorted(path for path in self.files if path.startswith(prefix + '/'))

    def listdir_attr(self, path):
        self.check()
        if path not in self.dirs:
            raise FileNotFoundError(path)
        entries = []
        for child in self.dirs:
            if posixpath.dirname(child) == path:
                entries.append(SimpleNamespace(filename=posixpath.basename(child), st_size=0,
                                               st_mode=stat.S_IFDIR | 0o755))
        for child, content in self.files.items():
            if posixpath.dirname(child) == path:
                entries.append(SimpleNamespace(filename=posixpath.basename(child), st_size=len(content),
                                               st_mode=stat.S_IFREG | 0o644,
                                               st_mtime=self.mtimes.get(child, time.time())))
        return entries

    def stat(self, path):
        self.check()
        if path in self.dirs:
            return SimpleNamespace(st_size=0, st_mode=stat.S_IFDIR | 0o755)
        if path in self.files:
            return SimpleNamespace(st_size=len(self.files[path]), st_mode=stat.S_IFREG | 0o644)
        raise FileNotFoundError(path)

    def mkdir(self, path):
        self.check()
        if self.exists(path):
            raise OSError(f'exists: {path}')
        if posixpath.dirname(path) not in self.dirs:
            raise FileNotFoundError(path)
        self.dirs.add(path)

    def open(self, path, mode='r'):
        self.check()
        if posixpath.dirname(path) not in self.dirs:
            raise FileNotFoundError(path)
        if mode == 'wb':
            self.files[path] = b''
            self.opened_for_write.append(path)
        elif path not in self.files:
            raise FileNotFoundError(path)
        return FakeRemoteFile(self, path, mode)

    def rename(self, old, new):
        self.check()
        if old not in self.files:
            raise FileNotFoundError(old)
        if self.exists(new):
            raise OSError(f'exists: {new}')
        self.files[new] = self.files.pop(old)

    def remove(self, path):
        self.check()
        if path not in self.files:
            raise FileNotFoundError(path)
        del self.files[path]

    def close(self):
        pass


class SaveFileTest(unittest.TestCase):
    def setUp(self):
        nas.close()
        self.addCleanup(nas.close)
        self.fake = FakeSftp()
        self.transport = mock.Mock()
        patcher = mock.patch.object(nas, 'connect_from_env', return_value=(self.fake, self.transport))
        self.connect = patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_file_is_saved_in_the_matching_course_folder(self):
        result = nas.save_file(SEM, '물리학 1', 'hw.pdf', 7, 5, [b'he', b'llo'])
        self.assertEqual(result, SaveResult('saved', f'{COURSE_DIR}/hw.pdf', h(b'hello')))
        self.assertEqual(self.fake.files[f'{COURSE_DIR}/hw.pdf'], b'hello')
        self.assertEqual(self.fake.files_under(NAS_STAGING_DIR), [])

    def test_missing_semester_and_course_folders_are_created(self):
        result = nas.save_file('2027년 1학기', '새 강의', 'a.pdf', 8, 1, [b'x'])
        self.assertEqual(result.remote_path, f'{NAS_ROOT}/2027년 1학기/새 강의/a.pdf')

    def test_nfd_course_folder_is_reused(self):
        self.fake.dirs.add(f'{NAS_ROOT}/{SEM}/' + unicodedata.normalize('NFD', '역학'))
        result = nas.save_file(SEM, '역학', 'a.pdf', 9, 1, [b'x'])
        self.assertTrue(result.remote_path.startswith(f'{NAS_ROOT}/{SEM}/' + unicodedata.normalize('NFD', '역학')))

    def test_nfd_semester_folder_is_reused(self):
        nfd_semester = unicodedata.normalize('NFD', '2025년 여름')
        self.fake.dirs.add(f'{NAS_ROOT}/{nfd_semester}')
        result = nas.save_file('2025년 여름', '영어', 'a.pdf', 10, 1, [b'x'])
        self.assertEqual(result.remote_path, f'{NAS_ROOT}/{nfd_semester}/영어/a.pdf')
        self.assertNotIn(f'{NAS_ROOT}/2025년 여름', self.fake.dirs)

    def test_identical_file_with_same_name_is_not_saved_again(self):
        self.fake.files[f'{COURSE_DIR}/a.pdf'] = b'hello'
        result = nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 5, [b'hello'])
        self.assertEqual(result, SaveResult('already_present', f'{COURSE_DIR}/a.pdf', h(b'hello')))
        self.assertNotIn(f'{COURSE_DIR}/a (2).pdf', self.fake.files)
        self.assertEqual(self.fake.files_under(NAS_STAGING_DIR), [])

    def test_identical_file_saved_under_a_numbered_name_is_recognized(self):
        self.fake.files[f'{COURSE_DIR}/a.pdf'] = b'other'
        self.fake.files[f'{COURSE_DIR}/a (2).pdf'] = b'hello'
        result = nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 5, [b'hello'])
        self.assertEqual(result.outcome, 'already_present')
        self.assertEqual(result.remote_path, f'{COURSE_DIR}/a (2).pdf')

    def test_different_file_with_same_name_and_size_gets_numbered_name(self):
        self.fake.files[f'{COURSE_DIR}/a.pdf'] = b'world'
        result = nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 5, [b'hello'])
        self.assertEqual(result, SaveResult('saved', f'{COURSE_DIR}/a (2).pdf', h(b'hello')))
        self.assertEqual(self.fake.files[f'{COURSE_DIR}/a.pdf'], b'world')

    def test_write_the_nas_silently_dropped_is_an_upload_error(self):
        self.fake.max_stored_bytes = 2
        with self.assertRaisesRegex(NasUploadError, '크기 불일치'):
            nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 5, [b'he', b'llo'])
        self.assertNotIn(f'{COURSE_DIR}/a.pdf', self.fake.files)
        self.assertEqual(self.fake.files_under(NAS_STAGING_DIR), [])

    def test_each_attempt_writes_its_own_staging_file(self):
        # 실행이 겹쳐도 다른 실행의 임시 파일을 덮어쓰거나 옮기지 않는다.
        nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 1, [b'x'])
        nas.save_file(SEM, '물리학 1', 'b.pdf', 7, 1, [b'y'])
        first, second = self.fake.opened_for_write
        self.assertNotEqual(first, second)

    def test_stale_staging_files_are_removed_and_fresh_ones_left_alone(self):
        fresh = f'{NAS_STAGING_DIR}/7.other-run.part'
        stale = f'{NAS_STAGING_DIR}/8.old-run.part'
        self.fake.dirs.add(NAS_STAGING_DIR)
        self.fake.files[fresh] = b'he'
        self.fake.files[stale] = b'he'
        self.fake.mtimes[stale] = time.time() - 2 * 24 * 3600

        nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 1, [b'x'])

        self.assertEqual(self.fake.files_under(NAS_STAGING_DIR), [fresh])

    def test_directory_with_the_same_name_is_not_a_candidate(self):
        self.fake.dirs.add(f'{COURSE_DIR}/README')
        result = nas.save_file(SEM, '물리학 1', 'README', 11, 0, [])
        self.assertEqual(result, SaveResult('saved', f'{COURSE_DIR}/README (2)', h(b'')))

    def test_size_mismatch_is_an_upload_error_and_leaves_no_part_file(self):
        with self.assertRaisesRegex(NasUploadError, '크기 불일치'):
            nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 10, [b'hello'])
        self.assertEqual(self.fake.files_under(NAS_STAGING_DIR), [])
        self.assertNotIn(f'{COURSE_DIR}/a.pdf', self.fake.files)

    def test_download_error_is_an_upload_error_without_its_message(self):
        def chunks():
            yield b'he'
            raise requests.ConnectionError('https://etl.example/files/7?verifier=SECRET')
        with self.assertRaises(NasUploadError) as caught:
            nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 5, chunks())
        self.assertIn('Canvas 다운로드 실패: ConnectionError', str(caught.exception))
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertEqual(self.fake.files_under(NAS_STAGING_DIR), [])

    def test_dropped_connection_fails_every_remaining_file_in_the_run(self):
        self.fake.fail_with = EOFError()
        for file_id in (1, 2):
            with self.assertRaisesRegex(NasUploadError, 'NAS 저장 실패: EOFError'):
                nas.save_file(SEM, '물리학 1', 'a.pdf', file_id, 1, [b'x'])

    def test_unexpected_error_from_the_nas_is_an_upload_error(self):
        # NAS 폴더에 UTF-8이 아닌 이름이 있으면 paramiko가 목록을 읽다 UnicodeDecodeError를 낸다.
        self.fake.fail_with = UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')
        with self.assertRaisesRegex(NasUploadError, 'NAS 저장 실패: UnicodeDecodeError'):
            nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 1, [b'x'])

    def test_rename_refused_because_the_target_appeared_is_an_upload_error(self):
        # 이름을 정한 뒤 옮기기 직전에 같은 이름이 생긴 경우(예: Synology Drive 동기화)
        with mock.patch.object(self.fake, 'rename', side_effect=OSError('exists')):
            with self.assertRaisesRegex(NasUploadError, 'NAS 저장 실패: OSError'):
                nas.save_file(SEM, '물리학 1', 'a.pdf', 7, 1, [b'x'])
        self.assertEqual(self.fake.files_under(NAS_STAGING_DIR), [])

    def test_stalled_nas_is_not_used_again_for_the_rest_of_the_run(self):
        # 작업이 시간 초과로 끝난 연결은 다시 쓰면 파일마다 시간 제한만큼 또 기다린다.
        self.fake.fail_with = TimeoutError()
        with self.assertRaisesRegex(NasUploadError, 'NAS 저장 실패: TimeoutError'):
            nas.save_file(SEM, '물리학 1', 'a.pdf', 1, 1, [b'x'])
        self.assertEqual(self.fake.operations, 1)

        with self.assertRaisesRegex(NasUploadError, 'NAS 저장 실패: TimeoutError'):
            nas.save_file(SEM, '물리학 1', 'b.pdf', 2, 1, [b'x'])

        self.assertEqual(self.fake.operations, 1)
        self.transport.close.assert_called()
        self.connect.assert_called_once()

    def test_connection_failure_is_remembered_for_the_rest_of_the_run(self):
        self.connect.side_effect = NasUploadError('NAS 접속 실패: TimeoutError')
        for file_id in (1, 2):
            with self.assertRaisesRegex(NasUploadError, 'NAS 접속 실패: TimeoutError'):
                nas.save_file(SEM, '물리학 1', 'a.pdf', file_id, 1, [b'x'])
        self.connect.assert_called_once()

    def test_close_allows_reconnecting_next_run(self):
        self.connect.side_effect = [NasUploadError('NAS 접속 실패: TimeoutError'), (self.fake, mock.Mock())]
        with self.assertRaises(NasUploadError):
            nas.save_file(SEM, '물리학 1', 'a.pdf', 1, 1, [b'x'])
        nas.close()
        self.assertEqual(nas.save_file(SEM, '물리학 1', 'a.pdf', 1, 1, [b'x']).outcome, 'saved')


class ConnectTest(unittest.TestCase):
    """connect_from_env 자체 (패치하지 않음)"""

    HOST_KEY = nas.paramiko.RSAKey.generate(1024)
    ENV = {'NAS_HOST': 'h', 'NAS_SFTP_PORT': '22', 'NAS_HYEONU_ID': 'u', 'NAS_HYEONU_PASSWORD': 'p',
           'NAS_HOST_KEY': f'{HOST_KEY.get_name()} {HOST_KEY.get_base64()}'}

    def test_missing_host_key_is_an_upload_error(self):
        env = {name: value for name, value in self.ENV.items() if name != 'NAS_HOST_KEY'}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(NasUploadError, 'NAS_HOST_KEY'):
                nas.connect_from_env()

    def test_invalid_host_key_is_an_upload_error(self):
        for value in ('not-a-key', 'ssh-foo AAAA', 'ssh-ed25519 AAAA'):
            with self.subTest(value=value), mock.patch.dict(os.environ, dict(self.ENV, NAS_HOST_KEY=value), clear=True):
                with self.assertRaisesRegex(NasUploadError, 'NAS_HOST_KEY'):
                    nas.connect_from_env()

    def test_server_is_verified_against_the_pinned_host_key(self):
        # 비밀번호를 보내기 전에 NAS의 서버 키가 맞는지 확인해야 다른 서버가 가로채지 못한다.
        with mock.patch.dict(os.environ, self.ENV, clear=True), \
             mock.patch.object(nas.socket, 'create_connection'), \
             mock.patch.object(nas.paramiko, 'Transport') as transport_class, \
             mock.patch.object(nas.paramiko.SFTPClient, 'from_transport'):
            nas.connect_from_env()
        hostkey = transport_class.return_value.connect.call_args.kwargs['hostkey']
        self.assertEqual(hostkey.asbytes(), self.HOST_KEY.asbytes())

    def test_missing_paramiko_is_an_upload_error(self):
        # paramiko가 없는 환경에서도 다른 알림은 계속 보내야 하므로 NAS 저장만 실패시킨다.
        with mock.patch.dict(os.environ, self.ENV, clear=True), \
             mock.patch.object(nas.socket, 'create_connection'), \
             mock.patch.object(nas, 'paramiko', None):
            with self.assertRaisesRegex(NasUploadError, 'paramiko'):
                nas.connect_from_env()

    def test_missing_env_is_an_upload_error_naming_the_variable(self):
        env = {'NAS_HOST': 'h', 'NAS_SFTP_PORT': '22', 'NAS_HYEONU_ID': 'u'}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(NasUploadError, 'NAS_HYEONU_PASSWORD'):
                nas.connect_from_env()

    def test_connection_error_does_not_expose_its_message(self):
        env = dict(self.ENV, NAS_HYEONU_PASSWORD='pw-SECRET')
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(nas.socket, 'create_connection', side_effect=TimeoutError('pw-SECRET')):
            with self.assertRaises(NasUploadError) as caught:
                nas.connect_from_env()
        self.assertEqual(str(caught.exception), 'NAS 접속 실패: TimeoutError')

    def test_invalid_port_is_an_upload_error(self):
        env = dict(self.ENV, NAS_SFTP_PORT='abc')
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(NasUploadError, 'NAS_SFTP_PORT'):
                nas.connect_from_env()

    def test_sftp_session_that_never_starts_is_an_upload_error(self):
        # 로그인 뒤 SFTP 세션이 응답하지 않으면 paramiko는 시간 제한 없이 기다린다.
        # 연결을 끊으면 그 대기가 예외로 끝난다.
        closed = threading.Event()

        def wait_until_closed(transport):
            if closed.wait(timeout=2):
                raise EOFError()
            return mock.MagicMock()

        with mock.patch.dict(os.environ, self.ENV, clear=True), \
             mock.patch.object(nas, 'SFTP_SETUP_TIMEOUT', 0.05), \
             mock.patch.object(nas.socket, 'create_connection'), \
             mock.patch.object(nas.paramiko, 'Transport') as transport_class, \
             mock.patch.object(nas.paramiko.SFTPClient, 'from_transport', side_effect=wait_until_closed):
            transport_class.return_value.close.side_effect = closed.set
            with self.assertRaisesRegex(NasUploadError, 'NAS 접속 실패: EOFError'):
                nas.connect_from_env()

    def test_sftp_operations_get_a_timeout_and_keepalive(self):
        with mock.patch.dict(os.environ, self.ENV, clear=True), \
             mock.patch.object(nas.socket, 'create_connection'), \
             mock.patch.object(nas.paramiko, 'Transport') as transport_class, \
             mock.patch.object(nas.paramiko.SFTPClient, 'from_transport') as from_transport:
            nas.connect_from_env()
        transport_class.return_value.set_keepalive.assert_called_once_with(30)
        from_transport.return_value.get_channel.return_value.settimeout.assert_called_once_with(60)


if __name__ == '__main__':
    unittest.main()
