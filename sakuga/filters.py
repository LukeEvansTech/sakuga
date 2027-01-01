"""Which listings are worth cataloguing: franchise from the Japanese title, junk and prints dropped.

Ported from the celwatch watcher (2026-11-04), whose rules were tuned on real titles. This is the cheap
first pass; the LLM (llm.py) then looks at the photo of anything that passes.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

MIN_YEN = 3000  # fixed prices below this are prints, prizes or scraps; real auctions start at ¥1

# "genga": whether drawings are wanted. True: every kind GENGA knows. "named": only a listing that says
# 原画, 動画 or レイアウト itself (names_drawing); 修正 or 設定 alone is not enough. False: cels only.
FRANCHISES: dict[str, dict[str, Any]] = {
    "broly": {
        "label": "Broly",
        "name": "Dragon Ball's Broly",
        "jp": ["ブロリー"],
        "en": ["broly"],
        "buyee": ["ブロリー"],
        "mercari": ["ブロリー セル画"],
        "ebay": "broly",
        "dragonball": True,  # bare セル is Cell, the villain: only セル画 says cel
        "genga": False,
    },
    "fma": {
        "label": "FMA",
        "name": "Fullmetal Alchemist",
        "jp": ["鋼の錬金術師", "ハガレン"],
        "en": ["fullmetal", "full metal alchemist", "hagaren"],
        "buyee": ["鋼の錬金術師", "ハガレン"],
        "mercari": ["鋼の錬金術師 セル画", "鋼の錬金術師 原画", "ハガレン セル画"],
        "ebay": "fullmetal alchemist",
        "genga": True,  # most FMA listings seen (2026-11-04) were 原画/動画 rather than cels
    },
    "eva": {
        "label": "Eva",
        "name": "Neon Genesis Evangelion (and the Rebuild films)",
        "jp": [
            "エヴァンゲリオン",
            "エヴァンゲリヲン",
            "ヱヴァンゲリヲン",
            "エヴァ",
            "渚カヲル",
            "綾波レイ",
            "初号機",
            "弐号機",
        ],
        "en": ["evangelion", "kaworu", "ayanami"],
        "buyee": ["エヴァンゲリオン", "エヴァ"],
        "mercari": ["エヴァンゲリオン セル画", "エヴァ 複製セル", "エヴァ セル画"],
        # Yahoo's own セル画 › さ行 › 新世紀エヴァンゲリオン: it holds titles the keywords miss (a typo).
        "category": "2084034853",
        "ebay": "evangelion",
        "genga": "named",
    },
    "pokemon": {
        "label": "Pokémon",
        "name": "Pokémon",
        "jp": ["ポケモン", "ポケットモンスター", "ピカチュウ"],
        "en": ["pokemon", "pokémon", "pocket monster", "pikachu"],
        "buyee": ["ポケモン", "ポケットモンスター"],
        "mercari": ["ポケモン セル画", "ポケットモンスター セル画"],
        "ebay": "pokemon",
        "genga": False,
    },
    # Dragon Ball characters after Broly, in this order: a title naming two goes to the first.
    # Yahoo files them all in one ドラゴンボール category of some 600, too many to read every sweep.
    "vegeta": {
        "label": "Vegeta",
        "name": "Dragon Ball's Vegeta",
        "jp": ["ベジータ", "ベジット"],  # Vegito, his fusion with Goku
        "en": ["vegeta", "vegito", "vegetto"],
        "buyee": ["ベジータ", "ベジット"],
        "mercari": ["ベジータ セル画", "ベジット セル画"],
        "ebay": "vegeta",
        "ebay_also": ["vegito", "vegetto"],
        "dragonball": True,  # bare セル is Cell, the villain: only セル画 says cel
        "genga": False,
    },
    "goku": {
        "label": "Goku",
        "name": "Dragon Ball's Son Goku",
        "jp": ["悟空"],
        "en": ["goku"],
        "buyee": ["悟空"],
        "mercari": ["悟空 セル画"],
        "ebay": "goku",
        "dragonball": True,  # bare セル is Cell, the villain: only セル画 says cel
        "genga": False,
    },
    "trunks": {
        "label": "Trunks",
        "name": "Dragon Ball's Trunks",
        "jp": ["トランクス"],
        "en": ["trunks"],
        "buyee": ["トランクス"],
        "mercari": ["トランクス セル画"],
        "ebay": "trunks",
        "dragonball": True,  # bare セル is Cell, the villain: only セル画 says cel
        "genga": False,
    },
    "kiki": {
        "label": "Kiki",
        "name": "Kiki's Delivery Service",
        "jp": ["魔女の宅急便"],
        "en": ["kiki's delivery", "kiki’s delivery", "kikis delivery", "majo no takkyubin"],
        "buyee": ["魔女の宅急便"],
        "mercari": ["魔女の宅急便 セル画"],
        "category": "2084035786",
        "ebay": "kiki's delivery service",
        "genga": "named",
    },
    "mononoke": {
        "label": "Mononoke",
        "name": "Princess Mononoke",
        "jp": ["もののけ姫"],
        "en": ["princess mononoke", "mononoke hime"],  # bare "mononoke" is also the 2007 series
        "buyee": ["もののけ姫"],
        "mercari": ["もののけ姫 セル画"],
        "category": "2084035780",
        "ebay": "princess mononoke",
        "genga": "named",
    },
    "bebop": {
        "label": "Bebop",
        "name": "Cowboy Bebop",
        "jp": [
            "カウボーイビバップ",
            "カウボーイ・ビバップ",
        ],  # bare ビバップ is also Be-Bop High School
        "en": ["cowboy bebop"],
        "buyee": ["カウボーイビバップ"],
        "mercari": ["カウボーイビバップ セル画"],
        "category": "2084034539",
        "ebay": "cowboy bebop",
        "genga": False,
    },
    "totoro": {
        "label": "Totoro",
        "name": "My Neighbor Totoro",
        "jp": ["トトロ"],
        "en": ["totoro"],
        "buyee": ["トトロ"],
        "mercari": ["トトロ セル画"],
        "ebay": "totoro",
        "genga": False,
    },
    # Every Ghibli film without an entry of its own. After those, as English titles say Ghibli on all of them.
    # ジブリ alone is not searched: sellers pad other shows' titles with it (over 500 on Yahoo, 2026-12-16).
    # Both films were coloured on computer: no cel was used in them, so any is a limited edition or a fake.
    "ghibli": {
        "label": "Ghibli",
        "name": "Studio Ghibli's Spirited Away or Howl's Moving Castle (any other Ghibli film not in "
        'this list, such as Laputa, Nausicaä, Porco Rosso, Ponyo or Only Yesterday, is "other")',
        "jp": ["千と千尋", "ハウルの動く城"],
        "en": ["ghibli", "spirited away", "moving castle"],
        "buyee": ["千と千尋", "ハウルの動く城"],
        "mercari": ["千と千尋 セル画", "ハウルの動く城 セル画"],
        "ebay": "ghibli",
        "ebay_also": ["spirited away", "howl's moving castle"],
        "genga": False,
    },
}

JUNK = re.compile(
    r"一番くじ|フィギュア|カード|セル画風|セル風|印刷|プリント|ポスター|同人|"
    r"原画集|設定資料|シール|ステッカー|アクリル|クリアファイル|下敷き|DVD|Blu-?ray|ブルーレイ|雑誌|アニメージュ|"
    r"付録|ZENBU|カタログ|フュージョンワールド|アートシート|ハガキ|はがき|フィルム|35mm|版画|ミストグラフ|キャラファイン|PSA|ブースター|メモリアル原画アート|テレカ|"
    r"テレホンカード|書籍|文庫|ムック|ポストカード|キーホルダー|缶バッジ|タペストリー|ジグソー|プライズ|景品|リペイント|カスタム|"
    r"ichiban\s*kuji|sericel|seri-cel|gicl[eé]e|lithograph|fan\s*art|\bcustom\b|\bprize\b|cel\s+print|print(?:ed)?\s+cel|limited\s+print|print\s*club|figure|\bcards?\b|poster|cel-style|doujin|sticker|acrylic|printed",
    re.I,
)
# Cel Club (セル画倶楽部): mass-produced printed collectibles, never wanted. 俱 is the other form of 倶;
# matched on NFKC text so full-width ＣＥＬ ＣＬＵＢ is caught too.
CEL_CLUB = re.compile(
    r"セル画?\s*[倶俱]楽部|セル画?\s*クラブ|cel+u?\s*-?\s*club", re.I
)  # Cellu Club on eBay
# eBay sellers of drawings write "Genga not Cel", "Non Cel Layout": that "cel" is not a cel.
NOT_CEL = re.compile(r"\bno[nt]\s*-?\s*cels?\b", re.I)
REPRO = re.compile(r"複製|復刻|リプロ|レプリカ|reproduction|\brepro\b|replica|duplicate", re.I)
# "Cell" alone is a phone or a CD on eBay; it means a cel only after these words.
CEL = re.compile(r"セル|\bcels?\b|\b(?:production|animation|anime|original)\s+cells?\b", re.I)
GENGA = re.compile(
    r"原画|動画|修正|レイアウト|genga|douga|key\s*frame|animation\s*drawing|original\s*drawing",
    re.I,
)
# What the LLM calls a drawing.
DRAWINGS = frozenset({"genga", "douga"})
# Words that hold 原画, 動画 or レイアウト and name no drawing: an exhibition (Ghibli's layouts toured as
# レイアウト展) and its goods, an art book, a clip of the item working, a video file or site.
NOT_DRAWING = re.compile(
    r"(?:原画|レイアウト)\s*(?:展|集|風)|(?:layout|genga)\s*(?:designs?\s*)?(?:exhibition|book|collection)"
    r"|(?:動作|作動|稼働|点灯|再生|確認|紹介|参考|説明|解説|宣伝|告知|配信|投稿|youtube|ユーチューブ)(?:の|用)?\s*動画"
    r"|動画\s*(?:あり|有|参照|配信|編集|再生|投稿|サイト|撮影|ファイル|データ|視聴|確認|プレ[ーイ]ヤー)",
    re.I,
)
NOT_A_COPY = re.compile(
    r"コピー(?:品|物)?(?:では|じゃ)(?:あり|な)|\bnot\s+(?:a\s+)?cop(?:y|ies)\b", re.I
)
COPY = re.compile(r"コピー|\bcop(?:y|ies)\b|photocop", re.I)
DRAWING = re.compile(r"原画|レイアウト|genga|\blayouts?\b", re.I)
IN_BETWEEN = re.compile(r"動画|douga", re.I)
# 動画 is also the everyday word for a video: beside one of these it is not an in-between drawing.
VIDEO = re.compile(
    r"VHS|DVD|Blu-?ray|ブルーレイ|ビデオ|レーザーディスク|(?<![a-z])(?:LD|BD|CD|USB|MP4)(?![a-z])|laser\s*disc|\bvideos?\b"
    r"|パチンコ|パチスロ|スロット|実機",
    re.I,
)
KEYBOARD = re.compile(r"キーボード|keyboard", re.I)  # its layout
# GAINAX's own limited reproduction cels (100 per cut, numbered, with certificate): wanted despite REPRO.
GAINAX_LIMITED = re.compile(
    r"限定|/\s*100|ガイナックス|gainax|公式|シリアル|of\s*100\b|numbered", re.I
)
# A reproduction cel in the title's own words: Japanese, or how eBay sellers write it in English.
REPRO_CEL = re.compile(
    r"複製セル|(?:reproduction|repro\.?|replica)\s+(?:animation\s+|anime\s+)?cell?s?\b", re.I
)


# One family, like Dragon Ball: the LLM took a Laputa embrace for Mononoke's (2026-12-16), and all are wanted.
GHIBLI = {"kiki", "mononoke", "totoro", "ghibli"}


# Films the owner does not collect: "Studio Ghibli" in a title that names one is no match.
LEFT_OUT = re.compile(
    r"ナウシカ|紅の豚|火垂るの墓|ラピュタ|耳をすませば|ぽんぽこ|狸合戦|おもひで|海がきこえる|ポニョ"
    r"|nausica|porco rosso|fireflies|laputa|castle in the sky|whisper of the heart|pom poko"
    r"|only yesterday|ocean waves|ponyo",
    re.I,
)
NO_CELS = re.compile(r"千と千尋|ハウルの動く城|spirited away|moving castle", re.I)
# The names Ghibli sells its editions under.
EDITION = re.compile(
    r"ghibli museum|art of ghibli|art collection|cel art print|アート\s*オブ\s*ジブリ|ジブリ\s*ハンドペイ|ジブリ美術館",
    re.I,
)


def edition_only(key: str, text: str) -> bool:
    """A Ghibli title that can only be a limited edition: kept once the LLM has confirmed that."""
    return (
        key in GHIBLI
        and bool(REPRO.search(text) or EDITION.search(text))
        or key == "ghibli"
        and bool(NO_CELS.search(text))
    )


def scope(key: str) -> tuple[str, ...]:
    """The franchises one cel may be filed under: Broly, Vegeta, Goku and Trunks share Dragon Ball cels (a
    cel of both is Vegeta by one title, Goku by another), so a relist is matched across all four.
    Ghibli's films likewise: one title names the film, another only the studio.
    """
    if key in GHIBLI:
        return tuple(k for k in FRANCHISES if k in GHIBLI)
    if FRANCHISES[key].get("dragonball"):
        return tuple(k for k, f in FRANCHISES.items() if f.get("dragonball"))
    return (key,)


# In Dragon Ball titles セル alone is Cell (セル編, VS セル 完全体), not a cel.
DB_CELL = re.compile(r"セル(?!画)")
NOT_EVA = re.compile(r"エヴァーガーデン|エヴァーグリーン|エヴァー|エヴァンス")
# The other Goku: Journey to the West and its anime (悟空の大冒険, 最遊記, ぼくの孫悟空), Gokudō (極道),
# Goku Midnight Eye (ミッドナイトアイ ゴクウ).
# A title naming one of these is never Dragon Ball's Goku, whatever else it says.
NOT_GOKU = re.compile(
    r"悟空の大冒険|西遊記|最遊記|ぼくの孫悟空|saiyuki|journey\s+to\s+the\s+west|gokudo|goku\s+no\s+daiboken|midnight\s*eye|ミッドナイトアイ",
    re.I,
)


def franchise_of(title: str, extra: str = "", english: bool = False) -> str | None:
    """From the Japanese title; the translated text only when there is no Japanese title at all.

    Buyee's English translations name voice actors' other roles ("Rika Matsumoto ... Pokémon" on an Outlaw
    Star cel, 2026-11-04), so they are not trusted when a Japanese title exists.
    """
    text = NOT_EVA.sub("", title)
    # An English title (eBay) is the seller's own words, so it is trusted like a Japanese one.
    low = (title if english else "" if title.strip() else extra).lower()
    for key, f in FRANCHISES.items():
        if key == "goku" and (NOT_GOKU.search(text) or NOT_GOKU.search(low)):
            continue
        en = [t for t in f["en"] if t != "ghibli" or not LEFT_OUT.search(low)]
        if any(t in text for t in f["jp"]) or any(t in low for t in en):
            return key
    return None


def names_drawing(title: str, extra: str = "") -> bool:
    """Whether the seller's own words say a production drawing: 原画 (修正原画 too), 動画 or レイアウト.

    The translation beside a Japanese title is not read: it turns 動画 into "video". It is read when it
    is that title going on, as Buyee cuts a picture's title at 30 characters.
    """
    cut, whole = " ".join(title.split()), " ".join(extra.split())
    text = unicodedata.normalize("NFKC", whole if whole.startswith(cut) else cut)
    text = NOT_DRAWING.sub(" ", NOT_A_COPY.sub(" ", text))
    if COPY.search(text) or KEYBOARD.search(text):
        return False
    return bool(DRAWING.search(text) or IN_BETWEEN.search(text) and not VIDEO.search(text))


def stored_kind(r) -> str:
    """What classify said of a stored listing, for a second look: its kind is the LLM's by then."""
    if edition_only(r["franchise"], f"{r['title']} {r['extra']}"):
        return "reproduction"
    return "gainax-limited" if r["gainax"] else "cel"


def classify(
    title: str,
    extra: str = "",
    yen: int | None = None,
    in_cel_category: bool = False,
    auction: bool = False,
    english: bool = False,
    hint: str = "",
) -> dict | None:
    """Franchise and kind for a listing worth alerting on, or None.

    title is the Japanese title; extra is any translated text (Buyee), used for the junk and kind checks.
    The price floor applies to fixed prices only: real cels go up on Yahoo at ¥1 starts.
    hint is the franchise of the Yahoo category the listing was found in. It names the franchise only
    when the title names none (a typo), and the result says so (hinted), since Yahoo's categories hold
    misfiled listings: the LLM must then confirm the franchise from the photo.
    """
    text = f"{title} {extra}"
    if CEL_CLUB.search(unicodedata.normalize("NFKC", text)):
        return None
    key = franchise_of(title, extra, english)
    hinted = not key and hint in FRANCHISES
    if hinted:
        key, in_cel_category = hint, True
    # Buyee's picture title stops at 30 characters, often before the character's name, and the card
    # beside it goes on. Read last: sellers pad the end with other shows.
    cut, whole = " ".join(title.split()), " ".join(extra.split())
    if not key and cut and whole.startswith(cut):
        key = franchise_of(whole)
    if not key:
        return None
    # The studio's name alone, or a second film that is not wanted as a cel: the LLM must say which.
    other = NO_CELS.search(text) or LEFT_OUT.search(text)
    hinted = hinted or key == "ghibli" or key in GHIBLI and bool(other)
    if not auction and yen is not None and yen < MIN_YEN:
        return None
    if (
        key == "eva"
        and REPRO.search(text)
        and REPRO_CEL.search(text)
        and GAINAX_LIMITED.search(text)
        and not JUNK.search(text)  # prizes, prints, fan art: never GAINAX's own
    ):
        return {"franchise": key, "kind": "gainax-limited", "hinted": hinted}
    if (
        edition_only(key, text)
        and (in_cel_category or CEL.search(text) or REPRO_CEL.search(text))
        and not JUNK.search(text)
    ):
        # Or a boxed replica set, a fake: only the LLM can tell, so hinted: not kept unanswered.
        return {"franchise": key, "kind": "reproduction", "hinted": True}
    if JUNK.search(text) or REPRO.search(text):
        return None
    cel_text = DB_CELL.sub("", text) if FRANCHISES[key].get("dragonball") else text
    if CEL.search(NOT_CEL.sub("", cel_text)) or in_cel_category and not GENGA.search(text):
        return {"franchise": key, "kind": "cel", "hinted": hinted}
    wanted = FRANCHISES[key]["genga"]
    if names_drawing(title, extra) if wanted == "named" else wanted and GENGA.search(text):
        return {"franchise": key, "kind": "genga", "hinted": hinted}
    return None


# A price starts with a digit and has at most 12 digits and commas. A longer number is not a price,
# and neither is a part of it.
YEN_RE = re.compile(r"(?<![\d,])(\d[\d,]{0,11})\s*(?:円|YEN)")
# "£677.28" in English, "(677.28ポンド)" on Buyee's Japanese pages.
GBP_RE = re.compile(
    r"£\s*\|?\s*(\d[\d,]{0,11}(?![\d,])(?:\.\d+)?)"
    r"|(?<![\d,.])(\d[\d,]{0,11}(?:\.\d+)?)\s*ポンド"
)
MAX_YEN = 999_999_999  # more than this is not a cel's price
MAX_GBP = 9_999_999


def yen_of(text: str) -> int | None:
    m = YEN_RE.search(text)
    yen = int(m.group(1).replace(",", "")) if m else None
    return yen if yen is not None and yen <= MAX_YEN else None


def gbp_of(text: str) -> float | None:
    m = GBP_RE.search(text)
    gbp = float((m.group(1) or m.group(2)).replace(",", "")) if m else None
    return gbp if gbp is not None and gbp <= MAX_GBP else None
