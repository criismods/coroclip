"""Pruebas del Pool Multi-API de CoroClip (solo stdlib, servidor HTTP mock).

Ejecutar desde la raiz del proyecto:  python test_llm_pool.py
Valida las 5 protecciones + rotacion, cloudflare/{account_id}, secretos en
config y retrocompatibilidad con [llm.cloud] / [llm.local].
Los temporales se borran solos (TemporaryDirectory) y el mock se cierra al final.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from coroclip import config, llm

POOL_ENV_KEYS = (
    "GEMINI_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY", "NVIDIA_API_KEY",
    "SAMBANOVA_API_KEY", "GITHUB_MODELS_TOKEN", "OPENROUTER_API_KEY",
    "CF_API_TOKEN", "CF_ACCOUNT_ID", "COROCLIP_LLM_KEY",
    # Nombres viejos y de carpeta: tambien se aislan para probar el renombre.
    "VIRALCUT_LLM_KEY", "VIRALCUT_TIKTOK_TOKEN", "COROCLIP_HOME", "VIRALCUT_HOME",
)


# --------------------------------------------------------------------------
# Servidor HTTP mock: cada proveedor es un prefijo de ruta (/gemini, /groq, ...)
# --------------------------------------------------------------------------

class _MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        pid = self.path.strip("/").split("/")[0]
        server = self.server
        with server.lock:
            server.requests.append({"pid": pid, "path": self.path})
            behavior = dict(server.behaviors.get(pid) or {})
        if behavior.get("delay"):
            time.sleep(behavior["delay"])
        content = behavior.get("content")
        if content is None:
            content = json.dumps({"provider": pid})
        if behavior.get("raw") is not None:
            data = str(behavior["raw"]).encode("utf-8")
        else:
            data = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
        self.send_response(behavior.get("status", 200))
        self.send_header("Content-Type", "application/json")
        for name, value in (behavior.get("headers") or {}).items():
            self.send_header(name, str(value))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _MockServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # silenciar broken-pipe del cliente que corto por timeout


class MockPool:
    def __init__(self):
        self.httpd = _MockServer(("127.0.0.1", 0), _MockHandler)
        self.httpd.lock = threading.Lock()
        self.httpd.requests = []
        self.httpd.behaviors = {}
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, pid: str) -> str:
        return f"http://127.0.0.1:{self.port}/{pid}"

    def set(self, pid: str, **behavior):
        with self.httpd.lock:
            self.httpd.behaviors[pid] = behavior

    def reset(self):
        with self.httpd.lock:
            self.httpd.requests.clear()
            self.httpd.behaviors.clear()

    def requests_for(self, pid: str) -> list:
        with self.httpd.lock:
            return [r for r in self.httpd.requests if r["pid"] == pid]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@contextlib.contextmanager
def pool_env(**values):
    """Aisla las claves del pool en os.environ y las restaura al salir."""
    saved = {key: os.environ.get(key) for key in POOL_ENV_KEYS}
    try:
        for key in POOL_ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(values)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def make_cfg(mock: MockPool, *, mode="pool", strategy="round_robin", timeout=5,
             fallback=False, enabled=True, account_path=False) -> types.SimpleNamespace:
    llm_cfg = copy.deepcopy(config.DEFAULTS["llm"])
    llm_cfg["enabled"] = enabled
    llm_cfg["mode"] = mode
    pool = llm_cfg["pool"]
    pool["strategy"] = strategy
    pool["timeout"] = timeout
    pool["fallback_to_local"] = fallback
    for pid, provider in pool["providers"].items():
        provider["base_url"] = mock.url(pid)
    if account_path:
        pool["providers"]["cloudflare"]["base_url"] = (
            mock.url("cloudflare") + "/accounts/{account_id}/ai/v1"
        )
    return types.SimpleNamespace(llm=llm_cfg)


def responder(text: str) -> str:
    return json.loads(text)["provider"]


def entry(cfg, pid: str) -> dict:
    return next(p for p in llm.pool_status(cfg) if p["id"] == pid)


# --------------------------------------------------------------------------
# Escenarios
# --------------------------------------------------------------------------

def test_1_round_robin(mock):
    llm.reset_pool_state()
    with pool_env(GEMINI_API_KEY="clave-gemini-test", GROQ_API_KEY="clave-groq-test"):
        cfg = make_cfg(mock)
        got = [responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) for _ in range(4)]
        assert got == ["gemini", "groq", "gemini", "groq"], got
        assert len(mock.requests_for("gemini")) == 2
        assert len(mock.requests_for("groq")) == 2
        # cascade: orden fijo, siempre empieza por el de mayor prioridad
        llm.reset_pool_state()
        mock.reset()
        cfg = make_cfg(mock, strategy="cascade")
        got = [responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) for _ in range(4)]
        assert got == ["gemini"] * 4, got
        assert len(mock.requests_for("groq")) == 0


def test_2_429_cooldown(mock):
    llm.reset_pool_state()
    with pool_env(GEMINI_API_KEY="clave-gemini-test", GROQ_API_KEY="clave-groq-test"):
        mock.set("gemini", status=429, raw='{"error":{"message":"Rate limit reached for requests"}}')
        cfg = make_cfg(mock)
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "groq"
        st = entry(cfg, "gemini")
        assert st["state"] == "cooldown", st
        assert 890 <= st["cooldown_remaining_s"] <= 900, st
        # la llamada posterior NO reintenta el proveedor pausado
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "groq"
        assert len(mock.requests_for("gemini")) == 1
        # Retry-After mayor que la pausa por defecto: se respeta el header
        llm.reset_pool_state()
        mock.reset()
        mock.set("gemini", status=429, raw='{"error":{"message":"slow down"}}',
                 headers={"Retry-After": "1800"})
        llm.chat_text("s", "u", cfg, log=lambda *a: None)
        st = entry(cfg, "gemini")
        assert 1790 <= st["cooldown_remaining_s"] <= 1800, st


def test_3_429_diario(mock):
    llm.reset_pool_state()
    with pool_env(GEMINI_API_KEY="clave-gemini-test", GROQ_API_KEY="clave-groq-test"):
        mock.set("gemini", status=429,
                 raw='{"error":{"message":"Daily quota exceeded: limit reached for day"}}')
        cfg = make_cfg(mock)
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "groq"
        st = entry(cfg, "gemini")
        assert st["state"] == "cooldown", st
        assert 3590 <= st["cooldown_remaining_s"] <= 3600, st
        assert "diario" in st["reason"], st


def test_4_401_403_descarte(mock):
    for code in (401, 403):
        llm.reset_pool_state()
        mock.reset()
        with pool_env(GEMINI_API_KEY="clave-gemini-test", GROQ_API_KEY="clave-groq-test"):
            mock.set("gemini", status=code, raw='{"error":{"message":"invalid api key"}}')
            cfg = make_cfg(mock)
            logs = []
            assert responder(llm.chat_text("s", "u", cfg, log=logs.append)) == "groq"
            st = entry(cfg, "gemini")
            assert st["state"] == "disabled", st
            assert any("desactivado por error de clave/permisos (401/403)" in m for m in logs), logs
            # sigue desactivado toda la sesion, sin detener la respuesta
            assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "groq"
            assert len(mock.requests_for("gemini")) == 1
            assert llm.is_available(cfg)  # groq sigue listo


def test_5_timeout_corto(mock):
    llm.reset_pool_state()
    with pool_env(GEMINI_API_KEY="clave-gemini-test", GROQ_API_KEY="clave-groq-test"):
        mock.set("gemini", delay=3.0)
        cfg = make_cfg(mock, timeout=1)
        started = time.monotonic()
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "groq"
        elapsed = time.monotonic() - started
        assert elapsed < 2.5, elapsed
        st = entry(cfg, "gemini")
        assert st["state"] == "cooldown", st
        assert 890 <= st["cooldown_remaining_s"] <= 900, st


def test_6_json_estricto(mock):
    llm.reset_pool_state()
    with pool_env(GEMINI_API_KEY="clave-gemini-test", GROQ_API_KEY="clave-groq-test"):
        mock.set("gemini", content="esto no es json, lo siento")
        cfg = make_cfg(mock)
        data = llm.chat_json("s", "u", cfg, log=lambda *a: None)
        assert data == {"provider": "groq"}, data
        assert llm._POOL_STATE.get("gemini")["consecutive_bad_json"] == 1
        # chat_text NO valida JSON: el texto plano se devuelve tal cual
        llm.reset_pool_state()
        assert llm.chat_text("s", "u", cfg, log=lambda *a: None) == "esto no es json, lo siento"
        # 3 JSON invalidos seguidos -> pausa de 5 minutos (solo gemini con clave)
        llm.reset_pool_state()
        mock.reset()
        os.environ.pop("GROQ_API_KEY", None)
        mock.set("gemini", content="texto plano sin json")
        cfg = make_cfg(mock)
        for _ in range(3):
            assert llm.chat_json("s", "u", cfg, log=lambda *a: None) is None
        st = entry(cfg, "gemini")
        assert st["state"] == "cooldown", st
        assert 290 <= st["cooldown_remaining_s"] <= 300, st
        assert llm._POOL_STATE.get("gemini")["consecutive_bad_json"] == 3


def test_7_contexto_largo(mock):
    llm.reset_pool_state()
    largo = "a" * 30000  # ~7500 tokens (chars / 4) >= 6000
    with pool_env(GEMINI_API_KEY="clave-gemini-test", GROQ_API_KEY="clave-groq-test",
                  MISTRAL_API_KEY="clave-mistral-test"):
        cfg = make_cfg(mock)
        assert responder(llm.chat_text("s", largo, cfg, log=lambda *a: None)) == "gemini"
        assert len(mock.requests_for("groq")) == 0  # groq (limite bajo) queda fuera
        assert len(mock.requests_for("mistral")) == 0
        # si gemini falla, sigue mistral (long_context), nunca groq
        llm.reset_pool_state()
        mock.reset()
        mock.set("gemini", status=429, raw='{"error":{"message":"rate limit"}}')
        assert responder(llm.chat_text("s", largo, cfg, log=lambda *a: None)) == "mistral"
        assert len(mock.requests_for("groq")) == 0
    # sin proveedores long_context disponibles, se usan los normales
    llm.reset_pool_state()
    mock.reset()
    with pool_env(GROQ_API_KEY="clave-groq-test"):
        cfg = make_cfg(mock)
        assert responder(llm.chat_text("s", largo, cfg, log=lambda *a: None)) == "groq"


def test_8_cloudflare_y_sin_clave(mock):
    llm.reset_pool_state()
    with pool_env(CF_API_TOKEN="clave-cf-test", CF_ACCOUNT_ID="acc-test-123"):
        cfg = make_cfg(mock, account_path=True)  # nvidia habilitado pero SIN clave
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "cloudflare"
        paths = [r["path"] for r in mock.requests_for("cloudflare")]
        assert paths == ["/cloudflare/accounts/acc-test-123/ai/v1/chat/completions"], paths
        assert len(mock.requests_for("nvidia")) == 0
        st = entry(cfg, "cloudflare")
        assert st["has_key"] and st["has_account_id"] and st["state"] == "ready", st
        assert entry(cfg, "nvidia")["state"] == "unconfigured"
        # sin CF_ACCOUNT_ID, cloudflare no participa aunque tenga token
        llm.reset_pool_state()
        mock.reset()
        os.environ.pop("CF_ACCOUNT_ID", None)
        cfg = make_cfg(mock, account_path=True)
        assert llm.chat_text("s", "u", cfg, log=lambda *a: None) is None
        assert len(mock.requests_for("cloudflare")) == 0


def test_9_config_secretos_y_env(mock):
    with pool_env():
        with tempfile.TemporaryDirectory(prefix="coroclip_pool_test_") as tmp:
            home = Path(tmp)
            # save_llm_overrides jamas guarda api_key ni account_id
            llm_cfg = copy.deepcopy(config.DEFAULTS["llm"])
            llm_cfg["api_key"] = "secreto-raiz"
            llm_cfg["pool"]["providers"]["gemini"]["api_key"] = "secreto-gemini"
            llm_cfg["pool"]["providers"]["cloudflare"]["account_id"] = "secreto-account"
            path = config.save_llm_overrides(home, llm_cfg)
            saved = json.loads(path.read_text(encoding="utf-8"))

            def walk(node):
                if isinstance(node, dict):
                    for key, value in node.items():
                        assert key.lower() not in config.SECRET_NAMES, key
                        walk(value)
                elif isinstance(node, list):
                    for item in node:
                        walk(item)

            walk(saved)
            text = path.read_text(encoding="utf-8")
            assert "secreto" not in text
            providers = saved["llm"]["pool"]["providers"]
            assert providers["gemini"]["api_key_env"] == "GEMINI_API_KEY"
            assert providers["cloudflare"]["account_id_env"] == "CF_ACCOUNT_ID"

            # update_env_key limpio para las 9 variables, preservando el resto
            env_path = home / ".env"
            env_path.write_text(
                "# comentario inicial\nOTRA_VAR=1\nGEMINI_API_KEY=vieja\n\n# final\n",
                encoding="utf-8",
            )
            nine = POOL_ENV_KEYS[:9]
            for index, key in enumerate(nine):
                config.update_env_key(home, f"valor-{index}", key=key)
                assert os.environ[key] == f"valor-{index}"
                content = env_path.read_text(encoding="utf-8")
                assert "# comentario inicial" in content and "# final" in content
                assert "OTRA_VAR=1" in content
                assert content.count(f"{key}=") == 1, key
                assert "GEMINI_API_KEY=vieja" not in content
            config.update_env_key(home, "", key="GROQ_API_KEY")  # borrado limpio
            content = env_path.read_text(encoding="utf-8")
            assert "GROQ_API_KEY" not in content
            assert "GEMINI_API_KEY=valor-0" in content
            assert "OTRA_VAR=1" in content and "# comentario inicial" in content
            assert "GROQ_API_KEY" not in os.environ

            # reset_pool_state limpia pausas y descartes
            llm._POOL_STATE.cooldown("gemini", 900, "prueba")
            llm._POOL_STATE.disable("groq", "prueba")
            result = llm.reset_pool_state()
            assert "gemini" in result["reset"] and "groq" in result["reset"]
            assert llm._POOL_STATE.get("gemini")["cooldown_until"] == 0.0
            assert not llm._POOL_STATE.get("groq")["disabled_for_session"]


def test_10_status_test_y_retro(mock):
    llm.reset_pool_state()
    with pool_env(GEMINI_API_KEY="clave-gemini-test"):
        mock.set("gemini", content='{"ok": true}')
        cfg = make_cfg(mock)
        assert llm.is_available(cfg)
        st = llm.status(cfg)
        assert st["pool"]["ready_count"] >= 1
        assert len(st["pool"]["providers"]) == 8
        gemini = entry(cfg, "gemini")
        assert gemini["key_hint"] == "••••test", gemini
        assert "clave-gemini-test" not in json.dumps(st)  # nunca la clave completa
        result = llm.test_pool_provider(cfg, "gemini")
        assert result["ok"] and result["provider"] == "gemini", result
        result = llm.test_pool_provider(cfg, "gemini", overrides={"model": "otro-modelo"})
        assert result["ok"] and result["model"] == "otro-modelo", result
        result = llm.test_pool_provider(cfg, "nvidia")
        assert not result["ok"] and "falta la clave" in result["detail"], result
        result = llm.test_connection(cfg, "pool")
        assert result["ok"] and result["provider"] == "gemini", result
        # mode auto con claves del pool -> usa el pool
        mock.set("gemini")  # respuesta por defecto {"provider": "gemini"}
        cfg_auto = make_cfg(mock, mode="auto")
        assert responder(llm.chat_text("s", "u", cfg_auto, log=lambda *a: None)) == "gemini"
        # pool deshabilitado -> no participa
        cfg_off = make_cfg(mock)
        cfg_off.llm["pool"]["enabled"] = False
        assert llm.chat_text("s", "u", cfg_off, log=lambda *a: None) is None
        assert not llm.is_available(cfg_off)

    # Retrocompatibilidad total con [llm.cloud] y [llm.local]
    llm.reset_pool_state()
    mock.reset()
    with pool_env(COROCLIP_LLM_KEY="clave-cloud-test"):
        cfg = make_cfg(mock, mode="cloud")
        cfg.llm["cloud"].update(base_url=mock.url("cloud"), model="modelo-test")
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "cloud"
        mock.set("cloud", content='{"ok": true}')
        assert llm.test_connection(cfg, "cloud")["ok"] is True
        cfg = make_cfg(mock, mode="local")
        cfg.llm["local"].update(base_url=mock.url("local"), model="modelo-local")
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "local"
        assert llm.is_available(cfg)
        # mode off / enabled false siguen apagando todo
        cfg = make_cfg(mock, mode="off")
        assert llm.chat_text("s", "u", cfg, log=lambda *a: None) is None
        cfg = make_cfg(mock, enabled=False)
        assert not llm.is_available(cfg)
        assert llm.chat_text("s", "u", cfg, log=lambda *a: None) is None


def test_11_renombre_coroclip_retro_viralcut(mock):
    """El renombre no rompe nada: el .env y la config viejos siguen funcionando."""
    llm.reset_pool_state()
    # 1) api_key_env configurado (nombre viejo) manda y la clave vieja se usa tal cual
    with pool_env(VIRALCUT_LLM_KEY="clave-vieja"):
        cfg = make_cfg(mock, mode="cloud")
        cfg.llm["cloud"].update(base_url=mock.url("cloud"), model="modelo-test",
                                api_key_env="VIRALCUT_LLM_KEY")
        assert llm._api_key(cfg, cfg.llm["cloud"]) == "clave-vieja"
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "cloud"
        assert llm.status(cfg)["cloud"]["api_key_env"] == "VIRALCUT_LLM_KEY"

    # 2) nombre nuevo por defecto: si no esta definido, cae al viejo
    llm.reset_pool_state()
    mock.reset()
    with pool_env(VIRALCUT_LLM_KEY="clave-vieja"):
        cfg = make_cfg(mock, mode="cloud")
        cfg.llm["cloud"].update(base_url=mock.url("cloud"), model="modelo-test",
                                api_key_env="COROCLIP_LLM_KEY")
        assert llm._api_key(cfg, cfg.llm["cloud"]) == "clave-vieja"
        assert responder(llm.chat_text("s", "u", cfg, log=lambda *a: None)) == "cloud"

    # 3) si estan los dos, manda el nombre nuevo
    with pool_env(COROCLIP_LLM_KEY="clave-nueva", VIRALCUT_LLM_KEY="clave-vieja"):
        cfg = make_cfg(mock, mode="cloud")
        cfg.llm["cloud"].update(base_url=mock.url("cloud"), model="modelo-test")
        assert llm._api_key(cfg, cfg.llm["cloud"]) == "clave-nueva"
        assert config.env_value("COROCLIP_LLM_KEY") == "clave-nueva"
        # El nombre pedido manda: si se pide el viejo, se lee el viejo.
        assert config.env_value("VIRALCUT_LLM_KEY") == "clave-vieja"

    # 4) .env viejo completo: load_config sigue poblando IA y tokens de publicacion
    with pool_env():
        with tempfile.TemporaryDirectory(prefix="coroclip_retro_") as tmp:
            home = Path(tmp)
            (home / ".env").write_text(
                "VIRALCUT_LLM_KEY=clave-ia-vieja\nVIRALCUT_TIKTOK_TOKEN=token-tiktok-viejo\n",
                encoding="utf-8",
            )
            cfg = config.load_config(home)
            assert cfg.llm["api_key"] == "clave-ia-vieja"
            assert cfg.publish["tiktok"]["access_token"] == "token-tiktok-viejo"
            assert llm._api_key(cfg, cfg.llm.get("cloud") or {}) == "clave-ia-vieja"

    # 5) carpeta por variable de entorno: nombre nuevo y viejo
    with pool_env(COROCLIP_HOME=r"C:\carpeta-nueva"):
        assert config.find_home() == Path(r"C:\carpeta-nueva")
    with pool_env(VIRALCUT_HOME=r"C:\carpeta-vieja"):
        assert config.find_home() == Path(r"C:\carpeta-vieja")


TESTS = [
    ("1. round-robin reparte 4 llamadas entre 2 proveedores (+ cascade fijo)", test_1_round_robin),    ("2. HTTP 429 normal: cooldown 15 min y salto sin reintento (+ Retry-After)", test_2_429_cooldown),
    ("3. HTTP 429 con limite diario: cooldown 60 min", test_3_429_diario),
    ("4. HTTP 401/403: desactivado toda la sesion sin detener la respuesta", test_4_401_403_descarte),
    ("5. timeout corto corta al proveedor colgado y pasa al siguiente", test_5_timeout_corto),
    ("6. JSON invalido descartado y reintentado (+ 3 seguidos = pausa 5 min)", test_6_json_estricto),
    ("7. prompt >6000 tokens prioriza gemini/mistral y salta groq", test_7_contexto_largo),
    ("8. cloudflare sustituye {account_id} y omite proveedores sin clave", test_8_cloudflare_y_sin_clave),
    ("9. secretos fuera de llm_config.json + update_env_key para 9 variables", test_9_config_secretos_y_env),
    ("10. status/is_available/test_pool_provider + retro cloud/local/auto/off", test_10_status_test_y_retro),
    ("11. renombre CoroClip: .env/config VIRALCUT_* siguen funcionando", test_11_renombre_coroclip_retro_viralcut),
]


def main() -> int:
    mock = MockPool()
    failures = 0
    try:
        for title, fn in TESTS:
            mock.reset()
            llm.reset_pool_state()
            try:
                fn(mock)
                print(f"[ok]   {title}")
            except Exception:  # noqa: BLE001
                failures += 1
                print(f"[FAIL] {title}")
                traceback.print_exc()
    finally:
        mock.close()
        llm.reset_pool_state()
    print(f"\n{len(TESTS) - failures}/{len(TESTS)} escenarios OK")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
