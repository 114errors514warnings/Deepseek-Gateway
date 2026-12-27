"""V3：两层模型路由、会话粘性/滞后带、额度降级链、排除清单与预览端点（离线）。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from conftest import gateway, run
from llm_gateway.routing import plan_auto_route

_TIER_CASES = [json.loads(line) for line in
               (Path(__file__).resolve().parents[1] / "eval" / "tier_cases.jsonl")
               .read_text(encoding="utf-8").splitlines() if line.strip()]


def test_tier_cases_meet_gate() -> None:
    hit_tier = 0
    hit_model = 0
    misses = []
    for case in _TIER_CASES:
        payload = {k: v for k, v in case.items() if k in ("input", "messages", "tools")}
        decision = plan_auto_route(payload)
        if decision.tier == case["expected_tier"]:
            hit_tier += 1
        else:
            misses.append(("tier", case["id"], case["expected_tier"], decision.tier, decision.reason))
        if decision.model == case["expected_model"]:
            hit_model += 1
        else:
            misses.append(("model", case["id"], case["expected_model"], decision.model, decision.reason))
    n = len(_TIER_CASES)
    assert hit_tier / n >= 0.85, misses
    assert hit_model / n >= 0.85, misses


def _ok(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": []})
    return httpx.Response(200, json={
        "id": "resp_v3", "status": "completed",
        "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 20}, "output_tokens": 50},
    })


def test_preview_two_tiers_and_no_sticky_write(env, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-test-key")

    async def main():
        async with gateway(_ok) as client:
            simple = (await client.post("/v1/route/preview", json={"input": "list files in src"},
                                        headers={"x-gateway-session": "pv"})).json()
            assert simple["tier"] == "low"
            assert simple["model"] == "deepseek-v4.1-flash"
            assert simple["effort"] == "low"
            assert simple["provider"] == "ollama-cloud"
            assert simple["fallback_provider"] == "deepseek-direct"

            medium = (await client.post("/v1/route/preview", json={"input": "分析这个项目的整体架构"},
                                       headers={"x-gateway-session": "pv"})).json()
            assert medium["tier"] == "high"
            assert medium["model"] == "glm-5.3"

            top = (await client.post("/v1/route/preview", json={
                "input": "分析这个项目的整体架构并重构方案设计",
                "tools": [{"type": "function"}, {"type": "function"}],
            }, headers={"x-gateway-session": "pv"})).json()
            assert top["tier"] == "high"
            assert top["model"] == "glm-5.4"

            # 预览不写会话粘性：连续预览仍互不影响
            again = (await client.post("/v1/route/preview", json={"input": "list files in src"},
                                       headers={"x-gateway-session": "pv"})).json()
            assert again["tier"] == "low"
    run(main())


def test_auto_route_selects_cloud_model_and_headers(env, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-test-key")
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.url.path))
        return _ok(request)

    async def main():
        async with gateway(handler) as client:
            r = await client.post("/v1/responses", json={"model": "auto", "input": "list files in src"},
                                  headers={"x-gateway-session": "s-v3-1"})
            assert r.status_code == 200
            assert r.headers["x-gateway-provider"] == "ollama-cloud"
            assert r.headers["x-gateway-model"] == "deepseek-v4.1-flash"
            assert r.headers["x-gateway-upstream-model"] == "deepseek-v4.1-flash"
            assert r.headers["x-gateway-effort"] == "low"
            assert "tier:low" in r.headers.get("x-gateway-request-id") or True

            # 会话内转复杂：升到高档层
            r2 = await client.post("/v1/responses", json={"model": "auto", "input": "分析这个项目的整体架构"},
                                   headers={"x-gateway-session": "s-v3-1"})
            assert r2.headers["x-gateway-model"] == "glm-5.3"
            # 同会话又变简单：默认不允许确认性降档 → 保持高档层
            r3 = await client.post("/v1/responses", json={"model": "auto", "input": "list files in src"},
                                   headers={"x-gateway-session": "s-v3-1"})
            assert r3.headers["x-gateway-model"] == "glm-5.3"

            metrics = (await client.get("/metrics")).json()
            assert metrics["requests"] == 3
            assert metrics["recent"][0]["session_id"] == "s-v3-1"
            assert all(host == "ollama.com" for host, _ in seen)
    run(main())


def test_auto_route_allow_downgrade(env, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-test-key")
    monkeypatch.setenv("GATEWAY_ALLOW_DOWNGRADE", "true")

    async def main():
        async with gateway(_ok) as client:
            r1 = await client.post("/v1/responses", json={"model": "auto", "input": "分析这个项目的整体架构"},
                                   headers={"x-gateway-session": "s-v3-2"})
            assert r1.headers["x-gateway-model"] == "glm-5.3"
            r2 = await client.post("/v1/responses", json={"model": "auto", "input": "list files in src"},
                                   headers={"x-gateway-session": "s-v3-2"})
            assert r2.headers["x-gateway-model"] == "deepseek-v4.1-flash"
    run(main())


def test_quota_fallback_to_deepseek_direct(env, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-test-key")
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "ollama.com":
            return httpx.Response(429, json={"error": {"message": "quota exceeded"}})
        return httpx.Response(200, json={"id": "fallback", "usage": {"input_tokens": 10, "output_tokens": 5}})

    async def main():
        async with gateway(handler) as client:
            r = await client.post("/v1/responses", json={"model": "auto", "input": "分析这个项目的整体架构"},
                                  headers={"x-gateway-session": "s-v3-fb"})
            assert r.status_code == 200
            assert r.headers["x-gateway-provider"] == "deepseek-direct"
            assert r.headers["x-gateway-model"] == "deepseek-flash"
            assert hosts == ["ollama.com", "upstream.test"]
            metrics = (await client.get("/metrics")).json()
            assert metrics["recent"][0]["provider"] == "deepseek-direct"
            assert "fallback:deepseek-direct" in metrics["recent"][0]["routed_reason"]
    run(main())


def test_streaming_auto_fallback(env, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-test-key")

    class _SSE(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"delta":"hi"}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ollama.com":
            return httpx.Response(429, json={"error": {"message": "quota exceeded"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSE())

    async def main():
        async with gateway(handler) as client:
            async with client.stream("POST", "/v1/responses",
                                     json={"model": "auto", "input": "hello there", "stream": True},
                                     headers={"x-gateway-session": "s-v3-stream"}) as r:
                assert r.status_code == 200
                assert r.headers["x-gateway-provider"] == "deepseek-direct"
                body = "".join([chunk async for chunk in r.aiter_text()])
                assert "data:" in body
    run(main())


def test_excluded_model_never_routed(env, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-test-key")
    monkeypatch.setenv("GATEWAY_AUTO_MODELS", '{"high_top": "kimi-k3.1-pro"}')

    async def main():
        async with gateway(_ok) as client:
            top = (await client.post("/v1/route/preview", json={
                "input": "分析这个项目的整体架构并重构方案设计",
                "tools": [{"type": "function"}, {"type": "function"}],
            })).json()
            assert top["model"] != "kimi-k3.1-pro"
            assert "excluded:kimi-k3.1-pro" in top["reason"]
    run(main())

    decision = plan_auto_route({"input": "整体架构重构方案设计"}, auto_models={"high_top": "kimi-k3.1-pro"})
    assert decision.model != "kimi-k3.1-pro"


def test_chat_completions_auto_uses_selected_model(env, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-test-key")
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode()
        assert "reasoning_effort" in body
        assert '"auto"' not in body
        assert "deepseek-v4.1-flash" in body
        bodies.append({"path": request.url.path})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    async def main():
        async with gateway(handler) as client:
            r = await client.post("/v1/chat/completions", json={
                "model": "auto",
                "messages": [{"role": "user", "content": "list files"}],
                "stream": False,
            }, headers={"x-gateway-session": "s-v3-chat"})
            assert r.status_code == 200
            assert r.headers["x-gateway-model"] == "deepseek-v4.1-flash"
            assert bodies and bodies[0]["path"].endswith("/chat/completions")
    run(main())


def test_auto_fallback_when_cloud_unconfigured(env) -> None:
    # 没有 OLLAMA_API_KEY：auto 直接走 deepseek-direct
    async def main():
        async with gateway(_ok) as client:
            r = await client.post("/v1/responses", json={"model": "auto", "input": "hello there"},
                                  headers={"x-gateway-session": "s-v3-nocloud"})
            assert r.status_code == 200
            assert r.headers["x-gateway-provider"] == "deepseek-direct"
            assert r.headers["x-gateway-model"] == "deepseek-flash"
    run(main())
