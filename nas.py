"""
Canvas 파일을 NAS(Synology)에 SFTP로 저장한다.

받는 동안에는 Synology Drive가 동기화하지 않는 임시 폴더에 쓰고, 다 받은 뒤 강의 폴더로 옮긴다.
연결은 실행 한 번 동안 하나만 쓰며, main이 끝날 때 close()로 닫는다.
"""
import base64
import os
import socket
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Iterable

import xxhash

try:
    import paramiko
except ImportError:
    # paramiko가 없어도 다른 알림은 보내야 하므로 NAS 저장만 실패시킨다.
    paramiko = None

from nas_path import NAS_ROOT, is_same_name_candidate, match_folder, next_free_name


NAS_STAGING_DIR = '/home/.etl-upload'
CONNECT_TIMEOUT = 15
SFTP_OPERATION_TIMEOUT = 60
SFTP_KEEPALIVE = 30
SFTP_SETUP_TIMEOUT = 60
READ_CHUNK_SIZE = 1024 * 1024
# 이보다 오래된 임시 파일은 끝나지 않은 이전 실행이 남긴 것으로 보고 지운다.
STALE_PART_SECONDS = 24 * 60 * 60
ENV_NAMES = ('NAS_HOST', 'NAS_SFTP_PORT', 'NAS_HYEONU_ID', 'NAS_HYEONU_PASSWORD', 'NAS_HOST_KEY')

# 실행(프로세스) 한 번 동안만 유지되는 연결과 접속 실패
_connection = None
_connect_error = None


class NasUploadError(Exception):
    """NAS에 파일을 저장하지 못했을 때 발생한다. 메시지에는 예외 종류만 담는다."""


@dataclass(frozen=True)
class SaveResult:
    outcome: str  # 'saved' 또는 'already_present'
    remote_path: str
    content_hash: str  # xxh3_128 hexdigest


def connect_from_env():
    """
    .env의 NAS 접속 정보로 SFTP에 접속해 (sftp, transport)를 돌려준다.
    예외 메시지에는 비밀번호 등이 들어갈 수 있어 예외 종류만 남긴다.
    """
    values = {}
    for name in ENV_NAMES:
        value = os.getenv(name)
        if not value:
            raise NasUploadError(f'NAS 환경 변수 없음: {name}')
        values[name] = value
    try:
        port = int(values['NAS_SFTP_PORT'])
    except ValueError:
        raise NasUploadError('NAS 환경 변수 오류: NAS_SFTP_PORT') from None
    if paramiko is None:
        raise NasUploadError('NAS 접속 실패: paramiko가 설치되지 않음')
    host_key = _parse_host_key(values['NAS_HOST_KEY'])

    sock = None
    transport = None
    try:
        sock = socket.create_connection((values['NAS_HOST'], port), timeout=CONNECT_TIMEOUT)
        transport = paramiko.Transport(sock)
        # 로그인과 SFTP 세션 시작에는 paramiko가 시간 제한 없이 기다리는 곳이 있다.
        # 시간이 지나면 연결을 끊어 그 대기를 예외로 끝낸다.
        watchdog = threading.Timer(SFTP_SETUP_TIMEOUT, transport.close)
        watchdog.daemon = True
        watchdog.start()
        try:
            # 서버 키가 고정해 둔 키와 다르면 비밀번호를 보내기 전에 실패한다.
            transport.connect(hostkey=host_key, username=values['NAS_HYEONU_ID'],
                              password=values['NAS_HYEONU_PASSWORD'])
            # create_connection의 타임아웃은 TCP 접속에만 걸리므로 접속 뒤의 작업에도 시간 제한을 둔다.
            transport.set_keepalive(SFTP_KEEPALIVE)
            sftp = paramiko.SFTPClient.from_transport(transport)
            sftp.get_channel().settimeout(SFTP_OPERATION_TIMEOUT)
        finally:
            watchdog.cancel()
        return sftp, transport
    except Exception as e:
        if transport is not None:
            transport.close()
        elif sock is not None:
            sock.close()
        raise NasUploadError(f'NAS 접속 실패: {type(e).__name__}') from None


def _parse_host_key(line):
    """known_hosts 형식의 '키종류 base64' 문자열(예: 'ssh-ed25519 AAAA...')을 읽는다."""
    try:
        key_type, key_data = line.split()[:2]
        return paramiko.PKey.from_type_string(key_type, base64.b64decode(key_data, validate=True))
    except Exception:
        # 형식 오류, 모르는 키 종류(UnknownKeyType) 등 어떤 이유든 설정 오류로 본다.
        raise NasUploadError('NAS 환경 변수 오류: NAS_HOST_KEY') from None


def _get_sftp():
    global _connection, _connect_error
    if _connect_error is not None:
        # 접속에 실패했거나 연결이 끊긴 실행에서는 파일마다 다시 접속하지 않는다.
        raise _connect_error
    if _connection is None:
        try:
            _connection = connect_from_env()
        except NasUploadError as e:
            _connect_error = e
            raise
    return _connection[0]


def _drop_connection(error):
    """연결을 닫고, error가 있으면 이번 실행의 나머지 파일을 그 오류로 바로 실패시킨다."""
    global _connection, _connect_error
    if _connection is not None:
        sftp, transport = _connection
        # transport를 먼저 닫아야 멈춘 NAS에 sftp.close가 응답을 기다리지 않는다.
        for resource in (transport, sftp):
            try:
                resource.close()
            except Exception:
                pass
    _connection = None
    _connect_error = error


def _is_connection_broken(error):
    if isinstance(error, (TimeoutError, EOFError, paramiko.SSHException)):
        return True
    return _connection is not None and not _connection[1].is_active()


def close():
    """연결을 닫고 이번 실행의 접속 실패 기록도 지운다."""
    _drop_connection(None)


def _ensure_dir(sftp, path):
    try:
        sftp.stat(path)
    except FileNotFoundError:
        sftp.mkdir(path)


def _ensure_child_dir(sftp, parent, wanted):
    """parent 안에서 wanted에 해당하는 폴더를 찾고, 없으면 만들어 그 경로를 돌려준다."""
    subdirs = [entry.filename for entry in sftp.listdir_attr(parent) if stat.S_ISDIR(entry.st_mode)]
    name = match_folder(subdirs, wanted)
    path = f'{parent}/{name}'
    if name not in subdirs:
        sftp.mkdir(path)
    return path


def _remove_stale_parts(sftp):
    """끝나지 않은 이전 실행이 남긴 오래된 임시 파일을 지운다. 진행 중인 다른 실행의 것은 두다."""
    cutoff = time.time() - STALE_PART_SECONDS
    for entry in sftp.listdir_attr(NAS_STAGING_DIR):
        if entry.filename.endswith('.part') and entry.st_mtime is not None and entry.st_mtime < cutoff:
            _remove_quietly(sftp, f'{NAS_STAGING_DIR}/{entry.filename}')


def _download_to(sftp, part_path, expected_size, chunks):
    """chunks를 part_path에 쓰고 내용 해시를 돌려준다."""
    _ensure_dir(sftp, NAS_STAGING_DIR)
    _remove_stale_parts(sftp)
    hasher = xxhash.xxh3_128()
    received = 0
    with sftp.open(part_path, 'wb') as remote_file:
        remote_file.set_pipelined(True)
        iterator = iter(chunks)
        while True:
            # requests 예외는 OSError의 하위 클래스라서 NAS 쪽 오류와 따로 잡는다.
            try:
                chunk = next(iterator)
            except StopIteration:
                break
            except Exception as e:
                raise NasUploadError(f'Canvas 다운로드 실패: {type(e).__name__}') from None
            remote_file.write(chunk)
            hasher.update(chunk)
            received += len(chunk)
    if received != expected_size:
        raise NasUploadError(f'크기 불일치: 받은 {received}바이트, 예상 {expected_size}바이트')
    # 파이프라인 쓰기의 실패 응답은 paramiko가 확인하지 않으므로 NAS에 실제로 쓰인 크기를 본다.
    stored = sftp.stat(part_path).st_size
    if stored != expected_size:
        raise NasUploadError(f'크기 불일치: NAS에 쓰인 {stored}바이트, 예상 {expected_size}바이트')
    return hasher.hexdigest()


def _hash_remote(sftp, path):
    hasher = xxhash.xxh3_128()
    with sftp.open(path, 'rb') as remote_file:
        remote_file.prefetch()
        while True:
            data = remote_file.read(READ_CHUNK_SIZE)
            if not data:
                break
            hasher.update(data)
    return hasher.hexdigest()


def _find_identical(sftp, course_path, entries, file_name, size, content_hash):
    """같은 이름(번호 붙은 사본 포함)이고 내용도 같은 파일의 경로를 돌려준다. 없으면 None."""
    for entry in sorted(entries, key=lambda entry: entry.filename):
        if stat.S_ISDIR(entry.st_mode) or not is_same_name_candidate(entry.filename, file_name):
            continue
        if entry.st_size != size:
            continue
        path = f'{course_path}/{entry.filename}'
        if _hash_remote(sftp, path) == content_hash:
            return path
    return None


def _remove_quietly(sftp, path):
    try:
        sftp.remove(path)
    except Exception:
        pass


def save_file(semester_dir: str, course_title: str, file_name: str, file_id: int,
              expected_size: int, chunks: Iterable[bytes]) -> SaveResult:
    """
    chunks를 NAS의 학기/강의 폴더에 저장한다. 같은 내용의 파일이 이미 있으면 저장하지 않는다.
    어떤 실패든 NasUploadError로 알린다.
    """
    sftp = _get_sftp()
    # 실행이 겹쳐도 서로의 임시 파일을 덮어쓰거나 옮기지 않도록 시도마다 다른 이름을 쓴다.
    part_path = f'{NAS_STAGING_DIR}/{file_id}.{uuid.uuid4().hex}.part'
    try:
        content_hash = _download_to(sftp, part_path, expected_size, chunks)
        semester_path = _ensure_child_dir(sftp, NAS_ROOT, semester_dir)
        course_path = _ensure_child_dir(sftp, semester_path, course_title)
        entries = sftp.listdir_attr(course_path)
        existing = _find_identical(sftp, course_path, entries, file_name, expected_size, content_hash)
        if existing is not None:
            _remove_quietly(sftp, part_path)
            return SaveResult('already_present', existing, content_hash)
        name = next_free_name([entry.filename for entry in entries], file_name)
        remote_path = f'{course_path}/{name}'
        # rename은 대상이 이미 있으면 실패하므로 사용자 파일을 덮어쓰지 않는다(posix_rename은 덮어씀).
        sftp.rename(part_path, remote_path)
        return SaveResult('saved', remote_path, content_hash)
    except NasUploadError:
        _remove_quietly(sftp, part_path)
        raise
    except Exception as e:
        error = NasUploadError(f'NAS 저장 실패: {type(e).__name__}')
        if _is_connection_broken(e):
            # 멈춘 연결을 계속 쓰면 파일마다 시간 제한만큼 기다린다. 임시 파일은 Drive 밖이라
            # 지우지 않고 남겨 두며, 하루가 지나면 다음 업로드가 지운다.
            _drop_connection(error)
        else:
            _remove_quietly(sftp, part_path)
        raise error from None
