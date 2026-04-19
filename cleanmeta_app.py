import os
import io
import json
import copy
import struct
import zipfile
import tempfile
import mimetypes
from pathlib import Path
from datetime import datetime

import flask
from flask import Flask, request, jsonify, send_file, render_template_string
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB

# ─── METADATA EXTRACTION ───────────────────────────────────────────────────

def extract_image_metadata(file_bytes: bytes, filename: str) -> dict:
    meta = {}
    try:
        img = Image.open(io.BytesIO(file_bytes))
        meta['Format'] = img.format or Path(filename).suffix.upper().lstrip('.')
        meta['Mode'] = img.mode
        meta['Size'] = f"{img.width} × {img.height} px"
        meta['Width'] = img.width
        meta['Height'] = img.height

        exif_raw = img._getexif() if hasattr(img, '_getexif') else None
        if exif_raw:
            for tag_id, value in exif_raw.items():
                tag = TAGS.get(tag_id, str(tag_id))
                if tag == 'GPSInfo' and isinstance(value, dict):
                    for gps_tag_id, gps_val in value.items():
                        gps_tag = GPSTAGS.get(gps_tag_id, str(gps_tag_id))
                        meta[f'GPS_{gps_tag}'] = str(gps_val)
                elif isinstance(value, bytes):
                    try:
                        meta[tag] = value.decode('utf-8', errors='replace').strip('\x00')
                    except Exception:
                        meta[tag] = f'<binary {len(value)} bytes>'
                else:
                    meta[tag] = str(value)

        info = img.info or {}
        skip_keys = {'exif', 'icc_profile', 'photoshop'}
        for k, v in info.items():
            if k.lower() in skip_keys:
                continue
            if isinstance(v, bytes):
                meta[f'info_{k}'] = f'<binary {len(v)} bytes>'
            else:
                meta[f'info_{k}'] = str(v)
    except Exception as e:
        meta['_error'] = str(e)
    return meta


def extract_pdf_metadata(file_bytes: bytes) -> dict:
    meta = {}
    try:
        text = file_bytes.decode('latin-1', errors='replace')
        import re
        # Extract /Info dictionary
        info_match = re.search(r'/Info\s+\d+\s+\d+\s+R', text)
        if info_match:
            meta['Has_Info_Dict'] = 'Yes'

        # Common PDF metadata fields
        for field in ['Title', 'Author', 'Subject', 'Keywords', 'Creator',
                      'Producer', 'CreationDate', 'ModDate', 'Trapped']:
            pattern = rf'/{field}\s*\(([^)]*)\)'
            m = re.search(pattern, text)
            if m:
                meta[field] = m.group(1).strip()

        # XMP metadata check
        if b'<x:xmpmeta' in file_bytes or b'<?xpacket' in file_bytes:
            meta['XMP_Metadata'] = 'Present'
            xmp_fields = ['dc:creator', 'dc:title', 'dc:description',
                          'xmp:CreatorTool', 'xmp:CreateDate', 'xmp:ModifyDate',
                          'pdf:Producer', 'pdf:Keywords']
            for xf in xmp_fields:
                tag = xf.split(':')[1]
                xm = re.search(rf'<{xf}>([^<]+)</{xf}>', text)
                if xm:
                    meta[f'XMP_{tag}'] = xm.group(1).strip()

        # PDF version
        ver_m = re.match(r'%PDF-(\d+\.\d+)', text[:20])
        if ver_m:
            meta['PDF_Version'] = ver_m.group(1)

        meta['File_Size'] = f'{len(file_bytes):,} bytes'
    except Exception as e:
        meta['_error'] = str(e)
    return meta


def extract_video_metadata(file_bytes: bytes, filename: str) -> dict:
    meta = {}
    ext = Path(filename).suffix.lower()
    meta['Format'] = ext.upper().lstrip('.')
    meta['File_Size'] = f'{len(file_bytes):,} bytes'

    try:
        if ext == '.mp4' or ext == '.mov':
            # Parse MP4/MOV boxes for metadata atoms
            import struct
            offset = 0
            data = file_bytes
            boxes_found = []
            while offset < min(len(data), 8192):
                if offset + 8 > len(data):
                    break
                size = struct.unpack('>I', data[offset:offset+4])[0]
                box_type = data[offset+4:offset+8].decode('latin-1', errors='replace')
                if size < 8:
                    break
                boxes_found.append(box_type)
                offset += size
                if len(boxes_found) > 20:
                    break
            meta['Container_Boxes'] = ', '.join(boxes_found[:10])

            # Look for common metadata strings
            import re
            text_region = data[:min(len(data), 65536)].decode('latin-1', errors='replace')
            for field in ['com.apple.quicktime.make', 'com.apple.quicktime.model',
                          'com.apple.quicktime.software', 'com.apple.quicktime.creationdate',
                          'com.apple.quicktime.location']:
                label = field.split('.')[-1].replace('quicktime.', '').title()
                idx = text_region.find(field)
                if idx >= 0:
                    snippet = text_region[idx+len(field):idx+len(field)+64]
                    snippet = re.sub(r'[^\x20-\x7E]', '', snippet)[:40].strip()
                    if snippet:
                        meta[label] = snippet

            if b'\xa9too' in data[:65536]:
                meta['Has_Encoder_Tag'] = 'Yes'
            if b'\xa9cpy' in data[:65536]:
                meta['Has_Copyright_Tag'] = 'Yes'

        meta['Note'] = 'Basic container metadata (ffprobe not available)'
    except Exception as e:
        meta['_error'] = str(e)
    return meta


def get_metadata(file_bytes: bytes, filename: str) -> dict:
    mime, _ = mimetypes.guess_type(filename)
    if mime and mime.startswith('image/'):
        return extract_image_metadata(file_bytes, filename)
    elif mime == 'application/pdf' or filename.lower().endswith('.pdf'):
        return extract_pdf_metadata(file_bytes)
    elif mime and mime.startswith('video/'):
        return extract_video_metadata(file_bytes, filename)
    else:
        return {'Info': 'Unsupported file type for deep metadata extraction',
                'File_Size': f'{len(file_bytes):,} bytes',
                'Extension': Path(filename).suffix.upper().lstrip('.')}


# ─── METADATA STRIPPING ────────────────────────────────────────────────────

def strip_image(file_bytes: bytes, filename: str) -> bytes:
    img = Image.open(io.BytesIO(file_bytes))
    ext = Path(filename).suffix.lower()

    # Create new image with only pixel data
    clean_img = Image.new(img.mode, img.size)
    clean_img.putdata(list(img.getdata()))

    buf = io.BytesIO()
    fmt = img.format or ('JPEG' if ext in ('.jpg', '.jpeg') else ext.lstrip('.').upper())
    if fmt == 'JPG':
        fmt = 'JPEG'
    save_kwargs = {}
    if fmt == 'JPEG':
        save_kwargs['quality'] = 95
        save_kwargs['subsampling'] = 0
    clean_img.save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def strip_pdf(file_bytes: bytes) -> bytes:
    import re
    text = file_bytes.decode('latin-1')

    # Remove Info dictionary entries
    for field in ['Title', 'Author', 'Subject', 'Keywords', 'Creator',
                  'Producer', 'CreationDate', 'ModDate', 'Trapped']:
        text = re.sub(rf'/{field}\s*\([^)]*\)', f'/{field} ()', text)
        text = re.sub(rf'/{field}\s*<[^>]*>', f'/{field} <>', text)

    # Remove XMP metadata packet
    text = re.sub(r'<\?xpacket[^?]*\?>.*?<\?xpacket[^?]*\?>', '', text, flags=re.DOTALL)
    text = re.sub(r'<x:xmpmeta[^>]*>.*?</x:xmpmeta>', '', text, flags=re.DOTALL)

    return text.encode('latin-1')


def strip_video(file_bytes: bytes, filename: str) -> bytes:
    # For video, we do a best-effort strip of known metadata atoms
    ext = Path(filename).suffix.lower()
    if ext not in ('.mp4', '.mov', '.m4v'):
        return file_bytes

    data = bytearray(file_bytes)
    # Null out common metadata string tags
    apple_tags = [b'com.apple.quicktime.make',
                  b'com.apple.quicktime.model',
                  b'com.apple.quicktime.software',
                  b'com.apple.quicktime.creationdate',
                  b'com.apple.quicktime.location',
                  b'\xa9too', b'\xa9cpy', b'\xa9nam', b'\xa9ART']
    for tag in apple_tags:
        idx = 0
        while True:
            idx = bytes(data).find(tag, idx)
            if idx == -1:
                break
            end = idx + len(tag) + 64
            for i in range(idx + len(tag), min(end, len(data))):
                if data[i] > 0x1F and data[i] < 0x7F:
                    data[i] = 0x20  # Replace with space
            idx += len(tag)
    return bytes(data)


def strip_metadata(file_bytes: bytes, filename: str) -> bytes:
    mime, _ = mimetypes.guess_type(filename)
    if mime and mime.startswith('image/'):
        return strip_image(file_bytes, filename)
    elif mime == 'application/pdf' or filename.lower().endswith('.pdf'):
        return strip_pdf(file_bytes)
    elif mime and mime.startswith('video/'):
        return strip_video(file_bytes, filename)
    return file_bytes


# ─── ROUTES ────────────────────────────────────────────────────────────────

STORED = {}  # In-memory store: token -> {original_bytes, filename, metadata}

@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE)

@app.route('/api/upload', methods=['POST'])
def upload():
    f = request.files.get('file')
    if not f:
        return jsonify({'error': 'No file provided'}), 400
    filename = f.filename
    data = f.read()
    meta = get_metadata(data, filename)
    token = os.urandom(12).hex()
    STORED[token] = {'bytes': data, 'filename': filename, 'meta': meta}
    return jsonify({'token': token, 'filename': filename, 'metadata': meta,
                    'size': len(data)})

@app.route('/api/clean/<token>', methods=['POST'])
def clean(token):
    entry = STORED.get(token)
    if not entry:
        return jsonify({'error': 'File not found'}), 404
    try:
        clean_bytes = strip_metadata(entry['bytes'], entry['filename'])
        clean_meta = get_metadata(clean_bytes, entry['filename'])
        STORED[token]['clean_bytes'] = clean_bytes
        STORED[token]['clean_meta'] = clean_meta
        return jsonify({'ok': True, 'before': entry['meta'], 'after': clean_meta,
                        'size_before': len(entry['bytes']),
                        'size_after': len(clean_bytes)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/download/<token>')
def download(token):
    entry = STORED.get(token)
    if not entry or 'clean_bytes' not in entry:
        return jsonify({'error': 'No cleaned file ready'}), 404
    stem = Path(entry['filename']).stem
    ext = Path(entry['filename']).suffix
    clean_name = f"{stem}_clean{ext}"
    return send_file(
        io.BytesIO(entry['clean_bytes']),
        as_attachment=True,
        download_name=clean_name,
        mimetype=mimetypes.guess_type(entry['filename'])[0] or 'application/octet-stream'
    )

# ─── HTML TEMPLATE ─────────────────────────────────────────────────────────

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>CleanMeta — Metadata Remover</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Syne:wght@400;600;700;800&family=JetBrains+Mono:wght@300;400;500&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #080b10;
    --surface: #0e1219;
    --surface2: #141923;
    --border: #1e2a3a;
    --accent: #00e5ff;
    --accent2: #ff3b6b;
    --accent3: #7c3aed;
    --text: #e2eaf4;
    --text-dim: #6b7e96;
    --text-muted: #3a4a5c;
    --green: #00ff88;
    --yellow: #ffc044;
    --red: #ff3b6b;
    --font-display: 'Syne', sans-serif;
    --font-mono: 'JetBrains Mono', monospace;
    --radius: 12px;
    --glow: 0 0 30px rgba(0,229,255,0.12);
  }

  * { margin: 0; padding: 0; box-sizing: border-box; }

  body {
    background: var(--bg);
    color: var(--text);
    font-family: var(--font-display);
    min-height: 100vh;
    overflow-x: hidden;
  }

  /* Background grid */
  body::before {
    content: '';
    position: fixed;
    inset: 0;
    background-image:
      linear-gradient(rgba(0,229,255,0.03) 1px, transparent 1px),
      linear-gradient(90deg, rgba(0,229,255,0.03) 1px, transparent 1px);
    background-size: 48px 48px;
    pointer-events: none;
    z-index: 0;
  }

  /* Ambient light blobs */
  .ambient {
    position: fixed;
    border-radius: 50%;
    filter: blur(120px);
    pointer-events: none;
    z-index: 0;
    opacity: 0.18;
  }
  .ambient-1 { width: 600px; height: 600px; background: var(--accent3); top: -200px; left: -200px; }
  .ambient-2 { width: 500px; height: 500px; background: var(--accent); bottom: -200px; right: -100px; }

  /* Layout */
  .wrapper { position: relative; z-index: 1; max-width: 1100px; margin: 0 auto; padding: 0 24px; }

  /* Header */
  header {
    padding: 32px 0 28px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .logo {
    display: flex;
    align-items: center;
    gap: 14px;
  }
  .logo-icon {
    width: 42px; height: 42px;
    background: linear-gradient(135deg, var(--accent), var(--accent3));
    border-radius: 10px;
    display: flex; align-items: center; justify-content: center;
    font-size: 20px;
  }
  .logo-text { font-size: 22px; font-weight: 800; letter-spacing: -0.5px; }
  .logo-text span { color: var(--accent); }
  .badge {
    font-family: var(--font-mono);
    font-size: 10px;
    background: rgba(0,229,255,0.1);
    border: 1px solid rgba(0,229,255,0.2);
    color: var(--accent);
    padding: 4px 10px;
    border-radius: 20px;
    letter-spacing: 1px;
    text-transform: uppercase;
  }

  /* Main content */
  main { padding: 48px 0 80px; }

  /* Hero */
  .hero { margin-bottom: 48px; }
  .hero h1 {
    font-size: clamp(32px, 5vw, 52px);
    font-weight: 800;
    line-height: 1.1;
    letter-spacing: -1.5px;
    margin-bottom: 14px;
  }
  .hero h1 .highlight {
    background: linear-gradient(90deg, var(--accent), #6ee7f7);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    background-clip: text;
  }
  .hero p {
    color: var(--text-dim);
    font-size: 16px;
    font-family: var(--font-mono);
    font-weight: 300;
    letter-spacing: 0.2px;
  }

  /* Upload zone */
  .upload-zone {
    border: 2px dashed var(--border);
    border-radius: var(--radius);
    padding: 64px 32px;
    text-align: center;
    cursor: pointer;
    transition: all 0.3s ease;
    background: var(--surface);
    position: relative;
    overflow: hidden;
  }
  .upload-zone::before {
    content: '';
    position: absolute;
    inset: 0;
    background: radial-gradient(ellipse at center, rgba(0,229,255,0.04), transparent 70%);
    opacity: 0;
    transition: opacity 0.3s;
  }
  .upload-zone:hover, .upload-zone.drag-over {
    border-color: var(--accent);
    box-shadow: var(--glow);
  }
  .upload-zone:hover::before, .upload-zone.drag-over::before { opacity: 1; }
  .upload-zone.drag-over { border-style: solid; }

  .upload-icon {
    width: 64px; height: 64px;
    background: linear-gradient(135deg, rgba(0,229,255,0.15), rgba(124,58,237,0.15));
    border: 1px solid rgba(0,229,255,0.2);
    border-radius: 16px;
    display: flex; align-items: center; justify-content: center;
    font-size: 28px;
    margin: 0 auto 20px;
  }
  .upload-zone h3 {
    font-size: 18px;
    font-weight: 700;
    margin-bottom: 8px;
  }
  .upload-zone p {
    color: var(--text-dim);
    font-size: 13px;
    font-family: var(--font-mono);
    margin-bottom: 20px;
  }
  .upload-zone .formats {
    display: flex;
    gap: 8px;
    justify-content: center;
    flex-wrap: wrap;
  }
  .format-tag {
    font-family: var(--font-mono);
    font-size: 10px;
    padding: 4px 10px;
    border-radius: 20px;
    border: 1px solid var(--border);
    color: var(--text-dim);
    letter-spacing: 0.5px;
  }

  #fileInput { display: none; }

  /* Btn */
  .btn {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 11px 22px;
    border-radius: 8px;
    font-family: var(--font-display);
    font-weight: 600;
    font-size: 13px;
    cursor: pointer;
    border: none;
    transition: all 0.2s;
    letter-spacing: 0.3px;
    text-decoration: none;
  }
  .btn-primary {
    background: linear-gradient(135deg, var(--accent), #0ab8d9);
    color: #000;
  }
  .btn-primary:hover { filter: brightness(1.1); transform: translateY(-1px); }
  .btn-danger {
    background: linear-gradient(135deg, var(--red), #d4004e);
    color: #fff;
  }
  .btn-danger:hover { filter: brightness(1.1); transform: translateY(-1px); }
  .btn-ghost {
    background: transparent;
    color: var(--text-dim);
    border: 1px solid var(--border);
  }
  .btn-ghost:hover { border-color: var(--accent); color: var(--accent); }
  .btn:disabled { opacity: 0.4; cursor: not-allowed; transform: none !important; }

  /* Progress */
  .progress-bar {
    height: 3px;
    background: var(--border);
    border-radius: 2px;
    overflow: hidden;
    margin-top: 20px;
    display: none;
  }
  .progress-bar.active { display: block; }
  .progress-fill {
    height: 100%;
    background: linear-gradient(90deg, var(--accent3), var(--accent));
    border-radius: 2px;
    transition: width 0.3s ease;
    width: 0%;
  }
  .progress-fill.indeterminate {
    width: 40%;
    animation: slide 1.2s ease-in-out infinite;
  }
  @keyframes slide {
    0% { transform: translateX(-100%); }
    100% { transform: translateX(350%); }
  }

  /* Results section */
  .results { margin-top: 40px; animation: fadeUp 0.4s ease; }
  @keyframes fadeUp {
    from { opacity: 0; transform: translateY(20px); }
    to { opacity: 1; transform: translateY(0); }
  }

  /* File info card */
  .file-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 20px 24px;
    display: flex;
    align-items: center;
    gap: 16px;
    margin-bottom: 28px;
  }
  .file-icon {
    width: 48px; height: 48px;
    border-radius: 10px;
    display: flex; align-items: center; justify-content: center;
    font-size: 22px;
    flex-shrink: 0;
  }
  .file-icon.img { background: rgba(0,229,255,0.12); }
  .file-icon.pdf { background: rgba(255,59,107,0.12); }
  .file-icon.vid { background: rgba(124,58,237,0.12); }
  .file-info h4 { font-size: 15px; font-weight: 700; margin-bottom: 3px; }
  .file-info p { font-family: var(--font-mono); font-size: 12px; color: var(--text-dim); }
  .file-actions { margin-left: auto; display: flex; gap: 10px; }

  /* Comparison grid */
  .comparison {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 20px;
  }
  @media (max-width: 720px) { .comparison { grid-template-columns: 1fr; } }

  .meta-panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    overflow: hidden;
  }
  .meta-panel-header {
    padding: 14px 20px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .meta-panel-header h3 {
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 0.5px;
    text-transform: uppercase;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; }
  .dot-red { background: var(--red); box-shadow: 0 0 8px var(--red); }
  .dot-green { background: var(--green); box-shadow: 0 0 8px var(--green); }
  .count-badge {
    font-family: var(--font-mono);
    font-size: 11px;
    padding: 3px 9px;
    border-radius: 12px;
    font-weight: 500;
  }
  .count-badge.red { background: rgba(255,59,107,0.15); color: var(--red); }
  .count-badge.green { background: rgba(0,255,136,0.12); color: var(--green); }

  .meta-list {
    padding: 8px 0;
    max-height: 380px;
    overflow-y: auto;
  }
  .meta-list::-webkit-scrollbar { width: 4px; }
  .meta-list::-webkit-scrollbar-track { background: transparent; }
  .meta-list::-webkit-scrollbar-thumb { background: var(--border); border-radius: 2px; }

  .meta-item {
    display: flex;
    padding: 9px 20px;
    gap: 12px;
    transition: background 0.15s;
    border-bottom: 1px solid rgba(255,255,255,0.03);
  }
  .meta-item:hover { background: rgba(255,255,255,0.03); }
  .meta-key {
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--accent);
    min-width: 130px;
    flex-shrink: 0;
    font-weight: 500;
    word-break: break-all;
  }
  .meta-val {
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--text-dim);
    word-break: break-all;
    line-height: 1.5;
  }
  .meta-val.sensitive { color: var(--red); }
  .sensitive-label {
    display: inline-block;
    background: rgba(255,59,107,0.12);
    color: var(--red);
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 0.5px;
    vertical-align: middle;
    margin-left: 6px;
    text-transform: uppercase;
  }
  .meta-empty {
    padding: 32px 20px;
    text-align: center;
    color: var(--text-muted);
    font-family: var(--font-mono);
    font-size: 12px;
  }

  /* Stats bar */
  .stats-bar {
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 18px 24px;
    display: flex;
    gap: 32px;
    margin-bottom: 20px;
    flex-wrap: wrap;
  }
  .stat { }
  .stat-label {
    font-family: var(--font-mono);
    font-size: 10px;
    color: var(--text-muted);
    text-transform: uppercase;
    letter-spacing: 1px;
    margin-bottom: 4px;
  }
  .stat-value {
    font-size: 20px;
    font-weight: 800;
    letter-spacing: -0.5px;
  }
  .stat-value.accent { color: var(--accent); }
  .stat-value.red { color: var(--red); }
  .stat-value.green { color: var(--green); }

  /* Toast */
  .toast {
    position: fixed;
    bottom: 28px;
    right: 28px;
    z-index: 9999;
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 20px;
    font-size: 13px;
    font-family: var(--font-mono);
    display: flex;
    align-items: center;
    gap: 10px;
    box-shadow: 0 8px 32px rgba(0,0,0,0.4);
    transform: translateY(80px);
    opacity: 0;
    transition: all 0.3s cubic-bezier(.34,1.56,.64,1);
    pointer-events: none;
  }
  .toast.show { transform: translateY(0); opacity: 1; }
  .toast.success { border-color: rgba(0,255,136,0.3); }
  .toast.error { border-color: rgba(255,59,107,0.3); }

  /* Loading spinner */
  .spinner {
    width: 16px; height: 16px;
    border: 2px solid rgba(0,229,255,0.2);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.7s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* Step indicator */
  .steps {
    display: flex;
    gap: 0;
    margin-bottom: 36px;
    position: relative;
  }
  .steps::before {
    content: '';
    position: absolute;
    top: 15px;
    left: 15px;
    right: 15px;
    height: 1px;
    background: var(--border);
  }
  .step {
    flex: 1;
    text-align: center;
    position: relative;
  }
  .step-dot {
    width: 30px; height: 30px;
    border-radius: 50%;
    background: var(--surface2);
    border: 2px solid var(--border);
    display: flex; align-items: center; justify-content: center;
    margin: 0 auto 8px;
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 600;
    position: relative;
    z-index: 1;
    transition: all 0.3s;
  }
  .step.active .step-dot {
    background: var(--accent);
    border-color: var(--accent);
    color: #000;
    box-shadow: 0 0 20px rgba(0,229,255,0.4);
  }
  .step.done .step-dot {
    background: var(--green);
    border-color: var(--green);
    color: #000;
  }
  .step-label {
    font-size: 10px;
    color: var(--text-muted);
    font-family: var(--font-mono);
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }
  .step.active .step-label { color: var(--accent); }
  .step.done .step-label { color: var(--green); }

  /* Sensitive fields highlighting */
  .sensitive-fields-warning {
    background: rgba(255,59,107,0.08);
    border: 1px solid rgba(255,59,107,0.25);
    border-radius: 8px;
    padding: 12px 16px;
    margin-bottom: 20px;
    font-family: var(--font-mono);
    font-size: 12px;
    color: var(--red);
    display: flex;
    align-items: center;
    gap: 10px;
  }

  .divider-label {
    display: flex;
    align-items: center;
    gap: 12px;
    margin: 32px 0 20px;
    color: var(--text-muted);
    font-family: var(--font-mono);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 1px;
  }
  .divider-label::before, .divider-label::after {
    content: '';
    flex: 1;
    height: 1px;
    background: var(--border);
  }
</style>
</head>
<body>
<div class="ambient ambient-1"></div>
<div class="ambient ambient-2"></div>

<div class="wrapper">
  <header>
    <div class="logo">
      <div class="logo-icon">🔍</div>
      <div class="logo-text">Clean<span>Meta</span></div>
    </div>
    <span class="badge">MVP v1.0</span>
  </header>

  <main>
    <div class="hero">
      <h1>Supprimez les<br><span class="highlight">métadonnées cachées</span></h1>
      <p> Photos · Vidéos · PDF - Nettoyage instantané et sécurisé</p>
    </div>

    <!-- Steps -->
    <div class="steps">
      <div class="step active" id="step1">
        <div class="step-dot">01</div>
        <div class="step-label">Upload</div>
      </div>
      <div class="step" id="step2">
        <div class="step-dot">02</div>
        <div class="step-label">Analyser</div>
      </div>
      <div class="step" id="step3">
        <div class="step-dot">03</div>
        <div class="step-label">Nettoyer</div>
      </div>
      <div class="step" id="step4">
        <div class="step-dot">04</div>
        <div class="step-label">Télécharger</div>
      </div>
    </div>

    <!-- Upload Zone -->
    <div class="upload-zone" id="uploadZone">
      <div class="upload-icon">📁</div>
      <h3>Déposez votre fichier ici</h3>
      <p>ou cliquez pour sélectionner</p>
      <div class="formats">
        <span class="format-tag">JPG</span>
        <span class="format-tag">PNG</span>
        <span class="format-tag">HEIC</span>
        <span class="format-tag">TIFF</span>
        <span class="format-tag">PDF</span>
        <span class="format-tag">MP4</span>
        <span class="format-tag">MOV</span>
        <span class="format-tag">GIF</span>
      </div>
    </div>
    <input type="file" id="fileInput" accept="image/*,.pdf,video/*">

    <!-- Progress -->
    <div class="progress-bar" id="progressBar">
      <div class="progress-fill indeterminate" id="progressFill"></div>
    </div>

    <!-- Results -->
    <div class="results" id="results" style="display:none">

      <!-- File Card -->
      <div class="file-card" id="fileCard"></div>

      <!-- Stats Bar -->
      <div class="stats-bar" id="statsBar" style="display:none">
        <div class="stat">
          <div class="stat-label">Champs trouvés</div>
          <div class="stat-value red" id="statTotal">—</div>
        </div>
        <div class="stat">
          <div class="stat-label">Données sensibles</div>
          <div class="stat-value accent" id="statSensitive">—</div>
        </div>
        <div class="stat">
          <div class="stat-label">Après nettoyage</div>
          <div class="stat-value green" id="statAfter">—</div>
        </div>
        <div class="stat">
          <div class="stat-label">Réduction taille</div>
          <div class="stat-value green" id="statSize">—</div>
        </div>
      </div>

      <!-- Sensitive warning -->
      <div id="sensitiveWarning" style="display:none" class="sensitive-fields-warning">
        ⚠️ <span id="sensitiveText"></span>
      </div>

      <div class="divider-label">Comparaison Avant / Après</div>

      <!-- Comparison Panels -->
      <div class="comparison">
        <div class="meta-panel">
          <div class="meta-panel-header">
            <h3><span class="dot dot-red"></span> Avant</h3>
            <span class="count-badge red" id="countBefore">0 champs</span>
          </div>
          <div class="meta-list" id="metaBefore"></div>
        </div>
        <div class="meta-panel">
          <div class="meta-panel-header">
            <h3><span class="dot dot-green"></span> Après</h3>
            <span class="count-badge green" id="countAfter">0 champs</span>
          </div>
          <div class="meta-list" id="metaAfter"></div>
        </div>
      </div>

    </div>
  </main>
</div>

<!-- Toast -->
<div class="toast" id="toast">
  <span id="toastIcon"></span>
  <span id="toastMsg"></span>
</div>

<script>
const SENSITIVE_KEYS = [
  'gps', 'location', 'latitude', 'longitude', 'author', 'creator',
  'software', 'make', 'model', 'serial', 'copyright', 'email',
  'owner', 'phone', 'address', 'comment', 'description', 'subject',
  'keywords', 'producer', 'creationdate', 'moddate', 'computer',
  'username', 'hostname'
];

let currentToken = null;

function isSensitive(key) {
  const k = key.toLowerCase();
  return SENSITIVE_KEYS.some(s => k.includes(s));
}

function sensitiveCount(meta) {
  return Object.keys(meta).filter(k => isSensitive(k) && !k.startsWith('_')).length;
}

function renderMeta(meta, containerId) {
  const el = document.getElementById(containerId);
  const entries = Object.entries(meta).filter(([k]) => !k.startsWith('_'));
  if (entries.length === 0) {
    el.innerHTML = '<div class="meta-empty">✓ Aucune métadonnée détectée</div>';
    return 0;
  }
  el.innerHTML = entries.map(([k, v]) => {
    const sens = isSensitive(k);
    return `<div class="meta-item">
      <span class="meta-key">${escHtml(k)}</span>
      <span class="meta-val ${sens ? 'sensitive' : ''}">${escHtml(String(v).substring(0, 120))}${sens ? '<span class="sensitive-label">sensible</span>' : ''}</span>
    </div>`;
  }).join('');
  return entries.length;
}

function escHtml(str) {
  return str.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function showToast(msg, type = 'info') {
  const icons = { success: '✅', error: '❌', info: 'ℹ️', warn: '⚠️' };
  const t = document.getElementById('toast');
  document.getElementById('toastIcon').textContent = icons[type] || icons.info;
  document.getElementById('toastMsg').textContent = msg;
  t.className = `toast show ${type}`;
  setTimeout(() => t.className = 'toast', 3200);
}

function setStep(n) {
  ['step1','step2','step3','step4'].forEach((id, i) => {
    const el = document.getElementById(id);
    el.className = 'step ' + (i + 1 < n ? 'done' : i + 1 === n ? 'active' : '');
  });
}

function fileIcon(name) {
  const ext = name.split('.').pop().toLowerCase();
  if (['jpg','jpeg','png','gif','webp','heic','tiff','bmp'].includes(ext)) return { icon: '🖼️', cls: 'img' };
  if (ext === 'pdf') return { icon: '📄', cls: 'pdf' };
  if (['mp4','mov','avi','mkv','m4v','webm'].includes(ext)) return { icon: '🎬', cls: 'vid' };
  return { icon: '📁', cls: 'img' };
}

function formatBytes(b) {
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b/1024).toFixed(1) + ' KB';
  return (b/1048576).toFixed(2) + ' MB';
}

// Upload
async function uploadFile(file) {
  setStep(2);
  document.getElementById('progressBar').className = 'progress-bar active';
  document.getElementById('results').style.display = 'none';

  const fd = new FormData();
  fd.append('file', file);
  try {
    const res = await fetch('/api/upload', { method: 'POST', body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error);
    currentToken = data.token;

    const { icon, cls } = fileIcon(data.filename);
    const sensCount = sensitiveCount(data.metadata);
    document.getElementById('fileCard').innerHTML = `
      <div class="file-icon ${cls}">${icon}</div>
      <div class="file-info">
        <h4>${escHtml(data.filename)}</h4>
        <p>${formatBytes(data.size)} · ${Object.keys(data.metadata).filter(k=>!k.startsWith('_')).length} champs de métadonnées${sensCount ? ` · <span style="color:var(--red)">${sensCount} sensibles</span>` : ''}</p>
      </div>
      <div class="file-actions">
        <button class="btn btn-ghost" onclick="resetApp()">✕ Nouveau</button>
        <button class="btn btn-danger" id="btnClean" onclick="cleanFile()">🗑 Supprimer les métadonnées</button>
      </div>`;

    document.getElementById('results').style.display = 'block';
    document.getElementById('progressBar').className = 'progress-bar';

    const count = renderMeta(data.metadata, 'metaBefore');
    document.getElementById('countBefore').textContent = count + ' champs';
    document.getElementById('metaAfter').innerHTML = '<div class="meta-empty">En attente du nettoyage…</div>';
    document.getElementById('countAfter').textContent = '0 champs';
    document.getElementById('statsBar').style.display = 'none';
    document.getElementById('sensitiveWarning').style.display = 'none';

    if (sensCount > 0) {
      document.getElementById('sensitiveWarning').style.display = 'flex';
      document.getElementById('sensitiveText').textContent =
        `${sensCount} champ(s) sensible(s) détecté(s) : données GPS, logiciels, auteur, appareil…`;
    }

    setStep(3);
    showToast(`Fichier analysé — ${count} métadonnées trouvées`, 'warn');
  } catch(e) {
    document.getElementById('progressBar').className = 'progress-bar';
    setStep(1);
    showToast('Erreur : ' + e.message, 'error');
  }
}

async function cleanFile() {
  if (!currentToken) return;
  const btn = document.getElementById('btnClean');
  btn.disabled = true;
  btn.innerHTML = '<div class="spinner"></div> Nettoyage…';
  document.getElementById('progressBar').className = 'progress-bar active';

  try {
    const res = await fetch(`/api/clean/${currentToken}`, { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error);

    document.getElementById('progressBar').className = 'progress-bar';

    const afterCount = renderMeta(data.after, 'metaAfter');
    const beforeCount = Object.keys(data.before).filter(k=>!k.startsWith('_')).length;
    const sensCount = sensitiveCount(data.before);
    const reduction = data.size_before > 0
      ? Math.round((1 - data.size_after / data.size_before) * 100)
      : 0;

    document.getElementById('countAfter').textContent = afterCount + ' champs';
    document.getElementById('statTotal').textContent = beforeCount;
    document.getElementById('statSensitive').textContent = sensCount;
    document.getElementById('statAfter').textContent = afterCount;
    document.getElementById('statSize').textContent = (reduction >= 0 ? '-' : '+') + Math.abs(reduction) + '%';
    document.getElementById('statsBar').style.display = 'flex';
    document.getElementById('sensitiveWarning').style.display = 'none';

    // Update file card with download button
    const fc = document.getElementById('fileCard');
    const actions = fc.querySelector('.file-actions');
    actions.innerHTML = `
      <button class="btn btn-ghost" onclick="resetApp()">✕ Nouveau</button>
      <a class="btn btn-primary" href="/api/download/${currentToken}" download>⬇ Télécharger version nettoyée</a>`;

    setStep(4);
    showToast(`Nettoyage terminé — ${beforeCount - afterCount} champs supprimés !`, 'success');
  } catch(e) {
    btn.disabled = false;
    btn.innerHTML = '🗑 Supprimer les métadonnées';
    document.getElementById('progressBar').className = 'progress-bar';
    showToast('Erreur : ' + e.message, 'error');
  }
}

function resetApp() {
  currentToken = null;
  document.getElementById('results').style.display = 'none';
  document.getElementById('fileInput').value = '';
  setStep(1);
}

// Events
document.getElementById('uploadZone').addEventListener('click', () =>
  document.getElementById('fileInput').click());

document.getElementById('fileInput').addEventListener('change', e => {
  if (e.target.files[0]) uploadFile(e.target.files[0]);
});

const zone = document.getElementById('uploadZone');
zone.addEventListener('dragover', e => { e.preventDefault(); zone.classList.add('drag-over'); });
zone.addEventListener('dragleave', () => zone.classList.remove('drag-over'));
zone.addEventListener('drop', e => {
  e.preventDefault();
  zone.classList.remove('drag-over');
  if (e.dataTransfer.files[0]) uploadFile(e.dataTransfer.files[0]);
});
</script>
</body>
</html>
"""

if __name__ == '__main__':
    app.run(debug=True, port=5000)
