#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
简易 TXT 阅读器（纯标准库，无需安装依赖）

用法：
    python3 reader.py          # 默认端口 8000
    python3 reader.py 9000     # 指定端口

安全入口：
    http://服务器IP:8000/eapFefmVdhNjjBMThwut/
    未带该入口前缀的网页/API 请求一律返回 404。
    注意：这只是隐藏入口，不等同于强鉴权，仍建议限制安全组来源。

页面 title 固定为"阅读器"，浏览过程中不会动态修改。

分页模型：
    扫描时为每本书预计算页锚点序列（相邻两页重叠一行）。
    翻页与进度条跳转都落在同一页网格上，上一页/下一页严格相邻、可逆。

目录结构（books 文件夹和数据库会自动创建）：
    reader.py
    books/       <- 把 .txt 文件放进这里，也可通过网页上传
    reader.db    <- SQLite，记录每本书的阅读进度
"""

import json
import os
import re
import sqlite3
import sys
import threading
import urllib.parse
from bisect import bisect_right
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BOOKS_DIR = os.path.join(BASE_DIR, "books")
DB_PATH = os.path.join(BASE_DIR, "reader.db")
PAGE_CHARS = 3000          # 每页目标字符数（相邻两页重叠一行）
MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 上传文件大小上限 50MB

ENTRY = "eapFefmVdhNjjBMThwut"
ENTRY_PREFIX = "/" + ENTRY

BOOKS = {}                 # {文件名: {"text","total","mtime","anchors"}}
LOCK = threading.Lock()


# ---------- 书籍扫描与解码 ----------

def load_text(path):
    """自动识别常见编码：UTF-8(含BOM) / GB18030(兼容GBK、GB2312) / UTF-16，
    并跳过空行（包括只有空格、制表符的行）"""
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        for enc in ("utf-8-sig", "gb18030"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line for line in text.split("\n") if line.strip())
    return text


def build_anchors(text):
    """预计算页锚点：下一页从本页最后一行的行首开始 => 相邻两页重叠一行。
    超长单行无法按行重叠时按字符续排。锚点严格递增，末锚点即最后一页。"""
    n = len(text)
    anchors = [0]
    pos = 0
    while pos + PAGE_CHARS < n:
        chunk = text[pos:pos + PAGE_CHARS]
        trimmed = chunk.rstrip("\n")
        nl = trimmed.rfind("\n")
        nxt = pos + nl + 1 if nl != -1 else pos + PAGE_CHARS
        if nxt <= pos:
            nxt = pos + PAGE_CHARS
        if nxt < n and text[nxt] == "\n":
            nxt += 1
        anchors.append(nxt)
        pos = nxt
    return anchors


def scan_books():
    """扫描 books 目录，内容没变的书直接用内存缓存"""
    os.makedirs(BOOKS_DIR, exist_ok=True)
    found = {}
    for fn in sorted(os.listdir(BOOKS_DIR)):
        if not fn.lower().endswith(".txt"):
            continue
        path = os.path.join(BOOKS_DIR, fn)
        if not os.path.isfile(path):
            continue
        mtime = os.path.getmtime(path)
        old = BOOKS.get(fn)
        if old and old["mtime"] == mtime:
            found[fn] = old
        else:
            text = load_text(path)
            found[fn] = {
                "text": text,
                "total": len(text),
                "mtime": mtime,
                "anchors": build_anchors(text),
            }
    with LOCK:
        BOOKS.clear()
        BOOKS.update(found)


# ---------- SQLite 进度 ----------

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS progress(
        book    TEXT PRIMARY KEY,
        pos     INTEGER NOT NULL DEFAULT 0,
        updated TEXT NOT NULL DEFAULT ''
    )""")
    conn.commit()
    conn.close()


def get_progress(book):
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        row = conn.execute("SELECT pos FROM progress WHERE book=?", (book,)).fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def save_progress(book, pos):
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO progress(book, pos, updated) "
            "VALUES(?, ?, datetime('now', 'localtime'))", (book, pos))
        conn.commit()
    finally:
        conn.close()


def api_books():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        prog = {b: (p, u) for b, p, u in
                conn.execute("SELECT book, pos, updated FROM progress")}
    finally:
        conn.close()
    items = []
    with LOCK:
        for name, info in BOOKS.items():
            pos, updated = prog.get(name, (0, ""))
            total = info["total"]
            if updated and total:
                percent = round(min(pos + PAGE_CHARS, total) * 100.0 / total, 1)
            else:
                percent = 0
            items.append({
                "name": name,
                "total": total,
                "percent": percent,
                "updated": updated,
            })
    items.sort(key=lambda x: x["updated"], reverse=True)   # 最近读的排前面
    return items


# ---------- Multipart 解析（上传用） ----------

def parse_multipart(content_type, body):
    """解析 multipart/form-data，返回 {字段名: {"filename":..., "data": bytes}}"""
    # 提取 boundary
    m = re.search(r'boundary=([^\s;]+)', content_type)
    if not m:
        raise ValueError("缺少 boundary")
    boundary = m.group(1).encode("ascii")
    if boundary.startswith(b'"') and boundary.endswith(b'"'):
        boundary = boundary[1:-1]

    delimiter = b"--" + boundary
    parts = body.split(delimiter)

    result = {}
    for part in parts[1:]:  # 跳过第一段（boundary 之前的空内容）
        if part.startswith(b"--"):  # 结束标记
            break
        # 去掉开头的 \r\n
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]
        # 去掉结尾的 \r\n
        if part.endswith(b"\r\n"):
            part = part[:-2]
        elif part.endswith(b"\n"):
            part = part[:-1]

        # 分离头部和内容
        header_end = part.find(b"\r\n\r\n")
        if header_end == -1:
            header_end = part.find(b"\n\n")
            if header_end == -1:
                continue
            headers_raw = part[:header_end].decode("utf-8", errors="replace")
            data = part[header_end + 2:]
        else:
            headers_raw = part[:header_end].decode("utf-8", errors="replace")
            data = part[header_end + 4:]

        # 解析 Content-Disposition
        name_match = re.search(r'name="([^"]*)"', headers_raw)
        filename_match = re.search(r'filename="([^"]*)"', headers_raw)
        if not name_match:
            # 尝试不带引号的格式
            name_match = re.search(r"name=([^\s;]+)", headers_raw)
        if not name_match:
            continue

        name = name_match.group(1)
        filename = filename_match.group(1) if filename_match else None

        result[name] = {
            "filename": filename,
            "data": data,
        }

    return result


def sanitize_filename(name):
    """清理文件名，防止路径穿越和非法字符"""
    # 去掉路径分隔符
    name = name.replace("/", "").replace("\\", "").replace("..", "")
    # 去掉控制字符
    name = re.sub(r'[\x00-\x1f\x7f]', '', name)
    # 去掉首尾空格和点
    name = name.strip().strip('.')
    return name if name else "uploaded.txt"


# ---------- HTTP 服务 ----------

class Handler(BaseHTTPRequestHandler):

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _html(self, template):
        return template.replace("__ENTRY__", ENTRY)

    def _check_entry(self):
        """检查请求是否在安全入口下，返回 inner path 或 None（已发 404）"""
        u = urllib.parse.urlsplit(self.path)
        path = u.path
        if path != ENTRY_PREFIX and not path.startswith(ENTRY_PREFIX + "/"):
            self._send(404, "404 Not Found", "text/plain; charset=utf-8")
            return None, None, None
        inner = path[len(ENTRY_PREFIX):] or "/"
        qs = urllib.parse.parse_qs(u.query)
        return inner, qs, u

    def do_GET(self):
        inner, qs, u = self._check_entry()
        if inner is None:
            return

        try:
            if inner in ("", "/"):
                self._send(200, self._html(SHELF_HTML), "text/html; charset=utf-8")
            elif inner == "/read":
                self._send(200, self._html(READER_HTML), "text/html; charset=utf-8")
            elif inner == "/api/books":
                scan_books()          # 刷新书架时顺带发现新增/改动的 txt
                self._send(200, json.dumps(api_books(), ensure_ascii=False))
            elif inner == "/api/page":
                self.api_page(qs)
            else:
                self._send(404, json.dumps({"error": "not found"}, ensure_ascii=False))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))

    def do_POST(self):
        inner, qs, u = self._check_entry()
        if inner is None:
            return

        try:
            if inner == "/api/upload":
                self.api_upload()
            else:
                self._send(404, json.dumps({"error": "not found"}, ensure_ascii=False))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))

    def api_upload(self):
        """处理文件上传"""
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            self._send(400, json.dumps({"error": "仅支持 multipart/form-data 上传"}, ensure_ascii=False))
            return

        # 检查 Content-Length
        content_length = self.headers.get("Content-Length")
        if content_length is None:
            self._send(400, json.dumps({"error": "缺少 Content-Length"}, ensure_ascii=False))
            return

        length = int(content_length)
        if length > MAX_UPLOAD_SIZE:
            self._send(413, json.dumps(
                {"error": f"文件太大，上限 {MAX_UPLOAD_SIZE // (1024*1024)} MB"},
                ensure_ascii=False))
            return

        # 读取请求体
        body = self.rfile.read(length)

        # 解析 multipart
        try:
            parts = parse_multipart(content_type, body)
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        file_part = parts.get("file")
        if not file_part or not file_part.get("filename"):
            self._send(400, json.dumps({"error": "未选择文件"}, ensure_ascii=False))
            return

        filename = sanitize_filename(file_part["filename"])

        # 确保是 .txt 文件
        if not filename.lower().endswith(".txt"):
            self._send(400, json.dumps({"error": "仅支持 .txt 文件"}, ensure_ascii=False))
            return

        # 检查文件内容是否为空
        if not file_part["data"]:
            self._send(400, json.dumps({"error": "文件内容为空"}, ensure_ascii=False))
            return

        # 保存到 books 目录
        save_path = os.path.join(BOOKS_DIR, filename)

        # 如果同名文件已存在，添加序号
        if os.path.exists(save_path):
            base = filename[:-4]  # 去掉 .txt
            counter = 1
            while os.path.exists(save_path):
                filename = f"{base}_{counter}.txt"
                save_path = os.path.join(BOOKS_DIR, filename)
                counter += 1

        with open(save_path, "wb") as f:
            f.write(file_part["data"])

        # 重新扫描以加载新书
        scan_books()

        self._send(200, json.dumps({
            "ok": True,
            "filename": filename,
            "size": len(file_part["data"]),
        }, ensure_ascii=False))

    def api_page(self, qs):
        name = (qs.get("book") or [""])[0]
        with LOCK:
            book = BOOKS.get(name)     # 只认扫描到的文件名，天然防路径穿越
        if book is None:
            self._send(404, json.dumps({"error": "书不存在"}, ensure_ascii=False))
            return

        total = book["total"]
        full = book["text"]
        anchors = book["anchors"]
        pages = len(anchors)

        raw_pos = (qs.get("pos") or [""])[0]
        if raw_pos:
            try:
                target = int(raw_pos)
            except ValueError:
                target = 0
        else:
            target = get_progress(name)   # 没给位置 => 自动续读上次进度
        target = max(0, min(target, total))

        # 任意目标位置（翻页 / 进度条跳转）都对齐到同一页网格
        i = bisect_right(anchors, target) - 1
        i = max(0, min(i, pages - 1))
        pos = anchors[i]

        text = full[pos:pos + PAGE_CHARS]
        save_progress(name, pos)          # 自动记录进度
        end = pos + len(text)

        prev = anchors[i - 1] if i > 0 else None
        nxt = anchors[i + 1] if i + 1 < pages else None
        # 本页首行是否与上一页末行重叠（由页网格本身决定，前进后退一致）
        overlap = i > 0 and anchors[i] < anchors[i - 1] + PAGE_CHARS

        self._send(200, json.dumps({
            "book": name, "text": text, "pos": pos, "total": total,
            "page": i + 1, "pages": pages,
            "percent": round(end * 100.0 / total, 1) if total else 0,
            "prev": prev, "next": nxt, "overlap": overlap,
        }, ensure_ascii=False))


# ---------- 前端页面 ----------

SHELF_HTML = r"""<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<base href="/__ENTRY__/">
<title>阅读器</title>
<style>
html{scrollbar-width:thin;scrollbar-color:#cfc8b8 #f6f4ef}
html:has(body.night){scrollbar-color:#3a3a3a #121212}
::-webkit-scrollbar{width:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#cfc8b8;border-radius:5px;border:2px solid #f6f4ef}
::-webkit-scrollbar-thumb:hover{background:#b3a88f}
body.night ::-webkit-scrollbar-thumb{background:#3a3a3a;border-color:#121212}
body.night ::-webkit-scrollbar-thumb:hover{background:#4a4a4a}
body{margin:0;background:#f6f4ef;color:#333;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
body.night{background:#121212;color:#9e9e9e}
.wrap{max-width:760px;margin:0 auto;padding:16px}
.head{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;gap:8px;flex-wrap:wrap}
h1{margin:0;font-size:20px}
button{border:1px solid #c9c2b4;background:#fff;color:#333;border-radius:6px;
       padding:6px 10px;font-size:14px;cursor:pointer}
button:active:not(:disabled){transform:translateY(1px)}
body.night button{background:#262626;border-color:#444;color:#aaa}
.head-btns{display:flex;gap:6px;align-items:center}
a.book{display:block;background:#fff;border:1px solid #e3ded4;border-radius:8px;
       padding:12px 14px;margin-bottom:10px;text-decoration:none;color:inherit}
a.book:hover{border-color:#b3a88f}
body.night a.book{background:#1d1d1d;border-color:#333;color:#c9c9c9}
body.night a.book:hover{border-color:#5a5a5a}
.name{font-size:16px;font-weight:600}
.meta{font-size:12px;color:#888;margin-top:6px}
body.night .meta{color:#7a7a7a}
.bar{height:4px;background:#eceae4;border-radius:2px;margin-top:8px;overflow:hidden}
body.night .bar{background:#2a2a2a}
.bar i{display:block;height:100%;background:#8ab478}
.empty{color:#999;text-align:center;padding:40px 0}
body.night .empty{color:#666}
/* 上传相关样式 */
#uploadArea{display:none;margin-bottom:16px;background:#fff;border:2px dashed #c9c2b4;
            border-radius:10px;padding:20px;text-align:center;transition:border-color .2s}
#uploadArea.show{display:block}
#uploadArea.dragover{border-color:#8ab478;background:#f0f7ec}
body.night #uploadArea{background:#1d1d1d;border-color:#444}
body.night #uploadArea.dragover{border-color:#8ab478;background:#1a2a1a}
#uploadArea p{margin:0 0 12px;color:#666;font-size:14px}
body.night #uploadArea p{color:#999}
#uploadArea .upload-btn{display:inline-block;background:#8ab478;color:#fff;border:none;
                        padding:8px 18px;border-radius:6px;font-size:14px;cursor:pointer}
#uploadArea .upload-btn:hover{background:#7aa368}
#uploadArea .upload-btn:disabled{opacity:.5;cursor:not-allowed}
#uploadStatus{margin-top:10px;font-size:13px;color:#666;display:none}
body.night #uploadStatus{color:#aaa}
#uploadStatus.error{color:#d44}
#uploadStatus.success{color:#6a9}
.progress-bar{height:6px;background:#eceae4;border-radius:3px;margin-top:8px;overflow:hidden;display:none}
body.night .progress-bar{background:#2a2a2a}
.progress-bar .fill{height:100%;background:#8ab478;width:0;transition:width .2s}
#fileInput{display:none}
</style>
</head>
<body>
<script>try{if(localStorage.getItem('night')==='1')document.body.classList.add('night')}catch(e){}</script>
<div class="wrap">
<div class="head">
  <h1>📚 书架</h1>
  <div class="head-btns">
    <button id="uploadToggle" title="上传 TXT 文件">📤 上传</button>
    <button id="night" title="夜间模式">🌙</button>
  </div>
</div>

<div id="uploadArea">
  <p>拖拽 .txt 文件到此处，或点击下方按钮选择文件</p>
  <label class="upload-btn" for="fileInput">选择文件</label>
  <input type="file" id="fileInput" accept=".txt,text/plain">
  <div id="uploadStatus"></div>
  <div class="progress-bar" id="uploadProgress"><div class="fill" id="uploadFill"></div></div>
</div>

<div id="list" class="empty">加载中…</div>
</div>
<script>
function stripTxt(name){ return name.toLowerCase().endsWith('.txt') ? name.slice(0, -4) : name; }

// 夜间模式（与阅读页共用同一个记录，自动同步）
const nightBtn = document.getElementById('night');
function setNight(on) {
  document.body.classList.toggle('night', on);
  nightBtn.textContent = on ? '☀️' : '🌙';
  localStorage.setItem('night', on ? '1' : '0');
}
nightBtn.onclick = () => setNight(!document.body.classList.contains('night'));
setNight(localStorage.getItem('night') === '1');

// 上传功能
const uploadToggle = document.getElementById('uploadToggle');
const uploadArea = document.getElementById('uploadArea');
const fileInput = document.getElementById('fileInput');
const uploadStatus = document.getElementById('uploadStatus');
const uploadProgress = document.getElementById('uploadProgress');
const uploadFill = document.getElementById('uploadFill');

uploadToggle.onclick = () => {
  uploadArea.classList.toggle('show');
  uploadToggle.textContent = uploadArea.classList.contains('show') ? '✕ 关闭' : '📤 上传';
};

// 拖拽上传
uploadArea.addEventListener('dragover', e => {
  e.preventDefault();
  uploadArea.classList.add('dragover');
});
uploadArea.addEventListener('dragleave', e => {
  e.preventDefault();
  uploadArea.classList.remove('dragover');
});
uploadArea.addEventListener('drop', e => {
  e.preventDefault();
  uploadArea.classList.remove('dragover');
  const files = e.dataTransfer.files;
  if (files.length > 0) uploadFile(files[0]);
});

// 点击选择文件
fileInput.addEventListener('change', () => {
  if (fileInput.files.length > 0) {
    uploadFile(fileInput.files[0]);
    fileInput.value = '';  // 重置，允许重复选择同一文件
  }
});

function showStatus(msg, type) {
  uploadStatus.textContent = msg;
  uploadStatus.className = type || '';
  uploadStatus.style.display = 'block';
}

function uploadFile(file) {
  // 验证文件
  if (!file.name.toLowerCase().endsWith('.txt')) {
    showStatus('❌ 仅支持 .txt 文件', 'error');
    return;
  }
  if (file.size > 50 * 1024 * 1024) {
    showStatus('❌ 文件太大，上限 50 MB', 'error');
    return;
  }
  if (file.size === 0) {
    showStatus('❌ 文件内容为空', 'error');
    return;
  }

  showStatus('⏳ 正在上传 ' + file.name + ' …');
  uploadProgress.style.display = 'block';
  uploadFill.style.width = '0%';

  const formData = new FormData();
  formData.append('file', file);

  const xhr = new XMLHttpRequest();
  xhr.open('POST', 'api/upload');

  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) {
      const pct = Math.round(e.loaded * 100 / e.total);
      uploadFill.style.width = pct + '%';
      showStatus('⏳ 正在上传 ' + file.name + ' (' + pct + '%)');
    }
  };

  xhr.onload = () => {
    uploadProgress.style.display = 'none';
    try {
      const resp = JSON.parse(xhr.responseText);
      if (xhr.status === 200 && resp.ok) {
        showStatus('✅ 上传成功：' + resp.filename + ' (' + (resp.size / 1024).toFixed(1) + ' KB)', 'success');
        refreshBooks();
      } else {
        showStatus('❌ ' + (resp.error || '上传失败'), 'error');
      }
    } catch (e) {
      showStatus('❌ 服务器响应异常', 'error');
    }
  };

  xhr.onerror = () => {
    uploadProgress.style.display = 'none';
    showStatus('❌ 网络错误，上传失败', 'error');
  };

  xhr.send(formData);
}

// 加载书架
function refreshBooks() {
  fetch('api/books').then(r => r.json()).then(books => {
    const list = document.getElementById('list');
    if (!books.length) { list.textContent = 'books 文件夹里还没有 txt 文件'; list.className = 'empty'; return; }
    list.className = '';
    list.innerHTML = '';
    for (const b of books) {
      const a = document.createElement('a');
      a.className = 'book';
      a.href = 'read?book=' + encodeURIComponent(b.name);
      const status = b.updated ? ('读到 ' + b.percent + '% · ' + b.updated) : '未开始';
      a.innerHTML =
        '<div class="name"></div>' +
        '<div class="meta">' + (b.total / 10000).toFixed(1) + ' 万字 · ' + status + '</div>' +
        '<div class="bar"><i style="width:' + Math.min(b.percent, 100) + '%"></i></div>';
      a.querySelector('.name').textContent = stripTxt(b.name);
      list.appendChild(a);
    }
  }).catch(e => { document.getElementById('list').textContent = '加载失败：' + e; });
}
refreshBooks();
</script>
</body>
</html>
"""

READER_HTML = r"""<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<base href="/__ENTRY__/">
<title>阅读器</title>
<style>
:root{--accent:#6f9c5c;--accent-soft:rgba(111,156,92,.22);--track:#e4dfd4;
      --panel:#ffffff;--panel-border:#d8d2c4;--btn-bg:#fff;--muted:#888;--thumb:#fff}
body.night{--accent:#8ab478;--accent-soft:rgba(138,180,120,.20);--track:#333;
      --panel:#1d1d1d;--panel-border:#3a3a3a;--btn-bg:#262626;--muted:#7a7a7a;--thumb:#262626}
html{scrollbar-width:thin;scrollbar-color:#cfc8b8 #f6f4ef}
html:has(body.night){scrollbar-color:#3a3a3a #121212}
::-webkit-scrollbar{width:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#cfc8b8;border-radius:5px;border:2px solid #f6f4ef}
::-webkit-scrollbar-thumb:hover{background:#b3a88f}
body.night ::-webkit-scrollbar-thumb{background:#3a3a3a;border-color:#121212}
body.night ::-webkit-scrollbar-thumb:hover{background:#4a4a4a}
body{margin:0;background:#f6f4ef;color:#333;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
body.night{background:#121212;color:#9e9e9e}
.bar{display:flex;align-items:center;gap:8px;padding:8px 10px;
     background:#efece4;border-bottom:1px solid #ddd}
.bar.top{position:sticky;top:0;z-index:20}
.bar.bottom{position:sticky;bottom:0;z-index:20;border-bottom:none;border-top:1px solid #ddd;justify-content:center}
body.night .bar{background:#1d1d1d;border-color:#333}
#title{flex:1;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
button,.btn{border:1px solid #c9c2b4;background:#fff;color:#333;border-radius:6px;
            padding:6px 10px;font-size:14px;cursor:pointer;text-decoration:none}
button:disabled{opacity:.4;cursor:default}
button:active:not(:disabled),.btn:active{transform:translateY(1px)}
body.night button,body.night .btn{background:#262626;border-color:#444;color:#aaa}
#content{max-width:760px;margin:0 auto;padding:20px 16px 40px;
         white-space:pre-wrap;word-break:break-word;line-height:1.9;font-size:18px}
@keyframes pageIn{from{opacity:.35;transform:translateY(4px)}to{opacity:1;transform:none}}
#content.turn{animation:pageIn .18s ease}
@media (prefers-reduced-motion:reduce){#content.turn{animation:none}}
.overlap{opacity:.45}
/* 进度按钮：自身背景即迷你进度条 */
#pctBtn{display:inline-flex;align-items:center;justify-content:center;gap:6px;
        min-width:138px;font-weight:600;font-variant-numeric:tabular-nums;
        border-color:var(--accent);background-color:var(--btn-bg);
        background-image:linear-gradient(to right,var(--accent-soft) var(--p,0%),transparent var(--p,0%))}
body.night #pctBtn{color:#c9c9c9}
.caret{font-size:10px;color:var(--accent);transition:transform .18s ease}
#pctBtn[aria-expanded="true"] .caret{transform:rotate(180deg)}
/* 进度跳转弹层 */
.jump-panel{position:fixed;left:50%;bottom:66px;z-index:40;width:min(720px,calc(100vw - 24px));
  background:var(--panel);border:1px solid var(--panel-border);border-radius:12px;
  padding:14px 16px 12px;box-shadow:0 12px 32px rgba(0,0,0,.18);
  opacity:0;visibility:hidden;pointer-events:none;transform:translate(-50%,10px);
  transition:opacity .18s ease,transform .18s ease,visibility .18s}
.jump-panel.open{opacity:1;visibility:visible;pointer-events:auto;transform:translate(-50%,0)}
body.night .jump-panel{box-shadow:0 12px 32px rgba(0,0,0,.55)}
.jump-head{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.jump-title{font-size:13px;color:var(--muted)}
#jumpPct{flex:1;text-align:right;font-size:20px;font-weight:700;color:var(--accent);
         font-variant-numeric:tabular-nums}
#jumpClose{padding:2px 9px;font-size:16px;line-height:1.4}
.jump-ends{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:2px}
.jump-end{padding:3px 10px;font-size:12px}
#jumpChars{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums;text-align:center}
.jump-hint{margin-top:8px;text-align:center;font-size:11px;color:var(--muted);opacity:.85}
/* 自定义滑块 */
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:28px;
                  background:transparent;cursor:pointer;margin:0}
input[type=range]:focus-visible{outline:2px solid var(--accent);outline-offset:4px;border-radius:6px}
input[type=range]::-webkit-slider-runnable-track{height:8px;border-radius:4px;
  background:linear-gradient(to right,var(--accent) 0,var(--accent) var(--fill,0%),
             var(--track) var(--fill,0%),var(--track) 100%)}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;border-radius:50%;
  background:var(--thumb);border:3px solid var(--accent);margin-top:-7px;
  box-shadow:0 1px 4px rgba(0,0,0,.3)}
input[type=range]::-moz-range-track{height:8px;border-radius:4px;background:var(--track)}
input[type=range]::-moz-range-progress{height:8px;border-radius:4px;background:var(--accent)}
input[type=range]::-moz-range-thumb{width:16px;height:16px;border-radius:50%;
  background:var(--thumb);border:3px solid var(--accent);box-shadow:0 1px 4px rgba(0,0,0,.3)}
</style>
</head>
<body>
<script>try{if(localStorage.getItem('night')==='1')document.body.classList.add('night')}catch(e){}</script>
<div class="bar top">
  <a class="btn" href="./">← 书架</a>
  <div id="title"></div>
  <button id="fminus" title="减小字号">A-</button>
  <button id="fplus" title="增大字号">A+</button>
  <button id="night" title="夜间模式">🌙</button>
</div>
<div id="content">加载中…</div>
<div class="bar bottom">
  <button id="prev">上一页</button>
  <button id="pctBtn" aria-expanded="false" aria-controls="jumpPanel" title="点击调节进度">
    <span id="pctText">进度 0%</span><span class="caret">▴</span>
  </button>
  <button id="next">下一页</button>
</div>
<div id="jumpPanel" class="jump-panel" role="dialog" aria-label="跳转进度" aria-hidden="true">
  <div class="jump-head">
    <span class="jump-title">跳转进度</span>
    <span id="jumpPct">0%</span>
    <button id="jumpClose" title="关闭">×</button>
  </div>
  <input type="range" id="jumpSlider" min="0" max="100" step="0.1" value="0" aria-label="阅读进度">
  <div class="jump-ends">
    <button class="jump-end" data-p="0">开头</button>
    <span id="jumpChars"></span>
    <button class="jump-end" data-p="100">结尾</button>
  </div>
  <div class="jump-hint">拖动滑块松开即跳转 · 翻页时相邻两页重叠一行</div>
</div>
<script>
const book = new URLSearchParams(location.search).get('book') || '';
const content = document.getElementById('content');
const prevBtn = document.getElementById('prev');
const nextBtn = document.getElementById('next');
const pctBtn = document.getElementById('pctBtn');
const pctText = document.getElementById('pctText');
const panel = document.getElementById('jumpPanel');
const slider = document.getElementById('jumpSlider');
const jumpPct = document.getElementById('jumpPct');
const jumpChars = document.getElementById('jumpChars');
const NL = String.fromCharCode(10);
let prevPos = null, nextPos = null, total = 0, percent = 0, page = 1, pages = 1, loading = false;

function stripTxt(name){ return name.toLowerCase().endsWith('.txt') ? name.slice(0, -4) : name; }
function fmt(n){ return n.toLocaleString('zh-CN'); }

function setSlider(p) {
  slider.value = p;
  slider.style.setProperty('--fill', p + '%');
  jumpPct.textContent = p.toFixed(1) + '%';
  jumpChars.textContent = '约第 ' + fmt(Math.round(total * p / 100)) + ' 字 / 共 ' + fmt(total) + ' 字';
}
function syncProgress() {
  pctText.textContent = '进度 ' + percent.toFixed(1) + '%';
  pctBtn.style.setProperty('--p', Math.min(percent, 100) + '%');
  if (panel.classList.contains('open')) {
    setSlider(percent);
    jumpChars.textContent = '第 ' + page + ' / ' + pages + ' 页 · 共 ' + fmt(total) + ' 字';
  }
}

async function load(p) {
  if (loading) return false;
  loading = true;
  let url = 'api/page?book=' + encodeURIComponent(book);
  if (p !== null && p !== undefined) url += '&pos=' + p;
  try {
    const r = await fetch(url);
    const d = await r.json();
    if (!r.ok) { content.textContent = d.error || '加载失败'; return false; }
    prevPos = d.prev; nextPos = d.next;
    total = d.total; percent = d.percent; page = d.page; pages = d.pages;
    if (d.overlap && d.text.indexOf(NL) > 0) {
      const idx = d.text.indexOf(NL);
      const span = document.createElement('span');
      span.className = 'overlap';
      span.title = '与上一页重叠的一行';
      span.textContent = d.text.slice(0, idx);
      content.textContent = '';
      content.appendChild(span);
      content.appendChild(document.createTextNode(d.text.slice(idx)));
    } else {
      content.textContent = d.text || '（这本书是空文件）';
    }
    content.classList.remove('turn'); void content.offsetWidth; content.classList.add('turn');
    prevBtn.disabled = prevPos === null;
    nextBtn.disabled = nextPos === null;
    document.getElementById('title').textContent = stripTxt(d.book);
    // 页面 title 固定，不随书名变化
    syncProgress();
    window.scrollTo(0, 0);
    return true;
  } catch (e) { content.textContent = '网络错误：' + e; return false; }
  finally { loading = false; }
}
prevBtn.onclick = () => { if (prevPos !== null) load(prevPos); };
nextBtn.onclick = () => { if (nextPos !== null) load(nextPos); };

// 进度弹层
function openPanel() {
  setSlider(percent);
  jumpChars.textContent = '第 ' + page + ' / ' + pages + ' 页 · 共 ' + fmt(total) + ' 字';
  panel.classList.add('open');
  panel.setAttribute('aria-hidden', 'false');
  pctBtn.setAttribute('aria-expanded', 'true');
}
function closePanel() {
  panel.classList.remove('open');
  panel.setAttribute('aria-hidden', 'true');
  pctBtn.setAttribute('aria-expanded', 'false');
}
pctBtn.onclick = () => panel.classList.contains('open') ? closePanel() : openPanel();
document.getElementById('jumpClose').onclick = closePanel;
document.addEventListener('click', e => {
  if (!panel.classList.contains('open')) return;
  if (panel.contains(e.target) || pctBtn.contains(e.target)) return;
  closePanel();
});

async function jumpTo(p) {
  setSlider(p);
  const ok = await load(Math.round(total * p / 100));
  if (ok) closePanel();
}
slider.addEventListener('input', () => setSlider(parseFloat(slider.value)));
slider.addEventListener('change', () => jumpTo(parseFloat(slider.value)));
document.querySelectorAll('.jump-end').forEach(btn => {
  btn.onclick = () => jumpTo(parseFloat(btn.dataset.p));
});

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { closePanel(); return; }
  if (panel.classList.contains('open')) return;   // 弹层打开时方向键留给滑块
  if (e.key === 'ArrowLeft') prevBtn.click();
  if (e.key === 'ArrowRight') nextBtn.click();
});

// 夜间模式（与书架页共用同一个记录，自动同步）
const nightBtn = document.getElementById('night');
function setNight(on) {
  document.body.classList.toggle('night', on);
  nightBtn.textContent = on ? '☀️' : '🌙';
  localStorage.setItem('night', on ? '1' : '0');
}
nightBtn.onclick = () => setNight(!document.body.classList.contains('night'));
setNight(localStorage.getItem('night') === '1');

// 字号（记忆在浏览器本地）
let fs = parseInt(localStorage.getItem('fs') || '18', 10);
function setFs() { content.style.fontSize = fs + 'px'; localStorage.setItem('fs', fs); }
document.getElementById('fminus').onclick = () => { fs = Math.max(12, fs - 1); setFs(); };
document.getElementById('fplus').onclick = () => { fs = Math.min(30, fs + 1); setFs(); };
setFs();

load(null);   // 打开时自动从上次位置继续
</script>
</body>
</html>
"""


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    init_db()
    scan_books()
    print(f"已扫描到 {len(BOOKS)} 本 txt，目录：{BOOKS_DIR}")
    print(f"进度数据库：{DB_PATH}")
    print(f"安全入口：http://服务器IP:{port}/{ENTRY}/")
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
        server.server_close()


if __name__ == "__main__":
    main()
