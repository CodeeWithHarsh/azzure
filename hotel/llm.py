"""Optional AI service. Plain HTTP so no SDK is needed.

Supported: Anthropic (Claude), OpenAI or any OpenAI-compatible server
(Groq, OpenRouter, a local Ollama ...), and Google Gemini.
If no key is set, the program runs on rules alone.
"""
import json
import re
import urllib.error
import urllib.request
from typing import Optional

DEFAULT_MODELS = {
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
}


class LLMError(Exception):
    pass


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise LLMError(f"no JSON in answer: {text[:200]}")
    try:
        return json.loads(text[start:end + 1])
    except ValueError as e:
        raise LLMError(f"bad JSON from AI: {e}: {text[:200]}")


class LLM:
    def __init__(self, cfg):
        self.provider = cfg.llm_provider
        self.key = ""
        if not self.provider:
            if cfg.anthropic_key:
                self.provider = "anthropic"
            elif cfg.openai_key:
                self.provider = "openai"
            elif cfg.gemini_key:
                self.provider = "gemini"
        if self.provider == "anthropic":
            self.key = cfg.anthropic_key
        elif self.provider == "openai":
            self.key = cfg.openai_key
        elif self.provider == "gemini":
            self.key = cfg.gemini_key
        self.model = cfg.llm_model or DEFAULT_MODELS.get(self.provider, "")
        self.base_url = cfg.llm_base_url
        self.timeout = cfg.llm_timeout
        self.enabled = bool(self.provider and (self.key or (self.provider == "openai" and self.base_url)))
        self.calls = 0
        self.failures = 0

    def describe(self) -> str:
        if not self.enabled:
            return "off (rules only)"
        return f"{self.provider} / {self.model}"

    def _post(self, url: str, body: dict, headers: dict) -> dict:
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "hotel-agent/1.0", **headers}
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise LLMError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
        except Exception as e:  # network, timeout, bad JSON
            raise LLMError(f"{type(e).__name__}: {e}")

    def ask_json(self, system: str, user: str, max_tokens: int = 700) -> dict:
        if not self.enabled:
            raise LLMError("AI is not configured")
        self.calls += 1
        try:
            if self.provider == "anthropic":
                out = self._post(
                    (self.base_url or "https://api.anthropic.com") + "/v1/messages",
                    {"model": self.model, "max_tokens": max_tokens, "temperature": 0, "system": system,
                     "messages": [{"role": "user", "content": user}]},
                    {"x-api-key": self.key, "anthropic-version": "2023-06-01"})
                text = "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text")
            elif self.provider == "openai":
                base = (self.base_url or "https://api.openai.com/v1").rstrip("/")
                body = {"model": self.model, "temperature": 0, "max_tokens": max_tokens,
                        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
                if not self.base_url:
                    body["response_format"] = {"type": "json_object"}
                headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
                out = self._post(base + "/chat/completions", body, headers)
                text = out["choices"][0]["message"]["content"]
            elif self.provider == "gemini":
                url = (f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
                       f"?key={self.key}")
                out = self._post(url, {
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": {"temperature": 0, "responseMimeType": "application/json",
                                         "maxOutputTokens": max_tokens},
                }, {})
                text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"])
            else:
                raise LLMError(f"unknown provider {self.provider}")
            return extract_json(text)
        except LLMError:
            self.failures += 1
            raise
        except Exception as e:
            self.failures += 1
            raise LLMError(f"{type(e).__name__}: {e}")

    def ping(self) -> Optional[str]:
        """Returns None if the AI answers, else the error text."""
        try:
            r = self.ask_json("Answer with JSON only.", 'Reply with {"ok": true}', max_tokens=20)
            return None if r.get("ok") else f"unexpected answer {r}"
        except LLMError as e:
            return str(e)
