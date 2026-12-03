# Assistente de Voz Pipecat — Guia Operacional e Rollback

O assistente de voz do **VICE CUT AI / PeakCut** executa em um serviço Python isolado (`voice_service/` com Pipecat `1.16.0`) na porta interna `127.0.0.1:8770`, conectado ao painel pelo proxy WebSocket autenticado `/api/voice/ws`.

## 1. Instalação Local (Windows)

Use sempre um caminho curto (ex.: `D:\PeakCut` ou `C:\peakcut`) para evitar o limite de 260 caracteres do Windows ao carregar ONNX/DLLs:

```powershell
uv venv .venv-voice --python 3.11
uv pip install --python .venv-voice\Scripts\python.exe -r voice_service\requirements.txt
.venv-voice\Scripts\python.exe -m voice_service.fetch_models
```

Habilite no `.env`:

```env
PEAKCUT_VOICE_ENABLED=1
PEAKCUT_VOICE_WRITE_TOOLS=1
PEAKCUT_VOICE_URL=http://127.0.0.1:8770
```

Ao abrir o aplicativo pelo `PeakCut.bat` (`data/launch.ps1`), o `voice_service` sobe automaticamente quando `PEAKCUT_VOICE_ENABLED=1`. Para subir manualmente:

```powershell
.venv-voice\Scripts\python.exe -m voice_service.app
```

## 2. Deploy com Docker Compose

Adicione `voice` ao `COMPOSE_PROFILES` no `.env` (ex.: `COMPOSE_PROFILES=voice` ou `COMPOSE_PROFILES=own-https,voice`), defina `PEAKCUT_VOICE_ENABLED=1` e `PEAKCUT_VOICE_INTERNAL_TOKEN` (mínimo 32 caracteres aleatórios) e execute:

```bash
docker compose up -d --build
```

O container `voice` não expõe porta pública; todo o tráfego entra pelo Core (`/api/voice/ws`) e reverse proxy (`deploy/nginx-peakcut.conf` já inclui o bloco `location /api/voice/ws`).

## 3. Segurança, Confirmação em 2 Etapas e Auditoria

- **Áudio bruto:** nunca é gravado em disco (`record_audio_to_disk: false` em `/healthz`).
- **Leitura automática (`READ`):** 9 ferramentas isoladas por usuário (`ctx.as_user(uid)`).
- **Ações de baixo impacto (`WRITE_LOW`):** `check_youtube_warnings` (rate-limit 20/10min) e `trigger_live_clip` (rate-limit 6/min).
- **Ações sensíveis (`WRITE_SENSITIVE`):** protocolo obrigatório em 2 etapas (expira em 60s, uso único, invalidado se a chamada cair):
  - Pausar/retomar plataforma, boost de fila, retry de post e iniciar live: botão **Confirmar** no painel ou confirmação verbal.
  - **Alto impacto** (pausa global e encerrar gravação de live): **exige clique no botão Confirmar no painel** (confirmação por voz é recusada com `403`).
- **Proibidas (`DENIED`):** exclusões, OAuth, chaves de IA e `/api/admin/*`.
- **Auditoria e LGPD:** todas as operações ficam registradas (sanitizadas, sem segredos ou áudio) em `voice_audit` (`GET /api/voice/audit`), com limpeza automática em `POST /api/account/delete`.

## 4. Monitoramento e Rollback (< 10 segundos)

- **Saúde e latências:** `GET http://127.0.0.1:8770/healthz` exibe sessões ativas, `e2e_p50`/`e2e_p95`, contadores de failover e modelos em cooldown.
- **Voltar instantaneamente para somente leitura:** defina `PEAKCUT_VOICE_WRITE_TOOLS=0` no `.env` e reinicie o servidor.
- **Desativar totalmente o serviço de voz (zero impacto em lives/cortes/postagens):**
  - Defina `PEAKCUT_VOICE_ENABLED=0` no `.env` (ou execute `docker compose stop voice`).
  - O painel `#vchat-panel` faz fallback automático para o chat textual `/api/assistant/ask`.
