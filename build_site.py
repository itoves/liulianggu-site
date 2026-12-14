"""静态站生成器：把 output/*/index.md 渲染成可直接部署的静态 HTML 站点。

用法:
  python build_site.py                 # 用 config.yaml 里的 site.url 构建
  python build_site.py --domain https://你的域名.com   # 覆盖域名（部署时用真实域名）

产出: site/ 目录，包含 index.html、文章页、style.css、robots.txt、sitemap.xml。
本地预览: python -m http.server 8000 -d site
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import datetime
from html import escape
from pathlib import Path

import markdown as md_lib
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = PROJECT_ROOT / "output"
SITE_DIR = PROJECT_ROOT / "site"

MD = md_lib.Markdown(extensions=["tables", "fenced_code", "toc"])


# ---------------- 数据读取 ----------------

DEFAULT_SITE = {
    "name": "流量谷",
    "url": "https://liulianggu.site",
    "language": "zh-CN",
    "timezone": "Asia/Shanghai",
    "tagline": "免费在线计算工具与实用指南，覆盖理财、装修、母婴、健康等生活场景。",
}


def read_config() -> dict:
    """读取站点配置：内置默认 ← site.yaml（入库）← config.yaml（本地，含密钥，优先级最高）。

    config.yaml 里有 API Key，被 .gitignore 排除，CI 构建时并不存在。
    若只依赖它，线上页面的站点名/og:site_name/JSON-LD publisher 会退回默认值，
    因此站点信息必须同时落在已入库的 site.yaml 里。
    """
    cfg: dict = {"site": dict(DEFAULT_SITE)}
    for fname in ("site.yaml", "config.yaml"):  # 后者覆盖前者
        path = PROJECT_ROOT / fname
        if not path.exists():
            continue
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded.get("site"), dict):
            cfg["site"].update({k: v for k, v in loaded["site"].items() if v is not None})
        for key, val in loaded.items():
            if key != "site":
                cfg[key] = val
    return cfg


def read_articles() -> list[dict]:
    articles = []
    for md_file in sorted(OUTPUT_DIR.glob("*/index.md")):
        text = md_file.read_text(encoding="utf-8")
        if not text.startswith("---"):
            continue
        end = text.find("\n---", 3)
        if end == -1:
            continue
        meta = yaml.safe_load(text[3:end]) or {}
        body = text[end + 4 :].strip()
        if not meta.get("slug"):
            continue
        articles.append({"meta": meta, "body_md": body})
    # 按日期倒序
    articles.sort(key=lambda a: a["meta"].get("date", ""), reverse=True)
    return articles


def load_registry() -> dict:
    """读取 tools/registry.json（工具站配置）。缺失时返回空字典。"""
    reg_path = PROJECT_ROOT / "tools" / "registry.json"
    if reg_path.exists():
        try:
            return json.loads(reg_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def copy_tool_assets(site_dir: Path) -> None:
    """把工具引擎与配置复制到 site/assets，供浏览器加载。"""
    assets = site_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    src = PROJECT_ROOT / "tools" / "tools.js"
    if src.exists():
        shutil.copyfile(src, assets / "tools.js")
    reg = PROJECT_ROOT / "tools" / "registry.json"
    if reg.exists():
        shutil.copyfile(reg, assets / "registry.json")


def load_verification_head() -> str:
    """读取 verification.json，生成搜索引擎验证 meta 与 AdSense 脚本，注入每个页面 <head>。

    字段（留空则不注入）：
      google  - Google Search Console 的 content（meta google-site-verification）
      bing    - Bing Webmaster 的 content（meta msvalidate.01）
      baidu   - 百度搜索资源平台的 content（meta baidu-site-verification）
      adsense - AdSense 客户端 ID，如 ca-pub-XXXXXXXXXXXXXX（注入广告脚本）
    """
    vp = PROJECT_ROOT / "verification.json"
    if not vp.exists():
        return ""
    try:
        v = json.loads(vp.read_text(encoding="utf-8"))
    except Exception:
        return ""
    tags = []
    if v.get("google"):
        tags.append(f'<meta name="google-site-verification" content="{escape(str(v["google"]))}">')
    if v.get("bing"):
        tags.append(f'<meta name="msvalidate.01" content="{escape(str(v["bing"]))}">')
    if v.get("baidu"):
        tags.append(f'<meta name="baidu-site-verification" content="{escape(str(v["baidu"]))}">')
    if v.get("adsense"):
        tags.append(
            '<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js'
            f'?client={escape(str(v["adsense"]))}" crossorigin="anonymous"></script>'
        )
    return "\n".join(tags)


# ---------------- 变现位（广告 / CPA） ----------------

_MONETIZATION: dict | None = None


def load_monetization() -> dict:
    """读取 monetization.json（变现位配置），进程内缓存一次。

    结构：
      adsense.slot_in_article / adsense.slot_bottom —— AdSense 广告单元 slot ID；
        广告客户端 ID 统一取自 verification.json 的 adsense 字段，避免两处维护。
      cpa.<分类> —— {"title","text","cta","url"}，url 留空则整块不渲染。

    设计原则：**留空即不渲染**。默认配置下页面 HTML 与不加变现位时完全一致，
    不会出现空盒子、占位灰块，也不会影响现有布局与 SEO。
    """
    global _MONETIZATION
    if _MONETIZATION is not None:
        return _MONETIZATION
    path = PROJECT_ROOT / "monetization.json"
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    _MONETIZATION = data if isinstance(data, dict) else {}
    return _MONETIZATION


def adsense_client() -> str:
    """从 verification.json 取 AdSense 客户端 ID。"""
    vp = PROJECT_ROOT / "verification.json"
    if not vp.exists():
        return ""
    try:
        return str((json.loads(vp.read_text(encoding="utf-8")) or {}).get("adsense") or "")
    except Exception:
        return ""


def indexnow_key() -> str:
    """从 verification.json 取 IndexNow key（32 位十六进制）。

    没有 key 就不生成密钥文件、也不推送——功能等价于关闭。
    key 必须提交进仓库：CI 构建时才能把 <key>.txt 写进产物。
    """
    vp = PROJECT_ROOT / "verification.json"
    if not vp.exists():
        return ""
    try:
        key = str((json.loads(vp.read_text(encoding="utf-8")) or {}).get("indexnow") or "").strip()
    except Exception:
        return ""
    return key if re.fullmatch(r"[0-9a-f]{32}", key) else ""


def render_ad_slot(which: str) -> str:
    """渲染一个 AdSense 单元。client 或 slot 缺失时返回空字符串。"""
    client = adsense_client()
    slot = str(((load_monetization().get("adsense") or {}).get(which)) or "").strip()
    if not client or not slot:
        return ""
    return (
        '<div class="ad-slot"><span class="ad-tag">广告</span>'
        '<ins class="adsbygoogle" style="display:block"'
        f' data-ad-client="{escape(client)}" data-ad-slot="{escape(slot)}"'
        ' data-ad-format="auto" data-full-width-responsive="true"></ins></div>'
        "<script>(adsbygoogle=window.adsbygoogle||[]).push({});</script>"
    )


def render_cpa_block(category: str) -> str:
    """渲染与文章分类对应的合作推广块（CPA / 线索）。url 为空则不渲染。

    合规要点：带「推广」标识 + rel="sponsored nofollow"，避免被判定为隐藏广告。
    """
    item = ((load_monetization().get("cpa") or {}).get(category) or {})
    url = str(item.get("url") or "").strip()
    if not url:
        return ""
    title = escape(str(item.get("title") or ""))
    text = escape(str(item.get("text") or ""))
    cta = escape(str(item.get("cta") or "了解详情"))
    head = f'<div class="cpa-head"><strong>{title}</strong><span class="cpa-tag">推广</span></div>' if title else ""
    body = f"<p>{text}</p>" if text else ""
    return (
        f'<aside class="cpa">{head}{body}'
        f'<a class="cta" href="{escape(url)}" target="_blank" rel="sponsored nofollow noopener">{cta}</a>'
        "</aside>"
    )


# ---------------- 渲染 ----------------

def render_article_html(article: dict) -> str:
    """Markdown 正文转 HTML，并给 h2/h3 加锚点。"""
    MD.reset()
    # <!--af--> 是 answer_first.py 的幂等标记，渲染前剔除，避免进 HTML
    html = MD.convert(article["body_md"].replace("<!--af-->", ""))
    # 给标题加锚点 id（toc 扩展已生成 id，只需包一层）
    for level in (2, 3):
        pattern = re.compile(rf"<h{level}>(.*?)</h{level}>", re.S)
        html = pattern.sub(
            lambda m: f'<h{level} id="{_slug_id(m.group(1))}">{m.group(1)}</h{level}>', html
        )
    return html


def _slug_id(text: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text).strip("-").lower()
    return s[:60] or "sec"


def page_wrap(title: str, content_html: str, site: dict, canonical: str = "", description: str = "",
              extra_head: str = "", active: str = "") -> str:
    site_url = site["url"].rstrip("/")
    return f"""<!DOCTYPE html>
<html lang="{site.get('language', 'zh-CN')}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
{('<meta name="description" content="' + escape(description) + '">') if description else ""}
{('<link rel="canonical" href="' + escape(canonical) + '">') if canonical else ""}
<meta property="og:title" content="{escape(title)}">
<meta property="og:type" content="website">
<meta property="og:url" content="{escape(canonical or site_url)}">
<meta property="og:site_name" content="{escape(site.get('name', ''))}">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/style.css">
{load_verification_head()}
{extra_head}
</head>
<body>
<header class="site-header">
  <div class="container header-inner">
    <a class="logo" href="/">{escape(site.get('name', '流量谷'))}</a>
    <nav>
      <a href="/" class="{('active' if active == 'home' else '')}">首页</a>
      <a href="/#categories">分类</a>
      <a href="/about/" class="{('active' if active == 'about' else '')}">关于</a>
    </nav>
  </div>
</header>
<main class="container">{content_html}</main>
<footer class="site-footer">
  <div class="container">
    <p>&copy; {datetime.now().year} {escape(site.get('name', '流量谷'))} · 内容均为原创，仅供学习参考</p>
    <p><a href="/all/">全部内容</a> · <a href="/about/">关于本站</a> · <a href="/sitemap.xml">sitemap</a> · <a href="/robots.txt">robots</a> · <a href="/privacy/">隐私政策</a></p>
  </div>
</footer>
</body>
</html>"""


# 分类归一化（历史遗留的英文分类 -> 中文）与配色
CAT_FIX = {"converter": "工具", "guide": "站长", "faq": "工具"}
CAT_COLORS = [
    "#2563eb", "#0891b2", "#059669", "#d97706", "#dc2626", "#7c3aed",
    "#db2777", "#0d9488", "#65a30d", "#ea580c", "#4f46e5", "#b45309",
    "#0369a1", "#9333ea",
]


def _norm_cat(name: str) -> str:
    raw = (name or "").strip()
    return CAT_FIX.get(raw.lower(), raw or "未分类")


HOME_SEARCH_JS = """<script>(function(){
var q=document.getElementById('q'),nr=document.getElementById('nores');if(!q)return;
q.addEventListener('input',function(){
var v=q.value.trim().toLowerCase(),total=0;
document.querySelectorAll('.cat-section').forEach(function(s){var n=0;
s.querySelectorAll('.card').forEach(function(c){
var ok=!v||(c.getAttribute('data-search')||'').toLowerCase().indexOf(v)>=0;
c.style.display=ok?'':'none';if(ok)n++;});
s.style.display=n?'':'none';total+=n;});
if(nr){nr.style.display=total?'none':'block';}
});
})();</script>"""


def render_home(articles: list[dict], site: dict, registry: dict | None = None) -> str:
    """首页：渐变 hero + 搜索 + 分类快捷跳转 + 按分类分组的卡片网格。"""
    registry = registry or {}

    groups: dict[str, list[dict]] = {}
    for a in articles:
        groups.setdefault(_norm_cat(a["meta"].get("category")), []).append(a)
    order = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    color_of = {c: CAT_COLORS[i % len(CAT_COLORS)] for i, (c, _) in enumerate(order)}

    tool_n = sum(
        1 for a in articles if registry.get((a["meta"].get("keyword") or "").strip())
    )

    if not order:
        return (
            '<section class="hero"><h1>' + escape(site.get("name", "流量谷")) + "</h1>"
            '<p class="tagline">' + escape(site.get("tagline", "")) + "</p></section>"
            '<p class="empty">还没有文章。先运行 <code>python main.py generate --count 5</code> 生成内容。</p>'
        )

    chips = "\n".join(
        f'<a class="chip" href="#cat-{i}">{escape(c)}<span>{len(items)}</span></a>'
        for i, (c, items) in enumerate(order)
    )

    sections = []
    for i, (cat, items) in enumerate(order):
        cards = []
        for a in items:
            m = a["meta"]
            kw = (m.get("keyword") or "").strip()
            has_tool = bool(registry.get(kw))
            summary = (m.get("summary") or "")[:62]
            search = " ".join(
                [str(m.get("title", "")), str(m.get("summary", "")), kw, cat]
            )
            flag = '<span class="tool-flag">⚡ 可在线计算</span>' if has_tool else ""
            cards.append(
                f'<article class="card" data-search="{escape(search)}">'
                f'<a class="card-link" href="/{m["slug"]}/">'
                f'<div class="card-top">'
                f'<span class="badge" style="background:{color_of[cat]}">{escape(cat)}</span>'
                f"{flag}</div>"
                f"<h3>{escape(m['title'])}</h3>"
                f"<p>{escape(summary)}…</p>"
                f"<time>{escape(str(m.get('date', '')))}</time>"
                "</a></article>"
            )
        sections.append(
            f'<section class="cat-section" id="cat-{i}">'
            f'<div class="cat-head" style="--c:{color_of[cat]}"><h2>{escape(cat)}</h2>'
            f'<span class="cat-count">{len(items)} 篇</span></div>'
            f'<div class="grid">{"".join(cards)}</div></section>'
        )

    stats = (
        f'<div class="stats">'
        f'<span><b>{len(articles)}</b>篇内容</span>'
        f'<span><b>{tool_n}</b>个在线工具</span>'
        f'<span><b>{len(order)}</b>个分类</span>'
        f"</div>"
    )

    return (
        f'<section class="hero">'
        f'<h1>{escape(site.get("name", "流量谷"))}</h1>'
        f'<p class="tagline">{escape(site.get("tagline", "小而实用的在线工具与实用指南，全部免费使用。"))}</p>'
        f"{stats}"
        f'<input id="q" class="search" type="search" autocomplete="off" '
        f'placeholder="搜索工具或文章，如 BMI、房贷、单位换算…" aria-label="搜索站内内容">'
        f"</section>"
        f'<nav class="chips" id="categories" aria-label="分类快捷跳转">{chips}</nav>'
        + "".join(sections)
        + '<p class="no-result" id="nores" style="display:none">没有找到匹配的内容，换个关键词试试。</p>'
        + HOME_SEARCH_JS
    )


def pick_related(article: dict, articles: list[dict], limit: int = 4) -> list[dict]:
    """挑选相关文章：同分类优先，不足则用最新文章补齐。排除自身。

    内链价值：此前 59 篇文章横向零链接（每篇只链回首页），爬虫深度=2、
    主题簇（topical cluster）也无法形成。这里补上同簇互链。
    """
    me = article["meta"]["slug"]
    cat = _norm_cat(article["meta"].get("category", ""))
    same = [a for a in articles
            if a["meta"]["slug"] != me and _norm_cat(a["meta"].get("category", "")) == cat]
    chosen = same[:limit]
    if len(chosen) < limit:
        chosen_slugs = {a["meta"]["slug"] for a in chosen} | {me}
        rest = sorted(
            (a for a in articles if a["meta"]["slug"] not in chosen_slugs),
            key=lambda x: x["meta"].get("date", ""), reverse=True,
        )
        chosen += rest[: limit - len(chosen)]
    return chosen


def render_related(article: dict, articles: list[dict], registry: dict) -> str:
    items = pick_related(article, articles)
    if not items:
        return ""
    lis = []
    for a in items:
        m = a["meta"]
        kw = (m.get("keyword") or "").strip()
        flag = ' <span class="all-flag">⚡工具</span>' if registry.get(kw) else ""
        lis.append(f'<li><a href="/{m["slug"]}/">{escape(m["title"])}</a>{flag}</li>')
    return (
        '<section class="related"><h2>相关阅读</h2>'
        f'<ul class="rel-list">{"".join(lis)}</ul>'
        f'<p class="rel-more"><a href="/all/">查看全部 {len(articles)} 篇内容 →</a></p></section>'
    )


def render_article_page(article: dict, site: dict, registry: dict | None = None,
                        articles: list[dict] | None = None) -> str:
    meta = article["meta"]
    body_html = render_article_html(article)
    site_url = site["url"].rstrip("/")
    canonical = f"{site_url}/{meta['slug']}/"

    # 工具注入：若本页 keyword 在 registry 中，则在正文顶部放置可交互工具
    tool_cfg = (registry or {}).get(meta.get("keyword"))
    widget_html = ""
    tool_script = ""
    if tool_cfg:
        widget_html = f'<div class="tool-widget" data-tool-keyword="{escape(meta["keyword"])}"></div>'
        tool_script = (
            '<script type="module">'
            "import {autoMount} from '/assets/tools.js';"
            "fetch('/assets/registry.json').then(r=>r.json()).then(reg=>autoMount(reg)).catch(()=>{});"
            "</script>"
        )

    json_ld = meta.get("json_ld") or {}
    if not json_ld:
        json_ld = {
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": meta["title"],
            "description": meta.get("summary", ""),
            "datePublished": meta.get("date", ""),
            "author": {"@type": "Organization", "name": site.get("name", "")},
        }
    # 作者/发布者实体指向关于页：让 Google 能把「谁写的」落到一个可查的页面上（E-E-A-T）
    about_url = f"{site['url'].rstrip('/')}/about/"
    for _k in ("author", "publisher"):
        _node = json_ld.get(_k)
        if isinstance(_node, dict) and not _node.get("url"):
            _node["url"] = about_url

    # 有工具的页面补充 SoftwareApplication 结构化数据（增强富媒体机会）
    if tool_cfg:
        app_ld = {
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": meta["title"],
            "applicationCategory": "UtilityApplication",
            "operatingSystem": "Web",
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "CNY"},
        }
        json_ld = [json_ld, app_ld] if not isinstance(json_ld, list) else json_ld + [app_ld]
    ld_block = "".join(
        '<script type="application/ld+json">' + json.dumps(x, ensure_ascii=False) + "</script>"
        for x in (json_ld if isinstance(json_ld, list) else [json_ld])
    )

    # 变现位：留空即不渲染（见 load_monetization 说明）
    cpa_html = render_cpa_block(meta.get("category", ""))
    ad_top = render_ad_slot("slot_in_article")
    ad_bottom = render_ad_slot("slot_bottom")

    tags = "".join(f'<span class="tag">{escape(t)}</span>' for t in (meta.get("tags") or []))
    content = f"""
<nav class="breadcrumb"><a href="/">首页</a> <span>/</span> <span>{escape(meta.get('category', '文章'))}</span></nav>
<article class="post">
  <header>
    <h1>{escape(meta['title'])}</h1>
    <div class="post-meta"><time>{meta.get('date', '')}</time>{tags}</div>
  </header>
  <div class="post-body">{widget_html}{cpa_html}{ad_top}{body_html}{ad_bottom}</div>
</article>
{render_related(article, articles or [], registry or {})}"""
    return page_wrap(meta["title"], content, site, canonical=canonical,
                     description=meta.get("summary", ""), extra_head=ld_block + tool_script)


# ---------------- 站点文件 ----------------

STYLE_CSS = """:root{--bg:#f6f7f9;--card:#fff;--ink:#1f2937;--muted:#6b7280;--accent:#2563eb;--line:#e5e7eb}
*{box-sizing:border-box}
body{margin:0;font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif;background:var(--bg);color:var(--ink);line-height:1.7}
.container{max-width:960px;margin:0 auto;padding:0 20px}
.site-header{background:#fff;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:10}
.header-inner{display:flex;align-items:center;justify-content:space-between;height:60px}
.logo{font-size:19px;font-weight:700;color:var(--ink);text-decoration:none}
nav a{margin-left:18px;color:var(--muted);text-decoration:none}
nav a:hover,nav a.active{color:var(--accent)}
/* ---- 首页 hero / 搜索 / 分类导航 ---- */
.hero{text-align:center;padding:44px 24px 30px;margin:26px 0 6px;border-radius:18px;border:1px solid #e6ecff;
background:
radial-gradient(900px 280px at 18% -25%,rgba(37,99,235,.12),transparent 62%),
radial-gradient(760px 280px at 86% -10%,rgba(217,119,6,.12),transparent 62%),
linear-gradient(135deg,#eef4ff 0%,#f7f8ff 45%,#fff7ed 100%)}
.hero h1{font-size:34px;margin:0 0 8px;letter-spacing:.5px}
.hero .tagline{margin:6px 0 18px;color:var(--muted);font-size:15px}
.stats{display:flex;justify-content:center;flex-wrap:wrap;gap:10px;margin-bottom:18px}
.stats span{background:rgba(255,255,255,.92);border:1px solid #e3e9f7;border-radius:999px;
padding:6px 16px;font-size:13px;color:var(--muted);box-shadow:0 1px 2px rgba(16,24,40,.04)}
.stats b{color:var(--accent);font-size:16px;margin-right:4px}
.search{display:block;width:100%;max-width:460px;margin:0 auto;padding:12px 18px;font-size:15px;
font-family:inherit;border:1px solid #dbe3f5;border-radius:999px;background:#fff;color:var(--ink);
outline:none;box-shadow:0 2px 10px rgba(37,99,235,.06)}
.search:focus{border-color:var(--accent);box-shadow:0 3px 14px rgba(37,99,235,.18)}
.chips{display:flex;flex-wrap:wrap;gap:8px;justify-content:center;margin:20px 0 4px}
.chip{display:inline-flex;align-items:center;gap:6px;margin:0;padding:6px 8px 6px 14px;border-radius:999px;
background:#fff;border:1px solid var(--line);color:#374151;text-decoration:none;font-size:13px;
transition:transform .15s,border-color .15s,color .15s}
.chip:hover{border-color:var(--accent);color:var(--accent);transform:translateY(-1px)}
.chip span{background:#f1f5f9;border-radius:999px;padding:0 6px;font-size:11px;color:var(--muted)}
.no-result{text-align:center;color:var(--muted);padding:40px 0 60px}
/* ---- 分类区块与卡片 ---- */
.cat-section{margin:32px 0 0;scroll-margin-top:78px}
.cat-head{display:flex;align-items:center;gap:10px;margin:0 0 14px}
.cat-head h2{font-size:20px;margin:0;padding-left:12px;position:relative}
.cat-head h2::before{content:"";position:absolute;left:0;top:5px;bottom:5px;width:4px;border-radius:4px;background:var(--c,var(--accent))}
.cat-count{font-size:12px;color:var(--muted);background:#f3f4f6;border-radius:999px;padding:2px 9px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:16px;margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;transition:transform .15s,box-shadow .15s}
.card:hover{transform:translateY(-2px);box-shadow:0 6px 18px rgba(0,0,0,.07);border-color:#cfdcf5}
.card-link{display:block;padding:18px;text-decoration:none;color:inherit}
.card-top{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px}
.card h3{margin:6px 0;font-size:17px;color:var(--ink);line-height:1.45}
.card p{margin:0 0 10px;color:var(--muted);font-size:14px;min-height:44px}
.card time{color:var(--muted);font-size:13px}
.badge{display:inline-block;background:var(--accent);color:#fff;font-size:12px;padding:2px 9px;border-radius:999px}
.tool-flag{display:inline-block;font-size:11px;color:#b45309;background:#fffbeb;border:1px solid #fde68a;border-radius:999px;padding:2px 8px}
.empty{color:var(--muted)}
.breadcrumb{font-size:13px;color:var(--muted);margin:24px 0 8px}
.breadcrumb a{color:var(--accent);text-decoration:none}
.post{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:28px 32px;margin-bottom:24px}
.post h1{font-size:26px;margin:0 0 10px}
.post-meta{color:var(--muted);font-size:13px;margin-bottom:16px;display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.tag{background:#f3f4f6;padding:2px 8px;border-radius:999px}
.post-body h2{font-size:21px;margin:26px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.post-body h3{font-size:17px;margin:20px 0 8px}
.post-body table{border-collapse:collapse;width:100%;margin:14px 0;font-size:14px}
.post-body th,.post-body td{border:1px solid var(--line);padding:8px 10px;text-align:left}
.post-body th{background:#f9fafb}
.post-body blockquote{margin:14px 0;padding:10px 16px;border-left:4px solid var(--accent);background:#eff6ff;color:#374151}
.post-body code{background:#f3f4f6;padding:2px 5px;border-radius:4px;font-size:13px}
.post-body a{color:var(--accent)}
.post-body blockquote{margin:0 0 26px;padding:16px 20px;background:#f0f7ff;border-left:4px solid var(--accent);border-radius:0 10px 10px 0;color:var(--ink);font-size:15px}
.post-body blockquote p{margin:0 0 10px;line-height:1.75}
.post-body blockquote p:last-child{margin-bottom:0}
.post-body blockquote ul{margin:6px 0 0;padding-left:20px}
.post-body blockquote li{margin:4px 0;line-height:1.7}
.post-body blockquote strong{color:#1d4ed8}
.related{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px 28px;margin-bottom:40px}
.related h2{font-size:18px;margin:0 0 12px}
.rel-list{list-style:none;padding:0;margin:0;columns:2;column-gap:28px}
.rel-list>li{margin:6px 0;font-size:14px;break-inside:avoid}
.rel-list a{color:var(--ink);text-decoration:none}
.rel-list a:hover{color:var(--accent);text-decoration:underline}
.rel-more{margin:14px 0 0;font-size:14px}
.rel-more a{color:var(--accent);text-decoration:none}
.site-footer{border-top:1px solid var(--line);background:#fff;color:var(--muted);font-size:13px;padding:26px 0;margin-top:40px}
.site-footer p{margin:4px 0}
.site-footer a{color:var(--accent);text-decoration:none}
.tool-widget{background:linear-gradient(135deg,#eff6ff,#f9fafb);border:1px solid var(--line);border-radius:14px;padding:22px 24px;margin:8px 0 26px}
.tool-head strong{display:block;font-size:18px;color:var(--ink);margin-bottom:4px}
.tool-head p{margin:0 0 14px;color:var(--muted);font-size:14px}
.tool-form{display:flex;flex-wrap:wrap;gap:14px 18px;align-items:flex-end}
.field{display:flex;flex-direction:column;gap:5px;min-width:130px;flex:1 1 130px}
.field label{font-size:13px;color:var(--muted)}
.field input,.field select{padding:9px 10px;border:1px solid var(--line);border-radius:8px;font-size:15px;background:#fff;color:var(--ink)}
.tool-btn{background:var(--accent);color:#fff;border:none;border-radius:8px;padding:10px 22px;font-size:15px;cursor:pointer;height:40px}
.tool-btn:hover{filter:brightness(1.05)}
.tool-result{display:none;margin-top:18px;padding-top:16px;border-top:1px dashed var(--line)}
.tool-primary{font-size:30px;font-weight:700;color:var(--accent);line-height:1.2}
.tool-primary .u{font-size:15px;color:var(--muted);font-weight:400;margin-left:6px}
.tool-rows{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;margin:12px 0 0;font-size:14px}
.tool-rows dt{color:var(--muted)}
.tool-rows dd{margin:0;color:var(--ink)}
.tool-table{border-collapse:collapse;width:100%;margin:6px 0;font-size:14px}
.tool-table th,.tool-table td{border:1px solid var(--line);padding:7px 10px;text-align:left}
.tool-table th{background:#f9fafb}
.tool-note{color:var(--muted);font-size:13px;margin:10px 0 0}
.tool-disclaimer{margin-top:14px;font-size:13px;color:#b45309;background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:8px 12px}
.ad-slot{margin:22px 0;text-align:center}
.ad-tag{display:block;font-size:11px;color:#9ca3af;letter-spacing:.1em;margin-bottom:4px}
.cpa{margin:18px 0 4px;padding:16px 18px;border:1px solid #dbeafe;border-radius:12px;background:linear-gradient(135deg,#eff6ff,#f8fafc)}
.cpa-head{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.cpa-head strong{font-size:16px;color:var(--ink)}
.cpa-tag{font-size:11px;color:#64748b;border:1px solid #cbd5e1;border-radius:999px;padding:1px 7px}
.cpa p{margin:0 0 12px;font-size:14px;color:var(--muted);line-height:1.7}
.cpa .cta{display:inline-block;background:var(--accent);color:#fff;text-decoration:none;font-size:14px;padding:8px 18px;border-radius:8px}
.cpa .cta:hover{background:#1d4ed8}
.all-list{list-style:none;padding:0;margin:0 0 8px;columns:2;column-gap:28px}
.all-list>li{margin:5px 0;font-size:14px;break-inside:avoid}
.all-list a{color:var(--ink);text-decoration:none}
.all-list a:hover{color:var(--accent);text-decoration:underline}
.all-flag{font-size:11px;color:#b45309;background:#fffbeb;border:1px solid #fde68a;border-radius:999px;padding:1px 6px;margin-left:6px}
@media(max-width:640px){
.post{padding:20px}
.hero{padding:32px 16px 24px;border-radius:14px;margin-top:16px}
.hero h1{font-size:26px}
.grid{grid-template-columns:1fr}
.card p{min-height:auto}
.all-list{columns:1}
.tool-primary{font-size:24px}
}"""


def render_about_page(site: dict) -> str:
    """生成关于页：交代站点定位、内容生产与核查流程、免责与纠错渠道。

    存在的意义是 E-E-A-T：本站大量内容涉及疫苗、产假、退休、加班费等 YMYL
    主题，Google 对这类站点要求能看清「谁写的、依据什么、错了找谁」。
    刻意不做资历包装——独立个人站点如实写清楚，比编造专家头衔安全。
    """
    name = escape(site.get("name", "流量谷"))
    site_url = site["url"].rstrip("/")
    content = f"""
<article class="post">
  <header><h1>关于本站</h1></header>
  <div class="post-body">
    <p>{name}是一个个人独立运营的中文工具站，只做一件事：把生活里那些「查一次就够了、但每次都得重新查」的数字问题，做成打开就能用的计算工具，配一页讲清楚。</p>

    <h2>为什么会有这个站</h2>
    <p>办一次产假、算一笔加班费、估一下装修要用多少块砖，这类问题有共同点：答案很确定，但分散在政策文件、教科书和论坛帖子里，翻十页才能拼出一个数。本站的做法是把这些数字整理成一张能直接照着填的表，再给一个能直接出结果的工具，尽量让读者在一屏内拿到答案。</p>

    <h2>谁在做</h2>
    <p>本站由个人独立开发与维护，<strong>不是机构媒体，作者也不是医生、律师或注册理财规划师</strong>。所以站内涉及健康、法律、政策的内容，只做公开资料的整理与换算，不做专业判断，也不替读者做决定。</p>

    <h2>内容是怎么来的</h2>
    <p>每篇内容按同一套流程完成：</p>
    <ul>
      <li><strong>先定问题</strong>：先确定读者真正要的那个数，再决定写什么，而不是先攒字数。</li>
      <li><strong>数字对得上</strong>：正文里出现的数字和工具算出来的结果必须一致，同一个量在不同段落的取值不允许互相矛盾。</li>
      <li><strong>政策类查官方口径</strong>：产假、退休年龄、社保缴费、加班费等，以人力资源社会保障部、国家医保局及各地卫健委、人社局的公开文件为准，并在正文标注适用年份与地区差异。</li>
      <li><strong>健康类查权威指南</strong>：膳食、体重、营养素摄入等，以《中国居民膳食指南（2022）》《中国居民膳食营养素参考摄入量（2023 版）》等公开指南与国家标准为依据。</li>
      <li><strong>换算类只写算法</strong>：单位、汇率、时差、屏幕分辨率这类，讲清换算关系与常见坑，不堆无用背景。</li>
    </ul>

    <h2>没做到的地方</h2>
    <p>说清楚比说漂亮更有用：</p>
    <ul>
      <li>政策会调整，站内标注年份的内容可能滞后于最新文件，办事前请以官方渠道为准。</li>
      <li>地区差异很大（产假天数、社保基数、公积金比例各地不同），文中给的是常见口径，不覆盖全部城市。</li>
      <li>工具按公开公式实现，结果用于估算与参考，不作为报销、申报、诊断的依据。</li>
    </ul>

    <h2>免责声明</h2>
    <p>本站内容仅供学习与参考，<strong>不构成医疗建议、法律意见或投资建议</strong>。涉及健康问题请咨询执业医师，涉及法律与税务问题请咨询专业人士，涉及政策待遇请以当地主管部门答复为准。因使用本站内容或工具产生的后果，本站不承担责任。</p>

    <h2>发现错误怎么告诉我</h2>
    <p>站内任何一处数字、口径或算法有误，都欢迎直接指出，这是这个站能持续修正的唯一方式：</p>
    <ul>
      <li>在<a href="https://github.com/itoves/liulianggu-site/issues" target="_blank" rel="noopener">GitHub 仓库</a>提交一条 issue，写明页面地址和出错的地方。</li>
      <li>确认有误的，我会在正文更正并更新页面修改时间；口径发生变化的，会连同工具一起改。</li>
    </ul>
    <p>最后更新：{datetime.now().strftime('%Y-%m-%d')}</p>
  </div>
</article>"""
    schema = {
        "@context": "https://schema.org",
        "@type": "AboutPage",
        "name": f"关于{site.get('name', '流量谷')}",
        "url": f"{site_url}/about/",
        "inLanguage": "zh-CN",
        "mainEntity": {
            "@type": "WebSite",
            "name": site.get("name", "流量谷"),
            "url": f"{site_url}/",
            "description": site.get("tagline", ""),
        },
    }
    extra = ('<script type="application/ld+json">'
             + json.dumps(schema, ensure_ascii=False) + "</script>")
    return page_wrap(f"关于本站 · {name}", content, site,
                     canonical=f"{site_url}/about/",
                     description=f"{name}是什么、内容依据哪些公开资料、发现错误如何反馈。",
                     extra_head=extra)


def render_privacy_page(site: dict) -> str:
    """生成隐私政策页（AdSense / 百度联盟 审核硬性要求）。"""
    name = escape(site.get("name", "流量谷"))
    content = f"""
<article class="post">
  <header><h1>隐私政策</h1></header>
  <div class="post-body">
    <p>本页说明 <strong>{name}</strong>（以下简称"本站"）如何收集、使用与保护您的信息。访问或使用本站即表示您同意本政策。</p>

    <h2>一、我们收集的信息</h2>
    <p>本站为静态内容站点，<strong>不主动收集您的姓名、电话、邮箱等个人身份信息</strong>。服务器仅会记录标准的匿名访问日志（如访问时间、来源页、浏览器类型），用于排查故障与了解整体流量趋势，无法定位到具体个人。</p>

    <h2>二、第三方广告与 Cookie</h2>
    <p>为维持站点运营，本站可能投放 <strong>Google AdSense</strong> 等第三方广告。这些广告联盟会通过 Cookie 或类似技术，依据您的浏览行为投放个性化或一般性广告。您可随时在浏览器设置中清除或禁用 Cookie；禁用后页面仍可正常浏览，但广告相关性可能下降。关于 Google 广告的隐私控制，详见 <a href="https://policies.google.com/technologies/ads" target="_blank" rel="noopener">Google 广告政策</a>。</p>

    <h2>三、外部链接</h2>
    <p>本站可能包含指向第三方网站的链接。这些站点有独立的隐私政策，本站对其内容或数据处理方式不承担责任。</p>

    <h2>四、未成年人保护</h2>
    <p>本站内容面向一般成年读者，不含针对未成年人的定向广告。若您为未成年人，请在监护人指导下使用。</p>

    <h2>五、政策变更</h2>
    <p>本站可能不时更新本隐私政策，更新后将以本页最新版本为准。</p>

    <h2>六、联系我们</h2>
    <p>如对本政策有疑问，可通过站点首页提供的渠道与我们联系。</p>
  </div>
</article>"""
    return page_wrap(f"{name} · 隐私政策", content, site,
                     canonical=f"{site['url'].rstrip('/')}/privacy/",
                     description="了解本站如何收集与使用信息、第三方广告与 Cookie 的说明。")


def render_all_page(articles: list[dict], site: dict, registry: dict | None = None) -> str:
    """全部内容索引页：按分类列出所有链接。

    sitemap.xml 抓取失败时的兜底发现路径——爬虫只要抓到这一个页面，
    就能顺着链接走遍全站，因此每页页脚都会链到它。
    """
    registry = registry or {}
    groups: dict[str, list[dict]] = {}
    for a in articles:
        groups.setdefault(_norm_cat(a["meta"].get("category")), []).append(a)
    order = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    blocks = []
    for cat, items in order:
        lis = []
        for a in items:
            m = a["meta"]
            kw = (m.get("keyword") or "").strip()
            mark = ' <span class="all-flag">⚡工具</span>' if registry.get(kw) else ""
            lis.append(f'<li><a href="/{m["slug"]}/">{escape(m["title"])}</a>{mark}</li>')
        blocks.append(
            f"<h2>{escape(cat)}<span class='cat-count'>{len(items)} 篇</span></h2>"
            f"<ul class='all-list'>{''.join(lis)}</ul>"
        )

    name = escape(site.get("name", "流量谷"))
    content = (
        f'<nav class="breadcrumb"><a href="/">首页</a> <span>/</span> <span>全部内容</span></nav>'
        f'<article class="post"><header><h1>全部工具与文章（{len(articles)} 篇）</h1>'
        f'<div class="post-meta"><span class="tag">按分类整理</span>'
        f'<span class="tag">共 {len(order)} 个分类</span></div></header>'
        f'<div class="post-body">{"".join(blocks)}</div></article>'
    )
    return page_wrap(f"全部内容 · {name}", content, site,
                     canonical=f"{site['url'].rstrip('/')}/all/",
                     description=f"{name}全部在线工具与文章索引，按分类整理，共 {len(articles)} 篇。")


def write_static_files(site: dict, site_url: str) -> None:
    (SITE_DIR / "style.css").write_text(STYLE_CSS, encoding="utf-8")
    favicon = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100" rx="20" fill="#2563eb"/><text x="50" y="68" font-size="52" text-anchor="middle" fill="#fff" font-family="Arial">S</text></svg>'
    (SITE_DIR / "favicon.svg").write_text(favicon, encoding="utf-8")
    (SITE_DIR / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\nSitemap: {site_url.rstrip('/')}/sitemap.xml\n", encoding="utf-8"
    )
    # ads.txt：AdSense 审核通过后必须存在，否则会被标记「未授权卖方」。
    # 客户端 ID 一填（verification.json.adsense），这里自动生成/更新。
    ads_txt = SITE_DIR / "ads.txt"
    client = adsense_client()
    if client:
        pub = client.strip().replace("ca-", "")
        ads_txt.write_text(f"google.com, {pub}, DIRECT, f08c47fec0942fa0\n", encoding="utf-8")
    elif ads_txt.exists():
        ads_txt.unlink()

    # IndexNow 密钥文件：Bing / Yandex / Seznam 的即时推送协议要求站点根目录存在
    # <key>.txt 且内容等于 key 本身，否则推送会被判为「密钥无效」。
    key = indexnow_key()
    for old in SITE_DIR.glob("*.txt"):
        if len(old.stem) == 32 and old.name not in ("robots.txt", "ads.txt"):
            old.unlink()  # 清掉历史密钥文件，避免轮换后残留
    if key:
        (SITE_DIR / f"{key}.txt").write_text(key, encoding="utf-8")


def write_sitemap(articles: list[dict], site_url: str) -> None:
    today = datetime.now().date().isoformat()
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]

    def add(loc: str, lastmod: str, freq: str = "weekly") -> None:
        lines.append("  <url>")
        lines.append(f"    <loc>{loc}</loc>")
        lines.append(f"    <lastmod>{lastmod}</lastmod>")
        lines.append(f"    <changefreq>{freq}</changefreq>")
        lines.append("  </url>")

    # 首页与聚合页权重更高，单独列出
    add(f"{site_url.rstrip('/')}/", today, "daily")
    add(f"{site_url.rstrip('/')}/all/", today, "daily")
    add(f"{site_url.rstrip('/')}/privacy/", today, "monthly")
    add(f"{site_url.rstrip('/')}/about/", today, "monthly")
    for a in articles:
        meta = a["meta"]
        add(f"{site_url.rstrip('/')}/{meta['slug']}/",
            meta.get("date", today))
    lines.append("</urlset>")
    (SITE_DIR / "sitemap.xml").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------- 构建 ----------------

def build(domain: str | None = None) -> Path:
    config = read_config()
    site = config.get("site", {})
    site_url = (domain or site.get("url", "https://example.com")).rstrip("/")
    site = dict(site, url=site_url)

    registry = load_registry()
    articles = read_articles()
    SITE_DIR.mkdir(parents=True, exist_ok=True)

    # 清理站点里已不存在的文章目录，避免旧页面残留（单个失败不阻塞构建）
    # 跳过 privacy/assets：二者每次构建都会重新生成，无需先删
    current_slugs = {a["meta"]["slug"] for a in articles} | {"privacy", "all", "about"}
    for child in SITE_DIR.iterdir():
        if (
            child.is_dir()
            and (child / "index.html").exists()
            and child.name not in current_slugs
        ):
            try:
                shutil.rmtree(child)
            except OSError:
                pass  # 目录被占用/权限受限时跳过，不影响本次生成

    (SITE_DIR / "index.html").write_text(
        page_wrap(f"{site.get('name', DEFAULT_SITE['name'])} · 免费在线计算工具与实用指南",
                  render_home(articles, site, registry), site,
                  canonical=f"{site_url}/", description=site.get("tagline", ""), active="home"),
        encoding="utf-8",
    )
    for a in articles:
        meta = a["meta"]
        page_dir = SITE_DIR / meta["slug"]
        page_dir.mkdir(parents=True, exist_ok=True)
        (page_dir / "index.html").write_text(
            render_article_page(a, site, registry, articles), encoding="utf-8"
        )

    write_static_files(site, site_url)
    write_sitemap(articles, site_url)
    copy_tool_assets(SITE_DIR)

    # 隐私政策页（AdSense / 百度联盟 审核硬性要求）
    (SITE_DIR / "privacy").mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "privacy" / "index.html").write_text(render_privacy_page(site), encoding="utf-8")

    # 全部内容索引页：sitemap.xml 抓取失败时的爬虫发现兜底路径
    (SITE_DIR / "all").mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "all" / "index.html").write_text(
        render_all_page(articles, site, registry), encoding="utf-8"
    )

    # 关于页：E-E-A-T 基础（谁在做、依据什么、错了找谁）
    (SITE_DIR / "about").mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "about" / "index.html").write_text(render_about_page(site), encoding="utf-8")
    return SITE_DIR


def main() -> int:
    parser = argparse.ArgumentParser(description="构建静态 SEO 站点")
    parser.add_argument("--domain", help="覆盖站点域名，如 https://mytools.example.com")
    args = parser.parse_args()
    site_dir = build(args.domain or None)
    n = len(read_articles())
    print(f"构建完成: {site_dir}")
    print(f"页面数: 首页 + {n} 篇文章")
    print("本地预览: python -m http.server 8000 -d site")


if __name__ == "__main__":
    raise SystemExit(main())
