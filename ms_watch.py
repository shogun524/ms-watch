#!/usr/bin/env python3
"""
MS Watch — Microsoft 障害情報 & Copilot 新機能ウォッチャー

  * Microsoft の障害情報（Azure Status RSS / Microsoft 365 Service Health）を取得
  * Copilot の新機能情報（Microsoft 365 Roadmap / 公式ブログ / メッセージセンター）を取得
  * 日本語で要約（Claude API キーがあれば AI 要約、無ければルールベース要約）
  * 新着・更新があれば ntfy / Teams / Discord / Slack に通知
  * docs/index.html にまとめページ（GitHub Pages 用）を生成

使い方:
  python ms_watch.py                 # 1回実行
  python ms_watch.py --loop 15       # 15分ごとに常駐実行
  python ms_watch.py --dry-run       # 通知せずに内容だけ表示
  python ms_watch.py --test-notify   # 通知先の疎通テスト
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import feedparser
import requests
import yaml

JST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent
UA = "ms-watch/1.0 (+https://github.com/)"
HTTP_TIMEOUT = 30


# ---------------------------------------------------------------------------
# データ構造
# ---------------------------------------------------------------------------
@dataclass
class Item:
    kind: str                 # "incident" | "copilot"
    source: str               # 取得元の表示名
    uid: str                  # 同一記事を識別するID
    title: str
    link: str
    published: str            # ISO8601 (UTC)
    raw_text: str = ""        # 要約前の本文
    meta: dict[str, Any] = field(default_factory=dict)
    version: str = ""         # 内容が変わると変わるキー（更新検知用）
    summary: dict[str, Any] = field(default_factory=dict)
    is_update: bool = False   # 既知記事の更新か

    def compute_version(self) -> None:
        basis = json.dumps(
            [self.title, self.raw_text[:4000], self.meta.get("status"), self.meta.get("last_modified")],
            ensure_ascii=False,
        )
        self.version = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]

    @property
    def resolved(self) -> bool:
        return bool(self.meta.get("resolved"))


# ---------------------------------------------------------------------------
# ユーティリティ
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[{datetime.now(JST):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def strip_html(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def truncate(text: str, n: int) -> str:
    text = text.strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def to_iso(dt: datetime | None) -> str:
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        s = s.replace("Z", "+00:00")
        # Graph は小数秒が7桁のことがあるので6桁に丸める
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fmt_jst(iso: str) -> str:
    dt = parse_iso(iso)
    return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M") if dt else ""


def struct_to_dt(st) -> datetime | None:
    if not st:
        return None
    return datetime(*st[:6], tzinfo=timezone.utc)


def http_get(url: str, **kw) -> requests.Response:
    headers = {"User-Agent": UA, **kw.pop("headers", {})}
    r = requests.get(url, headers=headers, timeout=HTTP_TIMEOUT, **kw)
    r.raise_for_status()
    return r


def env(name: str) -> str:
    return os.environ.get(name, "").strip()


# ---------------------------------------------------------------------------
# 取得: RSS 系
# ---------------------------------------------------------------------------
def fetch_rss(feed_cfg: dict, kind: str) -> list[Item]:
    url = feed_cfg["url"]
    name = feed_cfg.get("name", url)
    keywords = [k.lower() for k in feed_cfg.get("keywords", [])]
    max_age_days = feed_cfg.get("max_age_days", 30)
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    resp = http_get(url)
    parsed = feedparser.parse(resp.content)
    items: list[Item] = []
    for e in parsed.entries:
        title = strip_html(e.get("title", "")).strip()
        full = max((c.get("value", "") for c in e.get("content", []) or []), key=len, default="")
        body = strip_html(full if len(full) > len(e.get("summary", "") or "") else (e.get("summary", "") or e.get("description", "")))
        tags = [t.get("term", "") for t in e.get("tags", []) if t.get("term")]
        if keywords:
            fields = feed_cfg.get("match_in", ["title", "body", "tags"])
            parts = {"title": title, "body": body, "tags": " ".join(tags)}
            hay = " ".join(parts[f] for f in fields if f in parts).lower()
            if not any(k in hay for k in keywords):
                continue
        dt = struct_to_dt(e.get("updated_parsed") or e.get("published_parsed"))
        if dt and dt < cutoff:
            continue
        uid = e.get("id") or e.get("guid") or e.get("link") or title
        meta: dict[str, Any] = {"tags": tags}
        if kind == "incident":
            meta["status"] = "発生中"
            meta["resolved"] = bool(re.search(r"(?i)\b(resolved|mitigated)\b", title + " " + body[:300]))
            if meta["resolved"]:
                meta["status"] = "解決/緩和"
        else:
            phase = next((t for t in tags if re.search(r"(?i)in development|rolling out|launched|preview|general availability", t)), "")
            if phase:
                meta["phase"] = phase
        it = Item(
            kind=kind,
            source=name,
            uid=f"{name}:{uid}",
            title=title or "(無題)",
            link=e.get("link", ""),
            published=to_iso(dt),
            raw_text=body,
            meta=meta,
        )
        it.compute_version()
        items.append(it)
    return items


# ---------------------------------------------------------------------------
# 取得: Microsoft Graph（任意・テナント管理者の同意が必要）
# ---------------------------------------------------------------------------
_graph_token_cache: dict[str, Any] = {}


def graph_token() -> str | None:
    tenant, cid, secret = env("MS_TENANT_ID"), env("MS_CLIENT_ID"), env("MS_CLIENT_SECRET")
    if not (tenant and cid and secret):
        return None
    tok = _graph_token_cache.get("token")
    if tok and _graph_token_cache.get("exp", 0) > time.time() + 60:
        return tok
    r = requests.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={
            "client_id": cid,
            "client_secret": secret,
            "scope": "https://graph.microsoft.com/.default",
            "grant_type": "client_credentials",
        },
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    _graph_token_cache.update(token=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)))
    return data["access_token"]


def graph_get_all(path: str, params: dict | None, max_pages: int = 5) -> list[dict]:
    token = graph_token()
    if not token:
        return []
    url = f"https://graph.microsoft.com/v1.0{path}"
    out: list[dict] = []
    for _ in range(max_pages):
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=HTTP_TIMEOUT)
        if r.status_code == 400 and params and "$filter" in params:
            # フィルタ非対応の場合はフィルタなしで再試行
            params = {k: v for k, v in params.items() if k != "$filter"}
            continue
        r.raise_for_status()
        data = r.json()
        out.extend(data.get("value", []))
        url = data.get("@odata.nextLink")
        params = None
        if not url:
            break
    return out


def fetch_graph_issues(cfg: dict) -> list[Item]:
    days = cfg.get("lookback_days", 3)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = graph_get_all(
        "/admin/serviceAnnouncement/issues",
        {"$filter": f"lastModifiedDateTime ge {since}", "$top": "100"},
    )
    cutoff = parse_iso(since)
    services = [s.lower() for s in cfg.get("services", [])]
    items: list[Item] = []
    for x in rows:
        lm = parse_iso(x.get("lastModifiedDateTime"))
        if lm and cutoff and lm < cutoff:
            continue
        if services and not any(s in (x.get("service") or "").lower() for s in services):
            continue
        posts = x.get("posts") or []
        latest = strip_html((posts[-1].get("description") or {}).get("content", "")) if posts else ""
        classification = x.get("classification", "")
        status = x.get("status", "")
        it = Item(
            kind="incident",
            source="Microsoft 365 Service Health",
            uid=f"m365issue:{x.get('id')}",
            title=f"[{x.get('id')}] {x.get('title', '')}",
            link=f"https://admin.microsoft.com/Adminportal/Home#/servicehealth/:/alerts/{x.get('id')}",
            published=to_iso(lm or parse_iso(x.get("startDateTime"))),
            raw_text=(x.get("impactDescription") or "") + "\n" + latest,
            meta={
                "service": x.get("service", ""),
                "status": STATUS_JA.get(status, status),
                "classification": "インシデント" if classification == "incident" else "アドバイザリ",
                "resolved": bool(x.get("isResolved")),
                "start": x.get("startDateTime"),
                "last_modified": x.get("lastModifiedDateTime"),
            },
        )
        it.compute_version()
        items.append(it)
    return items


def fetch_graph_messages(cfg: dict) -> list[Item]:
    days = cfg.get("lookback_days", 14)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = graph_get_all(
        "/admin/serviceAnnouncement/messages",
        {"$filter": f"lastModifiedDateTime ge {since}", "$top": "100"},
    )
    keywords = [k.lower() for k in cfg.get("keywords", ["copilot"])]
    cutoff = parse_iso(since)
    items: list[Item] = []
    for x in rows:
        lm = parse_iso(x.get("lastModifiedDateTime"))
        if lm and cutoff and lm < cutoff:
            continue
        body = strip_html((x.get("body") or {}).get("content", ""))
        hay = " ".join([x.get("title", ""), " ".join(x.get("services") or []), " ".join(x.get("tags") or []), body[:2000]]).lower()
        if keywords and not any(k in hay for k in keywords):
            continue
        it = Item(
            kind="copilot",
            source="Microsoft 365 メッセージセンター",
            uid=f"m365msg:{x.get('id')}",
            title=f"[{x.get('id')}] {x.get('title', '')}",
            link=f"https://admin.microsoft.com/Adminportal/Home#/MessageCenter/:/messages/{x.get('id')}",
            published=to_iso(lm),
            raw_text=body,
            meta={
                "services": x.get("services") or [],
                "tags": x.get("tags") or [],
                "major_change": bool(x.get("isMajorChange")),
                "action_by": x.get("actionRequiredByDateTime"),
                "last_modified": x.get("lastModifiedDateTime"),
            },
        )
        it.compute_version()
        items.append(it)
    return items


STATUS_JA = {
    "investigating": "調査中",
    "serviceDegradation": "サービス低下",
    "serviceInterruption": "サービス中断",
    "restoringService": "復旧中",
    "extendedRecovery": "復旧継続中",
    "investigationSuspended": "調査保留",
    "serviceRestored": "復旧済み",
    "falsePositive": "誤検知",
    "postIncidentReviewPublished": "事後レビュー公開",
    "resolved": "解決済み",
    "mitigated": "緩和済み",
    "resolvedExternal": "外部要因で解決",
    "confirmed": "確認済み",
    "reported": "報告済み",
    "verifyingService": "検証中",
    "restoredService": "復旧済み",
    "serviceOperational": "正常",
}


# ---------------------------------------------------------------------------
# 要約
# ---------------------------------------------------------------------------
SUMMARY_VERSION = 3

SUMMARY_PROMPT = """あなたはMicrosoft製品の情報を、社内向けに解説する日本人のIT担当者です。
読者は、この解説だけを読めば原文を見なくても内容をすべて理解でき、自社への影響を判断できる必要があります。
以下の記事それぞれを、日本語で詳しく、わかりやすく解説してください。

# 自社の環境（影響度の判断に使う）
{company}

# 書き方のルール
- 自然な日本語で書く。製品名・機能名は英語のままでよい（例: Teams, Copilot Chat）
- 専門用語は避ける。使う場合は terms で解説する
- 本文に書かれていないことは書かない。わからない項目は空文字にする（推測で埋めない）
- 日付は「2027年1月」のように日本語で書く

# 各項目
- label: 新機能 / 機能改善 / 仕様変更 / 提供終了 / 計画中止 / プレビュー / 障害 / 復旧 / お知らせ のどれか1つ
- headline: 何が起きた・何ができるようになるかを35文字以内で
- overview: これは何で、何が変わり、なぜ重要かを2〜4文で（ここだけ読めば全体像がわかるように）
- details: 具体的な内容・できること・使い方・変更点を3〜6個（各80文字以内）
- timeline: 提供時期・状況（例:「プレビュー 2026年12月 → 一般提供 2027年1月予定」。障害なら発生時刻と現状）
- who: 影響を受ける人・部署
- license: 使うのに必要なライセンスや前提条件（本文にあれば）
- impact: 自社への影響度 {{"level": "高|中|低|なし", "reason": "自社の環境に照らした理由を1〜2文", "paid": "有償版Copilotの利用者への影響（1文）", "free": "無償版Copilot Chatだけの社員への影響（1文）"}}
    level は会社全体として最も大きい影響で判断する。Copilotに関係しない記事では paid / free は空文字でよい
    高 = 多くの社員の日常業務・セキュリティ・コストに直接影響する、または管理者の対応が必要
    中 = 一部の部署・利用者に影響する、知っておくと役立つ
    低 = 影響は小さい（管理者向けの細かい変更、まだ先の予定など）
    なし = 自社で使っていない製品・ライセンスだけが対象
- admin_action: IT管理者がやるべきこと（無ければ空文字）
- user_action: 一般社員がやるべきこと・知っておくべきこと（無ければ空文字）
- caution: 注意点・制約・リスク（対象地域、オフにできるか、データの扱いなど。無ければ空文字）
- terms: 難しい用語の解説 0〜3個 [{{"term": "...", "desc": "40文字以内"}}]

# 出力
次の形式のJSONオブジェクトだけを出力（説明文やコードブロック記号は不要）:
{{"items": [{{"id": "記事のid", "label": "", "headline": "", "overview": "", "details": [], "timeline": "", "who": "", "license": "", "impact": {{"level": "", "reason": "", "paid": "", "free": ""}}, "admin_action": "", "user_action": "", "caution": "", "terms": []}}]}}

# 記事
{articles}
"""


def _normalize_summary(d: dict, it: "Item") -> dict:
    imp = d.get("impact") or {}
    if isinstance(imp, str):
        imp = {"level": imp, "reason": ""}
    level = str(imp.get("level", "")).strip()
    if level not in ("高", "中", "低", "なし"):
        level = ""
    details = [str(x) for x in d.get("details", []) if str(x).strip()][:6]
    terms = [t for t in d.get("terms", []) if isinstance(t, dict) and t.get("term")][:3]
    return {
        "v": SUMMARY_VERSION, "engine": "ai",
        "label": str(d.get("label", "")).strip(),
        "headline": str(d.get("headline", "")).strip() or it.title,
        "overview": str(d.get("overview", "")).strip(),
        "details": details,
        "points": details[:3],
        "timeline": str(d.get("timeline", "")).strip(),
        "who": str(d.get("who", "")).strip(),
        "license": str(d.get("license", "")).strip(),
        "impact": {"level": level, "reason": str(imp.get("reason", "")).strip(),
                   "paid": str(imp.get("paid", "")).strip(), "free": str(imp.get("free", "")).strip()},
        "admin_action": str(d.get("admin_action", "")).strip(),
        "user_action": str(d.get("user_action", "")).strip(),
        "action": str(d.get("admin_action") or d.get("user_action") or "").strip(),
        "caution": str(d.get("caution", "")).strip(),
        "terms": [{"term": str(t["term"]), "desc": str(t.get("desc", ""))} for t in terms],
    }


def _ai_provider(cfg: dict) -> tuple[str, str] | None:
    """使えるAIを (provider, key) で返す。優先: 設定 > Gemini(無料枠) > Anthropic"""
    pref = cfg.get("provider", "auto")
    gm, an = env("GEMINI_API_KEY"), env("ANTHROPIC_API_KEY")
    if pref in ("auto", "gemini") and gm:
        return "gemini", gm
    if pref in ("auto", "anthropic") and an:
        return "anthropic", an
    return None


_gemini_model_ok: dict[str, str] = {}


def _call_gemini(key: str, prompt: str, cfg: dict) -> str:
    models = [_gemini_model_ok["m"]] if "m" in _gemini_model_ok else cfg.get(
        "gemini_models", ["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-2.5-flash-lite"])
    last = None
    for model in models:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                  "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json",
                                       "maxOutputTokens": 16000}},
            timeout=180,
        )
        if r.status_code == 404:          # モデル名が無い → 次の候補へ
            last = r
            continue
        if r.status_code >= 400:
            log(f"Gemini エラー {r.status_code}: {r.text[:300]}")
        r.raise_for_status()
        _gemini_model_ok["m"] = model
        data = r.json()
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    raise RuntimeError(f"使えるGeminiモデルが見つかりません: {last.text[:200] if last is not None else ''}")


def _call_llm(provider: str, token: str, prompt: str, cfg: dict) -> str:
    if provider == "gemini":
        return _call_gemini(token, prompt, cfg)
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": token, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": cfg.get("anthropic_model", "claude-haiku-5-5"), "max_tokens": 12000,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=120,
    )
    r.raise_for_status()
    return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")


def _parse_items(text: str) -> list[dict]:
    t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    for cand in (t, (re.search(r"\{.*\}", t, re.S) or re.search(r"\[.*\]", t, re.S) or [None])[0]):
        if not cand:
            continue
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict):
            obj = obj.get("items") or next((v for v in obj.values() if isinstance(v, list)), [])
        if isinstance(obj, list):
            return [x for x in obj if isinstance(x, dict)]
    raise ValueError(f"AIの出力を解釈できません: {text[:300]!r}")


def summarize_batch(items: list["Item"], cfg: dict, _retry_single: bool = True) -> dict[str, dict]:
    """複数記事をまとめて1回のAI呼び出しで要約する。戻り値: uid -> summary"""
    prov = _ai_provider(cfg)
    if not prov or not items:
        return {}
    provider, token = prov
    batch_size = cfg.get("batch_size", 8)
    interval = cfg.get("request_interval_sec", 5)
    company = (cfg.get("company_profile") or "（未設定。一般的な日本企業として判断）").strip()
    out: dict[str, dict] = {}
    fails = 0
    for i in range(0, len(items), batch_size):
        if fails >= 2:
            log("AI要約が続けて失敗したため、残りは次回に回します")
            break
        chunk = items[i : i + batch_size]
        arts = []
        for n, it in enumerate(chunk):
            kind_ja = "障害情報" if it.kind == "incident" else "Copilot関連の新機能・変更情報"
            meta = {k: v for k, v in it.meta.items() if v and k not in ("last_modified",)}
            arts.append(f"--- id: {n}\n種類: {kind_ja}\nタイトル: {it.title}\n付帯情報: "
                        f"{json.dumps(meta, ensure_ascii=False)}\n本文: {truncate(it.raw_text, 5000)}")
        prompt = SUMMARY_PROMPT.format(company=company, articles="\n\n".join(arts))
        for attempt in range(3):
            try:
                text = _call_llm(provider, token, prompt, cfg)
                data = _parse_items(text)
                for d in data:
                    try:
                        it = chunk[int(str(d.get("id")).strip())]
                    except (ValueError, IndexError):
                        continue
                    out[it.uid] = _normalize_summary(d, it)
                fails = 0
                break
            except requests.HTTPError as ex:
                code = ex.response.status_code if ex.response is not None else 0
                if code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(15 * (attempt + 1))
                    continue
                if code == 429:
                    wait = int(float(ex.response.headers.get("retry-after", "30")))
                    if wait > 90:
                        log(f"AI要約の利用上限に達しました（残りは次回以降に要約）")
                        return out
                    time.sleep(wait)
                    continue
                log(f"AI要約に失敗: {ex}")
                fails += 1
                break
            except ValueError as ex:
                if _retry_single and len(chunk) > 1:
                    log(f"AIの出力が途切れたため、{len(chunk)}件を1件ずつ要約し直します")
                    out.update(summarize_batch(chunk, {**cfg, "batch_size": 1}, _retry_single=False))
                else:
                    log(f"AI要約に失敗: {str(ex)[:150]}")
                    fails += 1
                break
            except Exception as ex:  # noqa: BLE001
                log(f"AI要約に失敗: {ex}")
                fails += 1
                break
        log(f"AI要約 {min(i + batch_size, len(items))}/{len(items)}件 ({provider})")
        if i + batch_size < len(items):
            time.sleep(interval)
    return out


def summarize_rule(item: Item) -> dict:
    """AIが使えない時の予備（本文から要点を抜き出すだけ）"""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?。])\s+|\n", item.raw_text) if len(s.strip()) > 15]
    who, action = "", ""
    if item.kind == "incident":
        who = item.meta.get("service", "")
        if not item.resolved:
            action = "影響がある場合は公式の状況ページで最新情報を確認してください"
    elif item.meta.get("action_by"):
        action = f"{fmt_jst(item.meta['action_by'])} までに対応が必要"
    return {"headline": truncate(item.title, 60), "points": [truncate(s, 120) for s in sentences[:3]],
            "who": who, "action": action, "label": "障害" if item.kind == "incident" else "",
            "engine": "rule"}


# ---------------------------------------------------------------------------
# 状態管理
# ---------------------------------------------------------------------------
class State:
    def __init__(self, path: Path, history_path: Path, history_limit: int):
        self.path, self.history_path, self.history_limit = path, history_path, history_limit
        self.seen: dict[str, str] = self._load(path, {})
        self.history: list[dict] = self._load(history_path, [])
        self.first_run = not path.exists()

    @staticmethod
    def _load(p: Path, default):
        try:
            return json.loads(p.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            return default

    def classify(self, item: Item) -> str:
        prev = self.seen.get(item.uid)
        if prev is None:
            return "new"
        if prev != item.version:
            return "updated"
        return "same"

    def record(self, item: Item) -> None:
        self.seen[item.uid] = item.version
        self.history = [h for h in self.history if h["uid"] != item.uid]
        self.history.append(asdict(item) | {"seen_at": to_iso(None)})

    def save(self) -> None:
        self.history.sort(key=lambda h: h.get("published", ""), reverse=True)
        self.history = self.history[: self.history_limit]
        keep = {h["uid"] for h in self.history}
        # seen は履歴より多めに保持（再通知防止）
        if len(self.seen) > self.history_limit * 5:
            self.seen = {k: v for k, v in self.seen.items() if k in keep}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.seen, ensure_ascii=False, indent=1), "utf-8")
        self.history_path.write_text(json.dumps(self.history, ensure_ascii=False, indent=1), "utf-8")


# ---------------------------------------------------------------------------
# 通知
# ---------------------------------------------------------------------------
def item_label(item: Item) -> str:
    if item.kind == "incident":
        if item.resolved:
            return "✅ 障害 復旧"
        return "🔄 障害 更新" if item.is_update else "🚨 障害 発生"
    return "🔄 Copilot 更新" if item.is_update else "✨ Copilot 新機能"


IMPACT_MARK = {"高": "🔴", "中": "🟡", "低": "⚪", "なし": "⚪"}


def item_text(item: Item, with_link: bool = True) -> str:
    s = item.summary
    L: list[str] = []
    head = (f"【{s['label']}】" if s.get("label") else "") + (s.get("headline") or item.title)
    L.append(head)
    imp = s.get("impact") or {}
    if imp.get("level"):
        L.append(f"{IMPACT_MARK.get(imp['level'], '')} 自社への影響: {imp['level']}" + (f" — {imp['reason']}" if imp.get("reason") else ""))
    if imp.get("paid"):
        L.append(f"　└ 有償版の人: {imp['paid']}")
    if imp.get("free"):
        L.append(f"　└ 無償版の人: {imp['free']}")
    meta_bits = [item.meta.get(k) for k in ("service", "status", "classification") if item.meta.get(k)]
    if meta_bits:
        L.append("状況: " + " / ".join(map(str, meta_bits)))
    if s.get("overview"):
        L += ["", s["overview"]]
    det = s.get("details") or s.get("points") or []
    if det:
        L += ["", "■ 内容"] + [f"・{x}" for x in det]
    for key, name in (("timeline", "時期"), ("who", "対象"), ("license", "必要なライセンス")):
        if s.get(key):
            L.append(f"■ {name}: {s[key]}")
    if s.get("admin_action"):
        L.append(f"■ 管理者がやること: {s['admin_action']}")
    if s.get("user_action"):
        L.append(f"■ 社員がやること: {s['user_action']}")
    if not s.get("admin_action") and not s.get("user_action") and s.get("action"):
        L.append(f"■ 対応: {s['action']}")
    if s.get("caution"):
        L.append(f"■ 注意点: {s['caution']}")
    if s.get("terms"):
        L.append("■ 用語: " + " / ".join(f"{t['term']}＝{t.get('desc', '')}" for t in s["terms"]))
    L += ["", f"出典: {item.source}（{fmt_jst(item.published)}）", f"原題: {truncate(item.title, 120)}"]
    if with_link and item.link:
        L.append(item.link)
    return "\n".join(L)


class Notifier:
    def __init__(self, cfg: dict, dry_run: bool):
        self.cfg, self.dry = cfg, dry_run

    # --- 個別チャネル -------------------------------------------------
    def ntfy(self, title: str, body: str, priority: int, tags: list[str], click: str) -> None:
        topic = env("NTFY_TOPIC")
        if not topic:
            return
        server = env("NTFY_SERVER") or "https://ntfy.sh"
        headers = {}
        if env("NTFY_TOKEN"):
            headers["Authorization"] = f"Bearer {env('NTFY_TOKEN')}"
        payload = {"topic": topic, "title": title, "message": truncate(body, 1300), "priority": priority, "tags": tags}
        if click:
            payload["click"] = click
        requests.post(server.rstrip("/"), json=payload, headers=headers, timeout=HTTP_TIMEOUT).raise_for_status()

    def teams(self, title: str, body: str, link: str, color: str) -> None:
        url = env("TEAMS_WEBHOOK_URL")
        if not url:
            return
        card = {
            "type": "AdaptiveCard",
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4",
            "body": [
                {"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True, "color": color},
                {"type": "TextBlock", "text": truncate(body, 3500).replace("\n", "\n\n"), "wrap": True},
            ],
        }
        if link:
            card["actions"] = [{"type": "Action.OpenUrl", "title": "詳細を開く", "url": link}]
        payload = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}
        requests.post(url, json=payload, timeout=HTTP_TIMEOUT).raise_for_status()

    def discord(self, title: str, body: str, link: str, color: int) -> None:
        url = env("DISCORD_WEBHOOK_URL")
        if not url:
            return
        embed = {"title": truncate(title, 250), "description": truncate(body, 4000), "color": color}
        if link:
            embed["url"] = link
        requests.post(url, json={"embeds": [embed]}, timeout=HTTP_TIMEOUT).raise_for_status()

    def slack(self, title: str, body: str) -> None:
        url = env("SLACK_WEBHOOK_URL")
        if not url:
            return
        requests.post(url, json={"text": f"*{title}*\n{truncate(body, 3500)}"}, timeout=HTTP_TIMEOUT).raise_for_status()

    # --- 送信 ----------------------------------------------------------
    def send(self, title: str, body: str, *, link: str = "", level: str = "info") -> None:
        prio = {"critical": 5, "high": 4, "info": 3, "low": 2}[level]
        tags = {"critical": ["rotating_light"], "high": ["warning"], "info": ["sparkles"], "low": ["white_check_mark"]}[level]
        teams_color = {"critical": "Attention", "high": "Warning", "info": "Accent", "low": "Good"}[level]
        discord_color = {"critical": 0xD13438, "high": 0xFFB900, "info": 0x0078D4, "low": 0x107C10}[level]
        if self.dry:
            print("=" * 60, f"\n[{level}] {title}\n{body}\n")
            return
        for name, fn in (
            ("ntfy", lambda: self.ntfy(title, body, prio, tags, link)),
            ("teams", lambda: self.teams(title, body, link, teams_color)),
            ("discord", lambda: self.discord(title, body, link, discord_color)),
            ("slack", lambda: self.slack(title, body)),
        ):
            try:
                fn()
            except Exception as ex:  # noqa: BLE001
                log(f"{name} 通知に失敗: {ex}")

    def any_channel(self) -> bool:
        return any(env(k) for k in ("NTFY_TOPIC", "TEAMS_WEBHOOK_URL", "DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL"))

    def notify_items(self, items: list[Item], page_url: str) -> None:
        if not items:
            return
        max_individual = self.cfg.get("max_individual", 8)
        # 障害を先に
        items = sorted(items, key=lambda i: (i.kind != "incident", i.resolved, i.published))
        if len(items) <= max_individual:
            for it in items:
                lv = (it.summary.get("impact") or {}).get("level")
                level = "low" if it.resolved else ("critical" if it.kind == "incident" and not it.is_update else
                                                     "high" if it.kind == "incident" or lv == "高" else
                                                     "low" if lv in ("低", "なし") else "info")
                self.send(f"{item_label(it)}: {truncate(it.summary.get('headline') or it.title, 80)}",
                          item_text(it), link=it.link or page_url, level=level)
            return
        # 件数が多い場合はダイジェスト1通にまとめる
        inc = [i for i in items if i.kind == "incident"]
        cop = [i for i in items if i.kind == "copilot"]
        lines = []
        if inc:
            lines.append(f"■ 障害情報 {len(inc)}件")
            lines += [f"{item_label(i)} {truncate(i.summary.get('headline') or i.title, 70)}" for i in inc[:15]]
        if cop:
            lines.append(f"■ Copilot 新機能・変更 {len(cop)}件")
            lines += [f"{IMPACT_MARK.get((i.summary.get('impact') or {}).get('level'), '・')} {truncate(i.summary.get('headline') or i.title, 70)}" for i in cop[:15]]
        if page_url:
            lines.append(f"\n一覧: {page_url}")
        active = any(not i.resolved for i in inc)
        self.send(f"Microsoft 情報まとめ（{len(items)}件）", "\n".join(lines), link=page_url,
                  level="high" if active else "info")


# ---------------------------------------------------------------------------
# まとめページ生成
# ---------------------------------------------------------------------------
PAGE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Microsoft 障害 & Copilot 新機能ウォッチ</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--sub:#5b6570;--line:#e3e6ea;--red:#c4314b;--amb:#b7791f;--grn:#2f7d32;--blu:#0f6cbd}
@media (prefers-color-scheme:dark){:root{--bg:#121418;--card:#1b1e24;--ink:#e8eaed;--sub:#9aa3ad;--line:#2a2f37}}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,"Hiragino Sans","Yu Gothic UI",sans-serif;background:var(--bg);color:var(--ink);line-height:1.6}
header{padding:20px 16px 8px;max-width:960px;margin:auto}h1{font-size:1.3rem;margin:0 0 4px}.upd{color:var(--sub);font-size:.85rem}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 14px;font-size:.9rem}
.stat b{font-size:1.2rem;margin-right:4px}
nav{max-width:960px;margin:auto;padding:0 16px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
nav button{border:1px solid var(--line);background:var(--card);color:var(--ink);padding:6px 14px;border-radius:999px;cursor:pointer;font-size:.9rem}
nav button.on{background:var(--blu);color:#fff;border-color:var(--blu)}
nav input{flex:1;min-width:160px;padding:7px 12px;border-radius:999px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
main{max-width:960px;margin:auto;padding:12px 16px 40px;display:grid;gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;border-left:5px solid var(--blu)}
.card.inc{border-left-color:var(--red)}.card.inc.res{border-left-color:var(--grn)}
.top{display:flex;gap:8px;flex-wrap:wrap;align-items:center;font-size:.78rem;color:var(--sub)}
.badge{padding:1px 8px;border-radius:999px;background:var(--line);color:var(--ink);font-size:.75rem}
.badge.r{background:var(--red);color:#fff}.badge.g{background:var(--grn);color:#fff}.badge.b{background:var(--blu);color:#fff}
h2{font-size:1.02rem;margin:6px 0}ul{margin:4px 0 6px;padding-left:1.2em}li{margin:2px 0}
.kv{font-size:.85rem;color:var(--sub)}.kv b{color:var(--ink);font-weight:600}
a{color:var(--blu)}.orig{font-size:.8rem;color:var(--sub);margin-top:4px}
.empty{color:var(--sub);text-align:center;padding:40px}
.imp{display:flex;gap:8px;align-items:flex-start;padding:8px 10px;border-radius:8px;margin:8px 0;font-size:.88rem;background:var(--bg)}
.imp b{white-space:nowrap}.imp.h{background:#fde7ea;color:#7a1023}.imp.m{background:#fff4d6;color:#6b4a00}
@media (prefers-color-scheme:dark){.imp.h{background:#3b1820;color:#ffb3c0}.imp.m{background:#3a3117;color:#ffe08a}}
.ov{margin:6px 0 4px}.isub{margin-top:3px;font-size:.84rem}.sec{font-size:.8rem;font-weight:700;color:var(--sub);margin-top:8px}
table.info{border-collapse:collapse;width:100%;font-size:.86rem;margin:6px 0}
table.info th{text-align:left;white-space:nowrap;color:var(--sub);font-weight:600;padding:3px 10px 3px 0;vertical-align:top;width:7.5em}
table.info td{padding:3px 0}
.act{border:1px solid var(--line);border-radius:8px;padding:6px 10px;margin:4px 0;font-size:.88rem}
.terms{font-size:.82rem;color:var(--sub);margin-top:6px}
.tools{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.tools button{border:1px solid var(--line);background:var(--bg);color:var(--ink);padding:5px 12px;border-radius:999px;cursor:pointer;font-size:.85rem}
.tools button.on{background:#ffb900;border-color:#ffb900;color:#1b1f24;font-weight:600}
.rbox{display:none;margin-top:8px;padding:10px;border:1px dashed var(--line);border-radius:8px;font-size:.88rem}
.rbox.open{display:block}.rbox label{display:block;margin:4px 0}
.rbox input,.rbox textarea{font:inherit;padding:5px 8px;border-radius:6px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
.rbox textarea{width:100%;min-height:52px}.rbox .row{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.rbox .row button{border:1px solid var(--blu);background:var(--blu);color:#fff;padding:5px 12px;border-radius:6px;cursor:pointer;font-size:.85rem}
.rbox .row button.sub{background:transparent;color:var(--blu)}
.rbadge{display:inline-block;margin-top:6px;padding:2px 10px;border-radius:999px;font-size:.8rem;background:#e8f1fb;color:var(--blu)}
.rbadge.due{background:var(--red);color:#fff}.memo{font-size:.85rem;margin-top:4px;color:var(--sub)}
.duebar{max-width:960px;margin:8px auto 0;padding:0 16px}.duebar div{background:#fde7ea;color:#7a1023;border-radius:10px;padding:10px 14px;cursor:pointer;font-size:.9rem}
@media (prefers-color-scheme:dark){.rbadge{background:#1d2b3a}.duebar div{background:#3b1820;color:#ffb3c0}}
</style></head><body>
<header><h1>Microsoft 障害 & Copilot 新機能ウォッチ</h1>
<div class="upd">最終更新: __UPDATED__ JST</div>
<div class="stats" id="stats"></div></header>
<nav><button data-f="all" class="on">すべて</button><button data-f="active">🚨 発生中の障害</button>
<button data-f="incident">障害履歴</button><button data-f="copilot">✨ Copilot</button>
<button data-f="impact">🔴🟡 自社に影響あり</button>
<button data-f="saved" id="savedBtn">⭐ 保存済み</button>
<input id="q" placeholder="キーワードで絞り込み（例: Teams, Word）"></nav>
<div class="duebar" id="duebar"></div>
<main id="list"></main>
<script>
const DATA=__DATA__;
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const PH={"In development":"開発中","Rolling out":"展開中","Launched":"提供済み","Preview":"プレビュー","General Availability":"一般提供","Cancelled":"中止"};
const jst=iso=>{if(!iso)return"";const d=new Date(iso);return d.toLocaleString("ja-JP",{timeZone:"Asia/Tokyo",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"})};
let filter="all";
const KEY="msw_saved_v1";
let SAVED={};try{SAVED=JSON.parse(localStorage.getItem(KEY)||"{}")||{}}catch(e){SAVED={}}
const persist=()=>{try{localStorage.setItem(KEY,JSON.stringify(SAVED))}catch(e){}};
const today=()=>new Date().toLocaleDateString("sv-SE",{timeZone:"Asia/Tokyo"});
const isDue=u=>SAVED[u]&&SAVED[u].remind&&SAVED[u].remind<=today();
const byUid=Object.fromEntries(DATA.map(d=>[d.uid,d]));
function ics(d,date,memo){
  const s=d.summary||{},dt=date.replace(/-/g,"");
  const e=t=>String(t||"").replace(/\\/g,"\\\\").replace(/\n/g,"\\n").replace(/([,;])/g,"\\$1");
  const desc=[memo?("メモ: "+memo):"",s.overview||"",(s.details||[]).map(x=>"・"+x).join("\n"),s.timeline?("時期: "+s.timeline):"",d.link||""].filter(Boolean).join("\n");
  const txt=["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//MS Watch//JP","BEGIN:VEVENT",
    "UID:"+btoa(unescape(encodeURIComponent(d.uid))).replace(/[^A-Za-z0-9]/g,"")+"@ms-watch",
    "DTSTAMP:"+new Date().toISOString().replace(/[-:]/g,"").split(".")[0]+"Z",
    "DTSTART;TZID=Asia/Tokyo:"+dt+"T090000","DTEND;TZID=Asia/Tokyo:"+dt+"T093000",
    "SUMMARY:"+e("[MS Watch] "+(s.headline||d.title)),"DESCRIPTION:"+e(desc),d.link?"URL:"+d.link:"",
    "BEGIN:VALARM","ACTION:DISPLAY","TRIGGER:PT0M","DESCRIPTION:"+e(s.headline||d.title),"END:VALARM",
    "END:VEVENT","END:VCALENDAR"].filter(Boolean).join("\r\n");
  const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([txt],{type:"text/calendar"}));
  a.download="ms-watch-"+dt+".ics";document.body.appendChild(a);a.click();a.remove();
}
function toggleSave(u){if(SAVED[u]){if(SAVED[u].remind&&!confirm("リマインドとメモも消えます。保存を解除しますか？"))return;delete SAVED[u]}else SAVED[u]={at:Date.now()};persist();render()}
function setRemind(u,cal){
  const box=document.querySelector(`[data-rbox="${CSS.escape(u)}"]`);
  const date=box.querySelector("input").value,memo=box.querySelector("textarea").value.trim();
  if(!date){alert("日付を選んでください");return}
  SAVED[u]={...(SAVED[u]||{at:Date.now()}),remind:date,memo};persist();
  if(cal)ics(byUid[u],date,memo);render();
}
function clearRemind(u){if(SAVED[u]){delete SAVED[u].remind;persist();render()}}
function openR(u){document.querySelector(`[data-rbox="${CSS.escape(u)}"]`).classList.toggle("open")}
document.addEventListener("click",ev=>{const b=ev.target.closest("[data-act]");if(!b)return;const u=b.dataset.u;
  ({save:()=>toggleSave(u),open:()=>openR(u),set:()=>setRemind(u,false),cal:()=>setRemind(u,true),clr:()=>clearRemind(u)})[b.dataset.act]()});
function render(){
  const q=document.getElementById("q").value.trim().toLowerCase();
  const rows=DATA.filter(d=>{
    if(filter==="active"&&!(d.kind==="incident"&&!d.meta.resolved))return false;
    if(filter==="incident"&&d.kind!=="incident")return false;
    if(filter==="copilot"&&d.kind!=="copilot")return false;
    if(filter==="saved"&&!SAVED[d.uid])return false;
    if(filter==="due"&&!isDue(d.uid))return false;
    if(filter==="impact"&&!["高","中"].includes((d.summary.impact||{}).level))return false;
    if(q&&!JSON.stringify([d.title,d.summary,d.meta,d.source]).toLowerCase().includes(q))return false;
    return true});
  if(filter==="saved"||filter==="due")rows.sort((a,b)=>((SAVED[a.uid].remind||"9")>(SAVED[b.uid].remind||"9")?1:-1));
  const n=Object.keys(SAVED).filter(u=>byUid[u]).length;document.getElementById("savedBtn").textContent=`⭐ 保存済み（${n}）`;
  const due=Object.keys(SAVED).filter(u=>byUid[u]&&isDue(u));
  document.getElementById("duebar").innerHTML=due.length?`<div onclick="setF('due')">⏰ リマインドの日を迎えた記事が ${due.length}件 あります（タップで表示）</div>`:"";
  const el=document.getElementById("list");
  if(!rows.length){el.innerHTML='<div class="empty">該当する情報はありません</div>';return}
  el.innerHTML=rows.map(d=>{
    const s=d.summary||{},m=d.meta||{},inc=d.kind==="incident";
    const b=inc?(m.resolved?'<span class="badge g">復旧/解決</span>':'<span class="badge r">発生中</span>'):'<span class="badge b">Copilot</span>';
    const extra=[...new Set([s.label,m.service,m.status,m.classification,PH[m.phase]||m.phase].filter(Boolean))].map(x=>`<span class="badge">${esc(x)}</span>`).join("");
    const det=(s.details&&s.details.length?s.details:(s.points||[])).map(p=>`<li>${esc(p)}</li>`).join("");
    const imp=s.impact||{},lv=imp.level||"";
    const sub=[["有償版の人",imp.paid],["無償版の人",imp.free]].filter(r=>r[1]).map(r=>`<div class="isub"><b>${r[0]}:</b> ${esc(r[1])}</div>`).join("");
    const impHtml=lv?`<div class="imp ${lv==="高"?"h":lv==="中"?"m":""}"><div><b>${{"高":"🔴","中":"🟡"}[lv]||"⚪"} 自社への影響: ${esc(lv)}</b> ${esc(imp.reason||"")}${sub}</div></div>`:"";
    const rows2=[["時期",s.timeline],["対象",s.who],["必要なライセンス",s.license]].filter(r=>r[1]).map(r=>`<tr><th>${r[0]}</th><td>${esc(r[1])}</td></tr>`).join("");
    const acts=[["🛠 管理者がやること",s.admin_action],["👤 社員がやること",s.user_action]].filter(r=>r[1]);
    if(!acts.length&&s.action)acts.push(["対応",s.action]);
    const terms=(s.terms||[]).map(t=>`<b>${esc(t.term)}</b>: ${esc(t.desc)}`).join(" ／ ");
    return `<article class="card ${inc?"inc":""} ${m.resolved?"res":""}">
      <div class="top">${b}${extra}<span>${esc(d.source)}</span><span>${jst(d.published)}</span></div>
      <h2>${esc(s.headline||d.title)}</h2>
      ${impHtml}
      ${s.overview?`<p class="ov">${esc(s.overview)}</p>`:""}
      ${det?`<div class="sec">内容</div><ul>${det}</ul>`:""}
      ${rows2?`<table class="info">${rows2}</table>`:""}
      ${acts.map(a=>`<div class="act"><b>${a[0]}:</b> ${esc(a[1])}</div>`).join("")}
      ${s.caution?`<div class="act"><b>⚠ 注意点:</b> ${esc(s.caution)}</div>`:""}
      ${terms?`<div class="terms">📖 ${terms}</div>`:""}
      ${(()=>{const sv=SAVED[d.uid],u=esc(d.uid);
        const rb=sv&&sv.remind?`<div class="rbadge ${isDue(d.uid)?"due":""}">⏰ ${sv.remind.replace(/-/g,"/")} にリマインド${isDue(d.uid)?"（今日以前）":""}</div>`:"";
        const memo=sv&&sv.memo?`<div class="memo">📝 ${esc(sv.memo)}</div>`:"";
        const def=(sv&&sv.remind)||new Date(Date.now()+7*864e5).toLocaleDateString("sv-SE",{timeZone:"Asia/Tokyo"});
        return `${rb}${memo}<div class="tools"><button data-act="save" data-u="${u}" class="${sv?"on":""}">${sv?"★ 保存済み":"☆ 保存"}</button>
          <button data-act="open" data-u="${u}">⏰ リマインド${sv&&sv.remind?"を変更":""}</button></div>
          <div class="rbox" data-rbox="${u}"><label>リマインドする日 <input type="date" value="${def}" min="${today()}"></label>
          <label>メモ（任意）<textarea placeholder="例: 情シスに展開時期を確認する">${esc((sv&&sv.memo)||"")}</textarea></label>
          <div class="row"><button data-act="cal" data-u="${u}">📅 保存してカレンダーに追加</button><button class="sub" data-act="set" data-u="${u}">このサイトだけに保存</button>
          ${sv&&sv.remind?`<button class="sub" data-act="clr" data-u="${u}">リマインド解除</button>`:""}</div>
          <div class="memo">「カレンダーに追加」を押すと、その日の9:00に通知が鳴る予定ファイル（.ics）が開きます。</div></div>`})()}
      <div class="orig">原題: ${esc(d.title)} ${d.link?`— <a href="${esc(d.link)}" target="_blank" rel="noopener">原文を開く</a>`:""}</div>
    </article>`}).join("");
}
const act=DATA.filter(d=>d.kind==="incident"&&!d.meta.resolved).length;
const wk=Date.now()-7*864e5;
const cop7=DATA.filter(d=>d.kind==="copilot"&&new Date(d.published)>wk).length;
document.getElementById("stats").innerHTML=`<div class="stat"><b style="color:var(--red)">${act}</b>発生中の障害</div><div class="stat"><b style="color:var(--blu)">${cop7}</b>Copilot新着（7日）</div><div class="stat"><b style="color:var(--amb)">${DATA.filter(d=>["高","中"].includes((d.summary.impact||{}).level)).length}</b>自社に影響あり</div><div class="stat"><b>${DATA.length}</b>件 保存中</div>`;
function setF(f){filter=f;document.querySelectorAll("nav button").forEach(x=>x.classList.toggle("on",x.dataset.f===f||(f==="due"&&x.dataset.f==="saved")));render();window.scrollTo(0,0)}
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>setF(b.dataset.f));
document.getElementById("q").oninput=render;render();
</script></body></html>
"""


def build_page(history: list[dict], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    slim = [{k: h.get(k) for k in ("kind", "source", "uid", "title", "link", "published", "meta", "summary")} for h in history]
    data = json.dumps(slim, ensure_ascii=False).replace("</", "<\\/")
    page = PAGE_TEMPLATE.replace("__DATA__", data).replace("__UPDATED__", datetime.now(JST).strftime("%Y-%m-%d %H:%M"))
    out.write_text(page, "utf-8")


# ---------------------------------------------------------------------------
# メイン処理
# ---------------------------------------------------------------------------
def collect(cfg: dict) -> list[Item]:
    items: list[Item] = []
    jobs: list[tuple[str, Any]] = []
    for f in cfg.get("incident_feeds", []):
        if f.get("enabled", True):
            jobs.append((f.get("name", f["url"]), lambda f=f: fetch_rss(f, "incident")))
    for f in cfg.get("copilot_feeds", []):
        if f.get("enabled", True):
            jobs.append((f.get("name", f["url"]), lambda f=f: fetch_rss(f, "copilot")))
    g = cfg.get("graph", {})
    if g.get("enabled", True) and env("MS_TENANT_ID"):
        if g.get("issues", {}).get("enabled", True):
            jobs.append(("Graph issues", lambda: fetch_graph_issues(g.get("issues", {}))))
        if g.get("messages", {}).get("enabled", True):
            jobs.append(("Graph messages", lambda: fetch_graph_messages(g.get("messages", {}))))
    for name, job in jobs:
        try:
            got = job()
            log(f"取得 {name}: {len(got)}件")
            items.extend(got)
        except Exception as ex:  # noqa: BLE001
            log(f"取得失敗 {name}: {ex}")
    # uid 重複除去
    uniq: dict[str, Item] = {}
    for it in items:
        uniq[it.uid] = it
    return list(uniq.values())


def run_once(cfg: dict, args) -> None:
    paths = cfg.get("paths", {})
    state = State(
        BASE_DIR / paths.get("state", "state/seen.json"),
        BASE_DIR / paths.get("history", "state/history.json"),
        cfg.get("history_limit", 400),
    )
    notifier = Notifier(cfg.get("notify", {}), args.dry_run)
    items = collect(cfg)

    notify_updates = cfg.get("notify", {}).get("notify_updates", {"incident": True, "copilot": False})
    scfg = cfg.get("summary", {})
    prev = {h["uid"]: h.get("summary") or {} for h in state.history}

    changed: list[Item] = []
    for it in sorted(items, key=lambda i: i.published, reverse=True):
        status = state.classify(it)
        if status == "same":
            # 以前ルールベース要約だった記事は、AIが使えるならやり直す
            if prev.get(it.uid, {}).get("v") == SUMMARY_VERSION or not _ai_provider(scfg):
                continue
            it.is_update = False
            it.meta["_resummarize"] = True
        else:
            it.is_update = status == "updated"
        changed.append(it)

    # AI要約（上限件数まで。新しい記事を優先）
    limit = scfg.get("max_ai_per_run", 80)
    scfg = {**scfg, "company_profile": env("COMPANY_PROFILE") or cfg.get("company_profile", "")}
    # 新着・更新を優先し、古い要約の作り直しは後回し
    changed.sort(key=lambda i: (bool(i.meta.get("_resummarize")), ), reverse=False)
    ai = summarize_batch(changed[:limit], scfg)
    to_notify: list[Item] = []
    for it in changed:
        resum = it.meta.pop("_resummarize", False)
        it.summary = ai.get(it.uid) or (prev.get(it.uid) if resum and prev.get(it.uid) else summarize_rule(it))
        state.record(it)
        if resum:
            continue
        if state.first_run and not cfg.get("notify", {}).get("notify_on_first_run", False):
            continue
        if it.is_update and not notify_updates.get(it.kind, False):
            continue
        to_notify.append(it)

    log(f"新着/更新: {len(to_notify)}件 を通知" + ("（初回実行のため通知は省略）" if state.first_run and not to_notify else ""))
    notifier.notify_items(to_notify, cfg.get("page_url", ""))
    state.save()
    build_page(state.history, BASE_DIR / paths.get("page", "docs/index.html"))
    log("まとめページを更新しました")


def load_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def main() -> None:
    ap = argparse.ArgumentParser(description="Microsoft 障害 & Copilot 新機能ウォッチャー")
    ap.add_argument("-c", "--config", default=str(BASE_DIR / "config.yaml"))
    ap.add_argument("--dry-run", action="store_true", help="通知せず標準出力に表示")
    ap.add_argument("--loop", type=int, default=0, metavar="MIN", help="指定分ごとに繰り返し実行")
    ap.add_argument("--test-notify", action="store_true", help="通知先にテスト送信")
    args = ap.parse_args()

    cfg = load_config(Path(args.config))
    if env("PAGE_URL") and not cfg.get("page_url"):
        cfg["page_url"] = env("PAGE_URL")
    if args.test_notify:
        n = Notifier(cfg.get("notify", {}), args.dry_run)
        if not n.any_channel() and not args.dry_run:
            sys.exit("通知先が未設定です（NTFY_TOPIC / TEAMS_WEBHOOK_URL / DISCORD_WEBHOOK_URL / SLACK_WEBHOOK_URL）")
        n.send("MS Watch テスト通知", "通知の設定は正常です。", link=cfg.get("page_url", ""), level="info")
        log("テスト通知を送信しました")
        return

    while True:
        try:
            run_once(cfg, args)
        except Exception as ex:  # noqa: BLE001
            log(f"実行エラー: {ex}")
            if not args.loop:
                raise
        if not args.loop:
            break
        time.sleep(args.loop * 60)


if __name__ == "__main__":
    main()
