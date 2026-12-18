#!/usr/bin/env python3
"""Atualiza o dashboard "OpenRouter: custo x beneficio" semanalmente.

Cada passo fecha ou falha com um motivo declarado:
  1. OpenRouter (catalogo de modelos + precos)
  2. AI IQ (notas — a unica fonte de capacidade usada no dashboard)
  3. mapping.json (join AI IQ -> OpenRouter por identidade, nunca por valor)
  4. free_probe.json (probe de 4 tokens em cada :free, com chave autenticada)
  5. arena_elo.json + model_speed.json (sinais da tabela antiga, portados)
  6. guarded excluded.json (gerado no step 6/7 junto com index.html)
  7. regenera index.html com generate.py
  8. git push -> Vercel

Uso:
  python3 refresh.py             # tudo, inclusive probe e deploy
  python3 refresh.py --skip-probe --skip-deploy   # refresh barato, so gera
  python3 refresh.py --no-deploy                  # gera mas nao publica
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
import datetime
from pathlib import Path

REPO = Path(__file__).parent
DATA = REPO / "data"
DATA.mkdir(exist_ok=True)
ENV_PATH = os.path.expanduser("~/.hermes/.env")
TOKEN_DASHBOARD = Path("/home/ubuntu/token-dashboard")
UA = {"User-Agent": "Hermes-Agent/1.0"}
TIMEOUT = 60


def log(msg):
    print(msg, flush=True)


def fetch_json(url, timeout=TIMEOUT, headers=None):
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def openrouter_key():
    env = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env:
        return env
    try:
        for line in open(ENV_PATH, encoding="utf-8"):
            if line.startswith("OPENROUTER_API_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def step_openrouter():
    doc = fetch_json("https://openrouter.ai/api/v1/models")
    
    # Carrega modelos da execução anterior para comparação
    prev_file = DATA / "or_models.json"
    prev_ids = set()
    if prev_file.exists():
        try:
            prev_doc = json.loads(prev_file.read_text(encoding="utf-8"))
            prev_ids = {m["id"] for m in prev_doc.get("data", [])}
        except Exception:
            pass
    
    curr_ids = {m["id"] for m in doc["data"]}
    
    # Salva modelos atuais
    (DATA / "or_models.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    
    # Compara mudanças
    added = curr_ids - prev_ids
    removed = prev_ids - curr_ids
    
    log(f"1. OpenRouter: {len(doc['data'])} modelos")
    if prev_ids:
        log(f"   🆕 Novos: {len(added)} | 🗑️ Removidos: {len(removed)}")
        if added:
            for mid in sorted(added)[:15]:
                log(f"      + {mid}")
            if len(added) > 15:
                log(f"      + ... e mais {len(added) - 15}")
        if removed:
            for mid in sorted(removed)[:15]:
                log(f"      - {mid}")
            if len(removed) > 15:
                log(f"      - ... e mais {len(removed) - 15}")
    else:
        log("   (primeira execução — sem baseline para comparar)")
    
    return len(doc["data"])


def step_zdr():
    """Fetch ZDR endpoint data from OpenRouter and merge into or_models.json"""
    log("1b. ZDR: buscando endpoints com política de retenção...")
    try:
        zdr_doc = fetch_json("https://openrouter.ai/api/v1/endpoints/zdr")
        zdr_endpoints = zdr_doc.get("data", [])
        
        # Aggregate best tier per model
        # All endpoints in this response are ZDR-eligible.
        # safety_retention: false = native ZDR (always eligible)
        # safety_retention: true = Safety Retention (eligible only if user allows)
        # Models NOT in this list = RETENTION_TRAINING (no ZDR endpoints)
        model_has_native_zdr = set()
        model_has_safety_retention = set()
        
        for ep in zdr_endpoints:
            mid = ep.get("model_id")
            if not mid:
                continue
            
            if ep.get("safety_retention"):
                model_has_safety_retention.add(mid)
            else:
                model_has_native_zdr.add(mid)
        
        # Load current or_models.json and inject zdr_tier
        or_file = DATA / "or_models.json"
        or_doc = json.loads(or_file.read_text(encoding="utf-8"))
        
        for m in or_doc.get("data", []):
            mid = m["id"]
            if mid in model_has_native_zdr:
                m["zdr_tier"] = "ZDR"
            elif mid in model_has_safety_retention:
                m["zdr_tier"] = "SAFETY_RETENTION"
            else:
                m["zdr_tier"] = "RETENTION_TRAINING"
        
        or_file.write_text(json.dumps(or_doc, ensure_ascii=False), encoding="utf-8")
        
        # Summary
        from collections import Counter
        tier_counts = Counter(m.get("zdr_tier") for m in or_doc.get("data", []))
        log(f"1b. ZDR: {len(or_doc.get('data', []))} modelos classificados — {dict(tier_counts)}")
        
    except Exception as e:
        log(f"1b. ZDR: falha ({e}); continuando sem dados de ZDR")
        # Ensure zdr_tier field exists (null) even on failure
        or_file = DATA / "or_models.json"
        or_doc = json.loads(or_file.read_text(encoding="utf-8"))
        for m in or_doc.get("data", []):
            m.setdefault("zdr_tier", None)
        or_file.write_text(json.dumps(or_doc, ensure_ascii=False), encoding="utf-8")


def step_aiiq():
    doc = fetch_json("https://www.aiiq.org/api/v1/models")
    (DATA / "aiiq_v1_models.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    log(f"2. AI IQ: {len(doc['models'])} modelos")
    return len(doc["models"])


def step_mapping():
    subprocess.run([sys.executable, str(REPO / "build_map.py")],
                   cwd=DATA, check=True)


def step_probe(skip_probe=False):
    src = json.loads((DATA / "or_models.json").read_text(encoding="utf-8"))["data"]
    ids = [m["id"] for m in src if m["id"].endswith(":free")]
    cached = {r["model"]: r for r in json.loads((DATA / "free_probe.json").read_text(encoding="utf-8"))} \
        if (DATA / "free_probe.json").exists() else {}

    if skip_probe:
        if (DATA / "free_probe.json").exists():
            results = json.loads((DATA / "free_probe.json").read_text(encoding="utf-8"))
            usable = sum(1 for r in results if r.get("status") in ("ok", "agentic"))
            log(f"4. Probe ignorado; usando cache ({usable}/{len(results)} utilizaveis)")
            return results
        log("4. Probe ignorado e sem cache; saindo da lista vazia")
        return []

    key = openrouter_key()
    if not key:
        log("4. PROBE IGNORADO: sem OPENROUTER_API_KEY (reutilizando cache)")
        return [cached[i] for i in ids if i in cached]

    def probe(model):
        body = json.dumps({"model": model,
                           "messages": [{"role": "user", "content": "ok"}],
                           "max_tokens": 4}).encode()
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=body,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "User-Agent": "Hermes-Agent/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                j = json.load(resp)
            ch = (j.get("choices") or [{}])[0]
            txt = ((ch.get("message") or {}).get("content") or "").strip()
            if not txt and (ch.get("message") or {}).get("reasoning"):
                txt = "[reasoning]"
            return "ok", (txt or "[empty]")[:16], None
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                msg = json.loads(raw)["error"]["message"]
            except Exception:
                msg = raw[:120]
            if "agentic harness" in msg:
                return "gated", "agentic-harness", None
            if e.code == 429:
                return "rate-limited", msg[:60], None
            return f"http-{e.code}", msg[:70], None
        except Exception as e:
            return "error", str(e)[:60], None

    # O gate do inkling-2-small:free e "agentic harness" — este script nao e um
    # agente. Preserva a verificacao humana de que ele responde (esta sessao roda
    # nele) em vez de rebaixar para "gated" silenciosamente.
    AGENTIC_VERIFIED = {"thinkingmachines/inkling-2-small:free"}

    results = []
    for mid in ids:
        if mid in cached and cached[mid].get("verified_by") == "human":
            res = cached[mid]
        else:
            st, detail, _ = probe(mid)
            res = {"model": mid, "status": st, "detail": detail}
            if mid in AGENTIC_VERIFIED and st == "gated":
                res["status"] = "agentic"
                res["detail"] = ("curl direto 403 (gate agentic-harness); "
                                 "verificado pelo usuario como respondendo em sessao agente")
                res["verified_by"] = "human"
        results.append(res)
        log(f"   {res['status']:12} {res['model']}")
        time.sleep(0.3)
    (DATA / "free_probe.json").write_text(json.dumps(results, indent=1, ensure_ascii=False),
                                          encoding="utf-8")
    ok = sum(1 for r in results if r["status"] in ("ok", "agentic"))
    log(f"4. Probe: {ok}/{len(results)} endpoints :free utilizaveis")
    return results



def fetch_models():
    return json.loads((DATA / "or_models.json").read_text(encoding="utf-8"))["data"]


def step_arena():
    sys.path.insert(0, str(TOKEN_DASHBOARD / "scripts"))
    try:
        import update_llm_comparison as U
    except Exception as exc:
        log(f"6. Arena Elo: modulo nao carregado ({exc}); mantendo cache atual")
        return
    try:
        table = U.fetch_arena_elo()
        payload = {"fetched_at": datetime.datetime.now().isoformat(), "models": table}
        (DATA / "arena_elo.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        log(f"6. Arena Elo: {len(table)} modelos (HF rows)")
    except Exception as exc:
        if (DATA / "arena_elo.json").exists():
            cached = json.loads((DATA / "arena_elo.json").read_text(encoding="utf-8"))
            log(f"6. Arena Elo: falha ({exc}); mantendo cache de {cached.get('fetched_at', '?')[:16]}")
        else:
            log(f"6. Arena Elo: falha e sem cache ({exc})")


def step_speed():
    sys.path.insert(0, str(TOKEN_DASHBOARD / "scripts"))
    try:
        import update_llm_comparison as U
        selected = {m["id"]: m for m in fetch_models()}
        speed = U.load_speed_data(selected, refresh=False)
        (DATA / "model_speed.json").write_text(json.dumps(speed, indent=2, ensure_ascii=False),
                                               encoding="utf-8")
        log(f"6. Velocidade: {len(speed)} modelos (recarrega apenas >7d)")
    except Exception as exc:
        log(f"6. Velocidade: falha ({exc}); mantendo cache")


def step_flex_pricing():
    """Busca preços Flex para modelos da tabela (IQ >= 100)."""
    rows_path = REPO / "data.json"  # generate.py escreve aqui via DASH_ROWS
    if not rows_path.exists():
        log("Flex pricing: data.json não existe, pulando")
        return
    rows = json.loads(rows_path.read_text(encoding="utf-8"))
    oids = {r["id"] for r in rows}
    key = openrouter_key()
    if not key:
        log("Flex pricing: sem API key, pulando")
        return

    flex = {}
    for oid in oids:
        try:
            url = f"https://openrouter.ai/api/v1/models/{urllib.parse.quote(oid)}/endpoints"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", **UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)

            best_flex = None
            for ep in data.get("data", {}).get("endpoints", []):
                if ep.get("service_tier") == "flex":
                    p = ep.get("pricing", {})
                    in_p = float(p.get("prompt", 0)) * 1e6
                    out_p = float(p.get("completion", 0)) * 1e6
                    cache_p = float(p.get("input_cache_read", 0)) * 1e6
                    if best_flex is None or in_p < best_flex["in"]:
                        best_flex = {"in": in_p, "out": out_p, "cache": cache_p, "provider": ep["provider_name"]}

            if best_flex:
                flex[oid] = best_flex
            time.sleep(0.2)  # be nice
        except Exception as e:
            log(f"  Flex {oid}: {e}")

    (DATA / "flex_pricing.json").write_text(json.dumps(flex, ensure_ascii=False), encoding="utf-8")
    log(f"Flex pricing: {len(flex)}/{len(oids)} modelos com Flex")


def step_manufacturer_data():
    """Adiciona dados oficiais do fabricante para modelos sem AI IQ mas com specs conhecidos."""
    manufacturer_data = {
        "amazon/ergo-1.0": {
            "source": "aws.amazon.com/products/ergo",
            "source_label": "Amazon (fabricante)",
            "specs": {
                "total_params": "1.1T",
                "active_params": "55B",
                "architecture": "Mixture-of-Experts (256 experts, 8 active/token + 1 shared)",
                "context_window": "1M tokens",
                "max_output": "128K tokens",
                "speed_standard": "400 tok/s (Bedrock)",
                "speed_turbo": "2,200 tok/s (Turbo mode, preview)",
                "pricing_input": 1.0,
                "pricing_output": 3.0,
                "pricing_cache_read": 0.03,
                "benchmarks": {
                    "claim": "#1 entre modelos open-weight dos EUA em 7/7 benchmarks de coding (DeepSWE, FrontierSWE v2, Terminal-Bench 4.0, ProgramBench, FMR-Bench AI SWE, Ultra Long Horizon, Code Quality)",
                    "note": "Auto-relatado pelo fabricante"
                },
                "license": "Amazon Ergo Open-Weights License (uso comercial, fine-tune, redistribuição)",
                "availability": "Amazon Bedrock, SageMaker AI, Hugging Face, Kiro"
            },
            "disclaimer": "Dados fornecidos pelo próprio fabricante (Amazon AWS). Não validados por benchmark independente (AI IQ, Artificial Analysis, LMArena). Performance real pode variar."
        },
        "minimax/minimax-m4": {
            "source": "minimax.io/blog/m4",
            "source_label": "MiniMax (fabricante)",
            "specs": {
                "total_params": "2.74T",
                "active_params": "66B",
                "architecture": "Mixture-of-Experts (MSA2 sparse attention, MFlashKV SSD offloading, natively multimodal text+image+video)",
                "context_window": "1M tokens",
                "max_output": "128K tokens (estimado)",
                "speed_standard": "Alta throughput no Ascend 950DT (superior a modelos menores em GB300)",
                "speed_turbo": "8x decoding throughput vs versão anterior (MSA2 + MFlashKV)",
                "pricing_input": 0.8,
                "pricing_output": 3.1,
                "pricing_cache_read": "não publicado",
                "benchmarks": {
                    "claim": "Fronteira de inteligência entre modelos open-weight e chineses; competitivo em long-horizon coding e tarefas agenticas (MOPD multi-teacher distillation)",
                    "note": "Auto-relatado pelo fabricante (MiniMax Research)"
                },
                "license": "Open-weight (pesos a serem liberados; ver github.com/MiniMax-AI/MiniMax-M4)",
                "availability": "OpenRouter, Hugging Face (em breve), MiniMax API"
            },
            "disclaimer": "Dados fornecidos pelo próprio fabricante (MiniMax). Não validados por benchmark independente (AI IQ, Artificial Analysis, LMArena). Performance real pode variar."
        }
    }
    (DATA / "manufacturer_data.json").write_text(json.dumps(manufacturer_data, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"Manufacturer data: {len(manufacturer_data)} modelo(s) com specs oficiais")


def step_generate():
    env = os.environ.copy()
    env["DASH_DATA"] = str(DATA)
    env["DASH_ROWS"] = str(REPO / "data.json")
    env["DASH_HTML"] = str(REPO / "index.html")
    subprocess.run([sys.executable, str(REPO / "generate.py")], cwd=DATA, env=env, check=True)


GIT_USER = ("-c", "user.email=marck@hermes.local", "-c", "user.name=marck-hermes")

# O token-dashboard é um deploy 2s baseado em push para o branch padrão do repo:
# o projeto está ligado como "Other/static" com Vercel git integration; .vercel/project.json
# tem outputDirectory="." e o projeto NÃO depende mais do deploy.sh/npx vercel --prod
# (que quebra com múltiplas chamadas aguardadas). Por isso promoção = git push, não CLI.
def step_deploy():
    status = subprocess.run(["git", "status", "--porcelain"], cwd=REPO, capture_output=True, text=True)
    if not status.stdout.strip():
        log("8. nada a commitar; branch já está sincronizado, sem deploy")
        return True
    subprocess.run(["git", "add", "-A"], cwd=REPO, check=True)
    subprocess.run(["git", "-c", "user.email=marck@hermes.local",
                    "-c", "user.name=marck-hermes",
                    "commit", "-q", "-m",
                    f"chore: update dashboard ({datetime.date.today().isoformat()})"],
                   cwd=REPO, check=True)
    push = subprocess.run(["git", "push", "origin", "master"], cwd=REPO,
                          capture_output=True, text=True)
    if push.returncode != 0:
        log(f"8. git push FALHOU: {push.stderr.strip()[:300]}")
        return False
    log("8. git push: ok (Vercel faz deploy automático; o projeto está ligado ao branch)")
    return True


def main():
    skip_probe = "--skip-probe" in sys.argv
    no_deploy = "--no-deploy" in sys.argv
    skip_deploy = "--skip-deploy" in sys.argv or no_deploy

    log(f"== OpenRouter: custo x beneficio — refresh {datetime.date.today().isoformat()} ==")
    step_openrouter()
    step_zdr()
    step_aiiq()
    step_mapping()
    step_probe(skip_probe=skip_probe)
    step_arena()
    step_speed()
    step_manufacturer_data()
    step_generate()
    step_flex_pricing()   # roda DEPOIS do generate (data.json já existe)
    if skip_deploy:
        log("8. deploy ignorado (--skip-deploy)")
        return 0
    ok = step_deploy()
    log("== done ==" if ok else "== refresh ok, deploy FALHOU ==")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
