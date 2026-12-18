# -*- coding: utf-8 -*-
"""OpenAI 兼容 LLM 客户端（DeepSeek/通义/Kimi 等国内云API均兼容此协议）"""
import json
import re

import requests


class LLMError(Exception):
    pass


def chat(cfg_llm, messages, temperature=0.1, max_retries=3):
    base_url = cfg_llm.get("base_url", "").rstrip("/")
    api_key = cfg_llm.get("api_key", "")
    model = cfg_llm.get("model", "")
    timeout = int(cfg_llm.get("timeout_seconds", 180))
    if not base_url or not api_key or "填入" in api_key:
        raise LLMError("LLM 未配置：请在 config.json 的 llm 段填入 base_url/api_key/model")
    url = f"{base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {"model": model, "messages": messages,
               "temperature": temperature, "response_format": {"type": "json_object"}}
    last_err = None
    for i in range(max_retries):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=timeout)
            if r.status_code != 200:
                raise LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
            data = r.json()
            return data["choices"][0]["message"]["content"]
        except LLMError:
            raise
        except Exception as e:
            last_err = e
    raise LLMError(f"LLM 请求失败(重试{max_retries}次): {last_err}")


def parse_json(text):
    """从 LLM 回复中稳健提取 JSON 对象"""
    text = text.strip()
    # 去掉 ```json 包裹
    m = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 截取第一个 { 到最后一个 }
        s, e = text.find("{"), text.rfind("}")
        if s >= 0 and e > s:
            return json.loads(text[s:e + 1])
        raise
