"""Naver SmartEditor publisher using Aside's persistent-profile MCP REPL.

Uses the existing structured post elements; does not launch Selenium/Chrome,
export cookies, or call Naver's private write APIs.
"""
import base64
import fcntl
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from aside_mcp import AsideMCP
from config import BASE_DIR, settings

log = logging.getLogger(__name__)
STATE_DIR = BASE_DIR / "output" / "aside_jobs"


class PublishNeedsReview(RuntimeError):
    """A commit may have happened. Never automatically publish another copy."""


# 이모지 한 덩어리(변형 선택자·ZWJ 결합 포함). SmartEditor 는 한글과 이모지를 한 번의
# insertText 로 넣으면 입력 버퍼를 마지막 이모지로 바꿔 버려 한글이 사라진다.
# 2026-11-13: 예전 정규식은 U+10000 이상(🏍️👇)만 잡아서, AI 문장의 기본 영역
# 이모지(❄️ U+2744·✨ U+2728·☀️ U+2600)가 한글과 섞여 문장이 "❄️" 하나로 바뀌었다
# → EDITOR_VERIFY_FAILED. 기본 영역 기호·딩뱃(U+2190~2BFF)까지 이모지로 떼어 넣는다.
_EMOJI_BASE = "[\U00010000-\U0010ffff\u2190-\u2bff\u3030\u303d\u3297\u3299]"
EMOJI_CHUNK = re.compile(
    "([0-9#*]\ufe0f?\u20e3|" + _EMOJI_BASE + "[\ufe0e\ufe0f\u20e3]?(?:\u200d" + _EMOJI_BASE + "[\ufe0e\ufe0f]?)*)")


def split_emoji(text):
    """한글/영문 덩어리와 이모지를 분리. 빈 조각과 떨어진 변형 선택자는 버리지 않는다."""
    return [c for c in EMOJI_CHUNK.split(text) if c]


def normalize(value):
    return re.sub(r"\s+", "", value.replace("\u200b", ""))


def valid_post_url(url, blog_id):
    parsed = urlparse(url)
    return (parsed.scheme == "https" and parsed.netloc == "blog.naver.com"
            and re.fullmatch(r"/" + re.escape(blog_id) + r"/\d+", parsed.path)
            is not None)


class NaverBlogPublisherAside:
    def __init__(self):
        self.blog_id = settings.naver_id
        self.blog_url = settings.naver_blog_url.rstrip("/")
        self.write_url = (self.blog_url + "?Redirect=Write&categoryNo="
                          + settings.naver_category_no)
        self.client = None
        self.state = {}
        self.job_dir = None
        self.step = 0

    def _save(self, **values):
        self.state.update(values)
        temporary = self.job_dir / "state.tmp"
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2))
        temporary.replace(self.job_dir / "state.json")

    def _js(self, code):
        return self.client.repl(code)

    def _json(self, expression):
        output = self._js('console.log("RIDY_JSON:" + JSON.stringify(' + expression + '))')
        for line in output.splitlines():
            if line.startswith("RIDY_JSON:"):
                return json.loads(line[len("RIDY_JSON:"):])
        raise RuntimeError("Aside returned no structured result")

    def _snapshot(self, name):
        text = self._js("console.log((await snapshot(bp)).tree)")
        self.step += 1
        if self.job_dir:
            (self.job_dir / ("%03d-%s.txt" % (self.step, name))).write_text(text)
        return text

    def _open_editor(self):
        self._js("var bp = await openTab(" + json.dumps(self.write_url) + ");")
        tree = self._snapshot("editor-open")
        if "nid.naver.com" in tree:
            raise RuntimeError("LOGIN_REQUIRED: Aside에서 네이버 로그인 후 다시 실행하세요")
        self._js('var fr = bp.frameLocator("#mainFrame");')
        source = self._json('await bp.locator("#mainFrame").getAttribute("src")')
        from urllib.parse import parse_qs
        if parse_qs(urlparse(source).query).get("blogId") != [self.blog_id]:
            raise RuntimeError("ACCOUNT_MISMATCH: 글쓰기 대상 블로그가 다릅니다")
        if 'button "닫기"' in tree and 'heading "도움말"' in tree:
            self._js('await fr.getByRole("button", {name:"닫기",exact:true}).click();')
            self._snapshot("help-closed")
        # Do not silently overwrite an existing auto-recovered draft.
        if '작성 중인 글' in tree or '작성하던 글' in tree:
            raise RuntimeError("DRAFT_REVIEW_REQUIRED: 기존 임시 글을 먼저 확인하세요")

    def _focus_tail(self):
        # SmartEditor's hidden input buffer ignores Home/End in Aside. Move
        # through the visible last paragraph using real arrow key events.
        self._js('var tail = fr.locator(".se-component.se-text .se-text-paragraph").last();'
                 'var tailLength = (await tail.innerText()).length; await tail.click();'
                 'for(var i=0;i<=tailLength+1;i++) await bp.keyboard.press("ArrowRight");')

    def _text(self, value, bold=False, align="center"):
        self._focus_tail()
        if align == "center":
            self._js('await fr.locator("button[data-name=align-drop-down-with-justify]").click();')
            self._snapshot("alignment-menu")
            self._js('await fr.locator("button[data-value=center]").click();')
        if bold:
            self._js('await fr.locator("button[data-name=bold]").click();')
        for index, line in enumerate(value.split("\n")):
            if index:
                self._js('await bp.keyboard.press("Enter");')
            if line:
                # A mixed BMP/emoji insertText can replace SmartEditor's input
                # buffer with just the final emoji. Commit each Unicode chunk.
                for chunk in split_emoji(line):
                    if chunk:
                        self._js("await bp.keyboard.insertText(" + json.dumps(chunk) + ");"
                                 'await bp.keyboard.press("ArrowRight");')
        if bold:
            self._js('await fr.locator("button[data-name=bold]").click();')
        self._js('await bp.keyboard.press("Enter");')
        self._snapshot("text-added")

    def _link(self, label, url):
        self._focus_tail()
        # SmartEditor 는 insertText 를 조합(IME) 버퍼에 담고, ArrowRight 로 커밋해야
        # 캐럿이 글자 밖으로 나간다(_text 가 청크마다 ArrowRight 하는 이유).
        # 이전 _link 는 커밋 없이 Shift+ArrowLeft 로 역선택해서 선택 범위가 밀렸고
        # (예: "가입 문의" → "입 문의"), 링크 라벨이 잘렸다.
        # → _text 와 동일하게 청크별로 커밋한 뒤 역선택한다.
        for chunk in split_emoji(label):
            if chunk:
                self._js("await bp.keyboard.insertText(" + json.dumps(chunk) + ");"
                         'await bp.keyboard.press("ArrowRight");')
        self._js('for(var i=0;i<' + str(len(label)) + ';i++) await bp.keyboard.press("Shift+ArrowLeft");'
                 'await fr.locator("button[data-name=text-link]").click();')
        self._snapshot("link-menu")
        self._js('await fr.locator("input[placeholder*=URL]").fill(' + json.dumps(url) + ');'
                 'await fr.getByRole("button",{name:"링크 입력",exact:true}).click();')
        self._snapshot("link-added")
        self._focus_tail()
        self._js('await bp.keyboard.press("Enter");')

    def _images(self, paths, expected_total):
        names = []
        for index, image in enumerate(paths):
            name = "./uploads/" + hashlib.sha256(str(image).encode()).hexdigest()[:12] + image.suffix
            payload = base64.b64encode(image.read_bytes()).decode("ascii")
            self._js('await fs.mkdir("./uploads",{recursive:true}); await fs.writeFile('
                     + json.dumps(name) + ',Buffer.from(' + json.dumps(payload) + ',"base64"));')
            names.append(name)
        self._focus_tail()
        self._js('var uploadPromise = bp.waitForEvent("filechooser");'
                 'await fr.locator("button.se-image-toolbar-button").click();'
                 'var uploadChooser = await uploadPromise;'
                 'await uploadChooser.setFiles(' + json.dumps(names) + ');')
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            tree = self._snapshot("upload")
            if 'button "콜라주"' in tree:
                self._js('await fr.getByRole("button",{name:"콜라주",exact:true}).click();')
                continue
            # SmartEditor replaces off-screen images with SVG placeholders.
            # Previously verified groups must not be mistaken for failed uploads.
            stats = self._json('await fr.locator("article img").evaluateAll(es=>({count:es.length,'
                               'ready:es.slice(-' + str(len(paths)) + ').every(e=>e.complete && e.naturalWidth>0 && /^https:/.test(e.src))}))')
            if stats["count"] == expected_total and stats["ready"] and "전송중" not in tree:
                return
            if "오류" in tree and "전송" in tree:
                raise RuntimeError("IMAGE_UPLOAD_FAILED: 네이버 사진 전송 오류")
            time.sleep(1)
        raise RuntimeError("IMAGE_UPLOAD_TIMEOUT: 사진 업로드가 완료되지 않았습니다")

    def _verify(self, title, text_parts, expected_images, links):
        tree = self._snapshot("published")
        current = self._json("bp.url()")
        if not valid_post_url(current, self.blog_id):
            raise PublishNeedsReview("PUBLISH_UNCERTAIN: 게시물 URL을 확인하지 못했습니다")
        # Store URL before further verification, so a verification error cannot
        # lose the reference to a post that already exists.
        self._save(url=current)
        body = self._json('await fr.locator("body").innerText()')
        missing = [s for s in [title] + text_parts if normalize(s) not in normalize(body)]
        images = self._json('await fr.locator(".se-main-container img").evaluateAll(es=>'
                            'es.map(e=>({src:e.getAttribute("data-lazy-src") || e.src,alt:e.alt})))')
        hrefs = self._json('await fr.locator(".se-main-container a").evaluateAll(es=>es.map(e=>e.href))')
        if missing or len(images) != expected_images or any(url not in hrefs for url in links):
            raise PublishNeedsReview("PUBLISH_VERIFY_FAILED: 게시됨. 본문/사진/링크 검증 필요: " + current)
        self._save(status="published", image_count=len(images), verified=True)
        return current

    def publish(self, title, html_content, images, footer_images=None, data=None,
                tags=None, job_key=None, visibility="전체공개"):
        if not isinstance(data, list) or not data:
            raise ValueError("Structured content elements are required")
        if visibility not in ("전체공개", "비공개"):
            raise ValueError("Unsupported visibility")
        all_images = [Path(p).resolve() for p in list(images) + list(footer_images or [])]
        if any(not p.is_file() for p in all_images):
            raise ValueError("One or more image files are missing")
        key = hashlib.sha256((job_key or json.dumps([title, data, [str(p) for p in all_images]],
                                                  ensure_ascii=False)).encode()).hexdigest()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with (STATE_DIR / "publisher.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.job_dir = STATE_DIR / key
            self.job_dir.mkdir(exist_ok=True)
            state_file = self.job_dir / "state.json"
            self.state = json.loads(state_file.read_text()) if state_file.exists() else {}
            if self.state.get("status") == "published":
                return self.state["url"]
            if self.state.get("commit_started"):
                raise PublishNeedsReview("PUBLISH_UNCERTAIN: 중복 방지를 위해 재발행 중지. "
                                         + self.state.get("url", str(state_file)))
            self._save(status="preparing", title=title, job_key=job_key,
                       manifest={"elements": data, "images": [str(p) for p in all_images],
                                 "tags": tags or [], "visibility": visibility})
            text_parts, links = [], []
            count = 0
            with AsideMCP(settings.aside_executable, settings.aside_profile,
                          settings.aside_host) as self.client:
                try:
                    self._open_editor()
                    self._js('await fr.locator(".se-title-text").click();'
                             'await bp.keyboard.insertText(' + json.dumps(title) + ');')
                    self._snapshot("title")
                    for element in data:
                        kind = element["type"]
                        log.info("Aside 작성: %s", kind)
                        if kind in ("text", "list"):
                            value = (element.get("content", "") if kind == "text" else
                                     "\n".join("• " + s for s in element["items"]))
                            self._text(value, element.get("bold", False), element.get("align", "center"))
                            text_parts.append(value)
                        elif kind == "divider":
                            self._focus_tail()
                            self._js('await fr.locator("button.se-insert-horizontal-line-default-toolbar-button").click();')
                            self._snapshot("divider")
                        elif kind == "image_group":
                            group = [all_images[i] for i in element["indices"]]
                            count += len(group)
                            self._images(group, count)
                        elif kind == "link":
                            self._link(element["text"], element["url"])
                            text_parts.append(element["text"])
                            links.append(element["url"])
                        else:
                            raise ValueError("Unsupported content type: " + kind)
                    editor = self._json('await fr.locator("article").innerText()')
                    if any(normalize(s) not in normalize(editor) for s in [title] + text_parts):
                        raise RuntimeError("EDITOR_VERIFY_FAILED: 본문 누락, 발행하지 않았습니다")
                    self._js('await fr.getByRole("button",{name:"발행",exact:true}).click();')
                    self._snapshot("publish-options")
                    category = self._json('await fr.getByRole("button",{name:"카테고리 목록 버튼"}).innerText()')
                    if settings.naver_blog_category not in category:
                        raise RuntimeError("CATEGORY_MISMATCH: 카테고리를 확인하세요")
                    self._js('await fr.locator("label").filter({hasText:/^' + visibility + '$/}).click();')
                    for tag in list(dict.fromkeys(t.lstrip("#") for t in (tags or [])))[:30]:
                        self._js('await fr.getByRole("combobox",{name:"태그 입력 (최대 30개)"}).fill('
                                 + json.dumps(tag) + '); await fr.getByRole("combobox",'
                                 '{name:"태그 입력 (최대 30개)"}).press("Enter");')
                    self._snapshot("ready-to-publish")
                    self._save(status="publishing", commit_started=True)
                    self._js('await fr.getByRole("button",{name:"발행",exact:true}).last().click();')
                    deadline = time.monotonic() + 90
                    while time.monotonic() < deadline:
                        self._snapshot("publish-wait")
                        url = self._json("bp.url()")
                        if valid_post_url(url, self.blog_id):
                            return self._verify(title, text_parts, count, links)
                        time.sleep(1)
                    raise PublishNeedsReview("PUBLISH_UNCERTAIN: 발행 결과 확인 필요")
                except Exception as exc:
                    self._save(status="needs_review" if self.state.get("commit_started") else "failed",
                               error=str(exc))
                    if self.state.get("commit_started") and not isinstance(exc, PublishNeedsReview):
                        raise PublishNeedsReview("PUBLISH_UNCERTAIN: " + str(exc)) from exc
                    raise

    def check_session(self):
        with AsideMCP(settings.aside_executable, settings.aside_profile,
                      settings.aside_host) as self.client:
            self._open_editor()
            return True, "Aside 로그인 및 대상 블로그 글쓰기 확인"
