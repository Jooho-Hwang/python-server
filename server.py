from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
import html
import urllib.parse
from urllib.parse import quote, unquote
from datetime import datetime
import sys
import threading
from colorama import init
import socket

# Initialize colorama for Windows PowerShell / ANSI stability
init()

# Thread lock for synchronized logging
log_lock = threading.Lock()


def format_size(size):
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def get_type(name, is_dir):
    if is_dir:
        return "DIR"
    ext = os.path.splitext(name)[1].lower()
    return ext[1:].upper() if ext else "FILE"


class CustomHandler(SimpleHTTPRequestHandler):

    log_file = None

    # Disable default logging
    def log_message(self, format, *args):
        return

    # ANSI color codes
    COLOR_RESET = "\033[0m"
    COLOR_YELLOW = "\033[93m"
    COLOR_GREEN = "\033[92m"
    COLOR_RED = "\033[91m"

    # Custom logger with thread-safe output
    def log_custom(self, action, status):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        client_ip = self.client_address[0]
        decoded_path = unquote(self.path)

        max_path_width = 60
        if len(decoded_path) > max_path_width:
            decoded_path = decoded_path[:max_path_width - 3] + "..."

        request_col = f"{decoded_path}"

        # File log
        log_line = f"[{now}]\t{client_ip}\t\t{status}\t{action}\t{request_col}"

        # Console log
        if action == "OPENDIR":
            action_col = f"{self.COLOR_YELLOW}{action}{self.COLOR_RESET}"
        elif action == "GETFILE":
            action_col = f"{self.COLOR_GREEN}{action}{self.COLOR_RESET}"
        elif action == "ERR":
            action_col = f"{self.COLOR_RED}{action}{self.COLOR_RESET}"
        else:
            action_col = action

        colored_line = f"[{now}]\t{client_ip}\t{status}\t{action_col}\t{request_col}"

        # Thread-safe console print
        with log_lock:
            sys.stdout.write(colored_line + "\n")
            sys.stdout.flush()

            # Write plain log to file
            if CustomHandler.log_file:
                CustomHandler.log_file.write(log_line + "\n")
                CustomHandler.log_file.flush()

    # Handle file or directory request
    def send_head(self):

        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return None

        path = self.translate_path(self.path)

        if os.path.isdir(path):
            self.log_custom("OPENDIR", 200)
            return self.list_directory(path)

        if not os.path.exists(path):
            self.send_error(404, "File not found")
            self.log_custom("ERR", 404)
            return None

        try:
            f = open(path, 'rb')
        except OSError:
            self.send_error(403, "File not accessible")
            self.log_custom("ERR", 403)
            return None

        fs = os.fstat(f.fileno())
        filename = os.path.basename(path)
        encoded_filename = quote(filename)

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{encoded_filename}"
        )
        self.send_header("Content-Length", str(fs.st_size))
        self.end_headers()

        self.log_custom("GETFILE", 200)
        return f

    # Directory listing
    def list_directory(self, path):
        try:
            entries = os.listdir(path)
        except OSError:
            self.send_error(403, "No permission to list contents")
            self.log_custom("ERR", 403)
            return None

        # Hide server.py and server_log directory
        entries = [e for e in entries if e not in ("server.py", "server_log")]

        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        sort_key = query.get("sort", ["name"])[0]

        directories = []
        files = []
        total_size = 0

        for name in entries:
            fullpath = os.path.join(path, name)
            stat = os.stat(fullpath)

            item = {
                "name": name,
                "is_dir": os.path.isdir(fullpath),
                "size": stat.st_size,
                "mtime": stat.st_mtime
            }

            if item["is_dir"]:
                directories.append(item)
            else:
                files.append(item)
                total_size += item["size"]

        # Sorting
        if sort_key == "size":
            files.sort(key=lambda x: x["size"])
        elif sort_key == "time":
            files.sort(key=lambda x: x["mtime"])
        elif sort_key == "type":
            files.sort(key=lambda x: get_type(x["name"], False))
        else:
            files.sort(key=lambda x: x["name"].lower())

        directories.sort(key=lambda x: x["name"].lower())

        # HTML page
        html_content = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Server</title>
<style>
body {{ font-family: Arial; margin: 40px; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ padding: 8px; border-bottom: 1px solid #ddd; text-align: left; }}
th a, td a {{ text-decoration: none; color: black; }}
.info {{ margin-bottom: 15px; color: #555; }}
</style>
</head>
<body>
<h1>File Tree</h1>
<div class="info">
Total files: {len(files)} | Total size: {format_size(total_size)}
</div>
<table>
<tr>
<th><a href="?sort=name">Name</a></th>
<th><a href="?sort=type">Type</a></th>
<th><a href="?sort=size">Size</a></th>
<th><a href="?sort=time">Modified</a></th>
</tr>
"""

        if os.path.abspath(path) != os.path.abspath(os.getcwd()):
            html_content += """
<tr>
<td><a href="../">[..]</a></td>
<td>DIR</td>
<td>-</td>
<td>-</td>
</tr>
"""

        for item in directories:
            name = html.escape(item["name"])
            url = urllib.parse.quote(item["name"])
            mtime = datetime.fromtimestamp(item["mtime"]).strftime("%Y-%m-%d %H:%M")

            html_content += f"""
<tr>
<td><a href="{url}/">[{name}]</a></td>
<td>DIR</td>
<td>-</td>
<td>{mtime}</td>
</tr>
"""

        for item in files:
            name = html.escape(item["name"])
            url = urllib.parse.quote(item["name"])
            size = format_size(item["size"])
            mtime = datetime.fromtimestamp(item["mtime"]).strftime("%Y-%m-%d %H:%M")
            file_type = get_type(item["name"], False)

            html_content += f"""
<tr>
<td><a href="{url}">{name}</a></td>
<td>{file_type}</td>
<td>{size}</td>
<td>{mtime}</td>
</tr>
"""

        html_content += "</table></body></html>"

        encoded = html_content.encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

        return None


if __name__ == "__main__":

    # Ensure server_log directory exists in the script's directory
    script_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.join(script_dir, "server_log")
    os.makedirs(log_dir, exist_ok=True)

    # Log file name with timestamp
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_filename = os.path.join(log_dir, f"{timestamp}.txt")

    CustomHandler.log_file = open(log_filename, "a", encoding="utf-8")

    # Log the directory from which the server is running
    current_folder = os.getcwd()
    with log_lock:
        CustomHandler.log_file.write(f"{current_folder}\n\n")
        CustomHandler.log_file.flush()

    port = 8000
    server = ThreadingHTTPServer(("0.0.0.0", port), CustomHandler)

    # --- Helper function to get the local network IP ---
    def get_local_ip():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # Create a dummy connection to figure out the local routing IP
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    local_ip = get_local_ip()

    try:
        print(f"Server successfully started on port {port}.")
        print(f"[Local Access]:   http://127.0.0.1:{port}")
        if local_ip and local_ip != "127.0.0.1":
            print(f"[Network Access]: http://{local_ip}:{port}")
        
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    finally:
        server.server_close()
        CustomHandler.log_file.close()
        print("Server stopped.")
