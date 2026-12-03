# Módulo de Múltiplas Contas, Canais e Nichos (`accounts` / `posting` / `creators`)

Registro técnico do funcionamento atual de multi-contas no **VICE CUT AI** e dos ajustes planejados para operar múltiplos nichos além de GTA sem vazamento de hashtags, categorias ou conflitos de fila.

---

## 1. O que já funciona hoje no código

- **Conexão múltipla por plataforma (`studio/accounts.py`):**
  - Cada conta conectada é salva em `accounts.json` com ID único por plataforma:
    - **YouTube:** `yt_<channel_id>` (`_youtube_finish`, linhas `456–472`) — aceita múltiplos canais (de contas Google distintas ou canais diferentes da mesma conta escolhidos no OAuth).
    - **TikTok:** `tt_<open_id>` (`_tiktok_finish`, linhas `746–759`) — aceita múltiplas contas trocando o login no navegador ao conectar.
    - **Instagram:** `ig_<user_id>` (`_instagram_save` / `_instagram_save_unified`, linhas `607–642`).
- **Roteamento por Criador / Nicho (`studio/creators.py`, `web/index.html`):**
  - Cada criador mantém sua própria lista de contas de destino (`accounts`, até 20 contas por criador).
  - Permite isolar nichos: criadores de **GTA** enviam somente para canais de GTA; criadores de um **Nicho B** enviam somente para canais do Nicho B.
  - O editor de clipe também permite envio manual selecionando contas específicas.
- **Fila independente por conta (`studio/posting.py`):**
  - `_next_slot(account_id)` e `rebalance_account(account_id)` calculam espaçamento e limites diários por `account_id`, evitando que um canal/nicho bloqueie ou roube horários de outro.
- **Identidade visual por criador (`studio/covers.py`):**
  - `cover_mode="custom"` já permite capa padrão independente por criador/nicho.

---

## 2. Ajustes planejados para escalar múltiplos nichos

### 2.1. Hashtags SEO, CTA, rodapé e `categoryId` por conta ou nicho
- **Situação atual:**
  - `PLATFORM_PREF_DEFAULTS` e `platform_prefs` (`studio/accounts.py`, linhas `26–57`) são globais por plataforma (atualmente voltados para GTA: `GTA6, GTAVI, GTA6Brasil, ViceCity`).
  - `youtube_upload` (`studio/accounts.py`, linha `492`) envia `categoryId: "20"` (*Gaming*) fixo para todos os canais.
- **Evolução planejada:**
  - Permitir override de `hashtags`, `cta`, `footer`, `privacy`, `gap_min`, `daily_cap` e `youtube_category_id` no nível da **conta** (`account_id`) ou de um **perfil de nicho**, com herança de `platform_prefs` como fallback.
  - Expor a seleção de categoria do YouTube (ex.: `20` Gaming, `24` Entretenimento, `22` Pessoas & Blogs, `17` Esportes, `27` Educação, `28` Ciência & Tecnologia) nas configurações da conta/criador.

### 2.2. Importação de múltiplas contas Instagram no mesmo Meta Business
- **Situação atual:**
  - `_instagram_save_unified` (`studio/accounts.py`, linha `624`) lê `ig = data[0]` e salva apenas a primeira conta profissional retornada pelo token.
- **Evolução planejada:**
  - Percorrer todos os itens de `data` retornados por `/me/assigned_instagram_accounts` ou `/me/accounts`, salvando cada conta `ig_<id>` disponível (ou exibir tela de seleção quando houver mais de uma conta).

### 2.3. Limites operacionais externos (YouTube Data API e TikTok)
- **YouTube (Google Cloud):**
  - Todos os canais conectados sob o mesmo OAuth Client compartilham a cota do projeto (`10.000` unidades/dia no padrão gratuito ≈ `6` uploads/dia, a ~`1.600` unidades por upload + leituras de status).
  - Para operar múltiplos canais ativos no YouTube: solicitar aumento de cota no Google Cloud Console (auditoria gratuita) ou suportar múltiplos projetos OAuth por grupo de canais.
- **TikTok (Developer Portal):**
  - Enquanto o aplicativo estiver em modo não auditado/Sandbox, cada conta TikTok adicional precisa ser adicionada em *Target Users* no painel do TikTok Developers antes da conexão OAuth.

---

## 3. Checklist para implementação futura

- [ ] Adicionar `account_prefs` por `account_id` em `studio/accounts.py` (com fallback para `platform_prefs`).
- [ ] Tornar `categoryId` configurável em `youtube_upload()` (`studio/accounts.py`) e nos prompts de nicho em `studio/brain.py`.
- [ ] Atualizar `_instagram_save_unified()` para salvar todas as contas profissionais autorizadas em um mesmo login Meta.
- [ ] Expor configuração por conta na UI (`web/index.html` → Configurações → Contas conectadas e abas de plataforma).
- [ ] Cobrir isolamento de hashtags/CTA/categoria entre duas contas da mesma plataforma com testes em `tests/`.
