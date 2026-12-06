"""联网工具：搜索（baidu→bing→sogou 降级）、抓正文、无头浏览器渲染，全走 stdlib + 本机 Chrome/Edge。"""

import re, subprocess, urllib.error, urllib.parse, urllib.request
from html import unescape
from pathlib import Path

from .. import config
from ..registry import tool

TIMEOUT, SEARCH_TIMEOUT, BROWSER_TIMEOUT = 30, 20, 90
BROWSER_WAIT = 3  # 页面脚本的虚拟时间预算（秒）
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
ENGINES = [  # baidu 在前：bing 常把广告/首页当结果返回，解析得出条数但全是垃圾，降级轮不到后面
    ("baidu", "https://www.baidu.com/s?wd=%s",
     re.compile(r'(?s)<h3[^>]*class="[^"]*\bt\b[^"]*"[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>')),
    ("bing", "https://cn.bing.com/search?q=%s",
     re.compile(r'(?s)<li class="b_algo".*?<h2[^>]*>\s*<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>')),
    ("sogou", "https://www.sogou.com/web?query=%s",
     re.compile(r'(?s)<h3[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>')),
]
CHROMES = [  # 本机浏览器按可能性排：先 Chrome 后 Edge，两个安装位置都试
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def _get(url: str, timeout: int | None = None) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})

    with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")


def _err(e: Exception) -> str:
    """HTTP 错误补上响应正文——拒绝原因常写在里面，str(e) 只有状态码。"""

    if isinstance(e, urllib.error.HTTPError):
        return f"{type(e).__name__}: {e}\n{e.read().decode('utf-8', 'replace')}"
    return f"{type(e).__name__}: {e}"


def _text(html: str, keep_links: bool = False) -> str:
    """HTML → 纯文本；keep_links 时把 <a> 变成「文字 <url>」。"""

    if keep_links:
        html = re.sub(r'(?is)<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', lambda m: f"{_text(m.group(2))} <{m.group(1)}>", html)
    html = re.sub(r"(?is)<(script|style|noscript|head).*?</\1>|<!--.*?-->", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>|</h[1-6]>", "\n", html)
    text = unescape(re.sub(r"(?s)<(?!\w+://)[^>]+>", " ", html)).replace("\xa0", " ")  # 放过 <http…>：那是上一步刚生成的链接
    text = re.sub(r"[ \t]{2,}", " ", text)
    return "\n".join(x.strip() for x in text.splitlines() if x.strip())


@tool("web_search", "联网搜索（baidu→bing→sogou 自动降级）", approve=False)
def web_search(query: str, limit: int | None = None) -> str:
    q = urllib.parse.quote(query)
    limit = limit if limit is not None else config.get("limits.web_search_limit")

    if not isinstance(limit, int) or limit < 1:  # 0 会让三个引擎都「解析0条」，最后甩锅给网络
        return f"ERROR limit 至少 1，收到 {limit!r}"
    tried, fallback = [], ""

    for name, tpl, rx in ENGINES:
        page = tpl % q

        try:
            html = _get(page, timeout=SEARCH_TIMEOUT)
        except Exception as e:
            tried.append(f"{name}: {_err(e)}")
            continue
        found = rx.findall(html)[:limit]

        if not found:
            tried.append(f"{name}:解析0条")
            continue
        out = f"[{name}] " + "\n".join(f"- {_text(t) or u}\n  {urllib.parse.urljoin(page, u)}" for u, t in found)  # 百度给的是 /link?url=… 相对地址

        if len(found) == 1 or len({u for u, _ in found}) > 1:  # 多条全指向同一个 URL：广告页或首页，不是真结果，换下一个引擎
            return out
        fallback = fallback or out
        tried.append(f"{name}:结果全是同一页")
    return fallback or "ERROR 搜索失败 " + ", ".join(tried) + "（本机网络可能受限）"


@tool("web_extract", "抓网页转纯文本（含链接）", approve=False)
def web_extract(url: str, char_limit: int | None = None) -> str:
    if not url.startswith(("http://", "https://")):  # 只接网址：本地文件走 read_file，这里不碰磁盘
        return f"ERROR 只接 http/https：{url}"
    try:
        html = _get(url)
    except Exception as e:
        return f"ERROR {_err(e)}"
    txt = _text(html, keep_links=True)
    char_limit = char_limit if char_limit is not None else config.get("limits.web_extract_chars")
    head = f"[共 {len(txt)} 字符，只回前 {char_limit}]\n" if len(txt) > char_limit else ""
    return head + txt[:char_limit]


@tool("browser_dom", "无头 Chrome 渲染后取 DOM 文本（只读，不做点击）", approve=False)
def browser_dom(url: str, wait: int | None = None, keep_links: bool = True) -> str:
    if not url.startswith(("http://", "https://")):  # 同上：file:// 不归浏览器管
        return f"ERROR 只接 http/https：{url}"
    wait = wait if wait is not None else BROWSER_WAIT
    ex = next((c for c in CHROMES if Path(c).exists()), None)

    if not ex: return "ERROR 未找到 Chrome/Edge"

    try:
        r = subprocess.run([ex, "--headless=new", "--disable-gpu", "--no-sandbox", f"--virtual-time-budget={wait * 1000}", "--dump-dom", url], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=BROWSER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"ERROR 渲染超时 {BROWSER_TIMEOUT}s"
    if not r.stdout.strip(): return f"ERROR 空 DOM {r.stderr}"
    return _text(r.stdout, keep_links=keep_links)
