# VICE CUT AI

Transforme vídeos longos e transmissões ao vivo em clipes verticais legendados (`9:16`) e vídeos longos para YouTube (`16:9`), prontos para postar — rodando na sua própria máquina ou servidor, sem custo de assinatura.

Cole um link do YouTube, Twitch ou Kick (ou envie um arquivo local) e o **VICE CUT AI** transcreve o áudio localmente, identifica os momentos de maior retenção com IA, gera legendas palavra por palavra, ganchos (`hooks`), thumbnails e distribui automaticamente na fila para **YouTube**, **Instagram Reels** e **TikTok**.

---

## O que o sistema faz hoje

- **Clipes curtos (`9:16`) e vídeos longos (`16:9`):**
  - **Curtos (Shorts / Reels / TikTok):** Layouts `blur`, `zoom`, `crop` e `gameplay` (com detecção automática de facecam via `studio/facecam.py`), legendas sincronizadas palavra por palavra (`bounce`, `hype` e `clean`), ganchos de retenção nos primeiros `5–10s` e séries em múltiplas partes sequenciais (`PARTE 1`, `PARTE 2`...).
  - **Longos (`16:9`, 5–30 min):** Blocos narrativos contínuos e compilações com trava automática contra música protegida (`> 5s` via `studio/quality.py`): se houver música contínua, o bloco não vai como vídeo longo no YouTube e é convertido em Shorts derivados.
  - **Caça inteligente por categoria:** Detecta ação, comédia, clímax e também conteúdos calmos de alta retenção como **tutoriais**, **glitches/macetes**, **armas/carros raros** e **missões completas**, além de gatilhos falados em português (`"clipa"`, `"corta isso"`, `"como pegar"`, `"passo a passo"`, `"esse glitch"`, etc.).
- **Gravação e corte de lives em tempo real (`studio/live.py`):**
  - Monitora canais configurados ou links de live e recorta destaques enquanto a transmissão ainda está acontecendo, combinando transcrição, picos de áudio, contexto do jogo (`studio/games.py`) e comandos de voz.
- **PT-BR nativo e transcrição 100% local (`studio/transcribe.py`):**
  - Transcrição via `sherpa-onnx` com modelo multilíngue Parakeet v3 (`int8`) rodando localmente na CPU (ou em GPU remota via `studio/asr_worker.py`), com tradução ou ajuste de acentuação em PT-BR e suporte a numerais romanos (`studio/roman.py`).
- **Roteamento de IA com múltiplos provedores e modelos gratuitos (`studio/ai.py`):**
  - Suporta `openrouter`, `gemini`, `openai`, `xai`, `groq`, `anthropic`, `ollama` e `custom` (formato OpenAI), com fallback automático.
  - No OpenRouter, seleciona automaticamente modelos `:free` especializados por tarefa (análise longa, legendas rápidas, visão computacional para facecam/frame e assistente de voz), mantendo fallback sem IA por picos de volume quando nenhuma chave está configurada.
- **Thumbnails `1280x720` e Capas Padrão (`studio/thumbs.py`, `studio/covers.py`):**
  - Compositor local em colagem (frame principal + secundário + recorte de webcam + manchete em alto contraste) e geração/edição por IA via Gemini (`_try_ai_thumb`), mesmo quando o provedor principal de texto é o OpenRouter.
  - Sistema de **Capa Padrão** global ou por criador (`global`, `custom` ou frame do clipe), com opção de injeção no primeiro frame (`frame 0`) para TikTok e Instagram Reels.
- **Publicação multiplataforma, controle unificado de fila e auditoria YouTube (`studio/posting.py`, `studio/accounts.py`):**
  - Abas dedicadas para **TikTok**, **YouTube** e **Instagram** com regras independentes de intervalo, limite diário, hashtags SEO, CTA nos comentários, privacidade e legendas prontas para copiar.
  - **Modo Inbox no TikTok:** Fallback para envio à Caixa de Entrada no celular enquanto o app estiver sem escopo público aprovado, exibindo o Gancho do vídeo para identificação rápida.
  - **Controle Unificado de Fila (`/api/queue/config`, `/api/queue/boost`):** Gerenciamento dinâmico de vídeos curtos e longos, presets (`normal`, `weekend`, `turbo`), compactação intradia para evitar sobreposição de horários e booster instantâneo para o mesmo dia sincronizando Instagram Reels com YouTube Shorts.
  - **Pausa granular:** Pausa global ou individual por plataforma (`TikTok`, `YouTube`, `Instagram`).
  - **Inspeção de Avisos do YouTube (`POST /api/youtube/check-warnings`):** Consulta `statistics,status,contentDetails` via YouTube Data API v3 e sinaliza bloqueios regionais (`BR` e outros países), `Content ID` / direitos autorais, restrição `+18`, rejeições, views e likes direto nos cards.
- **Assistente Operacional por Voz e Chat (`studio/assistant.py`, `web/index.html`):**
  - Painel flutuante Liquid Glass (`#vchat-panel`) no desktop e mobile com leitura de telemetria em tempo real (lives gravando, clipes gerados no dia, fila por plataforma, avisos do YouTube, uso de CPU/RAM/disco e Google Drive).
  - Entrada por texto, microfone com `MediaRecorder` + VAD automático (detecção de pausa na fala enviando para `POST /api/assistant/audio` no Parakeet local) e resposta por voz em `pt-BR` (`speechSynthesis`) com *barge-in*.
- **Interface Apple Liquid Glass, Modo Claro/Escuro, Mobile QR e Google Drive:**
  - Frontend em arquivo único sem etapa de build (`web/index.html`), com Modo Escuro e Modo Claro (`vc_theme`), barra inferior adaptada para celular, acesso remoto por **QR Code SVG offline** e **Cloudflare Quick Tunnel** (`studio/remote.py`).
  - Arquivamento automático de clipes no **Google Drive** (`studio/gdrive.py`) com limpeza segura do SSD, alertas no Discord/Telegram (`studio/alerts.py`) e painel de uso de tokens (`studio/usage.py`).

---

## Pré-requisitos e Início Rápido

- **Python 3.10+**
- **`ffmpeg`** no `PATH` (o sistema detecta automaticamente e avisa no painel se faltar):
  - Windows: `winget install Gyan.FFmpeg`
  - macOS: `brew install ffmpeg`
  - Linux: `sudo apt install ffmpeg`

> **Atenção no Windows:** Instale em uma pasta curta e permanente (ex.: `C:\peakcut` ou `D:\PeakCut`). Caminhos muito longos (`> 260` caracteres) fazem o Windows falhar ao carregar DLLs do `sherpa-onnx`. Veja mais orientações em [AGENTS.md](AGENTS.md).

```bash
git clone https://github.com/wellingtonspdev/WSP_CUT.git C:\peakcut
cd C:\peakcut
pip install -r requirements.txt
```

Para iniciar o servidor:

```bash
python -m studio.server
```

Na primeira inicialização, o modelo de transcrição (~480 MB) é baixado automaticamente (ou execute antes `python -m studio.fetch_model`).

Por padrão (sem contas ativadas), o painel abre direto no navegador em `http://127.0.0.1:8765` (ou na porta definida em `PEAKCUT_PORT` no `.env`).  
Em seguida, abra **Configurações → IA**, selecione seu provedor, cole sua chave e clique em **Save and test**.

---

## Provedores de IA (`studio/ai.py`)

O **VICE CUT AI** precisa de um modelo de chat capaz de responder JSON estruturado. Você pode configurar pela interface (**Configurações → IA**, que salva em `ai.json` na pasta de dados e tem prioridade) ou pelo arquivo `.env`:

```ini
PEAKCUT_AI_PROVIDER=openrouter
PEAKCUT_AI_MODELS=openrouter/free
PEAKCUT_AI_KEY=sua-chave-aqui
```

| `PEAKCUT_AI_PROVIDER` | Serviço | Onde obter chave |
|---|---|---|
| `openrouter` | OpenRouter (múltiplos modelos e rotas `:free`) | https://openrouter.ai/keys |
| `gemini` | Google Gemini (chat e geração de imagens) | https://aistudio.google.com/apikey |
| `openai` | OpenAI | https://platform.openai.com/api-keys |
| `xai` | Grok (xAI) | https://console.x.ai |
| `groq` | Groq | https://console.groq.com/keys |
| `anthropic` | Claude | https://console.anthropic.com |
| `ollama` | Modelo local na sua máquina (sem chave) | https://ollama.com |
| `custom` | Qualquer endpoint compatível com OpenAI (`PEAKCUT_AI_BASE_URL`) | — |

- Você pode configurar também um **provedor Fallback** (`PEAKCUT_AI_FALLBACK_*` ou pelo painel).
- A transcrição de áudio roda localmente e não consome créditos de IA externa.

---

## Principais Variáveis de Ambiente (`.env`)

Veja todos os parâmetros comentados em [`.env.example`](.env.example). Os mais usados:

| Variável | Finalidade |
|---|---|
| `PEAKCUT_HOST`, `PEAKCUT_PORT`, `PEAKCUT_PUBLIC_URL` | Endereço de bind local e URL pública HTTPS (ex.: túnel Cloudflare ou domínio) |
| `PEAKCUT_DATA` | Pasta de dados (`videos`, clipes, banco e modelo ASR; padrão `./data` ou escolha em `storage.json`) |
| `PEAKCUT_ACCOUNTS` | `0` (padrão local sem login) ou `1` (multi-usuário com cadastro, login e `/admin`) |
| `PEAKCUT_AI_PROVIDER`, `PEAKCUT_AI_MODELS`, `PEAKCUT_AI_KEY` | IA principal (ou `*_FILE` para apontar um arquivo de segredo) |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Login com Google, conexão de canais YouTube e Google Drive |
| `PEAKCUT_IG_APP_ID`, `PEAKCUT_IG_APP_SECRET` | Conexão de contas profissionais do Instagram |
| `PEAKCUT_TIKTOK_CLIENT_KEY`, `PEAKCUT_TIKTOK_CLIENT_SECRET` | Conexão e envio para TikTok |
| `PEAKCUT_ASR_URL`, `PEAKCUT_ASR_TOKEN` | Worker remoto com GPU para transcrição acelerada (`studio/asr_worker.py`) |
| `PEAKCUT_SMTP_*`, `PEAKCUT_MAIL_FROM` | E-mails de verificação e recuperação de senha com contas ativas |

Nunca versione `.env`, `secrets/`, chaves ou `data/` no Git.

---

## Acesso Remoto, Microfone e Celular

- **Mobile QR (`studio/remote.py`):** No topo do aplicativo, clique em **Mobile QR** para gerar o QR Code da rede local ou iniciar um **Cloudflare Quick Tunnel** (`POST /api/remote/tunnel`).
- **Assistente de Voz:** Navegadores exigem contexto seguro (`https://` ou `http://127.0.0.1`) para liberar acesso ao microfone. Em outros dispositivos da rede ou celular, abra sempre pelo link **HTTPS** gerado pelo túnel no **Mobile QR**.

---

## Administração e Banco de Dados

Com `PEAKCUT_ACCOUNTS=1`, todo novo usuário entra como conta padrão. Papéis administrativos existem apenas no banco de dados e devem ser concedidos no servidor:

```bash
python -m studio.admin grant voce@exemplo.com
```

Os comandos `revoke` e `list` funcionam da mesma forma. O painel administrativo fica em `/admin`.

---

## Arquitetura do Projeto

| Caminho | Responsabilidade |
|---|---|
| `studio/server.py` | API FastAPI, middleware de segurança/limites, proxy de mídia e rotas de fila/assistente/OAuth |
| `studio/jobs.py` | Pipeline completo de download, transcrição progressiva, render e fila justa entre usuários |
| `studio/live.py` | Gravação em buffer circular e corte ao vivo com gatilhos de voz, chat e áudio |
| `studio/brain.py` | Prompts e seleção de clipes curtos, blocos longos, séries, tutoriais, glitches e ganchos |
| `studio/ai.py` | Cliente unificado de provedores IA, fallback, teste de saúde e roteamento por finalidade |
| `studio/transcribe.py`, `studio/asr_worker.py` | ASR local com `sherpa-onnx` (Parakeet v3) e worker GPU opcional |
| `studio/render.py`, `studio/facecam.py`, `studio/quality.py` | Cortes via `ffmpeg`, detecção de webcam, telas estáticas e música `> 5s` |
| `studio/thumbs.py`, `studio/covers.py` | Thumbnails `1280x720` em colagem/IA e capas padrão com injeção no frame 0 |
| `studio/accounts.py`, `studio/posting.py` | OAuth (YouTube/Instagram/TikTok), inspeção de avisos YouTube e agendador unificado |
| `studio/assistant.py` | Assistente operacional por chat/voz (telemetria em tempo real + STT + IA gratuita) |
| `studio/gdrive.py`, `studio/storage.py`, `studio/remote.py` | Arquivamento no Google Drive, gestão/migração de disco, QR Code offline e túnel Cloudflare |
| `studio/auth.py`, `studio/account.py`, `studio/admin.py`, `studio/db.py` | Autenticação, sessões HTTP-only, administração e persistência SQLAlchemy (SQLite/PostgreSQL) |
| `web/` | Interface web em HTML/CSS/JS puro sem build (`index.html`, `landing.html`, `auth.html`, `admin.html`, `brand/`) |
| `tests/` | Suíte completa com **27 baterias automatizadas** usando diretório temporário descartável |
| `deploy/`, `Dockerfile`, `docker-compose.yml` | Deploy em servidor único com PostgreSQL e HTTPS automático via Caddy |

---

## Testes

Execute a bateria completa sem afetar seus vídeos, chaves ou dados reais:

```bash
python tests/run.py
```

O executor sobe instâncias isoladas com `PEAKCUT_DATA` temporário, valida permissões, limites, fila sob carga, renderização `ffmpeg`, PT-BR, vídeos longos, séries, capas, QR Code offline, controle de fila, avisos do YouTube e rotas do assistente de voz.

---

## Deploy e Atualização

- **Deploy em servidor Linux (Docker + PostgreSQL + Caddy):** Veja o passo a passo completo em [DEPLOY.md](DEPLOY.md) e rode `docker compose up -d --build`.
- **Atualização automática:** Quando `PEAKCUT_UPDATE_CHECK=1`, o sistema verifica atualizações no GitHub e exibe aviso no painel; para atualizar manualmente sem perder `.env` nem clipes, rode `git pull && pip install -r requirements.txt` e reinicie o servidor.

---

## Segurança e Uso Responsável

- Com `PEAKCUT_ACCOUNTS=0`, o servidor escuta apenas em `127.0.0.1` com validação estrita de `Origin`/`Host`. Nunca exponha uma instância sem contas diretamente para a internet pública sem autenticação.
- Senhas são armazenadas com hash `scrypt` com sal; sessões usam tokens aleatórios com hash em cookies `HttpOnly`.
- Textos extraídos de vídeos externos passam por sanitização antes de irem aos prompts de IA.
- Utilize a ferramenta apenas em conteúdos próprios ou com autorização dos criadores originais, respeitando os termos de cada plataforma.

---

## Licença

Distribuído sob a licença [MIT](LICENSE). As fontes de legenda em `studio/fonts/` (`Anton`, `Archivo Black` e `Poppins`) seguem a licença **SIL Open Font License** (textos na própria pasta).
