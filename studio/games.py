"""What game is this?

A gaming stream says which game it is: in its title, in the category Twitch shows,
in the channel name. Knowing the game changes two things:

- the AI is told what kind of moment it is looking at (a clutch in the same game
  means something different from a talking segment), and
- every post carries the tags people actually search for (#GTA6), not just
  #gaming.

The game is read from the title only. It is a hint for the copy, never a filter:
a stream whose title says GTA 6 but which is really a chat stream still gets
clips, they just get GTA tags on them.
"""

from __future__ import annotations

import re

# name, words that mean it, tags to put on the post
GAMES: list[tuple[str, list[str], list[str]]] = [
    ("Grand Theft Auto VI", ["grand theft auto vi", "grand theft auto 6", "gta vi", "gta 6", "gta6"],
     ["GTA6", "GTAVI", "GTA6Brasil", "ViceCity", "GTA6Gameplay", "RockstarGames", "GTA6Launch"]),
    ("Grand Theft Auto V", ["grand theft auto v", "grand theft auto 5", "gta online", "gta v", "gta 5", "gta5", "gtav"],
     ["GTA5", "GTAOnline", "RockstarGames", "GTA5RP"]),
    ("Grand Theft Auto IV", ["grand theft auto iv", "gta 4", "gta4"], ["GTA4", "RockstarGames"]),
    ("Fortnite", ["fortnite"], ["Fortnite", "FortniteOG", "BattleRoyale"]),
    ("Minecraft", ["minecraft"], ["Minecraft", "MinecraftGame"]),
    ("Valorant", ["valorant"], ["Valorant", "ValRadiant"]),
    ("League of Legends", ["league of legends", "league of legend"], ["LeagueOfLegends", "LoL", "RiotGames"]),
    ("Counter-Strike", ["counter-strike", "counter strike", "cs2", "csgo"], ["CS2", "CounterStrike", "Esports"]),
    ("Elden Ring", ["elden ring"], ["EldenRing", "SoulsLike", "FromSoftware"]),
    ("Palworld", ["palworld"], ["Palworld", "Survival"]),
    ("Call of Duty", ["call of duty", "warzone"], ["CallOfDuty", "Warzone", "COD"]),
    ("Helldivers 2", ["helldivers 2", "helldivers2"], ["Helldivers2", "StarshipTroopers", "CoOp"]),
    ("Cyberpunk 2077", ["cyberpunk 2077", "cyberpunk"], ["Cyberpunk2077", "NightCity"]),
    ("Starfield", ["starfield"], ["Starfield", "Bethesda"]),
    ("Black Myth Wukong", ["black myth", "wukong"], ["BlackMythWukong", "ActionRPG"]),
    ("Marvel Rivals", ["marvel rivals"], ["MarvelRivals", "Heroes"]),
    ("Overwatch 2", ["overwatch 2", "overwatch"], ["Overwatch2", "OW2", "Blizzard"]),
    ("ARK", ["ark: survival", "ark survival"], ["ARK", "Survival"]),
    ("Dead by Daylight", ["dead by daylight"], ["DeadByDaylight", "Asymmetric"]),
    ("Rocket League", ["rocket league"], ["RocketLeague", "CarSports"]),
    ("Apex Legends", ["apex legends"], ["ApexLegends", "EApex"]),
    ("PUBG", ["pubg", "playerunknown"], ["PUBG", "BattleRoyale"]),
    ("Grand Theft Auto: San Andreas", ["grand theft auto san andreas", "gta sa"], ["GTA", "SanAndreas"]),
]

# for a stream whose game nobody can name
GENERIC = ["Gaming", "Gameplay", "GamingClips", "StreamHighlights"]

# longest word first, so "gta 6" is read before "gta"
_ALIASES: list[tuple[str, str, list[str]]] = sorted(
    ((alias, name, tags) for name, aliases, tags in GAMES for alias in aliases),
    key=lambda a: -len(a[0]),
)

_WORD = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    return _WORD.sub(" ", str(text or "").lower()).strip()


def detect(*texts) -> tuple[str | None, list[str]]:
    """The game named in the text, and the tags that belong on its posts.

    Returns (None, []) when no known game is named."""
    hay = _norm(" ".join(str(t or "") for t in texts))
    if not hay:
        return None, []
    for alias, name, tags in _ALIASES:
        if re.search(r"(?:^| )" + re.escape(_norm(alias)) + r"(?: |$)", hay):
            return name, list(tags)
    return None, []


def name_of(game: str | None) -> str:
    """The game's proper name, from a name, a tag or a spelling of its own."""
    if not game:
        return ""
    g = _norm(game)
    for name, aliases, _tags in GAMES:
        if g == _norm(name) or g in {_norm(a) for a in aliases}:
            return name
    return str(game)[:40]


def tags_of(game: str | None) -> list[str]:
    """The tags for a game, whether it is named in full, short, or by one of its tags."""
    if not game:
        return []
    g = _norm(game)
    for name, aliases, tags in GAMES:
        if g == _norm(name) or g in {_norm(a) for a in aliases} or g in {_norm(t) for t in tags}:
            return list(tags)
    return [re.sub(r"\W", "", str(game))[:30]] if re.sub(r"\W", "", str(game)) else []


_MECHANICS_HINTS = {
    "Grand Theft Auto VI": (
        "Prioritize GTA 6 COMPLETE Easter Eggs & secrets (clue/location -> activation -> full reveal -> reaction: UFOs/aliens, secret rooms, Rockstar references, Vice City mysteries), "
        "tutorials, glitches/exploits, how to unlock rare weapons/secret cars/money farms, "
        "new/exotic mechanics (realistic physics, water/weather/destruction, smart NPC/police AI reactions, weapon wheel, "
        "vehicle damage), funny bugs, and complete missions from start to finish."
    ),
}

_IRL_TITLE_RE = re.compile(
    r"(?i)\b(?:casando|casamento|pre[- ]?wed(?:ding)?|conversando\s+com\s+o\s+chat|"
    r"vlog|anivers[aá]rio|churrasco|cozinhando|unboxing|viajando|academia|festa\s+de\s+casamento|"
    r"noivado|batizado|formatura)\b"
)

_GAME_DOMAIN_CUES = {
    "Grand Theft Auto VI": (
        "gta", "vice city", "leonida", "rockstar", "jason", "lucia", "missao", "missoes",
        "policia", "tiroteio", "easter egg", "pay n spray", "npc", "gameplay", "controle",
        "mapa", "personagem", "garagem", "assalto", "jogo", "jogando", "game", "glitch",
    ),
}

_GENERIC_GAMING_CUES = (
    "jogo", "jogando", "game", "gameplay", "missao", "mapa", "boss", "chefe", "arma",
    "skin", "servidor", "lobby", "rank", "fps", "controle", "teclado", "easter egg", "glitch", "npc",
)


def _fold_ascii(s: str) -> str:
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFD", str(s or "")) if not unicodedata.combining(ch))


def is_off_topic(configured_game: str | None, title: str = "", transcript: str = "") -> tuple[bool, str]:
    """Return (True, reason) when a stream/video clearly does NOT match the creator's configured game.

    Protects gaming channels from labelling IRL/wedding/vlog streams or different games as the configured game.
    """
    cfg = name_of(configured_game)
    if not cfg:
        return False, ""
    title_str = str(title or "").strip()
    tx_str = str(transcript or "").strip()

    # 1. If the title explicitly names the configured game, it is on-topic.
    title_game, _ = detect(title_str)
    if title_game and title_game == cfg:
        return False, ""
    # 2. If the title explicitly names a DIFFERENT known game, it is off-topic.
    if title_game and title_game != cfg:
        return True, f"Título menciona outro jogo ({title_game}) em vez de {cfg}"

    folded_title = _fold_ascii(title_str).lower()
    folded_tx = _fold_ascii(tx_str).lower()
    tx_game, _ = detect(tx_str) if tx_str else (None, [])
    if tx_game and tx_game == cfg:
        return False, ""

    cues = _GAME_DOMAIN_CUES.get(cfg, _GENERIC_GAMING_CUES)
    cue_hits = sum(1 for kw in cues if re.search(r"(?:^|[^a-z0-9])" + re.escape(kw) + r"(?:[^a-z0-9]|$)", folded_tx))

    # 3. Strong IRL / non-gaming title (e.g., "TÔ CASANDO CHATTTT!!!!") with zero strong game cues
    if _IRL_TITLE_RE.search(title_str) or _IRL_TITLE_RE.search(folded_title):
        if cue_hits < 2:
            return True, f"Título IRL/fora do nicho sem sinais de {cfg}"

    # 4. Substantial transcript (>= 400 chars) with zero gaming cues AND title doesn't mention any game
    if len(folded_tx) >= 400 and cue_hits == 0:
        if tx_game and tx_game != cfg:
            return True, f"Transcrição menciona {tx_game} em vez de {cfg}"
        return True, f"Transcrição sem sinais de {cfg} ou gameplay"

    return False, ""


def mechanics_hint(game: str | None) -> str:
    """Extra focus hint for discovering exciting mechanics, tutorials, glitches, secrets, and missions."""
    name = name_of(game)
    return _MECHANICS_HINTS.get(
        name,
        "Prioritize COMPLETE Easter Eggs & hidden secrets (clue -> activation -> full reveal -> reaction), "
        "step-by-step tutorials, glitches, rare weapon/car/item guides, money/farm tricks, "
        "new/surprising mechanics, weird physics/AI reactions, and moments where the streamer teaches a trick or completes a full mission.",
    )
