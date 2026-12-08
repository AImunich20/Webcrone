#!/usr/bin/env python3
"""
webclone.py - โปรแกรมโคลนเว็บไซต์ทั้งเว็บเพื่อเปิดดูแบบออฟไลน์

ดึงหน้า HTML ทุกหน้าในโดเมนเดียวกัน พร้อมไฟล์ประกอบทั้งหมด (CSS, JS, รูป, ฟอนต์,
วิดีโอ, ไอคอน, ไฟล์ดาวน์โหลด ฯลฯ) แล้วแก้ลิงก์ให้ชี้ไปที่ไฟล์ในเครื่อง

ตัวอย่าง:
    python3 webclone.py https://example.com
    python3 webclone.py https://example.com -o out --depth 3 --max-pages 200 --workers 8
    python3 webclone.py https://spa-site.com --render      # เว็บที่สร้างด้วย JavaScript
"""
from __future__ import annotations

import argparse
import hashlib
import os
import posixpath
import queue
import re
import shutil
import sys
import threading
import time
import xml.etree.ElementTree as ET
from urllib import robotparser
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    from bs4 import BeautifulSoup
except ImportError:
    sys.exit("ต้องติดตั้งไลบรารีก่อน:  pip install requests beautifulsoup4")

try:
    import lxml  # noqa: F401
    HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# นามสกุลที่ถือว่าเป็น "หน้าเว็บ" (จะถูกแปลงเป็น .html)
PAGE_EXTS = {"", ".html", ".htm", ".php", ".asp", ".aspx", ".jsp", ".cfm", ".cgi", ".shtml", ".xhtml"}
SKIP_SCHEMES = ("data:", "javascript:", "mailto:", "tel:", "about:", "blob:", "#", "sms:", "whatsapp:")

CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.I | re.S)
CSS_IMPORT_RE = re.compile(r"""@import\s+(['"])(.*?)\1""", re.I)
INVALID_CHARS_RE = re.compile(r'[<>:"|?*\\\x00-\x1f]')

# แอตทริบิวต์ที่ชี้ไปยังไฟล์ประกอบ (asset)  tag -> [attr, ...]
ASSET_ATTRS = {
    "img": ["src", "data-src", "data-lazy-src", "data-original", "lowsrc"],
    "script": ["src"],
    "source": ["src"],
    "video": ["src", "poster"],
    "audio": ["src"],
    "track": ["src"],
    "embed": ["src"],
    "object": ["data"],
    "input": ["src"],
    "image": ["href", "xlink:href"],  # SVG
    "use": ["href", "xlink:href"],    # SVG
}
SRCSET_ATTRS = ["srcset", "data-srcset"]
LINK_ASSET_RELS = {
    "stylesheet", "icon", "shortcut", "apple-touch-icon", "apple-touch-icon-precomposed",
    "mask-icon", "manifest", "preload", "prefetch", "modulepreload", "image_src",
}


def log(msg: str) -> None:
    print(msg, flush=True)


class Cloner:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        start = args.url if "://" in args.url else "https://" + args.url
        self.start_url = self.normalize(start)
        self.root_host = urlsplit(self.start_url).netloc.lower()
        self.out = os.path.abspath(args.output or self.root_host.replace(":", "_"))

        self.session = requests.Session()
        retry = Retry(total=3, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504))
        adapter = HTTPAdapter(max_retries=retry, pool_connections=args.workers * 2,
                              pool_maxsize=args.workers * 2)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers.update({"User-Agent": args.user_agent, "Accept-Language": "th,en;q=0.8"})
        if args.cookie:
            self.session.headers["Cookie"] = args.cookie
        for h in args.header or []:
            k, _, v = h.partition(":")
            self.session.headers[k.strip()] = v.strip()

        self.q: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.seen: dict[str, str] = {}  # url -> kind
        self.page_count = 0
        self.stats = {"pages": 0, "assets": 0, "failed": 0, "bytes": 0}
        self.failed: list[str] = []
        self.robots: dict[str, robotparser.RobotFileParser | None] = {}
        self.tls = threading.local()
        self.excludes = [re.compile(p) for p in (args.exclude or [])]
        self.includes = [re.compile(p) for p in (args.include or [])]

    # ---------------------------------------------------------------- URL utils
    @staticmethod
    def normalize(url: str) -> str:
        p = urlsplit(url.strip())
        scheme = p.scheme.lower()
        netloc = p.netloc.lower()
        if (scheme == "http" and netloc.endswith(":80")) or (scheme == "https" and netloc.endswith(":443")):
            netloc = netloc.rsplit(":", 1)[0]
        path = p.path or "/"
        return urlunsplit((scheme, netloc, path, p.query, ""))

    def in_scope(self, url: str) -> bool:
        host = urlsplit(url).netloc.lower()
        if host == self.root_host:
            ok = True
        elif self.args.subdomains:
            base = self.root_host.split(":")[0]
            base = base[4:] if base.startswith("www.") else base
            ok = host == base or host.endswith("." + base)
        else:
            ok = False
        if ok and self.args.stay_in_path:
            ok = urlsplit(url).path.startswith(posixpath.dirname(urlsplit(self.start_url).path) or "/")
        if ok and self.includes:
            ok = any(r.search(url) for r in self.includes)
        if ok and self.excludes:
            ok = not any(r.search(url) for r in self.excludes)
        return ok

    def allowed_by_robots(self, url: str) -> bool:
        if self.args.ignore_robots:
            return True
        p = urlsplit(url)
        key = f"{p.scheme}://{p.netloc}"
        with self.lock:
            if key not in self.robots:
                rp = robotparser.RobotFileParser()
                try:
                    r = self.session.get(key + "/robots.txt", timeout=self.args.timeout)
                    rp.parse(r.text.splitlines() if r.ok else [])
                except requests.RequestException:
                    rp = None
                self.robots[key] = rp
            rp = self.robots[key]
        return rp is None or rp.can_fetch(self.args.user_agent, url)

    @staticmethod
    def is_page_url(url: str) -> bool:
        ext = posixpath.splitext(urlsplit(url).path)[1].lower()
        return ext in PAGE_EXTS

    def local_path(self, url: str, kind: str, hint_ext: str = "") -> str:
        """แปลง URL -> path ของไฟล์ในเครื่อง (relative ต่อโฟลเดอร์ output) แบบคงที่เสมอ"""
        p = urlsplit(url)
        host = p.netloc.lower().replace(":", "_")
        path = unquote(p.path) or "/"
        if path.endswith("/"):
            path += "index.html" if kind == "page" else "index"
        segs = []
        for s in path.split("/"):
            if s in ("", ".", ".."):
                continue
            s = INVALID_CHARS_RE.sub("_", s)[:150]
            segs.append(s)
        if not segs:
            segs = ["index.html"]
        name = segs[-1]
        base, ext = posixpath.splitext(name)
        if p.query:
            base += "_" + hashlib.sha1(p.query.encode()).hexdigest()[:10]
        if kind == "page":
            if ext.lower() not in (".html", ".htm"):
                if ext == "" and not p.query:
                    segs.append("index")  # /about -> /about/index.html
                    base = "index"
                elif ext:
                    base = base + "_" + ext.lstrip(".")
                ext = ".html"
        elif not ext and hint_ext:
            ext = hint_ext
        segs[-1] = base + ext
        return posixpath.join(host, *segs)

    def rel_link(self, from_local: str, to_local: str, fragment: str = "") -> str:
        rel = posixpath.relpath(to_local, posixpath.dirname(from_local) or ".")
        rel = "/".join(requests.utils.quote(s, safe="!$&'()*+,;=@-._~%") for s in rel.split("/"))
        return rel + ("#" + fragment if fragment else "")

    # ---------------------------------------------------------------- queueing
    def enqueue(self, url: str, kind: str, depth: int) -> bool:
        """เพิ่ม URL ลงคิว คืนค่า True ถ้า URL นี้จะถูก (หรือถูกแล้ว) ดาวน์โหลด"""
        with self.lock:
            if url in self.seen:
                return True
            if kind == "page":
                if self.args.max_pages and self.page_count >= self.args.max_pages:
                    return False
                self.page_count += 1
            self.seen[url] = kind
        self.q.put((url, kind, depth))
        return True

    def resolve(self, raw: str, base_url: str) -> tuple[str, str] | None:
        raw = (raw or "").strip()
        if not raw or raw.lower().startswith(SKIP_SCHEMES):
            return None
        absu = urljoin(base_url, raw)
        p = urlsplit(absu)
        if p.scheme not in ("http", "https"):
            return None
        return self.normalize(absu), p.fragment

    def handle_asset_ref(self, raw: str, base_url: str, from_local: str, depth: int, hint: str = "") -> str | None:
        r = self.resolve(raw, base_url)
        if not r:
            return None
        url, frag = r
        if not self.args.external_assets and not self.in_scope(url):
            return None
        kind = "css" if hint == ".css" else "asset"
        self.enqueue(url, kind, depth)
        return self.rel_link(from_local, self.local_path(url, kind, hint), frag)

    def handle_page_ref(self, raw: str, base_url: str, from_local: str, depth: int) -> str | None:
        r = self.resolve(raw, base_url)
        if not r:
            return None
        url, frag = r
        if not self.in_scope(url):
            return None
        if not self.is_page_url(url):  # ลิงก์ไปไฟล์ เช่น .pdf .zip .jpg
            if self.args.no_files:
                return None
            self.enqueue(url, "asset", depth)
            return self.rel_link(from_local, self.local_path(url, "asset"), frag)
        if url == base_url and frag:
            return "#" + frag
        if self.args.depth >= 0 and depth + 1 > self.args.depth:
            return None
        if not self.allowed_by_robots(url):
            return None
        if not self.enqueue(url, "page", depth + 1):
            return None
        return self.rel_link(from_local, self.local_path(url, "page"), frag)

    # ---------------------------------------------------------------- rewriting
    def rewrite_css(self, css: str, base_url: str, from_local: str, depth: int) -> str:
        def imp(m):
            new = self.handle_asset_ref(m.group(2), base_url, from_local, depth, ".css")
            return f'@import "{new}"' if new else m.group(0)

        def url(m):
            raw = m.group(2).strip()
            hint = ".css" if raw.split("?")[0].lower().endswith(".css") else ""
            new = self.handle_asset_ref(raw, base_url, from_local, depth, hint)
            return f'url("{new}")' if new else m.group(0)

        css = CSS_IMPORT_RE.sub(imp, css)
        return CSS_URL_RE.sub(url, css)

    def rewrite_srcset(self, value: str, base_url: str, from_local: str, depth: int) -> str:
        parts = []
        for cand in value.split(","):
            bits = cand.strip().split()
            if not bits:
                continue
            new = self.handle_asset_ref(bits[0], base_url, from_local, depth)
            if new:
                bits[0] = new
            parts.append(" ".join(bits))
        return ", ".join(parts)

    def rewrite_html(self, html: str, page_url: str, depth: int, fetched_url: str = "") -> str:
        soup = BeautifulSoup(html, HTML_PARSER)
        from_local = self.local_path(page_url, "page")
        base_url = fetched_url or page_url
        base = soup.find("base", href=True)
        if base:
            base_url = urljoin(page_url, base["href"])
            base.decompose()

        A = lambda raw, hint="": self.handle_asset_ref(raw, base_url, from_local, depth, hint)  # noqa: E731

        for tag in soup.find_all(True):
            name = tag.name.lower()
            # ไฟล์ประกอบทั่วไป
            for attr in ASSET_ATTRS.get(name, []):
                if tag.get(attr):
                    hint = ".js" if name == "script" else ""
                    new = A(tag[attr], hint)
                    if new:
                        tag[attr] = new
            for attr in SRCSET_ATTRS:
                if tag.get(attr):
                    tag[attr] = self.rewrite_srcset(tag[attr], base_url, from_local, depth)
            if name == "link" and tag.get("href"):
                rels = {r.lower() for r in (tag.get("rel") or [])}
                if rels & LINK_ASSET_RELS:
                    is_css = "stylesheet" in rels or tag.get("as") == "style"
                    new = A(tag["href"], ".css" if is_css else "")
                    if new:
                        tag["href"] = new
                elif rels & {"canonical", "alternate", "next", "prev"}:
                    pass
            # ลิงก์ระหว่างหน้า
            if name in ("a", "area") and tag.get("href"):
                new = self.handle_page_ref(tag["href"], base_url, from_local, depth)
                if new:
                    tag["href"] = new
                else:
                    r = self.resolve(tag["href"], base_url)
                    if r:  # ทำเป็นลิงก์เต็มเพื่อให้ยังกดออกไปเว็บจริงได้
                        tag["href"] = urlunsplit(urlsplit(r[0])._replace(fragment=r[1]))
            if name in ("iframe", "frame") and tag.get("src"):
                new = self.handle_page_ref(tag["src"], base_url, from_local, depth)
                if new:
                    tag["src"] = new
            if name == "form" and tag.get("action"):
                r = self.resolve(tag["action"], base_url)
                if r:
                    tag["action"] = r[0]
            # CSS แบบ inline
            if tag.get("style"):
                tag["style"] = self.rewrite_css(tag["style"], base_url, from_local, depth)
            for attr in ("data-bg", "data-background", "background"):
                if tag.get(attr):
                    new = A(tag[attr])
                    if new:
                        tag[attr] = new
            # ไฟล์ถูกแก้แล้ว hash เดิมใช้ไม่ได้
            if name in ("link", "script"):
                tag.attrs.pop("integrity", None)
            if name == "meta" and (tag.get("property", "").startswith("og:image") or tag.get("name") == "twitter:image"):
                if tag.get("content"):
                    new = A(tag["content"])
                    if new:
                        tag["content"] = new

        for style in soup.find_all("style"):
            if style.string:
                style.string.replace_with(self.rewrite_css(style.string, base_url, from_local, depth))

        return str(soup)

    # ---------------------------------------------------------------- fetching
    def fetch_rendered(self, url: str) -> tuple[str, str]:
        if not hasattr(self.tls, "browser"):
            from playwright.sync_api import sync_playwright
            self.tls.pw = sync_playwright().start()
            self.tls.browser = self.tls.pw.chromium.launch()
            self.tls.ctx = self.tls.browser.new_context(user_agent=self.args.user_agent)
        page = self.tls.ctx.new_page()
        try:
            page.goto(url, wait_until="networkidle", timeout=self.args.timeout * 1000 * 3)
            # เลื่อนลงเพื่อให้รูป lazy-load โหลด
            page.evaluate("""async () => { for (let y=0; y<document.body.scrollHeight; y+=800)
                { window.scrollTo(0,y); await new Promise(r=>setTimeout(r,100)); } }""")
            page.wait_for_timeout(500)
            return page.content(), self.normalize(page.url)
        finally:
            page.close()

    def save(self, rel_path: str, data: bytes) -> None:
        full = os.path.join(self.out, *rel_path.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if os.path.isdir(full):
            full = os.path.join(full, "index")
        with open(full, "wb") as f:
            f.write(data)
        with self.lock:
            self.stats["bytes"] += len(data)

    def process(self, url: str, kind: str, depth: int) -> None:
        if self.args.delay:
            time.sleep(self.args.delay)
        if kind == "page" and self.args.render:
            html, final_url = self.fetch_rendered(url)
            out = self.rewrite_html(html, url, depth, final_url)
            self.save(self.local_path(url, "page"), out.encode("utf-8"))
            with self.lock:
                self.stats["pages"] += 1
            log(f"[page  d{depth}] {url}")
            return

        r = self.session.get(url, timeout=self.args.timeout, stream=True)
        r.raise_for_status()
        size = int(r.headers.get("Content-Length") or 0)
        if self.args.max_size and size > self.args.max_size * 1024 * 1024:
            r.close()
            raise RuntimeError(f"ไฟล์ใหญ่เกิน {self.args.max_size} MB")
        data = r.content
        ctype = r.headers.get("Content-Type", "").lower()
        final_url = self.normalize(r.url)

        if kind == "page" and "html" in ctype:
            text = data.decode(r.encoding or r.apparent_encoding or "utf-8", errors="replace")
            # ถ้าโดน redirect ไปที่อื่น ให้คำนวณลิงก์จาก URL ปลายทาง แต่บันทึกตามชื่อเดิม
            out = self.rewrite_html(text, url, depth, final_url)
            self.save(self.local_path(url, "page"), out.encode("utf-8"))
            with self.lock:
                self.stats["pages"] += 1
            log(f"[page  d{depth}] {url}")
        elif kind == "css" or "text/css" in ctype:
            text = data.decode(r.encoding or "utf-8", errors="replace")
            local = self.local_path(url, kind, ".css")
            # @import / url() ใน CSS อ้างอิงจาก URL ของไฟล์ CSS เอง
            out = self.rewrite_css(text, final_url, local, depth)
            self.save(local, out.encode("utf-8"))
            with self.lock:
                self.stats["assets"] += 1
            log(f"[css       ] {url}")
        else:
            hint = ".js" if "javascript" in ctype else ""
            self.save(self.local_path(url, kind, hint), data)
            with self.lock:
                self.stats["assets"] += 1
            if self.args.verbose:
                log(f"[asset     ] {url}")

    def worker(self) -> None:
        while True:
            item = self.q.get()
            if item is None:
                self.q.task_done()
                break
            url, kind, depth = item
            try:
                self.process(url, kind, depth)
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    self.stats["failed"] += 1
                    self.failed.append(f"{url}\t{e}")
                log(f"[FAIL      ] {url} -> {e}")
            finally:
                self.q.task_done()
        if hasattr(self.tls, "browser"):
            self.tls.browser.close()
            self.tls.pw.stop()

    # ---------------------------------------------------------------- sitemap
    def seed_sitemap(self) -> None:
        todo = [f"{urlsplit(self.start_url).scheme}://{self.root_host}/sitemap.xml"]
        done = set()
        while todo:
            sm = todo.pop()
            if sm in done:
                continue
            done.add(sm)
            try:
                r = self.session.get(sm, timeout=self.args.timeout)
                if not r.ok:
                    continue
                root = ET.fromstring(r.content)
            except Exception:  # noqa: BLE001
                continue
            for loc in root.iter():
                if loc.tag.endswith("loc") and loc.text:
                    u = self.normalize(loc.text)
                    if u.endswith(".xml"):
                        todo.append(u)
                    elif self.in_scope(u) and self.is_page_url(u):
                        self.enqueue(u, "page", 0)

    # ---------------------------------------------------------------- main
    def run(self) -> None:
        os.makedirs(self.out, exist_ok=True)
        log(f"เริ่มโคลน {self.start_url}")
        log(f"บันทึกไปที่ {self.out}\n")
        t0 = time.time()
        self.enqueue(self.start_url, "page", 0)
        if self.args.sitemap:
            self.seed_sitemap()

        threads = [threading.Thread(target=self.worker, daemon=True) for _ in range(self.args.workers)]
        for t in threads:
            t.start()
        try:
            self.q.join()
        except KeyboardInterrupt:
            log("\nหยุดโดยผู้ใช้ — บันทึกเท่าที่ได้")
        for _ in threads:
            self.q.put(None)

        entry = self.local_path(self.start_url, "page")
        index = os.path.join(self.out, "index.html")
        if not os.path.exists(index) or entry != "index.html":
            with open(index, "w", encoding="utf-8") as f:
                f.write(f'<!DOCTYPE html><meta charset="utf-8"><meta http-equiv="refresh" '
                        f'content="0; url={entry}"><a href="{entry}">เปิดเว็บที่โคลน</a>')
        if self.failed:
            with open(os.path.join(self.out, "_failed.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(self.failed))

        s = self.stats
        log(f"\nเสร็จใน {time.time() - t0:.1f} วินาที — หน้าเว็บ {s['pages']}, ไฟล์ {s['assets']}, "
            f"ล้มเหลว {s['failed']}, รวม {s['bytes'] / 1024 / 1024:.1f} MB")
        log(f"เปิดดูได้ที่: {index}")

        if self.args.zip:
            z = shutil.make_archive(self.out, "zip", self.out)
            log(f"ไฟล์ zip: {z}")


def main() -> None:
    ap = argparse.ArgumentParser(description="โคลนเว็บไซต์ทั้งเว็บเพื่อเปิดดูแบบออฟไลน์")
    ap.add_argument("url", help="URL ของเว็บที่ต้องการโคลน")
    ap.add_argument("-o", "--output", help="โฟลเดอร์ปลายทาง (ค่าเริ่มต้น: ชื่อโดเมน)")
    ap.add_argument("-d", "--depth", type=int, default=-1, help="ความลึกของลิงก์ที่ตาม (-1 = ไม่จำกัด, 0 = หน้าเดียว)")
    ap.add_argument("-m", "--max-pages", type=int, default=0, help="จำนวนหน้าสูงสุด (0 = ไม่จำกัด)")
    ap.add_argument("-w", "--workers", type=int, default=8, help="จำนวนการดาวน์โหลดพร้อมกัน")
    ap.add_argument("--delay", type=float, default=0, help="หน่วงเวลาระหว่างคำขอ (วินาที)")
    ap.add_argument("--timeout", type=int, default=20, help="timeout ต่อคำขอ (วินาที)")
    ap.add_argument("--max-size", type=int, default=0, help="ข้ามไฟล์ที่ใหญ่กว่า N MB (0 = ไม่จำกัด)")
    ap.add_argument("--subdomains", action="store_true", help="ตามลิงก์ไปซับโดเมนด้วย")
    ap.add_argument("--stay-in-path", action="store_true", help="โคลนเฉพาะใต้ path ของ URL เริ่มต้น")
    ap.add_argument("--no-external-assets", dest="external_assets", action="store_false",
                    help="ไม่ดาวน์โหลดไฟล์จากโดเมนอื่น (เช่น CDN)")
    ap.add_argument("--no-files", action="store_true", help="ไม่ดาวน์โหลดไฟล์ที่ลิงก์ไว้ เช่น pdf/zip")
    ap.add_argument("--include", action="append", help="regex: โคลนเฉพาะ URL ที่ตรง (ใส่ซ้ำได้)")
    ap.add_argument("--exclude", action="append", help="regex: ข้าม URL ที่ตรง (ใส่ซ้ำได้)")
    ap.add_argument("--sitemap", action="store_true", help="อ่าน sitemap.xml เพื่อหาหน้าเพิ่ม")
    ap.add_argument("--render", action="store_true",
                    help="ใช้เบราว์เซอร์จริง (Playwright) รัน JavaScript ก่อนบันทึก สำหรับเว็บ SPA")
    ap.add_argument("--ignore-robots", action="store_true", help="ไม่สนใจ robots.txt")
    ap.add_argument("--user-agent", default=DEFAULT_UA)
    ap.add_argument("--cookie", help='ส่งคุกกี้ เช่น "session=abc; token=xyz" (สำหรับหน้าที่ต้องล็อกอินของคุณเอง)')
    ap.add_argument("-H", "--header", action="append", help='เพิ่ม header เช่น "Authorization: Bearer x"')
    ap.add_argument("--zip", action="store_true", help="บีบอัดผลลัพธ์เป็น .zip")
    ap.add_argument("-v", "--verbose", action="store_true", help="แสดงทุกไฟล์ที่ดาวน์โหลด")
    args = ap.parse_args()

    if args.render:
        try:
            import playwright  # noqa: F401
        except ImportError:
            sys.exit("--render ต้องติดตั้ง:  pip install playwright && playwright install chromium")
    Cloner(args).run()


if __name__ == "__main__":
    main()
