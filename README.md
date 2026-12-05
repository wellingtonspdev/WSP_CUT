# VICE CUT AI (`ViceCut`)

> **Pipeline autônomo *local-first* de produção, edição, empacotamento visual, publicação e observabilidade de vídeos 24/7** — transforma lives e vídeos longos (YouTube, Twitch e Kick) em **séries lineares verticais (`9:16`)** e **vídeos longos (`16:9`)** prontos para YouTube, Instagram Reels e TikTok, rodando na sua própria máquina ou VPS sem custo de assinatura SaaS.

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-HW%20Encode%20QSV%2FNVENC%2FAMF-007808?logo=ffmpeg&logoColor=white)
![ONNX](https://img.shields.io/badge/ASR-Whisper%2FParakeet%20ONNX%20Local-5B4DFF)
![Tests](https://img.shields.io/badge/Test%20Suites-39%20Automated-FF2E93)
![License](https://img.shields.io/badge/License-MIT-36E2D0)

---

## Por que o ViceCut foi construído (Engenharia de Produção Real)

Ferramentas tradicionais de corte com IA dependem de planos caros por minuto de vídeo, geram clipes soltos sem contexto narrativo (derrubando a retenção) e operam como caixas-pretas na nuvem.

O **ViceCut** nasceu como um sistema completo de engenharia de mídia autônoma projetado para operar **24 horas por dia em hardware comum**, unindo:
- **Zero custo de transcrição:** ASR 100% local via `sherpa-onnx` (Parakeet v3 `int8`) com *auto-unload* em inatividade.
- **Retenção orientada a narrativa:** pipeline de **Séries Lineares (`65–88s`, `Parte 1/N → N/N`)** em vez de microclipes isolados sem começo, meio e fim.
- **Eficiência comprovada em produção (telemetria real de 24h contínuas):**
  - Em **idle**: **`0,1%` CPU** e **`73–89 MB` RAM** (zero *memory leak* após descarregar modelos ONNX).
  - Com **2 lives simultâneas**: **`15–21%` CPU** e **`1,1–1,3 GB` RAM**.
  - Dimensionamento real medido para nuvem dedicada: **`4 vCPU · 8 GB RAM · 120 GB SSD`** (~**US$ 21/mês** numa VPS CPU — economia de >80% frente a instâncias GPU 24/7).

---

## Arquitetura do Sistema

```mermaid
flowchart LR
    A["Ingestão 24/7<br/>YouTube · Twitch · Kick · Uploads"] --> B["ASR Local<br/>sherpa-onnx Parakeet v3<br/>(auto-unload ONNX)"]
    B --> C["Motor Editorial IA<br/>brain.py · ai.py<br/>Séries Lineares 65–88s<br/>+ Longos 16:9"]
    C --> D["Renderização HW<br/>FFmpeg QSV/NVENC/AMF/MF<br/>Facecam CV+IA · Legendas<br/>Capa 9:16 Grade-Safe"]
    D --> E["Publicação Autônoma<br/>YouTube API · Instagram API<br/>TikTok Browser Engine<br/>Google Drive + N8N"]
    E --> F["Observabilidade & Controle<br/>Relatórios Diários IA<br/>Telemetria Win32/PDH + Cloud Sim<br/>Assistente de Voz · Mobile QR"]
```

---

## Capacidades Principais

### 1. Motor Editorial de Alta Retenção (`studio/brain.py`, `studio/series_reform.py`)
- **Séries Lineares (`9:16`, `65–88s`, `Parte 1/N..N/N`):** identifica arcos narrativos completos de 10–20 minutos e divide em episódios sequenciais contínuos com badge `PARTE X/N`, agrupamento atômico na fila e reformulador automático de fila legada.
- **Vídeos Longos (`16:9`, 5–30 min):** blocos narrativos contínuos com trava automática contra música protegida (`> 5s` em `studio/quality.py`) — caso detecte música contínua, o bloco não vai como longo no YouTube e é convertido em cortes seguros.
- **Modo Gaming (`studio/games.py`, `studio/facecam.py`):** reconhece 23+ jogos (GTA VI, GTA V, Valorant, Fortnite, Minecraft, Elden Ring, etc.), conta chat por **usuários únicos** (anti-spam de bots), detecta facecam por estabilidade temporal de bordas + validação por IA de visão e aplica tags nativas do jogo. Veja detalhes em [GAMING.md](GAMING.md).
- **PT-BR nativo:** ajuste ortográfico/acentuação, numerais romanos (`studio/roman.py`) e gatilhos falados ao vivo (`"clipa"`, `"corta isso"`, `"passo a passo"`, `"esse glitch"`).

### 2. Identidade Visual, Capas e Renderização Acelerada (`studio/render.py`, `studio/covers.py`, `studio/thumbs.py`)
- **Encoder de Hardware automático:** detecta e prioriza **Intel QuickSync (`h264_qsv`)**, **NVIDIA NVENC (`h264_nvenc`)**, **AMD AMF (`h264_amf`)** ou **Windows Media Foundation (`h264_mf`)**, com fallback transparente para `libx264` e zero re-encode duplicado.
- **Capa Padrão Grade-Safe (`3:4` e `4:5`):** compositor nativo em Pillow com preservação de facecam, título em duas linhas (assunto + desfecho), badge `PARTE X/N` e injeção no **primeiro quadro (`frame 0`)** do MP4 para Reels, TikTok e Shorts.
- **Thumbnails `1280x720`:** colagem local (cena principal + secundária + facecam + manchete) e geração/edição opcional via Gemini Image.
- **Legendas sincronizadas palavra por palavra:** estilos `bounce`, `hype` e `clean` com fontes tipográficas embutidas (`Anton`, `Archivo Black`, `Poppins`).

### 3. Distribuição Multiplataforma e Fila Inteligente (`studio/posting.py`, `studio/accounts.py`, `studio/tiktok_browser.py`)
- **YouTube (Shorts & Longos), Instagram Reels e TikTok:** agendador unificado com calendário visual de cobertura por plataforma, simulador de ritmo, presets (`normal`, `weekend`, `turbo`), modo hype, pausa granular por rede e compactação intradia.
- **TikTok Studio Browser Engine (`studio/tiktok_browser.py`):** integração automatizada via Playwright com sessão persistente local, além do modo Inbox oficial.
- **Auditoria de Avisos YouTube (`POST /api/youtube/check-warnings`):** consulta `statistics,status,contentDetails` na YouTube Data API v3 e sinaliza bloqueios regionais (`BR` e global), `Content ID`, restrição `+18`, views e likes diretamente nos cards.
- **Google Drive Archive + N8N Sync (`studio/gdrive.py`):** arquiva clipes já postados na nuvem liberando o SSD local e exporta fila estratégica estruturada (`.mp4 + .jpg + .json`) + feed HTTP `/api/n8n/due` para automações externas.

### 4. Relatórios Operacionais Diários com IA Híbrida (`studio/reports.py`)
- Aba **Relatórios** (`/app/reports`) com fechamento automático diário às **23:30** e histórico navegável por data.
- Agrega publicações por rede, taxa de entrega, views vs média de 7 dias, aderência a metas (Série Linear, Capa Padrão, Sessão TikTok, Alertas YouTube, Fila), roteiros/episódios criados e lives monitoradas.
- Gera **síntese executiva com IA** (roteada para modelos rápidos OpenRouter com fallback determinístico instantâneo) e formatadores prontos para **WhatsApp**, **Telegram** e **E-mail** (com disparo via webhook/SMTP).

### 5. Telemetria Nativa da Máquina & Simulador de Custos em Nuvem (`studio/telemetry.py`, `studio/perf.py`)
- **Perfis de Desempenho (`Eco`, `Balanceado`, `Máximo`):** regula paralelismo de renders, workers ONNX, prioridade de FFmpeg e animações WebGL em tempo real.
- **Coletor nativo zero-dependência (sem `psutil`):** lê CPU do sistema e árvore completa do ViceCut (`ViceCut.exe` + filhos `ffmpeg`/`yt-dlp` via `CreateToolhelp32Snapshot`), RAM, Disco e **GPU + Video Encode** via Windows PDH (`pdh.dll` em `< 1 ms`, compatível com Intel/AMD/NVIDIA) + `nvidia-smi`.
- **Histórico de 90 dias em SQLite (`sys_metrics`)** + ring buffer de 5s em memória + **3 gráficos SVG interativos** com linha **P95** e crosshair ao passar o mouse + **Exportação CSV (UTF-8 BOM) e JSON** por período (`15m`, `1h`, `6h`, `24h`, `7d`, `30d` ou intervalo personalizado).
- **Simulador de Custos na Nuvem:** calcula `vCPU`, `RAM`, `SSD`, necessidade de GPU e horas ativas/mês a partir do **consumo exclusivo do ViceCut** (isolando navegadores e outros apps do PC), comparando **4 cenários** (`VPS Econômica 24/7`, `Cloud CPU 24/7`, `Cloud GPU Sob Demanda`, `Cloud GPU 24/7`) em **US$** e **R$** com câmbio editável.

### 6. Assistente de Voz, Desktop App e Acesso Mobile
- **Assistente Operacional por Voz e Chat (`studio/voice_gateway.py`, `studio/assistant.py`):** painel flutuante com consulta em tempo real ao estado do sistema, transcrição local, síntese `pt-BR` com *barge-in* e confirmações de segurança para ações destrutivas.
- **Aplicativo Desktop Windows (`desktop/`):** empacotado em `ViceCut.exe` via PyInstaller (`onedir`), bandeja do sistema (`pystray`), autostart no Windows, Setup Wizard guiado e diagnóstico em 1 clique.
- **Interface 100% Responsiva (Desktop, Tablet e Mobile):** arquivo único HTML/CSS/JS puro sem etapa de build (`web/index.html`), **Dark Mode + Light Mode (Apple Liquid Glass)**, dock inferior mobile, **QR Code SVG offline** e **Cloudflare Quick Tunnel** (`studio/remote.py`).

---

## Pré-requisitos e Início Rápido

- **Python 3.10+** (recomendado 3.11)
- **`ffmpeg` e `ffprobe`** no `PATH`:
  - Windows: `winget install Gyan.FFmpeg`
  - macOS: `brew install ffmpeg`
  - Linux: `sudo apt install ffmpeg`

> **Dica no Windows:** instale em uma pasta curta e permanente (ex.: `C:\vicecut` ou `D:\ViceCut`). Caminhos acima de 260 caracteres podem impedir o carregamento de DLLs do `sherpa-onnx` ou legendas no FFmpeg.

```bash
git clone https://github.com/wellingtonspdev/WSP_CUT.git C:\vicecut
cd C:\vicecut
python -m venv .venv
.venv\Scripts\activate      # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python -m studio.server
```

Na primeira execução, o modelo de transcrição local (~480 MB) é baixado automaticamente (ou antecipe com `python -m studio.fetch_model`).  
Abra `http://127.0.0.1:8765` (ou a porta configurada no `.env`), vá em **Configurações → IA & Modelos**, cole sua chave e clique em **Save and test all**.

### Empacotamento Desktop Windows (`ViceCut.exe`)

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1
```

---

## Roteamento Multi-Provedor de IA (`studio/ai.py`)

O **ViceCut** suporta múltiplos provedores com **fallback automático** e roteamento especializado por tarefa (análise longa, legendas rápidas, visão computacional para facecam, relatórios executivos e voz).

| Provedor | Serviço | Onde obter chave |
|---|---|---|
| `openrouter` | OpenRouter (incluindo rotas `:free` otimizadas por tarefa) | https://openrouter.ai/keys |
| `gemini` | Google Gemini (chat, visão e geração de capas/thumbs) | https://aistudio.google.com/apikey |
| `openai` | OpenAI | https://platform.openai.com/api-keys |
| `xai` | Grok (xAI) | https://console.x.ai |
| `groq` | Groq | https://console.groq.com/keys |
| `anthropic` | Claude | https://console.anthropic.com |
| `ollama` | Modelos 100% locais (sem chave) | https://ollama.com |
| `custom` | Qualquer endpoint compatível com OpenAI | — |

Sem chave de IA configurada, o sistema continua operando com detecção por picos de energia/áudio e transcrição 100% local.

---

## Principais Variáveis de Ambiente (`.env`)

Veja todos os parâmetros comentados em [`.env.example`](.env.example).  
*(Nota: os prefixos `PEAKCUT_*` nas variáveis de ambiente são mantidos por compatibilidade retroativa com instalações existentes.)*

| Variável | Finalidade |
|---|---|
| `PEAKCUT_HOST`, `PEAKCUT_PORT`, `PEAKCUT_PUBLIC_URL` | Endereço local e URL HTTPS pública (domínio ou túnel Cloudflare) |
| `PEAKCUT_DATA` | Pasta de dados (`videos`, clipes, banco SQLite e modelo ASR) |
| `PEAKCUT_ACCOUNTS` | `0` (uso local sem login) ou `1` (multi-usuário com cadastro, login e `/admin`) |
| `PEAKCUT_PERF_PROFILE` | Trava perfil de recursos (`eco`, `balanced` ou `max`; se vazio, configurável na UI) |
| `PEAKCUT_AI_PROVIDER`, `PEAKCUT_AI_MODELS`, `PEAKCUT_AI_KEY` | Provedor de IA principal (aceita `*_FILE` para segredos em arquivo) |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | OAuth Google (login, YouTube Data API v3 e Google Drive) |
| `PEAKCUT_IG_APP_ID`, `PEAKCUT_IG_APP_SECRET` | Integração Instagram Graph API (Creator/Business) |
| `PEAKCUT_TIKTOK_CLIENT_KEY`, `PEAKCUT_TIKTOK_CLIENT_SECRET` | Integração TikTok Content Posting API |
| `PEAKCUT_ASR_URL`, `PEAKCUT_ASR_TOKEN` | Worker ASR remoto em GPU opcional (`studio/asr_worker.py`) |

Nunca versione `.env`, `secrets/`, chaves ou `data/`.

---

## Mapa da Arquitetura (`47` módulos em `studio/` · `39` suítes em `tests/`)

| Caminho | Responsabilidade |
|---|---|
| `studio/server.py` | API FastAPI, middleware `Gate` (CSRF/Origin/limites/headers), proxy de mídia e rotas REST/WebSocket |
| `studio/jobs.py`, `studio/live.py` | Pipeline de VODs com fila justa e gravação/recorte de lives em buffer circular |
| `studio/brain.py`, `studio/series_reform.py` | Seleção editorial, séries lineares (`65–88s`), blocos longos (`16:9`) e reformulador atômico |
| `studio/ai.py`, `studio/usage.py` | Cliente multi-provedor, fallback automático, health checks e rastreamento de tokens |
| `studio/transcribe.py`, `studio/asr_worker.py` | Transcrição local `sherpa-onnx` com auto-unload de memória e worker GPU opcional |
| `studio/render.py`, `studio/facecam.py`, `studio/quality.py` | Render FFmpeg com HW encode, detecção de facecam CV+IA, telas estáticas e trava de música `> 5s` |
| `studio/covers.py`, `studio/thumbs.py` | Capas padrão `9:16` grade-safe no frame 0, badges `PARTE X/N` e thumbnails `1280x720` |
| `studio/posting.py`, `studio/accounts.py`, `studio/tiktok_browser.py` | Publicação YouTube/Instagram/TikTok, calendário, avisos YouTube e TikTok Browser Engine |
| `studio/reports.py` | Relatórios operacionais diários (23:30), síntese IA híbrida e entrega WhatsApp/Telegram/E-mail |
| `studio/telemetry.py`, `studio/perf.py` | Coleta nativa Win32/PDH (árvore de processos + GPU), SQLite 90 dias, CSV/JSON e simulador de nuvem |
| `studio/assistant.py`, `studio/voice_gateway.py` | Assistente operacional por chat e voz em tempo real com ações confirmadas |
| `studio/gdrive.py`, `studio/storage.py`, `studio/remote.py` | Arquivamento Google Drive, sync N8N, gestão de disco assíncrona, QR Code SVG e túnel Cloudflare |
| `studio/desktop_ops.py`, `desktop/` | Empacotamento Windows (`ViceCut.exe`), tray, autostart e Setup Wizard |
| `studio/auth.py`, `studio/admin.py`, `studio/db.py` | Autenticação `scrypt`/HTTP-only, painel `/admin` e SQLAlchemy (SQLite / PostgreSQL) |
| `web/` | Interface web responsiva zero-build (`index.html`, `landing.html`, `auth.html`, `admin.html`, `brand/`) |
| `deploy/`, `Dockerfile`, `docker-compose.yml` | Deploy em produção Linux com PostgreSQL e HTTPS automático via Caddy |

---

## Testes Automatizados

O projeto conta com **39 suítes de testes** cobrindo pipeline de vídeo, séries lineares, capas, PT-BR, relatórios diários, telemetria Win32/PDH, simulador de nuvem, TikTok browser, voz, Google Drive, permissões e hardening de segurança — tudo isolado em diretório temporário sem tocar nos seus dados reais:

```bash
python tests/run.py
```

Suítes focadas também podem ser executadas individualmente:

```bash
python tests/test_telemetry.py
python tests/test_daily_reports.py
python tests/test_linear_series_v2.py
```

---

## Deploy em Servidor (Docker)

Para subir o **ViceCut** em servidor Linux multi-usuário com PostgreSQL e HTTPS automático (Caddy):

```bash
cp .env.example .env
docker compose up -d --build
```

Consulte o guia completo em [DEPLOY.md](DEPLOY.md).

---

## Segurança e Uso Responsável

- Com `PEAKCUT_ACCOUNTS=0`, o servidor escuta apenas em `127.0.0.1` com validação estrita de `Origin`/`Host`.
- Senhas usam `scrypt` com sal; sessões utilizam tokens aleatórios com hash em cookies `HttpOnly`.
- Conteúdos extraídos de vídeos externos passam por sanitização antes de compor prompts de IA.
- Utilize o ViceCut apenas em conteúdos próprios ou autorizados, respeitando os termos de uso das plataformas conectadas.

---

## Origem, Evolução & Créditos

O **ViceCut** nasceu a partir da base open-source sob licença MIT do projeto [PeakCut](https://github.com/haziqahmedqasmi/PeakCut) (mantendo integralmente o histórico de commits e os créditos originais em [LICENSE](LICENSE)).

Sobre essa base, foram construídas **+35.000 linhas de engenharia própria** que transformaram o projeto em uma plataforma autônoma de operação 24/7, incluindo:

- **Motor editorial de Séries Lineares (`65–88s`, `Parte 1/N..N/N`)** + reformulador atômico de fila (`studio/series_reform.py`) + trava automática contra música protegida em vídeos longos `16:9`.
- **Identidade visual e Capas Padrão grade-safe (`3:4` e `4:5`)** injetadas no frame 0 + thumbnails híbridas em colagem/IA (`studio/covers.py`, `studio/thumbs.py`).
- **Distribuição multiplataforma completa:** abas dedicadas (TikTok, YouTube, Instagram), calendário visual de cobertura, simulador de ritmo, auditoria de avisos YouTube (Content ID/Região/+18), **TikTok Studio Browser Engine** via Playwright (`studio/tiktok_browser.py`) e **Google Drive Archive + N8N Sync** (`studio/gdrive.py`).
- **Relatórios Operacionais Diários com IA Híbrida** (`studio/reports.py`), fechamento automático às 23:30 e formatadores para WhatsApp, Telegram e E-mail.
- **Telemetria Nativa Win32/PDH (zero `psutil`) + Simulador de Custos em Nuvem** (`studio/telemetry.py`, `studio/perf.py`) com histórico SQLite de 90 dias, gráficos SVG ao vivo, exportação CSV/JSON e perfis `Eco / Balanceado / Máximo` com auto-unload ONNX.
- **Assistente Operacional por Voz e Chat em tempo real** (`studio/voice_gateway.py`, `studio/assistant.py`), **Aplicativo Desktop Windows (`ViceCut.exe`)**, **Mobile QR + Cloudflare Quick Tunnel** e **UI responsiva Dark + Light Liquid Glass** validada de `390px` a `1440px`.

---

## Licença

Distribuído sob a licença [MIT](LICENSE). Fontes tipográficas em `studio/fonts/` (`Anton`, `Archivo Black`, `Poppins`) sob licença **SIL Open Font License**.
