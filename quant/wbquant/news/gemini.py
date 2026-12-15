"""Gemini 调用封装（直接走 HTTPS，不额外装 SDK）。

- API key 只从环境变量 GEMINI_API_KEY 读取，不写入任何日志或文件。
- 可开启 Google 搜索（grounding），返回的来源链接一并保存。
- 每次调用追加一行到 quant/news/calls.jsonl：模型、耗时、token 用量、来源数量、成败，便于核对费用。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-3.8-flash"  # 2026-12-11 用户 key 可用的最新非预览 Flash 模型
NEWS_DIR = Path(__file__).resolve().parents[2] / "news"


@dataclass
class GeminiResult:
    text: str
    model: str
    latency_s: float
    usage: dict = field(default_factory=dict)
    sources: list[dict] = field(default_factory=list)  # [{"title", "uri"}]，来自 Google 搜索
    queries: list[str] = field(default_factory=list)


class GeminiError(RuntimeError):
    pass


class GeminiClient:
    def __init__(self, model: str | None = None, timeout: float = 180, log_path: Path | None = None) -> None:
        self.model = model or os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL
        self.timeout = timeout
        self.log_path = log_path or NEWS_DIR / "calls.jsonl"
        if not os.environ.get("GEMINI_API_KEY"):
            raise GeminiError("环境变量 GEMINI_API_KEY 未设置")

    def generate(self, prompt: str, system: str | None = None, search: bool = True, temperature: float = 0.2, tag: str = "") -> GeminiResult:
        body: dict = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature},
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if search:
            body["tools"] = [{"google_search": {}}]
        data = json.dumps(body).encode("utf-8")
        t0 = time.time()
        last_err = None
        for attempt in range(3):
            req = urllib.request.Request(
                API.format(model=self.model),
                data=data,
                headers={"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    payload = json.load(r)
                break
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "replace")[:500]
                last_err = f"HTTP {e.code}: {msg}"
                if e.code not in (429, 500, 502, 503, 504):
                    break
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = str(e)
            time.sleep(5 * (attempt + 1))
        else:
            payload = None
        latency = time.time() - t0
        if payload is None:
            self._log(tag, latency, ok=False, error=last_err)
            raise GeminiError(last_err or "Gemini 调用失败")
        result = parse_response(payload, self.model, latency)
        self._log(tag, latency, ok=True, usage=result.usage, n_sources=len(result.sources))
        return result

    def _log(self, tag: str, latency: float, ok: bool, **extra) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        row = {"time_utc": datetime.now(timezone.utc).isoformat(), "tag": tag, "model": self.model, "ok": ok, "latency_s": round(latency, 2), **extra}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def parse_response(payload: dict, model: str, latency: float) -> GeminiResult:
    cands = payload.get("candidates") or []
    if not cands:
        raise GeminiError(f"Gemini 没有返回内容：{json.dumps(payload.get('promptFeedback', {}), ensure_ascii=False)[:300]}")
    c = cands[0]
    text = "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts", []) if not p.get("thought"))
    gm = c.get("groundingMetadata") or {}
    sources = [
        {"title": ch["web"].get("title", ""), "uri": ch["web"].get("uri", "")}
        for ch in gm.get("groundingChunks", [])
        if "web" in ch
    ]
    u = payload.get("usageMetadata") or {}
    usage = {k: u[k] for k in ("promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount", "toolUsePromptTokenCount", "totalTokenCount") if k in u}
    return GeminiResult(text=text, model=payload.get("modelVersion", model), latency_s=latency, usage=usage, sources=sources, queries=gm.get("webSearchQueries", []))


def extract_json(text: str) -> dict:
    """从模型回复里取出第一个完整的 JSON 对象（模型有时会在前后加说明或 ```json 包裹）。"""
    start = text.find("{")
    if start < 0:
        raise ValueError("回复里没有 JSON")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : i + 1])
    raise ValueError("JSON 不完整")
