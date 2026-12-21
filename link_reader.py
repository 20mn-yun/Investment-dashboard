"""텔레그램 글 속 링크 하나를 열어 본문을 읽는다 (조회 전용, 로그인·쿠키·유료 우회 없음).

read(url, max_chars=20000, pdf_max_pages=30, youtube=True)
  → {"kind", "status", "title", "body", "final_url", "reason", "chars", "truncated", "summarized", "images"}
  images = 네이버 블로그 본문(.se-main-container) 사진 수, 다른 종류는 0. youtube=False 면 유튜브 주소(리다이렉트 포함)를 읽지 않는다.
  kind   = article | pdf | naver_blog | youtube | unsupported
  status = ok | partial | failed
어떤 경우에도 예외를 밖으로 던지지 않는다. 텔레그램·tg_inbox 를 import 하지 않는다.
"""
import io
import ipaddress
import re
import socket
import time
from urllib.parse import parse_qs, urljoin, urlparse

import requests
import trafilatura
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
           "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"}
TIMEOUT = 15
MAX_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 10
MAX_CHARS = 20000
TRUNC_MARK = "\n\n…(본문이 길어 {:,}자에서 자름)"
PDF_MAX_PAGES = 30
PDF_MIN_CHARS = 200
YT_SUMMARY_MIN = 3000
YT_INPUT_MAX = 120000
YT_FALLBACK_MARK = "[요약 실패, 자막 원문]"
NO_YOUTUBE = "유튜브 주소는 읽지 않음(get_youtube_transcript 도구를 쓰세요)"
X_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com"}
NAVER_BLOG_HOSTS = {"blog.naver.com", "m.blog.naver.com"}
YT_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "youtube-nocookie.com"}

YT_SYSTEM = "너는 투자 방송·인터뷰 영상의 자막을 정리하는 편집자다. 자막에 있는 내용만 쓴다."
YT_PROMPT = """아래는 유튜브 영상 「{title}」({channel}, 길이 {duration})의 자막이다. 이 자막을 한국어로 정리하라.

규칙
1. 맨 위에 '결론' 소제목을 두고 영상 전체의 결론을 세 줄 이내로 적는다.
2. 그 아래는 영상에서 주제가 바뀌는 흐름대로 소제목을 나눈다. 순서를 바꾸거나 합치지 않는다.
3. 주제마다 다음을 빠뜨리지 않는다: 화자의 주장, 그 근거, 언급한 수치·종목·지수·가격·날짜, 주장의 전제 조건, 확신의 정도와 유보적 표현("~일 수도", "아직 모른다" 등).
4. 화자의 입장이 드러나는 핵심 발언은 짧게 큰따옴표로 그대로 인용한다.
5. 화자가 말하지 않은 해석, 배경지식, 전망, 평가를 보태지 않는다. 자막에서 확인되지 않는 이름·숫자는 쓰지 않는다.
6. 분량은 자막 글자 수({chars:,}자)의 30% 안팎(약 {target:,}자)으로 하고, 1,500자보다 짧게 줄이지 않는다.
7. 마크다운 소제목(##)과 글머리표만 쓰고, 서두 인사나 맺음말은 쓰지 않는다.

자막
{transcript}"""


def _result(kind, status, title="", body="", final_url="", reason="", summarized=False, max_chars=MAX_CHARS, images=0):
    body = (body or "").strip()
    truncated = len(body) > max_chars
    if truncated:
        body = body[:max_chars] + TRUNC_MARK.format(max_chars)
    return {"kind": kind, "status": status, "title": (title or "").strip(), "body": body, "final_url": final_url or "",
            "reason": reason or "", "chars": len(body), "truncated": truncated, "summarized": summarized, "images": images}


def _host(url):
    return (urlparse(url).hostname or "").lower().rstrip(".")


def _bare(host):
    return host[4:] if host.startswith("www.") else host


def _blocked_host(host):
    """localhost·사설·루프백·링크로컬·예약 대역이면 사유 문자열, 괜찮으면 None"""
    if not host:
        return "주소에 호스트가 없음"
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return "내부 주소 거절"
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return "도메인을 찾지 못함"
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return "내부 주소 거절"
    return None


def _kind_of(url):
    h = _bare(_host(url))
    if h in X_HOSTS:
        return "x"
    if h in YT_HOSTS or h.endswith(".youtube.com"):
        return "youtube"
    if h in NAVER_BLOG_HOSTS:
        return "naver_blog"
    return "web"


def _fetch(url):
    """리다이렉트를 한 단계씩 따라가며 각 주소를 검사한다. 반환 (response, content bytes, final_url, 오류 사유)"""
    sess = requests.Session()
    cur = url
    deadline = time.time() + TIMEOUT * 2
    for _ in range(MAX_REDIRECTS + 1):
        p = urlparse(cur)
        if p.scheme not in ("http", "https"):
            return None, b"", cur, "http·https 주소만 허용"
        bad = _blocked_host(_host(cur))
        if bad:
            return None, b"", cur, bad
        try:
            r = sess.get(cur, headers=HEADERS, timeout=TIMEOUT, allow_redirects=False, stream=True)
        except requests.Timeout:
            return None, b"", cur, "시간 초과(15초)"
        except requests.RequestException as e:
            return None, b"", cur, f"접속 실패({type(e).__name__})"
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("Location")
            r.close()
            if not loc:
                return None, b"", cur, f"리다이렉트 주소 없음(HTTP {r.status_code})"
            cur = urljoin(cur, loc)
            continue
        buf = bytearray()
        try:
            for chunk in r.iter_content(65536):
                buf += chunk
                if len(buf) > MAX_BYTES:
                    r.close()
                    return r, b"", cur, "응답이 10MB를 넘음"
                if time.time() > deadline:
                    r.close()
                    return r, b"", cur, "시간 초과(받는 중)"
        except requests.RequestException as e:
            return r, b"", cur, f"받는 중 끊김({type(e).__name__})"
        return r, bytes(buf), cur, ""
    return None, b"", cur, "리다이렉트가 너무 많음"


_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.I)


def _decode(content, ctype):
    """응답 헤더 charset → meta 선언 → utf-8 → 추정 순서. 헤더에 charset 이 없으면 ISO-8859-1 로 가정하지 않는다."""
    cands = []
    m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_\-]+)", ctype or "", re.I)
    if m:
        cands.append(m.group(1))
    m = _META_CHARSET.search(content[:8192])
    if m:
        cands.append(m.group(1).decode("ascii", "ignore"))
    cands.append("utf-8")
    for enc in cands:
        enc = {"ks_c_5601-1987": "cp949", "euc-kr": "cp949", "x-windows-949": "cp949"}.get(enc.lower(), enc)
        try:
            return content.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    try:
        from charset_normalizer import from_bytes
        best = from_bytes(content).best()
        if best is not None:
            return str(best)
    except Exception:
        pass
    return content.decode("utf-8", "replace")


def _norm(s):
    return re.sub(r"[\W_]+", "", s or "")


def _meta(soup, prop):
    t = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
    return (t.get("content") or "").strip() if t else ""


def _is_pdf(r, content):
    return "pdf" in (r.headers.get("Content-Type") or "").lower() or content[:5].startswith(b"%PDF")


def _read_pdf(content, final_url, max_chars=MAX_CHARS, pdf_max_pages=PDF_MAX_PAGES):
    try:
        import pdfplumber
        parts, title = [], ""
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            title = str((pdf.metadata or {}).get("Title") or "").strip()
            for page in pdf.pages[:pdf_max_pages]:
                parts.append(page.extract_text() or "")
        text = "\n".join(p for p in parts if p.strip())
    except Exception as e:
        return _result("pdf", "failed", final_url=final_url, reason=f"PDF 읽기 실패({type(e).__name__})", max_chars=max_chars)
    title = title or urlparse(final_url).path.rsplit("/", 1)[-1]
    if len(text.strip()) < PDF_MIN_CHARS:
        return _result("pdf", "failed", title=title, final_url=final_url, reason=f"PDF 글자가 {PDF_MIN_CHARS}자 미만(스캔 이미지일 수 있음)", max_chars=max_chars)
    return _result("pdf", "ok", title=title, body=text, final_url=final_url, max_chars=max_chars)


def _read_article(r, content, final_url, max_chars=MAX_CHARS):
    if r.status_code != 200:
        return _result("article", "failed", final_url=final_url, reason=f"HTTP {r.status_code}(접속 차단 또는 로그인·구독 필요)", max_chars=max_chars)
    html = _decode(content, r.headers.get("Content-Type"))
    soup = BeautifulSoup(html, "lxml")
    og_title = _meta(soup, "og:title")
    og_desc = _meta(soup, "og:description")
    title = og_title or (soup.title.get_text(" ", strip=True) if soup.title else "")
    body = trafilatura.extract(html, url=final_url) or ""
    reason = ""
    if body and og_desc:
        key = _norm(og_desc)[:20]
        if key and key not in _norm(body):
            body, reason = "", "추출 본문이 소개 문구와 맞지 않아 버림(사이드바 의심)"
    if body:
        return _result("article", "ok", title=title, body=body, final_url=final_url, max_chars=max_chars)
    if og_title or og_desc:
        return _result("article", "partial", title=title, body=og_desc, final_url=final_url,
                       reason=reason or "본문 추출 실패, 제목·소개 문구만", max_chars=max_chars)
    return _result("article", "failed", title=title, final_url=final_url, reason=reason or "본문을 찾지 못함(자바스크립트 페이지일 수 있음)", max_chars=max_chars)


def _naver_mobile(url):
    p = urlparse(url)
    q = parse_qs(p.query)
    if q.get("blogId") and q.get("logNo"):
        return f"https://m.blog.naver.com/{q['blogId'][0]}/{q['logNo'][0]}"
    parts = [x for x in p.path.split("/") if x]
    if len(parts) >= 2 and parts[1].isdigit():
        return f"https://m.blog.naver.com/{parts[0]}/{parts[1]}"
    return None


def _read_naver_blog(url, max_chars=MAX_CHARS):
    mob = _naver_mobile(url)
    if not mob:
        return _result("naver_blog", "failed", final_url=url, reason="블로그 글 주소 형태가 아님(아이디·글번호 없음)", max_chars=max_chars)
    r, content, final, err = _fetch(mob)
    if err:
        return _result("naver_blog", "failed", final_url=final, reason=err, max_chars=max_chars)
    if r.status_code != 200:
        return _result("naver_blog", "failed", final_url=final, reason=f"HTTP {r.status_code}", max_chars=max_chars)
    html = _decode(content, r.headers.get("Content-Type"))
    soup = BeautifulSoup(html, "lxml")
    title = _meta(soup, "og:title") or (soup.title.get_text(" ", strip=True) if soup.title else "")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    node = soup.select_one(".se-main-container")
    images = len(node.select("img.se-image-resource")) if node else 0
    body = node.get_text("\n", strip=True) if node else (trafilatura.extract(html, url=final) or "")
    if not body:
        return _result("naver_blog", "failed", title=title, final_url=final, reason="본문 영역을 찾지 못함", max_chars=max_chars, images=images)
    return _result("naver_blog", "ok", title=title, body=body, final_url=final, max_chars=max_chars, images=images)


def _read_youtube(url):
    try:
        import youtube_transcript
        data, _, err = youtube_transcript.get(url)
    except Exception as e:
        return _result("youtube", "failed", final_url=url, reason=f"자막 조회 오류({type(e).__name__})")
    if not data:
        return _result("youtube", "failed", final_url=url, reason=(err[1] if err else "자막을 얻지 못함"))
    text = data.get("text") or ""
    title = data.get("title") or ""
    final = f"https://www.youtube.com/watch?v={data.get('video_id')}" if data.get("video_id") else url
    if not text.strip():
        return _result("youtube", "failed", title=title, final_url=final, reason="자막이 비어 있음")
    if len(text) < YT_SUMMARY_MIN:
        return _result("youtube", "ok", title=title, body=text, final_url=final)
    src = text[:YT_INPUT_MAX]
    prompt = YT_PROMPT.format(title=title, channel=data.get("channel") or "-",
                              duration=youtube_transcript.duration_text(data.get("duration_sec")),
                              chars=len(src), target=max(1500, int(len(src) * 0.3)), transcript=src)
    try:
        import llm_client
        res = llm_client.complete("tg_link_youtube", prompt, system=YT_SYSTEM, max_tokens=16000)
        summary = (res.text or "").strip() if res.ok else ""
        why = "" if summary else (res.error or "빈 응답")
    except Exception as e:
        summary, why = "", f"{type(e).__name__}"
    if summary:
        return _result("youtube", "ok", title=title, body=summary, final_url=final, summarized=True)
    return _result("youtube", "ok", title=title, body=YT_FALLBACK_MARK + "\n" + text[:MAX_CHARS - len(YT_FALLBACK_MARK) - 1], final_url=final,
                   reason=f"요약 실패, 자막 원문({str(why)[:80]})")


def read(url, max_chars=MAX_CHARS, pdf_max_pages=PDF_MAX_PAGES, youtube=True):
    """링크 하나를 읽어 결과 dict 를 돌려준다. 예외를 던지지 않는다. 인자를 안 주면 본문 20,000자·PDF 30쪽."""
    try:
        url = (url or "").strip()
        if urlparse(url).scheme not in ("http", "https"):
            return _result("unsupported", "failed", final_url=url, reason="http·https 주소만 허용", max_chars=max_chars)
        kind = _kind_of(url)
        if kind == "x":
            return _result("unsupported", "failed", final_url=url, reason="엑스 링크는 읽지 않음", max_chars=max_chars)
        if kind == "youtube":
            return _read_youtube(url) if youtube else _result("youtube", "failed", final_url=url, reason=NO_YOUTUBE, max_chars=max_chars)
        if kind == "naver_blog":
            return _read_naver_blog(url, max_chars)
        r, content, final, err = _fetch(url)
        if err:
            return _result("article", "failed", final_url=final, reason=err, max_chars=max_chars)
        fk = _kind_of(final)
        if fk == "x":
            return _result("unsupported", "failed", final_url=final, reason="엑스 링크는 읽지 않음", max_chars=max_chars)
        if fk == "youtube":
            return _read_youtube(final) if youtube else _result("youtube", "failed", final_url=final, reason=NO_YOUTUBE, max_chars=max_chars)
        if fk == "naver_blog":
            return _read_naver_blog(final, max_chars)
        if _is_pdf(r, content):
            return _read_pdf(content, final, max_chars, pdf_max_pages)
        ctype = (r.headers.get("Content-Type") or "").lower()
        if ctype and not any(t in ctype for t in ("html", "xml", "text/plain")):
            return _result("unsupported", "failed", final_url=final, reason=f"읽지 않는 형식({ctype.split(';')[0]})", max_chars=max_chars)
        return _read_article(r, content, final, max_chars)
    except Exception as e:
        return _result("unsupported", "failed", final_url=url if isinstance(url, str) else "", reason=f"내부 오류({type(e).__name__})", max_chars=max_chars)
