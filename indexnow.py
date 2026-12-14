"""IndexNow 推送：把 sitemap 里的全部 URL 主动告知 Bing / Yandex / Seznam。

为什么值得做：Google 不用 IndexNow，但 Bing 的索引会喂给 Copilot 与 ChatGPT
搜索，而 Bing 对新站的抓取比 Google 宽松得多。这是唯一不依赖任何账号、
不需要登录后台、当天就能确认结果的收录通道。

用法：
    python indexnow.py            # 推送 sitemap 中全部 URL
    python indexnow.py --dry-run  # 只打印将要发送的内容

前置条件：verification.json 里要有 32 位 indexnow key，且
https://<域名>/<key>.txt 已经能访问（否则会被判「密钥无效」）。
"""

import argparse
import json
import re
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
SITE_DIR = PROJECT_ROOT / "site"
# Cloudflare 会 403 掉裸 Python-urllib 的 UA，统一带浏览器 UA
UA = "Mozilla/5.0 (compatible; liulianggu-indexnow/1.0; +https://liulianggu.site/about/)"


def read_config() -> dict:
    try:
        import yaml  # 本地已装；只解析 site.url
        return yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def load_site_url() -> str:
    """站点域名：优先 sitemap 里的第一条 loc，失败再退回 config.yaml。"""
    sm = SITE_DIR / "sitemap.xml"
    if sm.exists():
        m = re.search(r"<loc>(https?://[^/]+)/", sm.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    return str((read_config().get("site") or {}).get("url", "")).rstrip("/")


def load_key() -> str:
    vp = PROJECT_ROOT / "verification.json"
    if not vp.exists():
        return ""
    try:
        key = str((json.loads(vp.read_text(encoding="utf-8")) or {}).get("indexnow") or "").strip()
    except Exception:
        return ""
    return key if re.fullmatch(r"[0-9a-f]{32}", key) else ""


def load_urls(site_url: str) -> list[str]:
    sm = SITE_DIR / "sitemap.xml"
    if not sm.exists():
        raise SystemExit("先运行 build_site.py 生成 sitemap.xml")
    urls = re.findall(r"<loc>(.*?)</loc>", sm.read_text(encoding="utf-8"))
    return [u for u in urls if u.startswith(site_url)]


def check_key_live(site_url: str, key: str) -> bool:
    """推送前必须确认 <key>.txt 已上线，否则整个请求会被拒绝。

    注意带 UA：站点前面挂着 Cloudflare，裸 Python-urllib 的 UA 会被 403。
    """
    url = f"{site_url}/{key}.txt"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        got = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore").strip()
    except Exception as e:
        print(f"[!] 密钥文件不可访问：{url}  ({e})")
        return False
    if got != key:
        print(f"[!] 密钥文件内容不匹配：期望 {key}，实际 {got[:40]}")
        return False
    print(f"[ok] 密钥文件在线：{url}")
    return True


def submit(site_url: str, key: str, urls: list[str]) -> int:
    payload = {
        "host": site_url.split("://", 1)[-1],
        "key": key,
        "keyLocation": f"{site_url}/{key}.txt",
        "urlList": urls,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://api.indexnow.org/indexnow",
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            print(f"[ok] 推送 {len(urls)} 条 → HTTP {resp.status}")
            return 0
    except urllib.error.HTTPError as e:
        # 200/202 成功；422 = 部分 URL 不属于该 host；429 = 推太频繁
        detail = e.read().decode("utf-8", "ignore")[:300]
        print(f"[!] HTTP {e.code}  {detail}")
        return 1
    except Exception as e:
        print(f"[!] 请求失败：{e}")
        return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="IndexNow 批量推送")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不发送")
    args = ap.parse_args()

    site_url = load_site_url().rstrip("/")
    key = load_key()
    if not site_url:
        print("找不到站点域名（sitemap.xml 或 config.yaml）")
        return 1
    if not key:
        print("verification.json 里没有合法的 indexnow key（需 32 位小写十六进制）")
        return 1

    urls = load_urls(site_url)
    if not urls:
        print("sitemap 里没有该域名的 URL")
        return 1
    print(f"站点 {site_url}｜待推送 {len(urls)} 条")

    if args.dry_run:
        for u in urls[:10]:
            print("  ", u)
        print(f"   ...（共 {len(urls)} 条）")
        return 0

    if not check_key_live(site_url, key):
        return 1
    return submit(site_url, key, urls)


if __name__ == "__main__":
    raise SystemExit(main())
