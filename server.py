#!/usr/bin/env python3

import html
import io
import os
import socket
import stat
import sys
import threading
from contextlib import suppress
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit


# 실행한 디렉터리를 공유하고 서버 로그는 스크립트 옆에 저장
HOST = "0.0.0.0"
PORT = 8000
SCRIPT = Path(__file__).resolve()
LOG_DIR = SCRIPT.parent / "server_log"

# 동시에 기록되는 로그가 섞이지 않도록 한 줄씩 출력
LOG_LOCK = threading.Lock()
COLORS = {"DIR": "93", "FILE": "92", "ERR": "91", "HTTP": "96"}


# 목록 표시와 직접 요청에 같은 공유 범위 적용
def shared_info(path):
    if path in (SCRIPT, LOG_DIR) or path.name.lower() == ".git":
        raise PermissionError(path)

    info = path.lstat()
    reparse = os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if reparse or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise PermissionError(path)
    return info


# 공유 시작 경로와 요청의 최종 경로에 같은 제외 기준 적용
def excluded_path(path):
    return path.is_relative_to(LOG_DIR) or any(part.lower() == ".git" for part in path.parts)


# Windows 경로 구분자와 장치 이름 제외
def invalid_windows_name(name):
    if "\\" in name or ":" in name or name.endswith((" ", ".")):
        return True
    return os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()


# 하위 경로의 각 항목을 확인하여 링크와 제외된 디렉터리를 통과하지 않도록 처리
def requested_path(root, url_path):
    path = root
    parts = unquote(url_path, errors="strict").split("/")
    for name in filter(None, parts):
        if name in (".", "..") or "\x00" in name or (os.name == "nt" and invalid_windows_name(name)):
            raise PermissionError(name)
        path = path / name
        shared_info(path)

    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root) or excluded_path(resolved):
        raise PermissionError(path)
    return resolved, shared_info(resolved)


# 파일 크기와 수정 시각 표시
def format_size(size):
    if size < 1024:
        return f"{size} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        size /= 1024
        if size < 1024:
            break
    return f"{size:.1f} {unit}"


# 외부 리소스 없이 데스크톱과 모바일에서 동일한 목록 제공
STYLE = """
* { box-sizing: border-box }
body { margin: 0; background: #f5f7fb; color: #192840; font: 15px/1.5 system-ui, sans-serif }
main { max-width: 1100px; margin: 0 auto; padding: 48px 32px }
header, nav, .name { display: flex; align-items: center; gap: 12px }
header { justify-content: space-between; flex-wrap: wrap; margin-bottom: 24px }
h1 { font-size: 26px; margin: 0; letter-spacing: -.6px }
.summary, .meta { color: #53637a; font-size: 14px }
nav { flex-wrap: wrap; gap: 8px; padding: 16px 20px; border-bottom: 1px solid #e4e9f1 }
nav span { color: #8896ab }
a { text-decoration: none; color: #185abd }
a:hover { text-decoration: underline }
a, td, strong { overflow-wrap: anywhere }
section { background: white; border: 1px solid #dae2ed; border-radius: 12px; overflow: hidden }
table { width: 100%; table-layout: fixed; border-collapse: collapse }
th, td { text-align: left; padding: 13px 20px }
th { font-size: 13px; background: #f7f9fc }
th a { color: #516179 }
th[aria-sort] a { color: #1456bb }
th:nth-child(2), th:nth-child(3) { width: 15% }
th:last-child { width: 24% }
td { border-top: 1px solid #e8ecf2 }
tr:hover td { background: #f2f7ff }
.name { color: #1b3455; font-weight: 500 }
.name::before { content: ""; flex: none; width: 12px; height: 15px; border: 1.5px solid #8ca1bb;
                border-radius: 2px; background: linear-gradient(225deg, #d4dfec 4px, transparent 4px) }
.folder { color: #185abd }
.folder::before { width: 17px; height: 11px; background: #5593e9; border: 0;
                  box-shadow: -2px -4px 0 -1px #94bef9; margin-left: 1px }
.empty { text-align: center; color: #53637a; padding: 32px }
@media (max-width: 720px) {
    body, .summary, .meta { font-size: 13px }
    main { padding: 24px 10px }
    header { display: block; margin: 0 6px 16px }
    h1 { font-size: 22px; margin-bottom: 6px }
    nav { padding: 12px }
    th, td { padding: 10px 5px; font-size: 12px }
    th:first-child, td:first-child { padding-left: 10px }
    th:nth-child(2) { width: 15% }
    th:nth-child(3) { width: 18% }
    th:last-child { width: 27% }
    .name { gap: 6px }
    .meta { font-size: 11px }
}
"""


# 열 제목과 각 항목의 정렬 값 위치를 함께 관리
COLUMNS = {"name": ("Name", 0), "type": ("Type", 1), "size": ("Size", 2), "time": ("Modified", 3)}


def directory_page(relative, folders, files, query):
    # 정렬 기준은 요청마다 한 번만 선택하고 동률이면 이름순으로 정렬
    params = parse_qs(query)
    sort = params.get("sort", ["name"])[0]
    if sort not in COLUMNS:
        sort = "name"
    index = COLUMNS[sort][1]
    descending = params.get("order", ["asc"])[0] == "desc"

    def sort_key(item):
        name = item[0].casefold()
        return (name if index == 0 else item[index]), name

    folders.sort(key=sort_key, reverse=descending)
    files.sort(key=sort_key, reverse=descending)
    total = sum(size for _, _, size, _ in files)

    # 상위 경로만 링크로 표시
    parts = ("Home", *relative.parts)
    crumbs = []
    for depth, part in enumerate(parts[:-1], start=1):
        href = "../" * (len(parts) - depth)
        crumbs.append(f'<a href="{href}">{html.escape(part)}</a>')
    crumbs.append(f'<strong aria-current="page">{html.escape(parts[-1])}</strong>')

    # 같은 열을 다시 누르면 정렬 방향 전환
    headers = []
    for key, (title, _) in COLUMNS.items():
        order = "desc" if key == sort and not descending else "asc"
        state = ""
        if key == sort:
            title += " ↓" if descending else " ↑"
            state = ' aria-sort="descending"' if descending else ' aria-sort="ascending"'
        headers.append(f'<th scope="col"{state}><a href="?sort={key}&amp;order={order}">{title}</a></th>')

    # URL과 화면에 표시할 파일명을 각각 인코딩
    rows = []
    if relative.parts:
        rows.append('<tr><td colspan="4"><a class="name folder" href="../">[..]</a></td></tr>')

    for is_folder, items in ((True, folders), (False, files)):
        for name, kind, size, modified in items:
            href = quote(name, errors="surrogateescape") + ("/" if is_folder else "")
            style = "name folder" if is_folder else "name"
            amount = "–" if is_folder else format_size(size)
            try:
                timestamp = datetime.fromtimestamp(modified).strftime("%Y-%m-%d %H:%M")
            except (OSError, OverflowError, ValueError):
                timestamp = "–"
            rows.append(
                f'<tr><td><a class="{style}" href="{href}">{html.escape(name)}</a></td>'
                f'<td class="meta">{html.escape(kind)}</td><td class="meta">{amount}</td>'
                f'<td class="meta">{timestamp}</td></tr>'
            )

    if not folders and not files:
        rows.append('<tr><td colspan="4" class="empty">This directory is empty.</td></tr>')

    # 페이지 구성
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(parts[-1])} | File Server</title>
<style>{STYLE}</style>
</head>
<body>
<main>
<header>
  <h1>File Server</h1>
  <div class="summary">Folders {len(folders)} &nbsp;·&nbsp; Files {len(files)} &nbsp;·&nbsp; {format_size(total)}</div>
</header>
<section>
  <nav aria-label="Path">{' <span>›</span> '.join(crumbs)}</nav>
  <table aria-label="Directory contents">
    <thead><tr>{''.join(headers)}</tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</section>
</main>
</body>
</html>"""


# 색상 출력을 지원하는 터미널에서만 ANSI 코드 사용
def supports_color():
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        return False
    if os.name != "nt":
        return os.environ.get("TERM") != "dumb"

    import ctypes
    import msvcrt

    try:
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdout.fileno()))
        mode = ctypes.c_uint()
        available = ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode))
        return bool(available and mode.value & 0x0004)
    except (OSError, ValueError):
        return False


# 외부 서버와 통신하지 않고 호스트에 등록된 IPv4 주소 조회
def local_addresses():
    try:
        addresses = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    return sorted({entry[4][0] for entry in addresses if not entry[4][0].startswith("127.")})


class FileServerHandler(SimpleHTTPRequestHandler):
    log_file = None
    action = "HTTP"
    use_color = False

    # 표준 오류 로그의 중복 출력을 막고 응답 상태가 결정된 시점에 한 번 기록
    def log_message(self, message, *args):
        pass

    def log_request(self, code="-", size="-"):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        client = self.client_address[0]
        method = self.command or "-"
        action = "ERR" if isinstance(code, int) and code >= 400 else self.action
        path = unquote(getattr(self, "path", "-"))
        path = "".join(char if char.isprintable() else repr(char)[1:-1] for char in path)
        prefix = f"[{now}]  {client:<15}  {method:<4}  {code}  "

        # 색상은 콘솔에만 적용하고 파일에는 전체 요청 경로 기록
        label = f"{action:<4}"
        if self.use_color:
            label = f"\033[{COLORS[action]}m{label}\033[0m"
        with LOG_LOCK:
            if self.log_file:
                print(f"{prefix}{action:<4}  {path}", file=self.log_file, flush=True)
            print(f"{prefix}{label}  {path}", flush=True)

    # 다운로드 도중 클라이언트가 연결을 종료한 경우 해당 요청만 종료
    def handle(self):
        with suppress(ConnectionError, TimeoutError):
            super().handle()

    # GET과 HEAD의 공통 처리, 본문 전송과 스트림 종료는 표준 핸들러에 위임
    def send_head(self):
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return None

        try:
            root = Path(self.directory).resolve()
            url = urlsplit(self.path)
            if url.scheme or url.netloc:
                raise ValueError("Expected a local path")
            path, info = requested_path(root, url.path)
        except (FileNotFoundError, NotADirectoryError):
            return self.send_error(404, "File not found")
        except (OSError, ValueError):
            return self.send_error(403, "Access denied")

        # 디렉터리 상대 링크가 현재 경로를 기준으로 열리도록 끝에 슬래시 추가
        if stat.S_ISDIR(info.st_mode):
            self.action = "DIR"
            if url.path.endswith("/"):
                return self.directory_response(path, path.relative_to(root), url.query)
            self.send_response(301)
            self.send_header("Location", url._replace(path=url.path + "/").geturl())
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None

        # 일반 파일은 인코딩 변환 없이 원본 바이트 그대로 제공
        self.action = "FILE"
        if url.path.endswith("/"):
            return self.send_error(404, "File not found")

        try:
            stream = path.open("rb")
        except FileNotFoundError:
            return self.send_error(404, "File not found")
        except OSError:
            return self.send_error(403, "File not accessible")

        try:
            size = os.fstat(stream.fileno()).st_size
            filename = quote(path.name, errors="surrogateescape")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{filename}")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            return stream
        except OSError:
            stream.close()
            raise

    # 접근 가능한 항목을 조회하면서 폴더와 파일을 바로 분류
    def directory_response(self, path, relative, query):
        folders, files = [], []
        try:
            for child in path.iterdir():
                try:
                    info = shared_info(child)
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    folders.append((child.name, "DIR", 0, info.st_mtime))
                else:
                    kind = child.suffix[1:].upper() or "FILE"
                    files.append((child.name, kind, info.st_size, info.st_mtime))
        except FileNotFoundError:
            return self.send_error(404, "Directory not found")
        except OSError:
            return self.send_error(403, "Directory not accessible")

        # 목록을 메모리 스트림으로 반환하여 HEAD 응답에는 본문을 보내지 않음
        data = directory_page(relative, folders, files, query).encode("utf-8", errors="replace")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        return io.BytesIO(data)


if __name__ == "__main__":
    # 현재 작업 디렉터리를 공유 루트로 고정
    root = Path.cwd().resolve()
    if excluded_path(root):
        sys.exit(f"Excluded directory: {root}")

    handler = partial(FileServerHandler, directory=str(root))
    FileServerHandler.use_color = supports_color()
    sys.stdout.reconfigure(errors="backslashreplace")

    try:
        # 포트 확보 후 실행 시각별 로그 파일 준비
        with ThreadingHTTPServer((HOST, PORT), handler) as server:
            LOG_DIR.mkdir(exist_ok=True)
            log_path = LOG_DIR / datetime.now().strftime("%Y%m%d_%H%M%S.txt")
            with log_path.open("a", encoding="utf-8", newline="\n") as log:
                FileServerHandler.log_file = log
                print(f"Shared directory: {root}\n", file=log, flush=True)

                # 접속 정보 출력
                print(f"Shared directory : {root}")
                print(f"Local address    : http://127.0.0.1:{PORT}")
                for ip in local_addresses():
                    print(f"Network address  : http://{ip}:{PORT}")
                print(f"Log file         : {log_path}")
                print("Press Ctrl+C to stop the server.", flush=True)

                # 종료 중에는 추가 요청이 닫힌 로그 파일에 기록되지 않도록 처리
                try:
                    server.serve_forever()
                finally:
                    with LOG_LOCK:
                        FileServerHandler.log_file = None
    except KeyboardInterrupt:
        print("\nServer stopped.")
    except OSError as error:
        sys.exit(f"Server error: {error}")
