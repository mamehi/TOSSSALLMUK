#!/usr/bin/env python3
"""macOS에서 Toss Front의 무선 ADB 연결과 설치를 관리한다."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
AURORA_PROJECT = 'https://gitlab.com/api/v4/projects/AuroraOSS%2FAuroraStore'
AURORA_CERT = '4c626157ad02bda3401a7263555f68a79663fc3e13a4d4369a12570941aa280f'
CHROMIUM_HASH = '3ddf92ea3e222da1f87d0fc71ba9b62cc86f1bc5d0bcd4d4a91b094a7a188ea0'
A2DP_HASH = 'ada2b747f35ac7812accc09a2f54007859961846199cc6efd7588a97b17636e3'
DEFAULT_MODULE_REPO = 'KOWX712/PlayIntegrityFix' #https://github.com/KOWX712/PlayIntegrityFix thanks.
MAGISK = 'com.topjohnwu.magisk'


class InstallError(Exception):
    pass


def run(command: list[str], *, data: str | None = None, timeout: int = 15,
        check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command, input=data, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=timeout,
    )
    if check and result.returncode:
        raise InstallError(result.stdout.strip() or f'{command[0]} 종료 코드 {result.returncode}')
    return result


class Adb:
    def __init__(self, executable: str, port: int | None) -> None:
        self.command = [executable] + (['-P', str(port)] if port else [])

    def __call__(self, *args: str, **kwargs) -> subprocess.CompletedProcess[str]:
        return run(self.command + list(args), **kwargs)


@dataclass(frozen=True)
class Device:
    serial: str
    transport: str
    model: str

    def call(self, adb: Adb, *args: str, **kwargs) -> subprocess.CompletedProcess[str]:
        target = ['-t', self.transport] if self.transport else ['-s', self.serial]
        return adb(*target, *args, **kwargs)

    def shell(self, adb: Adb, command: str, **kwargs) -> subprocess.CompletedProcess[str]:
        return self.call(adb, 'shell', command, **kwargs)


@dataclass(frozen=True)
class Service:
    name: str
    kind: str
    address: str
    host: str
    port: int


@dataclass(frozen=True)
class MagiskModule:
    module_id: str
    name: str
    version: str


def parse_port(value: str) -> int:
    if not re.fullmatch(r'[0-9]{1,5}', value) or not 1 <= int(value) <= 65535:
        raise InstallError('포트는 1~65535 사이의 숫자여야 합니다.')
    return int(value)


def endpoint(value: str) -> tuple[str, int, str]:
    host, sep, port_text = value.rpartition(':')
    if not sep:
        raise InstallError('기기 화면의 IP:포트를 입력하세요.')
    ip = ipaddress.ip_address(host.strip('[]'))
    port = parse_port(port_text)
    return str(ip), port, f'[{ip}]:{port}' if ip.version == 6 else f'{ip}:{port}'


def discover(adb: Adb) -> list[Service]:
    result = adb('mdns', 'services', check=False)
    services = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        name, kind, address = fields
        kind = kind.rstrip('.')
        if kind not in ('_adb-tls-pairing._tcp', '_adb-tls-connect._tcp'):
            continue
        try:
            host, port, address = endpoint(address)
        except (ValueError, InstallError):
            continue
        service = Service(name.rstrip('.'), kind, address, host, port)
        if service not in services:
            services.append(service)
    return services


def connected_fronts(adb: Adb) -> list[Device]:
    devices = {}
    for line in adb('devices', '-l').stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] != 'device':
            continue
        info = dict(field.split(':', 1) for field in fields[2:] if ':' in field)
        if info.get('device') not in (None, 'front'):
            continue
        device = Device(fields[0], info.get('transport_id', ''), info.get('model', 'Toss_Front'))
        try:
            props = device.shell(adb, 'getprop ro.product.device; getprop ro.serialno',
                                 check=False, timeout=5)
        except subprocess.TimeoutExpired:
            continue
        product, _, hardware_serial = props.stdout.strip().partition('\n')
        if props.returncode == 0 and product == 'front':
            serial = hardware_serial.strip()
            key = serial if serial.lower() not in ('', 'unknown', 'null') else device.serial
            devices.setdefault(key, device)
    return list(devices.values())


def choose(items: list, label, *, auto: bool = False):
    if auto and len(items) == 1:
        return items[0]
    for number, item in enumerate(items, start=1):
        print(f'{number}. {label(item)}')
    value = input('번호 (Enter로 취소) > ').strip()
    if not value:
        return None
    if value.isascii() and value.isdecimal() and len(value) <= len(str(len(items))):
        number = int(value)
        if 1 <= number <= len(items):
            return items[number - 1]
    raise InstallError('목록에 있는 번호를 선택하세요.')


def connect(adb: Adb, address: str) -> bool:
    try:
        result = adb('connect', address, check=False, timeout=7)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and bool(re.search(
        r'(?m)^(?:already )?connected to ', result.stdout,
    ))


def manual_connect(adb: Adb) -> None:
    services = [item for item in discover(adb) if item.kind == '_adb-tls-connect._tcp']
    for number, service in enumerate(services, start=1):
        print(f'{number}. {service.address} ({service.name})')
    value = input('연결할 번호 또는 무선 디버깅 메인 화면의 IP:포트 (Enter로 취소) > ').strip()
    if not value:
        return
    address = (services[int(value) - 1].address
               if re.fullmatch(r'[0-9]{1,4}', value) and 1 <= int(value) <= len(services)
               else endpoint(value)[2])
    if not connect(adb, address):
        raise InstallError(f'{address} 연결 실패. 주소와 기존 페어링 상태를 확인하세요.')


def pair(adb: Adb) -> None:
    value = input('페어링 창의 포트 또는 IP:포트 (Enter로 취소) > ').strip()
    if not value:
        return
    if ':' in value:
        host, _, address = endpoint(value)
    else:
        port = parse_port(value)
        matches = [item for item in discover(adb) if item.port == port
                   and item.kind == '_adb-tls-pairing._tcp']
        if matches:
            target = choose(matches, lambda item: item.address, auto=True)
            if target is None:
                return
            host, address = target.host, target.address
        else:
            ip = ipaddress.ip_address(input('같은 페어링 창의 IP 주소 > ').strip().strip('[]'))
            host, _, address = endpoint(f'{ip}:{port}')

    active = {item.address for item in discover(adb)
              if item.host == host and item.kind == '_adb-tls-connect._tcp'}
    if len(active) == 1 and connect(adb, next(iter(active))):
        print('기존 ADB 페어링으로 연결했습니다.')
        return

    code = getpass.getpass('6자리 페어링 코드 > ').strip()
    if not re.fullmatch(r'[0-9]{6}', code):
        raise InstallError('페어링 코드는 숫자 6자리여야 합니다.')
    result = adb('pair', address, data=code + '\n', check=False, timeout=25)
    if result.returncode or 'Successfully paired' not in result.stdout:
        raise InstallError('페어링 실패. 기기에서 새 코드와 포트를 열고 다시 시도하세요.')
    print(f'{address} 페어링 완료.')
    guid_match = re.search(r'\[guid=([^\]]+)\]', result.stdout)
    guid = guid_match.group(1) if guid_match else None
    for _ in range(4):
        services = [item for item in discover(adb)
                    if item.host == host and item.kind == '_adb-tls-connect._tcp']
        exact = [item for item in services if item.name == guid]
        candidates = exact or services
        if len(candidates) == 1 and connect(adb, candidates[0].address):
            return
        time.sleep(1)
    print('페어링을 완료했습니다. c에서 무선 디버깅 메인 화면의 연결 포트를 입력하세요.')


def select_device(adb: Adb) -> Device | None:
    while True:
        devices = connected_fronts(adb)
        print('\n연결된 Toss Front')
        for number, device in enumerate(devices, start=1):
            print(f'{number}. {device.model.replace("_", " ")} ({device.serial})')
        if not devices:
            print('현재 연결된 Toss Front가 없습니다.')
        if len(devices) == 1:
            print('Enter로 연결된 기기 선택')
        print('p 새 페어링 / c 기존 페어링 연결 / r 새로고침 / q 종료')
        value = input('기기 선택 > ').strip().lower()
        try:
            if not value and len(devices) == 1:
                return devices[0]
            if value == 'q':
                return None
            if value == 'p':
                pair(adb)
            elif value == 'c':
                manual_connect(adb)
            elif value.isascii() and value.isdecimal() and len(value) <= len(str(len(devices))):
                number = int(value)
                if 1 <= number <= len(devices):
                    return devices[number - 1]
                print('목록에 있는 번호를 선택하세요.')
            elif value != 'r':
                print('기기 번호 또는 p, c, r, q를 입력하세요.')
        except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f'연결 실패 · {error}', file=sys.stderr)


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def local_asset(name: str, *alternatives: Path) -> Path:
    for path in (HERE / name, *alternatives):
        if path.is_file():
            return path
    raise InstallError(f'{name} 파일을 {HERE}에 두세요.')


def open_url(url: str):
    return urlopen(Request(url, headers={'User-Agent': 'Toss-Front-Installer/1.0'}), timeout=25)


def get_json(url: str) -> dict:
    with open_url(url) as response:
        value = json.load(response)
    if not isinstance(value, dict):
        raise InstallError(f'릴리스 응답 형식 오류 · {url}')
    return value


def download(url: str, destination: Path) -> None:
    with open_url(url) as response, destination.open('wb') as output:
        shutil.copyfileobj(response, output)


def sdk_tool(name: str) -> str:
    if executable := shutil.which(name):
        return executable
    sdk_roots = [Path(os.environ[key]).expanduser()
                 for key in ('ANDROID_SDK_ROOT', 'ANDROID_HOME') if os.environ.get(key)]
    sdk_roots.append(Path.home() / 'Library/Android/sdk')
    candidates = [tool for root in sdk_roots for tool in (root / 'build-tools').glob(f'*/{name}')]
    candidates.sort(key=lambda tool: tuple(int(x) for x in re.findall(r'\d+', tool.parent.name)),
                    reverse=True)
    candidates.append(WORKSPACE / '.local/sdk/android-15' / name)
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    raise InstallError(f'Android SDK Build-Tools에서 {name}을 설치하고 PATH 또는 ANDROID_HOME을 설정하세요.')


def verify_apk(path: Path, package: str, cert: str, sdk: str) -> None:
    result = run([sdk_tool('apksigner'), 'verify', '--min-sdk-version', sdk,
                  '--max-sdk-version', sdk, '--print-certs', str(path)], timeout=60)
    signers = re.findall(r'(?m)^Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F]+)$', result.stdout)
    if [signer.lower() for signer in signers] != [cert]:
        raise InstallError(f'{path.name}의 APK 서명 인증서가 일치하지 않습니다.')
    manifest = run([sdk_tool('aapt'), 'dump', 'badging', str(path)], timeout=30)
    if not re.search(rf"(?m)^package: name='{re.escape(package)}' ", manifest.stdout):
        raise InstallError(f'{path.name}의 패키지 이름이 {package}와 일치하지 않습니다.')


def install_apk(adb: Adb, device: Device, path: Path, package: str) -> None:
    result = device.call(adb, 'install', '-r', str(path), timeout=180)
    if 'Success' not in result.stdout.splitlines():
        raise InstallError(result.stdout.strip() or f'{path.name} 설치 결과를 확인할 수 없습니다.')
    installed = device.shell(adb, f'pm path {package}')
    if not installed.stdout.startswith('package:'):
        raise InstallError(f'{package} 설치를 패키지 관리자에서 확인할 수 없습니다.')
    print(f'설치 완료 · {path.name}')


def install_aurora(adb: Adb, device: Device, tmp: Path, sdk: str) -> None:
    version = get_json(f'{AURORA_PROJECT}/releases/permalink/latest').get('tag_name', '')
    if not isinstance(version, str) or not re.fullmatch(r'\d+(?:\.\d+){1,3}', version):
        raise InstallError('AuroraOSS의 최신 안정판 버전을 확인할 수 없습니다.')
    filename = f'AuroraStore-{version}.apk'
    apk = tmp / filename
    download(f'https://www.auroraoss.com/downloads/AuroraStore/Release/{filename}', apk)
    verify_apk(apk, 'com.aurora.store', AURORA_CERT, sdk)
    install_apk(adb, device, apk, 'com.aurora.store')


def install_chromium(adb: Adb, device: Device) -> None:
    name = 'Chromium-arm64-1766957.apk'
    apk = local_asset(name, WORKSPACE / 'toss-terminal' / name)
    if digest(apk) != CHROMIUM_HASH:
        raise InstallError(f'{name}의 SHA-256이 기존 APK와 일치하지 않습니다.')
    abis = device.shell(adb, 'getprop ro.product.cpu.abilist').stdout.strip().split(',')
    if 'arm64-v8a' not in abis:
        raise InstallError('선택한 기기가 arm64-v8a Chromium APK를 지원하지 않습니다.')
    install_apk(adb, device, apk, 'org.chromium.chrome')


def download_github_module(repo: str, tmp: Path, asset_name: str | None = None) -> Path | None:
    releases_url = f'https://github.com/{repo}/releases'
    try:
        release = get_json(f'https://api.github.com/repos/{repo}/releases/latest')
    except HTTPError as error:
        if error.code == 404:
            raise InstallError(f'{releases_url} 에 조회 가능한 최신 릴리스가 없습니다.') from error
        raise
    assets = [asset for asset in release.get('assets', [])
              if asset.get('name', '').lower().endswith('.zip')
              and (asset_name is None or asset['name'] == asset_name)]
    if not assets:
        label = asset_name or '모듈 ZIP'
        raise InstallError(f'{releases_url} 최신 릴리스의 첨부 파일에서 {label}을 찾지 못했습니다.')
    asset = choose(assets, lambda item: item['name'], auto=True)
    if asset is None:
        return None
    url = asset.get('browser_download_url', '')
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.netloc != 'github.com'
            or not parts.path.lower().startswith(f'/{repo.lower()}/releases/download/')
            or not parts.path.endswith('/' + quote(asset['name']))):
        raise InstallError(f'{repo}의 GitHub 릴리스 파일 주소를 확인할 수 없습니다.')
    archive = tmp / 'magisk-module.zip'
    download(url, archive)
    if checksum := asset.get('digest'):
        if checksum.lower() != f'sha256:{digest(archive)}':
            raise InstallError('모듈 ZIP의 SHA-256이 GitHub 릴리스와 일치하지 않습니다.')
    print(f'GitHub 릴리스 · {repo} {release.get("tag_name", "")} · {asset["name"]}')
    return archive


def read_magisk_module(archive: Path) -> MagiskModule:
    try:
        with ZipFile(archive) as zip_file:
            props = [entry for entry in zip_file.infolist() if entry.filename == 'module.prop']
            if len(props) != 1 or props[0].file_size > 16 * 1024:
                raise InstallError('ZIP 최상위에 유효한 module.prop 파일 하나가 있어야 합니다.')
            with zip_file.open(props[0]) as prop_file:
                content = prop_file.read(16 * 1024 + 1).decode('utf-8-sig')
    except (BadZipFile, RuntimeError, UnicodeError) as error:
        raise InstallError('Magisk ZIP에서 module.prop을 읽지 못했습니다.') from error
    values = {}
    for line in content.splitlines():
        key, separator, value = line.partition('=')
        if separator and key in ('id', 'name', 'version'):
            if key in values:
                raise InstallError(f'module.prop에 {key} 값이 중복되어 있습니다.')
            values[key] = value
    module_id = values.get('id', '')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9._-]+', module_id):
        raise InstallError('module.prop의 Magisk 모듈 ID 형식이 올바르지 않습니다.')
    name, version = values.get('name', ''), values.get('version', '')
    if not name.isprintable() or not version.isprintable():
        raise InstallError('module.prop에서 모듈 이름과 버전을 확인할 수 없습니다.')
    return MagiskModule(module_id, name, version)


def magisk_command(adb: Adb, device: Device) -> str | None:
    result = device.shell(adb, 'command -v su || true; ls -d /debug_ramdisk/su /sbin/su 2>/dev/null',
                          check=False)
    for su in dict.fromkeys(result.stdout.splitlines()):
        if not re.fullmatch(r'/[A-Za-z0-9_./-]+/su', su):
            continue
        probe = device.shell(adb, f'{su} -c "id -u"', check=False, timeout=30)
        if probe.returncode == 0 and probe.stdout.strip() == '0':
            return su
    return None


def magisk_root(adb: Adb, device: Device, su: str, command: str, **kwargs):
    return device.shell(adb, f'{su} -c {shlex.quote(command)}', **kwargs)


def tap_node(adb: Adb, device: Device, node: ET.Element) -> None:
    match = re.fullmatch(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', node.get('bounds', ''))
    if not match:
        raise InstallError('Magisk 화면의 버튼 위치를 확인할 수 없습니다.')
    x1, y1, x2, y2 = map(int, match.groups())
    if x2 <= x1 or y2 <= y1:
        raise InstallError('Magisk 화면에서 설치 버튼이 보이지 않습니다.')
    device.shell(adb, f'input tap {(x1 + x2) // 2} {(y1 + y2) // 2}')


def wait_ui(adb: Adb, device: Device, matches: Callable[[list[ET.Element]], ET.Element | None],
            seconds: int = 15) -> ET.Element | None:
    remote = f'/data/local/tmp/toss-front-{uuid4().hex}.xml'
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = device.shell(adb, f'uiautomator dump {remote} >/dev/null 2>&1 && cat {remote}; rm -f {remote}',
                                  check=False, timeout=11)
            nodes = list(ET.fromstring(result.stdout).iter('node'))
        except (ET.ParseError, subprocess.TimeoutExpired):
            continue
        if (node := matches(nodes)) is not None:
            return node
    return None


def install_magisk_ui(adb: Adb, device: Device, filename: str) -> None:
    print('ADB 셸 루트 권한이 없어 화면에서 Magisk 설치를 진행합니다. 화면 잠금이 있다면 해제하세요.')
    device.shell(adb, f'input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard; am start -W '
                  f'-n {MAGISK}/.ui.MainActivity --es section modules', timeout=25)
    def storage_button(nodes: list[ET.Element]) -> ET.Element | None:
        return next((n for n in nodes if n.get('package') == MAGISK
                     and n.get('text') in ('Install from storage', '저장소에서 설치')), None)

    storage = wait_ui(adb, device, storage_button, seconds=7)
    if storage is None:
        tab = wait_ui(adb, device, lambda nodes: next((n for n in nodes
                      if n.get('resource-id') == f'{MAGISK}:id/modulesFragment'
                      and n.get('clickable') == 'true'), None), seconds=7)
        if tab is not None:
            tap_node(adb, device, tab)
            storage = wait_ui(adb, device, storage_button)
    if storage is None:
        raise InstallError('Magisk의 저장소에서 설치 버튼을 찾지 못했습니다.')
    tap_node(adb, device, storage)

    def document(nodes: list[ET.Element]) -> ET.Element | None:
        return next((n for n in nodes if 'documentsui' in n.get('package', '')
                     and n.get('text') == filename), None)

    def document_or_drawer(nodes: list[ET.Element]) -> ET.Element | None:
        entry = document(nodes)
        if entry is not None:
            return entry
        return next((n for n in nodes if 'documentsui' in n.get('package', '')
                     and n.get('content-desc') in ('Show roots', 'Open navigation drawer',
                                                   '루트 표시', '탐색 창 열기', '위치 표시')), None)

    entry_or_menu = wait_ui(adb, device, document_or_drawer)
    if entry_or_menu is None:
        raise InstallError('Android 파일 선택기에서 모듈 ZIP을 찾지 못했습니다.')
    if entry_or_menu.get('text') != filename:
        tap_node(adb, device, entry_or_menu)
        downloads = wait_ui(adb, device, lambda nodes: next((n for n in nodes
                            if 'documentsui' in n.get('package', '') and n.get('text') in
                            ('Downloads', '다운로드')), None))
        if downloads is None:
            raise InstallError('Android 파일 선택기에서 다운로드 폴더를 찾지 못했습니다.')
        tap_node(adb, device, downloads)
        entry_or_menu = wait_ui(adb, device, document)
        if entry_or_menu is None:
            raise InstallError('다운로드 폴더에서 모듈 ZIP을 찾지 못했습니다.')
    tap_node(adb, device, entry_or_menu)

    def install_dialog(nodes: list[ET.Element]) -> ET.Element | None:
        magisk_nodes = [n for n in nodes if n.get('package') == MAGISK]
        if not any(filename in n.get('text', '') for n in magisk_nodes):
            return None
        return next((n for n in magisk_nodes if n.get('clickable') == 'true'
                     and n.get('text') in ('OK', '확인')), None)

    button = wait_ui(adb, device, install_dialog)
    if button is None:
        raise InstallError('Magisk에서 지정한 모듈 ZIP의 설치 확인 창을 찾지 못했습니다.')
    tap_node(adb, device, button)
    reboot = wait_ui(adb, device, lambda nodes: next((n for n in nodes
                     if n.get('resource-id') == f'{MAGISK}:id/restart_btn'), None), seconds=45)
    if reboot is None:
        raise InstallError('Magisk 설치 성공을 확인하지 못했습니다. 기기의 설치 로그를 확인하세요.')


def install_magisk_module(adb: Adb, device: Device, archive: Path,
                          expected_hash: str | None = None) -> None:
    archive_hash = digest(archive)
    if expected_hash is not None and archive_hash != expected_hash:
        raise InstallError('모듈 ZIP의 SHA-256이 확인된 파일과 일치하지 않습니다.')
    module = read_magisk_module(archive)
    su = magisk_command(adb, device)
    if not su and not device.shell(adb, f'pm path {MAGISK}', check=False).stdout.startswith('package:'):
        raise InstallError('기기에 Magisk 앱이 설치되어 있어야 합니다.')
    print(f'Magisk 설치 · {module.name} {module.version} ({module.module_id})')
    filename = f'toss-magisk-{uuid4().hex[:8]}.zip'
    directory = '/data/local/tmp' if su else '/sdcard/Download'
    remote = f'{directory}/{filename}'
    keep_for_manual = False
    try:
        device.call(adb, 'push', str(archive), remote, timeout=60)
        file_hash = device.shell(adb, f'sha256sum {remote}').stdout.split()
        if not file_hash or file_hash[0] != archive_hash:
            raise InstallError('기기로 전송한 모듈 ZIP의 SHA-256이 일치하지 않습니다.')
        if su:
            shell = 'export PATH=/debug_ramdisk:/sbin:$PATH\n'
            pending = f'/data/adb/modules_update/{module.module_id}'
            active = f'/data/adb/modules/{module.module_id}'
            command = (f'{shell}magisk --install-module {remote} && '
                       f'{{ test -f {pending}/module.prop || test -f {active}/module.prop; }}')
            result = magisk_root(adb, device, su, command, timeout=90)
            print(result.stdout.strip())
        else:
            keep_for_manual = True
            install_magisk_ui(adb, device, filename)
            keep_for_manual = False
        print(f'설치 완료 · {module.name}. 재부팅 후 적용됩니다.')
    finally:
        if keep_for_manual:
            print(f'Magisk에서 수동으로 이어서 설치할 ZIP · Download/{filename}')
        else:
            try:
                device.shell(adb, f'rm -f {remote}', check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass


def install_a2dp(adb: Adb, device: Device) -> None:
    name = 'a2dp_32bit_fix(2).zip'
    archive = local_asset(name, HERE / 'a2dp_32bit_fix.zip', WORKSPACE / 'toss-terminal' / name)
    install_magisk_module(adb, device, archive, expected_hash=A2DP_HASH)


def install_menu(adb: Adb, device: Device, repo: str, asset_name: str | None) -> bool:
    while True:
        print(f'\n대상 기기 · {device.model.replace("_", " ")} ({device.serial})')
        print('1. Aurora Store + Chromium 설치\n2. Magisk A2DP 모듈 설치\n'
              f'3. GitHub Magisk 모듈 설치 ({repo})\n4. 종료')
        action = input('설치 메뉴 > ').strip()
        if action == '4':
            return False
        if action not in ('1', '2', '3'):
            print('1~4 중 하나를 입력하세요.')
            continue
        try:
            state = device.call(adb, 'get-state', check=False).stdout.strip()
            if state != 'device':
                print('기기 연결이 끊겼습니다. 기기를 다시 선택하세요.')
                return True
            with tempfile.TemporaryDirectory(prefix='toss-front-installer-') as directory:
                tmp = Path(directory)
                if action == '2':
                    install_a2dp(adb, device)
                elif action == '3':
                    archive = download_github_module(repo, tmp, asset_name)
                    if archive is not None:
                        install_magisk_module(adb, device, archive)
                else:
                    sdk = device.shell(adb, 'getprop ro.build.version.sdk').stdout.strip()
                    if not re.fullmatch(r'\d{2,3}', sdk):
                        raise InstallError('기기의 Android API 레벨을 확인할 수 없습니다.')
                    for install in (lambda: install_aurora(adb, device, tmp, sdk),
                                    lambda: install_chromium(adb, device)):
                        try:
                            install()
                        except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
                            print(f'설치 실패 · {error}', file=sys.stderr)
        except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f'설치 실패 · {error}', file=sys.stderr)


def parse_github_repo(value: str) -> str:
    value = value.strip()
    parts = urlsplit(value)
    if parts.scheme:
        if parts.scheme != 'https' or parts.netloc.lower() != 'github.com':
            raise argparse.ArgumentTypeError('https://github.com의 저장소 주소를 입력하세요.')
        path = re.fullmatch(r'/([^/]+/[^/]+)(?:/releases(?:/latest)?)?/?', parts.path)
        if not path:
            raise argparse.ArgumentTypeError('GitHub 저장소 또는 Releases 페이지 주소를 입력하세요.')
        value = path.group(1).removesuffix('.git')

    repo = re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/([A-Za-z0-9_.-]{1,100})', value)
    if not repo or repo.group(1) in ('.', '..'):
        raise argparse.ArgumentTypeError('OWNER/REPO 또는 GitHub 저장소 주소를 입력하세요.')
    return value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb-port', metavar='PORT', help='Mac의 ADB 서버 포트 (기기 포트와 별개)')
    parser.add_argument('--github-repo', default=DEFAULT_MODULE_REPO, type=parse_github_repo,
                        metavar='OWNER/REPO|URL',
                        help=f'3번에서 최신 릴리스를 조회할 GitHub 저장소 (기본값 {DEFAULT_MODULE_REPO})')
    parser.add_argument('--module-asset', metavar='NAME.zip', help='3번에서 설치할 릴리스 ZIP 파일명')
    args = parser.parse_args()
    if args.module_asset is not None and not re.fullmatch(r'[^/\\\x00-\x1f]+\.zip', args.module_asset, re.I):
        parser.error('--module-asset에는 릴리스의 ZIP 파일명을 입력하세요.')
    return args


def main() -> int:
    args = parse_args()
    executable = shutil.which('adb')
    if not executable:
        mac_sdk_adb = Path.home() / 'Library/Android/sdk/platform-tools/adb'
        if os.access(mac_sdk_adb, os.X_OK):
            executable = str(mac_sdk_adb)
    if not executable:
        print('adb를 찾을 수 없습니다. Android SDK Platform-Tools를 설치하세요.', file=sys.stderr)
        return 1
    try:
        port = parse_port(args.adb_port) if args.adb_port else None
        adb = Adb(executable, port)
        adb('start-server')
        while (device := select_device(adb)) is not None:
            if not install_menu(adb, device, args.github_repo, args.module_asset):
                break
    except (KeyboardInterrupt, EOFError):
        print('\n종료합니다.')
    except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'실행 실패 · {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
#!/usr/bin/env python3
"""macOS에서 Toss Front의 무선 ADB 연결과 설치를 관리한다."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
AURORA_PROJECT = 'https://gitlab.com/api/v4/projects/AuroraOSS%2FAuroraStore'
AURORA_CERT = '4c626157ad02bda3401a7263555f68a79663fc3e13a4d4369a12570941aa280f'
CHROMIUM_HASH = '3ddf92ea3e222da1f87d0fc71ba9b62cc86f1bc5d0bcd4d4a91b094a7a188ea0'
A2DP_HASH = 'ada2b747f35ac7812accc09a2f54007859961846199cc6efd7588a97b17636e3'
DEFAULT_MODULE_REPO = 'mamehi/TOSSSALLMUK'
MAGISK = 'com.topjohnwu.magisk'


class InstallError(Exception):
    pass


def run(command: list[str], *, data: str | None = None, timeout: int = 15,
        check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command, input=data, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=timeout,
    )
    if check and result.returncode:
        raise InstallError(result.stdout.strip() or f'{command[0]} 종료 코드 {result.returncode}')
    return result


class Adb:
    def __init__(self, executable: str, port: int | None) -> None:
        self.command = [executable] + (['-P', str(port)] if port else [])

    def __call__(self, *args: str, **kwargs) -> subprocess.CompletedProcess[str]:
        return run(self.command + list(args), **kwargs)


@dataclass(frozen=True)
class Device:
    serial: str
    transport: str
    model: str

    def call(self, adb: Adb, *args: str, **kwargs) -> subprocess.CompletedProcess[str]:
        target = ['-t', self.transport] if self.transport else ['-s', self.serial]
        return adb(*target, *args, **kwargs)

    def shell(self, adb: Adb, command: str, **kwargs) -> subprocess.CompletedProcess[str]:
        return self.call(adb, 'shell', command, **kwargs)


@dataclass(frozen=True)
class Service:
    name: str
    kind: str
    address: str
    host: str
    port: int


@dataclass(frozen=True)
class MagiskModule:
    module_id: str
    name: str
    version: str


def parse_port(value: str) -> int:
    if not re.fullmatch(r'[0-9]{1,5}', value) or not 1 <= int(value) <= 65535:
        raise InstallError('포트는 1~65535 사이의 숫자여야 합니다.')
    return int(value)


def endpoint(value: str) -> tuple[str, int, str]:
    host, sep, port_text = value.rpartition(':')
    if not sep:
        raise InstallError('기기 화면의 IP:포트를 입력하세요.')
    ip = ipaddress.ip_address(host.strip('[]'))
    port = parse_port(port_text)
    return str(ip), port, f'[{ip}]:{port}' if ip.version == 6 else f'{ip}:{port}'


def discover(adb: Adb) -> list[Service]:
    result = adb('mdns', 'services', check=False)
    services = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        name, kind, address = fields
        kind = kind.rstrip('.')
        if kind not in ('_adb-tls-pairing._tcp', '_adb-tls-connect._tcp'):
            continue
        try:
            host, port, address = endpoint(address)
        except (ValueError, InstallError):
            continue
        service = Service(name.rstrip('.'), kind, address, host, port)
        if service not in services:
            services.append(service)
    return services


def connected_fronts(adb: Adb) -> list[Device]:
    devices = {}
    for line in adb('devices', '-l').stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] != 'device':
            continue
        info = dict(field.split(':', 1) for field in fields[2:] if ':' in field)
        if info.get('device') not in (None, 'front'):
            continue
        device = Device(fields[0], info.get('transport_id', ''), info.get('model', 'Toss_Front'))
        try:
            props = device.shell(adb, 'getprop ro.product.device; getprop ro.serialno',
                                 check=False, timeout=5)
        except subprocess.TimeoutExpired:
            continue
        product, _, hardware_serial = props.stdout.strip().partition('\n')
        if props.returncode == 0 and product == 'front':
            serial = hardware_serial.strip()
            key = serial if serial.lower() not in ('', 'unknown', 'null') else device.serial
            devices.setdefault(key, device)
    return list(devices.values())


def choose(items: list, label, *, auto: bool = False):
    if auto and len(items) == 1:
        return items[0]
    for number, item in enumerate(items, start=1):
        print(f'{number}. {label(item)}')
    value = input('번호 (Enter로 취소) > ').strip()
    if not value:
        return None
    if value.isascii() and value.isdecimal() and len(value) <= len(str(len(items))):
        number = int(value)
        if 1 <= number <= len(items):
            return items[number - 1]
    raise InstallError('목록에 있는 번호를 선택하세요.')


def connect(adb: Adb, address: str) -> bool:
    try:
        result = adb('connect', address, check=False, timeout=7)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and bool(re.search(
        r'(?m)^(?:already )?connected to ', result.stdout,
    ))


def manual_connect(adb: Adb) -> None:
    services = [item for item in discover(adb) if item.kind == '_adb-tls-connect._tcp']
    for number, service in enumerate(services, start=1):
        print(f'{number}. {service.address} ({service.name})')
    value = input('연결할 번호 또는 무선 디버깅 메인 화면의 IP:포트 (Enter로 취소) > ').strip()
    if not value:
        return
    address = (services[int(value) - 1].address
               if re.fullmatch(r'[0-9]{1,4}', value) and 1 <= int(value) <= len(services)
               else endpoint(value)[2])
    if not connect(adb, address):
        raise InstallError(f'{address} 연결 실패. 주소와 기존 페어링 상태를 확인하세요.')


def pair(adb: Adb) -> None:
    value = input('페어링 창의 포트 또는 IP:포트 (Enter로 취소) > ').strip()
    if not value:
        return
    if ':' in value:
        host, _, address = endpoint(value)
    else:
        port = parse_port(value)
        matches = [item for item in discover(adb) if item.port == port
                   and item.kind == '_adb-tls-pairing._tcp']
        if matches:
            target = choose(matches, lambda item: item.address, auto=True)
            if target is None:
                return
            host, address = target.host, target.address
        else:
            ip = ipaddress.ip_address(input('같은 페어링 창의 IP 주소 > ').strip().strip('[]'))
            host, _, address = endpoint(f'{ip}:{port}')

    active = {item.address for item in discover(adb)
              if item.host == host and item.kind == '_adb-tls-connect._tcp'}
    if len(active) == 1 and connect(adb, next(iter(active))):
        print('기존 ADB 페어링으로 연결했습니다.')
        return

    code = getpass.getpass('6자리 페어링 코드 > ').strip()
    if not re.fullmatch(r'[0-9]{6}', code):
        raise InstallError('페어링 코드는 숫자 6자리여야 합니다.')
    result = adb('pair', address, data=code + '\n', check=False, timeout=25)
    if result.returncode or 'Successfully paired' not in result.stdout:
        raise InstallError('페어링 실패. 기기에서 새 코드와 포트를 열고 다시 시도하세요.')
    print(f'{address} 페어링 완료.')
    guid_match = re.search(r'\[guid=([^\]]+)\]', result.stdout)
    guid = guid_match.group(1) if guid_match else None
    for _ in range(4):
        services = [item for item in discover(adb)
                    if item.host == host and item.kind == '_adb-tls-connect._tcp']
        exact = [item for item in services if item.name == guid]
        candidates = exact or services
        if len(candidates) == 1 and connect(adb, candidates[0].address):
            return
        time.sleep(1)
    print('페어링을 완료했습니다. c에서 무선 디버깅 메인 화면의 연결 포트를 입력하세요.')


def select_device(adb: Adb) -> Device | None:
    while True:
        devices = connected_fronts(adb)
        print('\n연결된 Toss Front')
        for number, device in enumerate(devices, start=1):
            print(f'{number}. {device.model.replace("_", " ")} ({device.serial})')
        if not devices:
            print('현재 연결된 Toss Front가 없습니다.')
        if len(devices) == 1:
            print('Enter로 연결된 기기 선택')
        print('p 새 페어링 / c 기존 페어링 연결 / r 새로고침 / q 종료')
        value = input('기기 선택 > ').strip().lower()
        try:
            if not value and len(devices) == 1:
                return devices[0]
            if value == 'q':
                return None
            if value == 'p':
                pair(adb)
            elif value == 'c':
                manual_connect(adb)
            elif value.isascii() and value.isdecimal() and len(value) <= len(str(len(devices))):
                number = int(value)
                if 1 <= number <= len(devices):
                    return devices[number - 1]
                print('목록에 있는 번호를 선택하세요.')
            elif value != 'r':
                print('기기 번호 또는 p, c, r, q를 입력하세요.')
        except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f'연결 실패 · {error}', file=sys.stderr)


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def local_asset(name: str, *alternatives: Path) -> Path:
    for path in (HERE / name, *alternatives):
        if path.is_file():
            return path
    raise InstallError(f'{name} 파일을 {HERE}에 두세요.')


def open_url(url: str):
    return urlopen(Request(url, headers={'User-Agent': 'Toss-Front-Installer/1.0'}), timeout=25)


def get_json(url: str) -> dict:
    with open_url(url) as response:
        value = json.load(response)
    if not isinstance(value, dict):
        raise InstallError(f'릴리스 응답 형식 오류 · {url}')
    return value


def download(url: str, destination: Path) -> None:
    with open_url(url) as response, destination.open('wb') as output:
        shutil.copyfileobj(response, output)


def sdk_tool(name: str) -> str:
    if executable := shutil.which(name):
        return executable
    sdk_roots = [Path(os.environ[key]).expanduser()
                 for key in ('ANDROID_SDK_ROOT', 'ANDROID_HOME') if os.environ.get(key)]
    sdk_roots.append(Path.home() / 'Library/Android/sdk')
    candidates = [tool for root in sdk_roots for tool in (root / 'build-tools').glob(f'*/{name}')]
    candidates.sort(key=lambda tool: tuple(int(x) for x in re.findall(r'\d+', tool.parent.name)),
                    reverse=True)
    candidates.append(WORKSPACE / '.local/sdk/android-15' / name)
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    raise InstallError(f'Android SDK Build-Tools에서 {name}을 설치하고 PATH 또는 ANDROID_HOME을 설정하세요.')


def verify_apk(path: Path, package: str, cert: str, sdk: str) -> None:
    result = run([sdk_tool('apksigner'), 'verify', '--min-sdk-version', sdk,
                  '--max-sdk-version', sdk, '--print-certs', str(path)], timeout=60)
    signers = re.findall(r'(?m)^Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F]+)$', result.stdout)
    if [signer.lower() for signer in signers] != [cert]:
        raise InstallError(f'{path.name}의 APK 서명 인증서가 일치하지 않습니다.')
    manifest = run([sdk_tool('aapt'), 'dump', 'badging', str(path)], timeout=30)
    if not re.search(rf"(?m)^package: name='{re.escape(package)}' ", manifest.stdout):
        raise InstallError(f'{path.name}의 패키지 이름이 {package}와 일치하지 않습니다.')


def install_apk(adb: Adb, device: Device, path: Path, package: str) -> None:
    result = device.call(adb, 'install', '-r', str(path), timeout=180)
    if 'Success' not in result.stdout.splitlines():
        raise InstallError(result.stdout.strip() or f'{path.name} 설치 결과를 확인할 수 없습니다.')
    installed = device.shell(adb, f'pm path {package}')
    if not installed.stdout.startswith('package:'):
        raise InstallError(f'{package} 설치를 패키지 관리자에서 확인할 수 없습니다.')
    print(f'설치 완료 · {path.name}')


def install_aurora(adb: Adb, device: Device, tmp: Path, sdk: str) -> None:
    version = get_json(f'{AURORA_PROJECT}/releases/permalink/latest').get('tag_name', '')
    if not isinstance(version, str) or not re.fullmatch(r'\d+(?:\.\d+){1,3}', version):
        raise InstallError('AuroraOSS의 최신 안정판 버전을 확인할 수 없습니다.')
    filename = f'AuroraStore-{version}.apk'
    apk = tmp / filename
    download(f'https://www.auroraoss.com/downloads/AuroraStore/Release/{filename}', apk)
    verify_apk(apk, 'com.aurora.store', AURORA_CERT, sdk)
    install_apk(adb, device, apk, 'com.aurora.store')


def install_chromium(adb: Adb, device: Device) -> None:
    name = 'Chromium-arm64-1766957.apk'
    apk = local_asset(name, WORKSPACE / 'toss-terminal' / name)
    if digest(apk) != CHROMIUM_HASH:
        raise InstallError(f'{name}의 SHA-256이 기존 APK와 일치하지 않습니다.')
    abis = device.shell(adb, 'getprop ro.product.cpu.abilist').stdout.strip().split(',')
    if 'arm64-v8a' not in abis:
        raise InstallError('선택한 기기가 arm64-v8a Chromium APK를 지원하지 않습니다.')
    install_apk(adb, device, apk, 'org.chromium.chrome')


def download_github_module(repo: str, tmp: Path, asset_name: str | None = None) -> Path | None:
    releases_url = f'https://github.com/{repo}/releases'
    try:
        release = get_json(f'https://api.github.com/repos/{repo}/releases/latest')
    except HTTPError as error:
        if error.code == 404:
            raise InstallError(f'{releases_url} 에 조회 가능한 최신 릴리스가 없습니다.') from error
        raise
    assets = [asset for asset in release.get('assets', [])
              if asset.get('name', '').lower().endswith('.zip')
              and (asset_name is None or asset['name'] == asset_name)]
    if not assets:
        label = asset_name or '모듈 ZIP'
        raise InstallError(f'{releases_url} 최신 릴리스의 첨부 파일에서 {label}을 찾지 못했습니다.')
    asset = choose(assets, lambda item: item['name'], auto=True)
    if asset is None:
        return None
    url = asset.get('browser_download_url', '')
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.netloc != 'github.com'
            or not parts.path.lower().startswith(f'/{repo.lower()}/releases/download/')
            or not parts.path.endswith('/' + quote(asset['name']))):
        raise InstallError(f'{repo}의 GitHub 릴리스 파일 주소를 확인할 수 없습니다.')
    archive = tmp / 'magisk-module.zip'
    download(url, archive)
    if checksum := asset.get('digest'):
        if checksum.lower() != f'sha256:{digest(archive)}':
            raise InstallError('모듈 ZIP의 SHA-256이 GitHub 릴리스와 일치하지 않습니다.')
    print(f'GitHub 릴리스 · {repo} {release.get("tag_name", "")} · {asset["name"]}')
    return archive


def read_magisk_module(archive: Path) -> MagiskModule:
    try:
        with ZipFile(archive) as zip_file:
            props = [entry for entry in zip_file.infolist() if entry.filename == 'module.prop']
            if len(props) != 1 or props[0].file_size > 16 * 1024:
                raise InstallError('ZIP 최상위에 유효한 module.prop 파일 하나가 있어야 합니다.')
            with zip_file.open(props[0]) as prop_file:
                content = prop_file.read(16 * 1024 + 1).decode('utf-8-sig')
    except (BadZipFile, RuntimeError, UnicodeError) as error:
        raise InstallError('Magisk ZIP에서 module.prop을 읽지 못했습니다.') from error
    values = {}
    for line in content.splitlines():
        key, separator, value = line.partition('=')
        if separator and key in ('id', 'name', 'version'):
            if key in values:
                raise InstallError(f'module.prop에 {key} 값이 중복되어 있습니다.')
            values[key] = value
    module_id = values.get('id', '')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9._-]+', module_id):
        raise InstallError('module.prop의 Magisk 모듈 ID 형식이 올바르지 않습니다.')
    name, version = values.get('name', ''), values.get('version', '')
    if not name.isprintable() or not version.isprintable():
        raise InstallError('module.prop에서 모듈 이름과 버전을 확인할 수 없습니다.')
    return MagiskModule(module_id, name, version)


def magisk_command(adb: Adb, device: Device) -> str | None:
    result = device.shell(adb, 'command -v su || true; ls -d /debug_ramdisk/su /sbin/su 2>/dev/null',
                          check=False)
    for su in dict.fromkeys(result.stdout.splitlines()):
        if not re.fullmatch(r'/[A-Za-z0-9_./-]+/su', su):
            continue
        probe = device.shell(adb, f'{su} -c "id -u"', check=False, timeout=30)
        if probe.returncode == 0 and probe.stdout.strip() == '0':
            return su
    return None


def magisk_root(adb: Adb, device: Device, su: str, command: str, **kwargs):
    return device.shell(adb, f'{su} -c {shlex.quote(command)}', **kwargs)


def tap_node(adb: Adb, device: Device, node: ET.Element) -> None:
    match = re.fullmatch(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', node.get('bounds', ''))
    if not match:
        raise InstallError('Magisk 화면의 버튼 위치를 확인할 수 없습니다.')
    x1, y1, x2, y2 = map(int, match.groups())
    if x2 <= x1 or y2 <= y1:
        raise InstallError('Magisk 화면에서 설치 버튼이 보이지 않습니다.')
    device.shell(adb, f'input tap {(x1 + x2) // 2} {(y1 + y2) // 2}')


def wait_ui(adb: Adb, device: Device, matches: Callable[[list[ET.Element]], ET.Element | None],
            seconds: int = 15) -> ET.Element | None:
    remote = f'/data/local/tmp/toss-front-{uuid4().hex}.xml'
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = device.shell(adb, f'uiautomator dump {remote} >/dev/null 2>&1 && cat {remote}; rm -f {remote}',
                                  check=False, timeout=11)
            nodes = list(ET.fromstring(result.stdout).iter('node'))
        except (ET.ParseError, subprocess.TimeoutExpired):
            continue
        if (node := matches(nodes)) is not None:
            return node
    return None


def install_magisk_ui(adb: Adb, device: Device, filename: str) -> None:
    print('ADB 셸 루트 권한이 없어 화면에서 Magisk 설치를 진행합니다. 화면 잠금이 있다면 해제하세요.')
    device.shell(adb, f'input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard; am start -W '
                  f'-n {MAGISK}/.ui.MainActivity --es section modules', timeout=25)
    def storage_button(nodes: list[ET.Element]) -> ET.Element | None:
        return next((n for n in nodes if n.get('package') == MAGISK
                     and n.get('text') in ('Install from storage', '저장소에서 설치')), None)

    storage = wait_ui(adb, device, storage_button, seconds=7)
    if storage is None:
        tab = wait_ui(adb, device, lambda nodes: next((n for n in nodes
                      if n.get('resource-id') == f'{MAGISK}:id/modulesFragment'
                      and n.get('clickable') == 'true'), None), seconds=7)
        if tab is not None:
            tap_node(adb, device, tab)
            storage = wait_ui(adb, device, storage_button)
    if storage is None:
        raise InstallError('Magisk의 저장소에서 설치 버튼을 찾지 못했습니다.')
    tap_node(adb, device, storage)

    def document(nodes: list[ET.Element]) -> ET.Element | None:
        return next((n for n in nodes if 'documentsui' in n.get('package', '')
                     and n.get('text') == filename), None)

    def document_or_drawer(nodes: list[ET.Element]) -> ET.Element | None:
        entry = document(nodes)
        if entry is not None:
            return entry
        return next((n for n in nodes if 'documentsui' in n.get('package', '')
                     and n.get('content-desc') in ('Show roots', 'Open navigation drawer',
                                                   '루트 표시', '탐색 창 열기', '위치 표시')), None)

    entry_or_menu = wait_ui(adb, device, document_or_drawer)
    if entry_or_menu is None:
        raise InstallError('Android 파일 선택기에서 모듈 ZIP을 찾지 못했습니다.')
    if entry_or_menu.get('text') != filename:
        tap_node(adb, device, entry_or_menu)
        downloads = wait_ui(adb, device, lambda nodes: next((n for n in nodes
                            if 'documentsui' in n.get('package', '') and n.get('text') in
                            ('Downloads', '다운로드')), None))
        if downloads is None:
            raise InstallError('Android 파일 선택기에서 다운로드 폴더를 찾지 못했습니다.')
        tap_node(adb, device, downloads)
        entry_or_menu = wait_ui(adb, device, document)
        if entry_or_menu is None:
            raise InstallError('다운로드 폴더에서 모듈 ZIP을 찾지 못했습니다.')
    tap_node(adb, device, entry_or_menu)

    def install_dialog(nodes: list[ET.Element]) -> ET.Element | None:
        magisk_nodes = [n for n in nodes if n.get('package') == MAGISK]
        if not any(filename in n.get('text', '') for n in magisk_nodes):
            return None
        return next((n for n in magisk_nodes if n.get('clickable') == 'true'
                     and n.get('text') in ('OK', '확인')), None)

    button = wait_ui(adb, device, install_dialog)
    if button is None:
        raise InstallError('Magisk에서 지정한 모듈 ZIP의 설치 확인 창을 찾지 못했습니다.')
    tap_node(adb, device, button)
    reboot = wait_ui(adb, device, lambda nodes: next((n for n in nodes
                     if n.get('resource-id') == f'{MAGISK}:id/restart_btn'), None), seconds=45)
    if reboot is None:
        raise InstallError('Magisk 설치 성공을 확인하지 못했습니다. 기기의 설치 로그를 확인하세요.')


def install_magisk_module(adb: Adb, device: Device, archive: Path,
                          expected_hash: str | None = None) -> None:
    archive_hash = digest(archive)
    if expected_hash is not None and archive_hash != expected_hash:
        raise InstallError('모듈 ZIP의 SHA-256이 확인된 파일과 일치하지 않습니다.')
    module = read_magisk_module(archive)
    su = magisk_command(adb, device)
    if not su and not device.shell(adb, f'pm path {MAGISK}', check=False).stdout.startswith('package:'):
        raise InstallError('기기에 Magisk 앱이 설치되어 있어야 합니다.')
    print(f'Magisk 설치 · {module.name} {module.version} ({module.module_id})')
    filename = f'toss-magisk-{uuid4().hex[:8]}.zip'
    directory = '/data/local/tmp' if su else '/sdcard/Download'
    remote = f'{directory}/{filename}'
    keep_for_manual = False
    try:
        device.call(adb, 'push', str(archive), remote, timeout=60)
        file_hash = device.shell(adb, f'sha256sum {remote}').stdout.split()
        if not file_hash or file_hash[0] != archive_hash:
            raise InstallError('기기로 전송한 모듈 ZIP의 SHA-256이 일치하지 않습니다.')
        if su:
            shell = 'export PATH=/debug_ramdisk:/sbin:$PATH\n'
            pending = f'/data/adb/modules_update/{module.module_id}'
            active = f'/data/adb/modules/{module.module_id}'
            command = (f'{shell}magisk --install-module {remote} && '
                       f'{{ test -f {pending}/module.prop || test -f {active}/module.prop; }}')
            result = magisk_root(adb, device, su, command, timeout=90)
            print(result.stdout.strip())
        else:
            keep_for_manual = True
            install_magisk_ui(adb, device, filename)
            keep_for_manual = False
        print(f'설치 완료 · {module.name}. 재부팅 후 적용됩니다.')
    finally:
        if keep_for_manual:
            print(f'Magisk에서 수동으로 이어서 설치할 ZIP · Download/{filename}')
        else:
            try:
                device.shell(adb, f'rm -f {remote}', check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass


def install_a2dp(adb: Adb, device: Device) -> None:
    name = 'a2dp_32bit_fix(2).zip'
    archive = local_asset(name, HERE / 'a2dp_32bit_fix.zip', WORKSPACE / 'toss-terminal' / name)
    install_magisk_module(adb, device, archive, expected_hash=A2DP_HASH)


def install_menu(adb: Adb, device: Device, repo: str, asset_name: str | None) -> bool:
    while True:
        print(f'\n대상 기기 · {device.model.replace("_", " ")} ({device.serial})')
        print('1. Aurora Store + Chromium 설치\n2. Magisk A2DP 모듈 설치\n'
              f'3. GitHub Magisk 모듈 설치 ({repo})\n4. 종료')
        action = input('설치 메뉴 > ').strip()
        if action == '4':
            return False
        if action not in ('1', '2', '3'):
            print('1~4 중 하나를 입력하세요.')
            continue
        try:
            state = device.call(adb, 'get-state', check=False).stdout.strip()
            if state != 'device':
                print('기기 연결이 끊겼습니다. 기기를 다시 선택하세요.')
                return True
            with tempfile.TemporaryDirectory(prefix='toss-front-installer-') as directory:
                tmp = Path(directory)
                if action == '2':
                    install_a2dp(adb, device)
                elif action == '3':
                    archive = download_github_module(repo, tmp, asset_name)
                    if archive is not None:
                        install_magisk_module(adb, device, archive)
                else:
                    sdk = device.shell(adb, 'getprop ro.build.version.sdk').stdout.strip()
                    if not re.fullmatch(r'\d{2,3}', sdk):
                        raise InstallError('기기의 Android API 레벨을 확인할 수 없습니다.')
                    for install in (lambda: install_aurora(adb, device, tmp, sdk),
                                    lambda: install_chromium(adb, device)):
                        try:
                            install()
                        except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
                            print(f'설치 실패 · {error}', file=sys.stderr)
        except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f'설치 실패 · {error}', file=sys.stderr)


def parse_github_repo(value: str) -> str:
    value = value.strip()
    parts = urlsplit(value)
    if parts.scheme:
        if parts.scheme != 'https' or parts.netloc.lower() != 'github.com':
            raise argparse.ArgumentTypeError('https://github.com의 저장소 주소를 입력하세요.')
        path = re.fullmatch(r'/([^/]+/[^/]+)(?:/releases(?:/latest)?)?/?', parts.path)
        if not path:
            raise argparse.ArgumentTypeError('GitHub 저장소 또는 Releases 페이지 주소를 입력하세요.')
        value = path.group(1).removesuffix('.git')

    repo = re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/([A-Za-z0-9_.-]{1,100})', value)
    if not repo or repo.group(1) in ('.', '..'):
        raise argparse.ArgumentTypeError('OWNER/REPO 또는 GitHub 저장소 주소를 입력하세요.')
    return value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb-port', metavar='PORT', help='Mac의 ADB 서버 포트 (기기 포트와 별개)')
    parser.add_argument('--github-repo', default=DEFAULT_MODULE_REPO, type=parse_github_repo,
                        metavar='OWNER/REPO|URL',
                        help=f'3번에서 최신 릴리스를 조회할 GitHub 저장소 (기본값 {DEFAULT_MODULE_REPO})')
    parser.add_argument('--module-asset', metavar='NAME.zip', help='3번에서 설치할 릴리스 ZIP 파일명')
    args = parser.parse_args()
    if args.module_asset is not None and not re.fullmatch(r'[^/\\\x00-\x1f]+\.zip', args.module_asset, re.I):
        parser.error('--module-asset에는 릴리스의 ZIP 파일명을 입력하세요.')
    return args


def main() -> int:
    args = parse_args()
    executable = shutil.which('adb')
    if not executable:
        mac_sdk_adb = Path.home() / 'Library/Android/sdk/platform-tools/adb'
        if os.access(mac_sdk_adb, os.X_OK):
            executable = str(mac_sdk_adb)
    if not executable:
        print('adb를 찾을 수 없습니다. Android SDK Platform-Tools를 설치하세요.', file=sys.stderr)
        return 1
    try:
        port = parse_port(args.adb_port) if args.adb_port else None
        adb = Adb(executable, port)
        adb('start-server')
        while (device := select_device(adb)) is not None:
            if not install_menu(adb, device, args.github_repo, args.module_asset):
                break
    except (KeyboardInterrupt, EOFError):
        print('\n종료합니다.')
    except (InstallError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'실행 실패 · {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

