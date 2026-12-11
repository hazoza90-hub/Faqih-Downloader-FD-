import os
import sys
import json
import time
import urllib.request
import urllib.error
import subprocess

_src_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if os.path.isdir(_src_dir) and _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

try:
    from faqih_downloader.config import APP_VERSION
    from faqih_downloader.services.core_patch_updater import build_core_patch_zip
except Exception:
    APP_VERSION = "2.1.0"
    build_core_patch_zip = None

REPO_OWNER = "hazoza90-hub"
REPO_NAME = "Faqih-Downloader-FD-"
TAG = f"v{APP_VERSION}"
RELEASE_NAME = f"Faqih Downloader (FD) / فقيه التنزيلات (FD) {TAG}"

RELEASE_BODY = rf"""# Faqih Downloader (FD) / فقيه التنزيلات (FD) {TAG}
## الإصدار الجديد {TAG} — محرك تحميل مرن واستيراد قوائم الدُفعات الضخمة

---

### 🌟 English Highlights
Faqih Downloader (FD) {TAG} delivers major engine resilience upgrades and massive batch queue orchestration alongside its full-featured social media downloader, Acrylic frameless high-DPI UI, bilingual localization, and streamlined Windows installer.

#### 🚀 What's New in {TAG}
- **Per-Host HTTP 429/503 AIMD Cooldown & `Retry-After` (`HostThrottleRegistry`)**: Shared thread-safe host throttling that parses both numeric seconds and RFC 7231 HTTP-date `Retry-After` headers, coalesces concurrent 429 waves, applies multiplicative connection step-down with safe gradual ramp-up, and tracks dynamic redirect hosts — ideal for `archive.org` and rate-limited CDNs.
- **Long Network Outage Recovery & `.sd_parts` Preservation**: Automatically distinguishes local internet outages from single dead target servers via lightweight reachability probing; enters `"Waiting for network..."` (zeroing UI speed/ETA) across extended outages without consuming retry budget, preserves `.sd_parts` cleanly on pause and graceful shutdown, and fails fast immediately on permanent HTTP 404/410 responses.
- **HTML / Cloudflare Response Guard**: Inspects response `Content-Type` and leading payload bytes across both `prober.py` and `chunk_worker.py` (keep-alive and `urllib` transport paths) to reject Cloudflare challenges and HTML error/verification pages masquerading as media or archive files — writing zero corrupted bytes to disk while still permitting explicit `.html`/`.htm`/`.txt` downloads.
- **Massive Batch Manifest Import (JSON / CSV / TXT) & Virtualized Persistent Queue**: Import 3,000–50,000+ links with strict Windows filename/path sanitization, traversal blocking, exact subfolder preservation, deterministic `(2)` / `(3)` collision-free deduplication, SQLite WAL persistent checkpointing with crash recovery, and a paginated/virtualized Batch Queue UI panel with live progress sync and pause/resume/retry controls.

#### Core Features & Packages
- **Multi-Platform Social Media Downloader**: Download high-definition videos and audio from **YouTube, TikTok, Instagram, Facebook, X (formerly Twitter), and Reddit**.
- **Bilingual Localization & Language Switcher (`🌐 العربية / English`)**: Instant dynamic Arabic/English toggle on the title bar with persistent preference.
- **High-Performance Multi-Segment Engine**: Parallel chunked downloads with dynamic midpoint splitting, token-bucket rate limiting, and auto-reassembly.
- **Chrome & Edge Browser Integration & Auto-Updater**: Seamless browser extension integration, background `yt-dlp` updates, and one-click OTA Core Patch updates.
- **Distribution Packages**:
  - `FaqihDownloader-Setup.exe`: Full Windows installer with zero-elevation installation, bundled FFmpeg, Desktop & Start Menu shortcuts, auto-startup, and clean uninstaller.
  - `FaqihDownloader-CorePatch.zip`: Lightweight OTA core hot-patch update archive.

---

### 🌟 أبرز مميزات الإصدار {TAG} باللغة العربية
يُقدّم إصدار **فقيه التنزيلات (FD) {TAG}** ترقية هندسية كبرى في مرونة محرك التحميل وإدارة قوائم التنزيل الضخمة إلى جانب واجهته العصرية والتعريب الكامل:

#### 🚀 الجديد في الإصدار {TAG}
- **تهدئة ذكية وتقليص تكيّفي للاتصالات لكل مضيف (HTTP 429/503 AIMD + `Retry-After`)**: نظام مشترك يقرأ ترويسة `Retry-After` (بالثواني أو بصيغة التاريخ القياسية)، ويُوحّد موجات الاستجابة المتزامنة (429/503) لتقليص الاتصالات تلقائياً ثم رفعها تدريجياً بأمان، مع تتبع مضيف التحويلات الديناميكية — مثالي لمواقع مثل `archive.org`.
- **الصمود أمام انقطاع الإنترنت الطويل وحفظ `.sd_parts`**: التمييز الذكي بين انقطاع الإنترنت الكلي وتعطّل خادم واحد فقط؛ يوقف المحرك الجلسة بأمان مع عبارة `"Waiting for network..."` دون استهلاك محاولات إعادة المحاولة، ويحفظ ملفات الأجزاء `.sd_parts` عند الإغلاق المنظّم، مع إنهاء فوري لأخطاء `404`/`410` الدائمة.
- **درع الحماية ضد صفحات Cloudflare و HTML المزيفة**: فحص نوع المحتوى وبداية البيانات المستلمة لمنع حفظ صفحات التحقق أو أخطاء HTML كملفات وسائط أو أرشيف تالفة (مع السماح بتنزيل صفحات `.html`/`.htm`/`.txt` المطلوبة صراحةً).
- **استيراد قوائم الدُفعات الضخمة (JSON / CSV / TXT) وصف انتظار دائم افتراضي**: استيراد آلاف الروابط (3,000 إلى +50,000 رابط) مع تعقيم صارم لمسارات ويندوز ومنع اختراق المسارات، والحفاظ على المجلدات الفرعية، ومنع تضارب الأسماء بترقيم حتمي `(2)` و `(3)`، وحفظ الحالة عبر SQLite WAL، وواجهة عرض مُصفّحة خفيفة مع تحديث لحظي للتقدم.

#### حزم التوزيع
- `FaqihDownloader-Setup.exe`: برنامج تثبيت سريع وسلس لا يتطلب صلاحيات مسؤول ويندوز مع برمجية FFmpeg المدمجة، والاختصارات، وبدء التشغيل التلقائي، وإلغاء التثبيت النظيف.
- `FaqihDownloader-CorePatch.zip`: حزمة التحديث الفوري الخفيفة لتحديث البرنامج مباشرة وبسرعة فائقة.
"""


def log(msg):
    print(msg, flush=True)


def get_git_credentials():
    p = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        check=True
    )
    token = None
    username = None
    for line in p.stdout.splitlines():
        if line.startswith("username="):
            username = line.split("=", 1)[1].strip()
        elif line.startswith("password="):
            token = line.split("=", 1)[1].strip()
    if not token:
        raise RuntimeError("Could not retrieve GitHub PAT/token from git credential fill")
    return username, token


def api_request(url, token, data=None, method="GET", headers=None):
    req_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "SmartDownload-ReleaseTool"
    }
    if headers:
        req_headers.update(headers)

    body = None
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        elif isinstance(data, bytes):
            body = data

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            content = resp.read()
            if resp.headers.get_content_type() == "application/json":
                return resp.status, json.loads(content.decode("utf-8"))
            return resp.status, content
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            return e.code, err_json
        except Exception:
            return e.code, err_body


def upload_asset_with_curl(upload_url, token, file_path, max_retries=3):
    """Uses curl.exe for high-reliability binary streaming upload."""
    cmd = [
        "curl.exe",
        "--http1.1",
        "-L",
        "-X", "POST",
        "-H", f"Authorization: Bearer {token}",
        "-H", "Accept: application/vnd.github+json",
        "-H", "Content-Type: application/octet-stream",
        "--data-binary", f"@{file_path}",
        "--retry", "3",
        "--retry-delay", "5",
        upload_url
    ]
    for attempt in range(1, max_retries + 1):
        log(f"[*] Running curl.exe to stream '{os.path.basename(file_path)}' (attempt {attempt}/{max_retries})...")
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout)
                if isinstance(data, dict):
                    if "errors" in data or ("message" in data and "id" not in data):
                        if attempt < max_retries:
                            log(f"[-] GitHub API error on attempt {attempt}: {data}. Retrying in 5s...")
                            time.sleep(5)
                            continue
                        raise RuntimeError(f"GitHub API error during upload of '{os.path.basename(file_path)}': {data}")
                return data
            except json.JSONDecodeError:
                return {"raw_output": res.stdout}
        else:
            log(f"[-] curl.exe exited with code {res.returncode}: {res.stderr.strip() or res.stdout.strip()}")
            if attempt < max_retries:
                log("[*] Waiting 5s before retrying upload...")
                time.sleep(5)
            else:
                raise RuntimeError(f"curl.exe failed with code {res.returncode} after {max_retries} attempts: {res.stderr}")


def main():
    global TAG, RELEASE_NAME
    for idx, arg in enumerate(sys.argv):
        if arg == "--tag" and idx + 1 < len(sys.argv):
            TAG = sys.argv[idx + 1]
            RELEASE_NAME = f"Faqih Downloader (FD) / فقيه التنزيلات (FD) {TAG}"

    username, token = get_git_credentials()
    log(f"[+] Retrieved git credentials for user: {username}")

    base_api = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}"

    # 1. Inspect release
    log(f"[*] Checking release {TAG}...")
    status, res = api_request(f"{base_api}/releases/tags/{TAG}", token)
    release_data = None
    if status == 200:
        log(f"[+] Release {TAG} exists (id: {res['id']}). Updating metadata...")
        release_data = res
        # Update name and body to ensure latest formatting
        update_payload = {
            "name": RELEASE_NAME,
            "body": RELEASE_BODY
        }
        api_request(f"{base_api}/releases/{res['id']}", token, data=update_payload, method="PATCH")
    elif status == 404:
        log(f"[*] Release {TAG} not found. Creating new release...")
        payload = {
            "tag_name": TAG,
            "target_commitish": "main",
            "name": RELEASE_NAME,
            "body": RELEASE_BODY,
            "draft": False,
            "prerelease": False
        }
        create_status, create_res = api_request(f"{base_api}/releases", token, data=payload, method="POST")
        if create_status in (200, 201):
            log(f"[+] Successfully created release {TAG} (id: {create_res['id']})!")
            release_data = create_res
        else:
            raise RuntimeError(f"Failed to create release: HTTP {create_status}: {create_res}")
    else:
        raise RuntimeError(f"Failed to inspect release: HTTP {status}: {res}")

    release_id = release_data["id"]
    upload_url_template = release_data["upload_url"]
    upload_base = upload_url_template.split("{")[0]
    log(f"[+] Upload URL base: {upload_base}")

    # Re-fetch latest release data to get current assets
    _, fresh_release = api_request(f"{base_api}/releases/{release_id}", token)
    existing_assets = {a["name"]: a for a in fresh_release.get("assets", [])}
    log(f"[*] Existing assets on release: {list(existing_assets.keys())}")

    # Aggressively delete legacy/stale assets (SmartDownload*, TurboDownloader*)
    for asset in list(fresh_release.get("assets", [])):
        a_name = asset.get("name", "")
        should_delete = False
        if a_name.startswith("SmartDownload") or a_name.startswith("TurboDownloader"):
            should_delete = True
        elif a_name == "FaqihDownloader.exe" and "--include-standalone" not in sys.argv:
            should_delete = True

        if should_delete:
            log(f"[*] Deleting legacy/stale '{a_name}' asset (id: {asset['id']}) from release...")
            del_status, _ = api_request(f"{base_api}/releases/assets/{asset['id']}", token, method="DELETE")
            if del_status in (200, 204):
                log(f"[+] Successfully removed '{a_name}' from GitHub release.")
                existing_assets.pop(a_name, None)
            else:
                log(f"[!] Warning: Failed to delete '{a_name}' asset (id: {asset['id']}): HTTP {del_status}")

    global build_core_patch_zip
    if build_core_patch_zip is None:
        _src_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
        if os.path.isdir(_src_dir) and _src_dir not in sys.path:
            sys.path.insert(0, _src_dir)
        from faqih_downloader.services.core_patch_updater import build_core_patch_zip

    is_full_build = "--full-build" in sys.argv
    upload_installer = ("--upload-installer" in sys.argv) or is_full_build

    # Generate lightweight OTA core patch zip (<150 KB, <0.5s, zero PyInstaller required)
    os.makedirs("dist", exist_ok=True)
    fd_core_patch = os.path.abspath(r"dist\FaqihDownloader-CorePatch.zip")
    log(f"[*] Building lightweight Core Patch archive: {fd_core_patch}...")
    build_core_patch_zip(fd_core_patch, version=TAG)
    if os.path.isfile(fd_core_patch):
        log(f"[+] Core Patch built successfully ({os.path.getsize(fd_core_patch):,} bytes).")

    fd_setup = os.path.abspath(r"dist\FaqihDownloader-Setup.exe")
    fd_standalone = os.path.abspath(r"dist\FaqihDownloader.exe")

    if upload_installer:
        if not os.path.isfile(fd_setup):
            raise FileNotFoundError(f"Setup executable requested via --upload-installer / --full-build not found: {fd_setup}")
        assets_to_upload = [
            fd_setup,
            fd_core_patch,
        ]
        required_asset_names = {
            "FaqihDownloader-Setup.exe",
            "FaqihDownloader-CorePatch.zip"
        }
        if "--include-standalone" in sys.argv:
            if not os.path.isfile(fd_standalone):
                raise FileNotFoundError(f"Standalone executable requested via --include-standalone not found: {fd_standalone}")
            assets_to_upload.insert(0, fd_standalone)
            required_asset_names.add("FaqihDownloader.exe")
    else:
        log("[*] Standard publish mode: Uploading ONLY FaqihDownloader-CorePatch.zip (pass --upload-installer or --full-build to upload FaqihDownloader-Setup.exe).")
        assets_to_upload = [fd_core_patch]
        required_asset_names = {"FaqihDownloader-CorePatch.zip"}
        if "--include-standalone" in sys.argv:
            if not os.path.isfile(fd_standalone):
                raise FileNotFoundError(f"Standalone executable requested via --include-standalone not found: {fd_standalone}")
            assets_to_upload.insert(0, fd_standalone)
            required_asset_names.add("FaqihDownloader.exe")

    for asset_path in assets_to_upload:
        asset_name = os.path.basename(asset_path)
        if not os.path.isfile(asset_path):
            raise FileNotFoundError(f"Asset file not found: {asset_path}")

        file_size = os.path.getsize(asset_path)
        log(f"\n[*] Evaluating '{asset_name}' ({file_size:,} bytes)...")

        force_replace = any(flag in sys.argv for flag in ("--overwrite", "--force", "--replace-assets"))
        # Check if already uploaded and valid size
        if asset_name in existing_assets:
            existing_info = existing_assets[asset_name]
            existing_size = existing_info.get("size", 0)
            existing_state = existing_info.get("state", "")
            if existing_size == file_size and existing_state == "uploaded" and not force_replace:
                log(f"[+] Asset '{asset_name}' is already completely uploaded ({existing_size:,} bytes). Skipping.")
                continue
            else:
                asset_id = existing_info.get("id")
                log(f"[*] Deleting existing/mismatched asset '{asset_name}' (id: {asset_id}, size: {existing_size:,}) to replace with fresh build...")
                if asset_id:
                    del_status, _ = api_request(f"{base_api}/releases/assets/{asset_id}", token, method="DELETE")
                    if del_status in (200, 204):
                        log(f"[+] Deleted existing '{asset_name}' successfully from GitHub release.")

        target_upload_url = f"{upload_base}?name={asset_name}"
        log(f"[*] Uploading '{asset_name}' via curl stream...")
        up_res = upload_asset_with_curl(target_upload_url, token, asset_path)
        if "browser_download_url" in up_res:
            log(f"[+] Successfully uploaded '{asset_name}'!")
            log(f"    Download URL: {up_res.get('browser_download_url')}")
            log(f"    Size: {up_res.get('size', 0):,} bytes")
        elif "id" in up_res:
            log(f"[+] Uploaded '{asset_name}' with asset ID: {up_res.get('id')}")
        else:
            log(f"[?] Upload output: {up_res}")

    # Final verification
    log("\n[*] Verifying release assets on GitHub...")
    v_status, v_res = api_request(f"{base_api}/releases/{release_id}", token)
    if v_status == 200:
        final_assets = v_res.get("assets", [])
        log(f"[+] Verification succeeded! Total assets uploaded: {len(final_assets)}")
        for a in final_assets:
            dl_url = a.get("browser_download_url", "")
            sz = a.get("size", 0)
            log(f" - {a.get('name', 'unknown')} ({sz:,} bytes, state={a.get('state')}) -> {dl_url}")

        uploaded_names = {a["name"]: a for a in final_assets if a.get("state") == "uploaded"}
        if "--include-standalone" not in sys.argv and any(x in uploaded_names for x in ("SmartDownload.exe", "FaqihDownloader.exe")):
            raise RuntimeError("Release verification failed: standalone executable is still present on GitHub Release!")
        stale_present = [x for x in uploaded_names if x.startswith("SmartDownload") or x.startswith("TurboDownloader")]
        if stale_present:
            raise RuntimeError(f"Release verification failed: stale legacy assets still present: {stale_present}")
        missing = set(required_asset_names) - set(uploaded_names.keys())
        if missing:
            raise RuntimeError(f"Release verification failed: missing assets {missing}")
        allowed_asset_names = set(required_asset_names)
        if not upload_installer:
            allowed_asset_names.add("FaqihDownloader-Setup.exe")
        extra = set(uploaded_names.keys()) - allowed_asset_names
        if extra:
            raise RuntimeError(f"Release verification failed: unexpected extra assets on release: {extra}")
    else:
        raise RuntimeError(f"Could not verify release: HTTP {v_status}")

    log(f"\n[+] RELEASE {TAG} COMPLETE & PUBLISHED (Exactly {len(required_asset_names)} assets: {sorted(list(required_asset_names))})!")


if __name__ == "__main__":
    main()
