"""Opt-in integration test. Requires a running C/M with local-chat, Qwen3 4B and Playwright."""
import os
import secrets
import socket
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Thread

import httpx
import uvicorn
from playwright.sync_api import sync_playwright, expect

from hermes_equipment_poc.http_client import JsonApiClient
from hermes_equipment_poc.orchestrator import AgentOrchestraStateStore, SingleOrchestrator, ContextManagerChatClient
from hermes_equipment_poc.web_service import create_app


class ExampleEvidence:
    def retrieve(self, **kwargs):
        return {"sources": [{
            "source_id": "D1", "record_id": "doc-1", "source_type": "document",
            "file_name": "sample.md", "text": "은하수 기록실의 열람 신청 코드는 별빛나루입니다.",
        }]}


def exercise(app, cm, address):
    worker = app.state.worker
    with sync_playwright() as pw, ThreadPoolExecutor(1) as pool:
        browser = pw.chromium.launch(channel=os.environ.get("AO_BROWSER", "msedge"), headless=True)
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(address)
            submit = page.locator("#submit")
            field = page.locator("#objective")
            question = "은하수 기록실의 열람 신청 코드는 무엇인가요? 근거 번호 [D1]을 인용하세요."
            expect(page.locator("#mode")).to_contain_text("C/M 사용 가능")
            field.fill(question)
            key = {"X-CM-Cancel-Token": secrets.token_hex(16)}
            first = pool.submit(cm.post, "/v1/chat/completions", headers=key, json={
                "model": "local-chat", "max_tokens": 1800, "temperature": 0,
                "messages": [{"role": "user", "content": "1부터 500까지 숫자마다 한글로 읽는 방법을 하나씩 줄마다 적어 주세요."}]})
            try:
                expect(page.locator("#mode")).to_contain_text("답변 생성 중")
                expect(submit).to_be_disabled()
                expect(field).to_have_value(question)
                response = page.request.post(address + "/v1/tasks", data={"objective": question},
                                             headers={"X-AO-Request": "1"})
                assert response.status == 429, response.status
                assert "다시 전송" in response.json()["detail"]
                with closing(worker.db()) as db:
                    assert db.execute("SELECT count(*) FROM web_jobs").fetchone()[0] == 0
            finally:
                stopped = cm.post("/v1/cancel", headers=key)
            assert stopped.status_code == 202 and first.result().status_code == 409
            expect(submit).to_be_enabled(timeout=20000)
            expect(field).to_have_value(question)
            with closing(worker.db()) as db:
                assert db.execute("SELECT count(*) FROM web_jobs").fetchone()[0] == 0
            print("PASS: 429, no queued job, draft kept, manual retry available")
            with page.expect_response(lambda r: r.url == address + "/v1/tasks" and r.request.method == "POST") as res:
                submit.click()
            assert res.value.status == 202
            task = res.value.json()["task_id"]
            for _ in range(240):
                result = page.request.get(address + "/v1/tasks/" + task).json()
                if result.get("submission_status") in ("failed", "completed"):
                    break
                time.sleep(0.25)
            assert result["submission_status"] == "completed", (result["submission_status"], result["error"])
            assert "별빛나루" in result["answer"] and "[D1]" in result["answer"], result["answer"]
            assert not errors, errors
            print("PASS: A/O -> C/M -> llama.cpp -> A/O", result["answer"])
        finally:
            browser.close()


def main():
    base = "http://127.0.0.1:8091"
    key = os.environ.get("CONTEXT_MANAGER_API_KEY", "")
    with tempfile.TemporaryDirectory() as directory, socket.socket() as sock:
        root = Path(directory)
        (root / "work").mkdir()
        store = AgentOrchestraStateStore(root / "state.db")
        store.create_workspace("demo", name="Phase 1-4", root_path=str(root / "work"))
        chat = ContextManagerChatClient(JsonApiClient(base, key, 130, retry_count=0), "local-chat")
        engine = SingleOrchestrator(store, ExampleEvidence(), chat)
        app = create_app(engine, "demo", cm_status=JsonApiClient(base, key, 8, retry_count=0))
        sock.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", proxy_headers=False))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            headers = {"Authorization": "Bearer " + key} if key else {}
            with httpx.Client(base_url=base, timeout=130, trust_env=False, headers=headers) as cm:
                assert cm.get("/v1/status").json()["available"]
                exercise(app, cm, address)
        finally:
            server.should_exit = True
            thread.join()


if __name__ == "__main__":
    main()
