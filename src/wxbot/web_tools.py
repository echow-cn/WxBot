#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联网工具：必应搜索 + wttr.in 天气。纯标准库，无需第三方依赖。"""
import json, re, time, gzip, html, urllib.parse, urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_cache = {}


def _get(url, timeout=12):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            data = gzip.decompress(data)
        return data.decode("utf-8", "replace")


def _clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _strip_ts(s):
    return re.sub(r"^\d+\s*(小时|分钟|天|秒)前[·\s]*", "", s).strip()


def search(query, n=5):
    """必应网页搜索，返回 [(标题, 摘要, 链接)]"""
    query = (query or "").strip()
    if not query:
        return []
    key = "s:" + query
    now = time.time()
    if key in _cache and now - _cache[key][0] < 300:
        return _cache[key][1]
    url = "https://cn.bing.com/search?" + urllib.parse.urlencode(
        {"q": query, "setlang": "zh-Hans", "ensearch": "0"})
    out = []
    try:
        h = _get(url)
        for b in re.findall(r'<li class="b_algo".*?</li>', h, re.S)[:n * 2]:
            m = re.search(r'<h2[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
            if not m:
                continue
            link, title = m.group(1), _clean(m.group(2))
            sn = re.search(r'<p[^>]*>(.*?)</p>', b, re.S)
            snippet = _strip_ts(_clean(sn.group(1))) if sn else ""
            if not title or not link.startswith("http"):
                continue
            host = urllib.parse.urlsplit(link).netloc
            if any(x[2] == link for x in out):
                continue
            out.append((title[:120], snippet[:220], host))
            if len(out) >= n:
                break
    except Exception as e:
        out = [("搜索失败", f"{type(e).__name__}: {e}", "")]
    _cache[key] = (now, out)
    return out


STOP = ("今天", "今日", "新闻", "有什么", "什么", "最新", "大事", "要闻", "的", "吗", "呢",
        "帮我", "查一下", "看看", "消息", "报道")


def _rss_items(url):
    try:
        x = _get(url, timeout=12)
    except Exception:
        return []
    out = []
    for m in re.finditer(r"<item>(.*?)</item>", x, re.S):
        b = m.group(1)
        t = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", b, re.S)
        d = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", b, re.S)
        p = re.search(r"<pubDate>(.*?)</pubDate>", b, re.S)
        if not t:
            continue
        out.append((_clean(t.group(1))[:120], _clean(d.group(1))[:220] if d else "",
                    _clean(p.group(1))[:25] if p else ""))
    return out


RSS_NEWS = ["https://www.chinanews.com.cn/rss/scroll-news.xml"]


def news(query, n=5):
    """新闻搜索：百度新闻优先，失败回退中新网即时新闻（关键词过滤）"""
    query = (query or "").strip() or "今天新闻"
    key = "n:" + query
    now = time.time()
    if key in _cache and now - _cache[key][0] < 300:
        return _cache[key][1]
    out = []
    # 1) 百度新闻
    try:
        h = _get("https://news.baidu.com/ns?" + urllib.parse.urlencode(
            {"word": query, "tn": "news", "rn": str(max(10, n)), "ie": "utf-8"}))
        if "安全验证" not in h:
            for m in re.finditer(r"<!--s-data:(\{.*?\})\s*-->", h, re.S):
                try:
                    d = json.loads(m.group(1))
                except Exception:
                    continue
                title = _clean(d.get("title"))
                if not title or not d.get("titleUrl"):
                    continue
                if any(title == x[0] for x in out):
                    continue
                out.append((title[:120], _clean(d.get("summary"))[:220],
                            ((d.get("sourceName") or "百度新闻") + " "
                             + _clean(d.get("dispTime") or "")).strip()))
                if len(out) >= n:
                    break
    except Exception:
        pass
    # 2) 中新网 RSS
    if len(out) < n:
        items = []
        for u in RSS_NEWS:
            items.extend(_rss_items(u))
        q2 = query
        for w in STOP:
            q2 = q2.replace(w, " ")
        toks = [t for t in re.split(r"[\s,，、]+", q2) if len(t) >= 2]
        hit = [it for it in items if any(t in it[0] + it[1] for t in toks)] if toks else []
        picked = hit if hit else items
        for it in picked:
            if any(it[0] == x[0] for x in out):
                continue
            out.append(it)
            if len(out) >= n:
                break
        if not hit and out:
            out = [(t, s, "中新网即时新闻 " + p) for t, s, p in out]
    _cache[key] = (now, out[:n])
    return out[:n]


WEATHER_ZH = {
    "sunny": "晴", "clear": "晴", "partly cloudy": "多云", "cloudy": "阴",
    "overcast": "阴", "mist": "薄雾", "fog": "雾", "haze": "霾",
    "patchy rain nearby": "附近有零星小雨", "patchy rain possible": "可能有零星小雨",
    "light rain": "小雨", "moderate rain": "中雨", "heavy rain": "大雨",
    "light drizzle": "毛毛雨", "patchy light drizzle": "零星毛毛雨",
    "light rain shower": "阵雨", "moderate or heavy rain shower": "强阵雨",
    "thundery outbreaks possible": "可能有雷阵雨", "light snow": "小雪",
    "moderate snow": "中雪", "heavy snow": "大雪", "patchy snow possible": "可能有零星雪",
    "light sleet": "小雨夹雪", "moderate or heavy sleet": "雨夹雪",
    "blizzard": "暴风雪", "patchy light snow": "零星小雪",
    "freezing fog": "冻雾", "smoky": "烟霾",
}


def _zh(desc):
    d = (desc or "").strip()
    return WEATHER_ZH.get(d.lower(), d)


def weather(city, days=2):
    """wttr.in 实时天气 + 未来预报（中文摘要文本）"""
    city = (city or "").strip()
    if not city:
        return "缺少城市名"
    key = f"w:{city}:{days}"
    now = time.time()
    if key in _cache and now - _cache[key][0] < 600:
        return _cache[key][1]
    url = "https://wttr.in/" + urllib.parse.quote(city) + "?format=j1&lang=zh"
    try:
        j = json.loads(_get(url, timeout=15))
    except Exception as e:
        return f"天气查询失败（{type(e).__name__}）"
    try:
        c = j["current_condition"][0]
        lines = ["%s 实时：%s℃，体感 %s℃，%s，湿度 %s%%，风 %s km/h" % (
            city, c.get("temp_C"), c.get("FeelsLikeC"),
            _zh(c.get("weatherDesc", [{}])[0].get("value")),
            c.get("humidity"), c.get("windspeedKmph"))]
        for d in j.get("weather", [])[:max(1, int(days))]:
            hourly = d.get("hourly", [{}])
            mid = hourly[len(hourly) // 2] if hourly else {}
            lines.append("%s：%s~%s℃，%s，降水概率 %s%%" % (
                d.get("date"), d.get("mintempC"), d.get("maxtempC"),
                _zh(mid.get("weatherDesc", [{}])[0].get("value")),
                mid.get("chanceofrain")))
        txt = "；".join(lines)
    except Exception as e:
        txt = f"天气数据解析失败（{type(e).__name__}）"
    _cache[key] = (now, txt)
    return txt


def _rates():
    """美元汇率表（open.er-api），缓存 10 分钟"""
    key, now = "fx", time.time()
    if key in _cache and now - _cache[key][0] < 600:
        return _cache[key][1]
    try:
        j = json.loads(_get("https://open.er-api.com/v6/latest/USD", timeout=12))
        r = j.get("rates") or {}
        r["_time"] = j.get("time_last_update_utc", "")
    except Exception:
        r = {}
    _cache[key] = (now, r)
    return r


CUR_ALIAS = {
    "美元": "USD", "美金": "USD", "usd": "USD", "人民币": "CNY", "rmb": "CNY", "cny": "CNY",
    "日元": "JPY", "日币": "JPY", "jpy": "JPY", "欧元": "EUR", "eur": "EUR",
    "英镑": "GBP", "gbp": "GBP", "港币": "HKD", "港元": "HKD", "hkd": "HKD",
    "韩元": "KRW", "krw": "KRW", "澳元": "AUD", "aud": "AUD", "加元": "CAD", "cad": "CAD",
    "新台币": "TWD", "twd": "TWD", "卢布": "RUB", "rub": "RUB", "泰铢": "THB", "thb": "THB",
    "新加坡元": "SGD", "sgd": "SGD", "越南盾": "VND", "vnd": "VND", "马币": "MYR", "myr": "MYR",
}


def quote(target):
    """行情查询：BTC / 黄金 / 汇率。target 为自然语言片段"""
    target = (target or "").strip()
    low = target.lower()
    key, now = "q:" + low, time.time()
    if key in _cache and now - _cache[key][0] < 120:
        return _cache[key][1]
    txt = ""
    if any(k in low for k in ("btc", "bitcoin", "比特币", "比特")) :
        try:
            j = json.loads(_get("https://blockchain.info/ticker", timeout=12))
            usd = j.get("USD", {}).get("last")
            cny = j.get("CNY", {}).get("last")
            if usd:
                txt = "比特币 BTC 现价约 %.0f 美元" % float(usd)
                if cny:
                    txt += "，约 %.0f 元人民币" % float(cny)
                txt += "（blockchain.info 实时行情）"
        except Exception as e:
            txt = f"比特币行情获取失败（{type(e).__name__}）"
    elif any(k in target for k in ("黄金", "金价", "xau", "gold")):
        try:
            j = json.loads(_get("https://api.gold-api.com/price/XAU", timeout=12))
            usd = float(j.get("price"))
            r = _rates()
            fx = float(r.get("CNY") or 0)
            txt = "国际金价约 %.2f 美元/盎司" % usd
            if fx:
                txt += "，折合 %.2f 元/克" % (usd * fx / 31.1035)
            txt += "（gold-api 实时价，%s）" % (j.get("updatedAtReadable") or "")
        except Exception as e:
            txt = f"金价获取失败（{type(e).__name__}）"
    else:
        r = _rates()
        hits = []
        for k, v in CUR_ALIAS.items():
            if k in low and v not in hits:
                hits.append(v)
        if r and len(hits) >= 2:
            a, b = hits[0], hits[1]
            ra, rb = float(r.get(a) or 0), float(r.get(b) or 0)
            if ra and rb:
                txt = "1 %s ≈ %.4f %s（汇率，更新 %s）" % (a, rb / ra, b, r.get("_time", "")[:16])
        if not txt and r:
            txt = "1 USD ≈ %.4f CNY，1 EUR ≈ %.4f CNY，更新 %s" % (
                float(r.get("CNY") or 0), float(r.get("CNY") or 0) / max(float(r.get("EUR") or 1), 1e-9),
                (r.get("_time") or "")[:16])
        if not txt:
            txt = "汇率获取失败"
    _cache[key] = (now, txt)
    return txt


def dispatch(name, args):
    """给模型调用的统一入口"""
    try:
        args = args or {}
        if name == "web_search":
            res = search(str(args.get("query") or ""), int(args.get("n") or 5))
            if not res:
                return "没有搜到结果"
            return "\n".join(f"{i+1}. {t} | {s} | 来源:{h}"
                             for i, (t, s, h) in enumerate(res))
        if name == "news_search":
            res = news(str(args.get("query") or "今日要闻"), int(args.get("n") or 5))
            if not res:
                return "没有搜到相关新闻"
            return "\n".join(f"{i+1}. {t} | {s} | {g}"
                             for i, (t, s, g) in enumerate(res))
        if name == "get_weather":
            return weather(str(args.get("city") or ""), int(args.get("days") or 2))
        if name == "get_quote":
            return quote(str(args.get("target") or "美元兑人民币"))
    except Exception as e:
        return f"工具执行失败：{type(e).__name__}: {e}"
    return f"未知工具 {name}"


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "w":
        print(weather(sys.argv[2] if len(sys.argv) > 2 else "郑州"))
    else:
        for t, s, h in search(sys.argv[1] if len(sys.argv) > 1 else "今天新闻", 5):
            print("-", t, "|", s, "|", h)
