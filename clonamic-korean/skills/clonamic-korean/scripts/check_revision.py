#!/usr/bin/env python3
"""Scan Korean prose for revision candidates and gate a revision against its source.

Deterministic, stdlib only, Python >= 3.12. Rules live in ../references/features.tsv
(definitions, edited by hand) and ../references/evidence.tsv (measurements, written by
the private measurement tool). The script points at text; it never rewrites the user's text.

Subcommands
  scan  FILE|-  [--genre G] [--mode light|default|deep|diagnose] [--scope S] [--allow-drop] [--voice PROFILE] [--json]
        The edit scope first (제안만 / 메모 교정 / 교정만 / 짚은 곳만 / 문단 다듬기). In an open scope the
        five kinds of excess to look for; outside the locked scopes the sentences to look at again
        ([다시 볼 문장]); then norm and tool-residue candidates with line:col, protected
        spans, a preservation ledger and style stats. Never a verdict on who wrote the text.
  gate  --before SRC --after OUT [--mode M] [--genre G] [--scope S] [--plan PLAN] [--keep "이름,…"]
        [--limit N] [--no-spaces] [--allow-register] [--allow-drop] [--voice PROFILE] [--json]
  gate  --after DRAFT [--facts FACTS] [--limit N] [--no-spaces] [--json]   (new draft)
  voice SAMPLE... [--json]    quantitative style profile of the author's own samples
  codes                        gate code table (references/revise.md points here)

Calling without a subcommand runs `gate` with the v2 arguments (--before/--after/--deep).
Exit codes: 0 pass, 1 check the warnings, 2 do not ship, 3 input error. `scan`, `voice`
and `codes` exit 0 unless the input cannot be read.
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # pragma: no cover - interpreter policy guard
    sys.stderr.write(
        "check_revision.py needs Python 3.12 or newer. "
        "Install it (for example `uv python install 3.12`) and rerun.\n"
    )
    raise SystemExit(3)

import argparse
import bisect
import difflib
import json
import re
import statistics
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

REFS = Path(__file__).resolve().parent.parent / "references"
FEATURES_PATH = REFS / "features.tsv"
EVIDENCE_PATH = REFS / "evidence.tsv"

MODES = ("light", "default", "deep", "diagnose")
GENRES = ("general", "resume", "portfolio", "cover", "report", "tech", "blog", "column",
          "public", "ui", "chat", "legal", "medical", "policy", "literary", "note")
# Edit scope. An open scope (짚은 곳만) needs a reference style: a genre profile, the author's samples,
# or an explicit request. Without one the text is only proofread. Where the style is the author the
# text is locked, and the lock rests on the text's own surface, never on a label alone: a hand-typed
# memo (two memo traces in any genre, one under `note`) may have the joins between its words mended and
# none of its notation changed; an old text (two old endings in any genre, one under `literary`) is returned untouched.
NO_PROFILE = frozenset({"general"})
SCOPES = ("suggest", "typo", "proof", "located", "paragraph")
SCOPE_LABEL = {"suggest": "제안만", "typo": "메모 교정", "proof": "교정만", "located": "짚은 곳만", "paragraph": "문단 다듬기", "diagnose": "진단만"}
SCOPE_RULE = {
    "suggest": "본문은 한 글자도 바꾸지 않는다. 오식으로 보이는 곳만 답변 끝에 '원문 → 제안'으로 적는다. 옛 표기와 필자의 말투는 제안에도 넣지 않는다.",
    "typo": "필자의 메모다. 말을 잇는 꼴의 틀린 곳(띄어쓰기, 조사와 어미, 겹치거나 빠진 글자, 주어·목적어와 서술어)과 겹말만 그 줄에서 고친다. 뜻이 갈리거나 짝이 맞지 않는 문장부호(따옴표·괄호)도 틀린 곳이다. 이름을 적는 꼴은 필자의 표기라 둔다: 영문 표기(철자와 대소문자), 용어·외래어의 한글 철자, 기호와 그 앞뒤 띄어쓰기, 구어 표기, 줄 끝맺음. 같은 꼴이 글에 또 나오면 표기다. 조사를 보태 메모를 문장으로 만들지 않고, 낱말을 바꾸거나 뜻을 풀지 않는다. 표기가 틀려 보이는 곳은 답변 끝에 '원문 → 제안'으로 적는다.",
    "proof": "[찾을 것]의 네 가지만 그 문장 안에서 고친다. 뜻을 보태는 낱말을 들이거나 문장을 지우거나 쪼개거나 멀쩡한 문장을 다시 쓰지 않는다. 고칠 곳이 없으면 원문을 그대로 돌려준다.",
    "located": "다듬어 달라고 가져온 초안이다. 전문을 읽고 틀린 곳, 문장 짜임, 옮긴 말을 바로잡고 넘치는 말을 던다. 뜻을 보태는 낱말을 들이지 않고, 문장을 지우거나 쪼개지 않으며, 높낮이·끝맺음과 서식은 건드리지 않는다.",
    "paragraph": "전문을 읽고 넘치는 곳을 찾아 덜어 낸다. 걸린 문단은 문장 잇기·나누기까지 한다. 고친 뒤 뜻이 달라진 문장이 없는지 원문과 대조한다.",
    "diagnose": "글은 고치지 않는다. 후보와 이유, 강점만 알린다. 누가 썼는지는 판정하지 않는다.",
}
LIGHT_RULE = "가볍게는 [고칠 후보]만 고친다. 판단으로 고치지 않는다. 후보가 없으면 원문을 그대로 돌려준다."
RATE = {"light": (0.15, 0.30), "default": (0.30, 0.20), "deep": (0.50, None), "diagnose": (0.30, 0.50)}
WRITTEN_WARN = {"default": 0.10}  # newly written share that is asked about before the stop-line
UNGROUNDED_LIMIT = {"light": 0.10, "default": 0.20}
PROOF_EDIT = 1  # characters that may differ inside one word group for an edit to count as proofreading
SHORT_TEXT = 300
WINDOW = 12
MONOTONE_RUN = 5
QUOTE_MIN = 8


@dataclass(frozen=True)
class Finding:
    code: str
    detail: str
    feature: str = ""


# ============================================================================ text prep

FENCE = re.compile(r"^[ \t]*```.*?(?:^[ \t]*```[ \t]*$|\Z)", re.MULTILINE | re.DOTALL)  # an unclosed fence is code to the end; list items indent theirs
INLINE_CODE = re.compile(r"`([^`\n]+)`")
TABLE_ROW = re.compile(r"^[ \t]*\|.*\|[ \t]*$", re.MULTILINE)
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
LIST_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")
# A period between digits (3.2초, v1.4) does not end a sentence.
SENTENCE = re.compile(r"(?:[^.?!…\n]|(?<=\d)\.(?=\d))+[.?!…]*")
PARAGRAPH = re.compile(r"[^\n]+(?:\n[^\n]+)*")
HANGUL_WORD = re.compile(r"[가-힣]{2,}")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n")
    text = re.sub("[\xa0\u2000-\u200a\u202f\u3000]", " ", text)  # every kind of space is a space
    return re.sub("[\u200b-\u200d\u2060\ufeff]", "", text)


def _blank(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group(0))


def prose(text: str) -> str:
    """Text with fenced blocks and inline code blanked out (offsets and lines preserved)."""
    return INLINE_CODE.sub(_blank, FENCE.sub(_blank, text))


def plain_prose(text: str) -> str:
    """Prose without headings and table rows (for register and rhythm statistics)."""
    return TABLE_ROW.sub(_blank, HEADING.sub(_blank, text))


def char_counts(text: str) -> tuple[int, int]:
    body = text.strip()
    return len(body), sum(1 for ch in body if not ch.isspace())


def sentence_spans(body: str) -> list[tuple[int, int]]:
    spans = []
    for m in SENTENCE.finditer(body):
        s = m.group(0)
        if s.strip():
            lead = len(s) - len(s.lstrip())
            spans.append((m.start() + lead, m.start() + len(s.rstrip())))
    return spans


def paragraph_spans(body: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in PARAGRAPH.finditer(body) if m.group(0).strip()]


def line_col(body: str, pos: int) -> tuple[int, int]:
    return body.count("\n", 0, pos) + 1, pos - (body.rfind("\n", 0, pos) + 1) + 1


# ============================================================================ change rate
# Diff sentence units first, then words inside changed runs, then characters.

_SPLITTERS = (re.compile(r"[^\n.?!]*(?:[.?!]+\s*|\n+|$)"), re.compile(r"\s+|\S+\s*"))
_QUADRATIC_LIMIT = 1_000_000


def _diff(a: str, b: str, depth: int = 0) -> tuple[int, int]:
    """(characters changed, characters newly written). Deleting costs change but writes nothing."""
    if a == b:
        return 0, 0
    if not a or not b:
        return max(len(a), len(b)), len(b)
    if depth < len(_SPLITTERS):
        units_a = [u for u in _SPLITTERS[depth].findall(a) if u]
        units_b = [u for u in _SPLITTERS[depth].findall(b) if u]
        if len(units_a) == 1 and len(units_b) == 1:
            return _diff(a, b, depth + 1)
        seq = difflib.SequenceMatcher(None, units_a, units_b, autojunk=len(units_a) * len(units_b) > _QUADRATIC_LIMIT)
        parts = [_diff("".join(units_a[i1:i2]), "".join(units_b[j1:j2]), depth + 1)
                 for tag, i1, i2, j1, j2 in seq.get_opcodes() if tag != "equal"]
    else:
        seq = difflib.SequenceMatcher(None, a, b, autojunk=len(a) * len(b) > _QUADRATIC_LIMIT)
        parts = [(max(i2 - i1, j2 - j1), j2 - j1) for tag, i1, i2, j1, j2 in seq.get_opcodes() if tag != "equal"]
    return sum(c for c, _ in parts), sum(w for _, w in parts)


def _cost(a: str, b: str) -> int:
    return _diff(a, b)[0]


def change_rate(before: str, after: str) -> float:
    """Approximate character edits divided by source length."""
    if not before:
        return 1.0 if after else 0.0
    return _cost(before, after) / len(before)


def written_rate(before: str, after: str) -> float:
    """Newly written characters divided by source length: rewriting, as opposed to cutting."""
    if not before:
        return 1.0 if after else 0.0
    return _diff(before, after)[1] / len(before)


# ============================================================================ numbers
# "10,000원" = "10000원" = "1만 원"; "1만 2천" = 12000. List numbering and identifiers
# (A1-N2, v1.4.0, SHA-256) are not quantities. A unit syllable that starts another word
# (10만큼, 3조각, 천천히) is not a unit.

LIST_NUMBER = re.compile(r"^(\s*(?:#{1,6}\s*)?)\d+(?:\.\d+)*[.)]\s", re.MULTILINE)
IDENT_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]+-?\d+(?:[.-][A-Za-z0-9]+)*")
NUMBER = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?([십백천만억조]*)")
UNIT_VALUE = {"십": 10**1, "백": 10**2, "천": 10**3, "만": 10**4, "억": 10**8, "조": 10**12}
NOT_UNIT_NEXT = {"만": "큼", "조": "각건사정치직합금명절", "천": "천장국", "백": "업엔서신", "억": "제울", "십": "자"}


def _fmt_number(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def number_tokens(text: str) -> tuple[str, list[list[float]]]:
    """(prose with list numbers and identifiers blanked, [start, end, value, last_unit] per quantity)."""
    cleaned = IDENT_TOKEN.sub(lambda m: " " * len(m.group(0)), LIST_NUMBER.sub(lambda m: m.group(1) + " " * (len(m.group(0)) - len(m.group(1))), prose(text)))
    tokens: list[list[float]] = []  # [start, end, value, last_unit]
    for m in NUMBER.finditer(cleaned):
        whole, frac, units = m.groups()
        end = m.end()
        nxt = cleaned[end:end + 1]
        if units and nxt and nxt in NOT_UNIT_NEXT.get(units[-1], ""):
            end -= len(units)
            units = ""
        value = float(whole.replace(",", "") + (frac or ""))
        for unit in units:
            value *= UNIT_VALUE[unit]
        last_unit = UNIT_VALUE[units[-1]] if units else 1
        prev = tokens[-1] if tokens else None
        gap = cleaned[int(prev[1]):m.start()] if prev else None
        if prev and gap is not None and gap.strip() == "" and len(gap) <= 1 and prev[3] >= 10**4 and value < prev[3]:
            prev[1], prev[2], prev[3] = end, prev[2] + value, last_unit
            continue
        tokens.append([m.start(), end, value, last_unit])
    return cleaned, tokens


def number_values(text: str) -> set[str]:
    return {_fmt_number(t[2]) for t in number_tokens(text)[1]}


# A marker of approximation or bound is part of the number it qualifies ("약 30만", "10분 정도", "3년 이상"):
# dropping it changes how sure the sentence is. Grouped by what it says; '여' counts only stuck to the digits.
APPROX_KIND = {**dict.fromkeys(("약", "대략", "거의", "정도", "가량", "쯤", "내외", "안팎", "남짓", "여"), "근사"),
               **dict.fromkeys(("최소", "적어도", "이상", "초과"), "하한"), **dict.fromkeys(("최대", "이하", "미만"), "상한")}
APPROX_BEFORE = re.compile(r"(?<![가-힣])(약|대략|거의|최대|최소|적어도) ?$")
APPROX_AFTER = re.compile(r"여(?=[\s가-힣])| ?(?:[가-힣A-Za-z%]{1,4} ?)??(정도|가량|쯤|내외|안팎|남짓|이상|이하|미만|초과)(?![하한해했할])")


def approx_numbers(text: str) -> list[tuple[str, str, str]]:
    """(value, kind of marker, the number as written with its marker) for every qualified number."""
    cleaned, tokens = number_tokens(text)
    out = []
    for start, end, value, _ in tokens:
        start, end = int(start), int(end)
        if before := APPROX_BEFORE.search(cleaned[max(0, start - 4):start]):
            out.append((_fmt_number(value), APPROX_KIND[before.group(1)], cleaned[start - len(before.group(0)):end]))
        if after := APPROX_AFTER.match(cleaned, end):
            out.append((_fmt_number(value), APPROX_KIND[after.group(1) or "여"], cleaned[start:after.end()]))
    return out


# ============================================================================ quotes

QUOTE_PAIRS = (("“", "”"), ("「", "」"), ("『", "』"))
SPEECH_STEMS = (
    "말했", "말한", "말하", "밝혔", "밝힌", "강조", "언급", "설명했", "설명한", "전했", "덧붙",
    "지적", "답했", "답변", "물었", "묻자", "따르면", "주장", "경고", "당부", "호소", "촉구",
    "발표", "회고", "털어놓", "토로",
)
QUOTATIVE_AFTER = re.compile(r"^\s*(?:이?라고|고)\s*[가-힣]")


def quotes(text: str) -> list[tuple[str, int, int]]:
    """(quote body, start, end) for every quote long enough to matter.

    Straight double quotes are paired only on lines where they come in pairs."""
    spans = []
    for open_, close in QUOTE_PAIRS:
        for m in re.finditer(re.escape(open_) + "([^" + close + "\n]+)" + re.escape(close), text):
            spans.append((m.group(1), m.start(), m.end()))
    offset = 0
    for line in text.split("\n"):
        if line.count('"') % 2 == 0:
            for m in re.finditer(r'"([^"\n]+)"', line):
                spans.append((m.group(1), offset + m.start(), offset + m.end()))
        offset += len(line) + 1
    return [s for s in spans if len(s[0].strip()) >= QUOTE_MIN]


def attributed(text: str, start: int, end: int) -> bool:
    if QUOTATIVE_AFTER.match(text[end:end + 12]):
        return True
    left = max(text.rfind(". ", 0, start), text.rfind("\n", 0, start)) + 1
    right_candidates = [i for i in (text.find(". ", end), text.find("\n", end)) if i >= 0]
    right = min(right_candidates) if right_candidates else len(text)
    sentence = text[left:start] + " " + text[end:right]
    return any(stem in sentence for stem in SPEECH_STEMS)


def unquoted_prose(text: str) -> str:
    """Prose with speaker-attributed quotes blanked out (offsets and lines preserved)."""
    body = prose(text)
    chars = list(body)
    for _, start, end in quotes(body):
        if attributed(body, start, end):
            for i in range(start, end):
                if chars[i] != "\n":
                    chars[i] = " "
    return "".join(chars)


# ============================================================================ protected tokens

LATIN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*(?:[-_.+][A-Za-z0-9]+)*")
URL = re.compile(r"https?://[^\s<>()\"'”」]+")
LINK_TARGET = re.compile(r"\]\(([^)\s]+)\)")
PLACEHOLDER = re.compile(
    r"\{\{[^{}\n]+\}\}"                     # {{count}}
    r"|\$\{[^{}\n]+\}"                      # ${user}
    r"|\{[A-Za-z_][\w.]*(?:,[^{}\n]*)?\}"   # {name}, {n, plural, ...}
    r"|%(?:\d+\$)?[sdf@]"                   # %s, %1$s
    r"|</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>\n]*)?/?>"  # HTML/JSX tags
)


def latin_terms(text: str) -> set[str]:
    stripped = URL.sub(" ", FENCE.sub("", text))
    return {t for t in LATIN.findall(stripped) if len(t) >= 2}


def links(text: str) -> set[str]:
    body = FENCE.sub("", text)
    return {u.rstrip(".,;:!?") for u in URL.findall(body)} | set(LINK_TARGET.findall(body))


def placeholders(text: str) -> Counter[str]:
    return Counter(PLACEHOLDER.findall(prose(text)))


# ============================================================================ modality

def _open_syllable_with(char: str, vowels: str) -> bool:
    code = ord(char) - 0xAC00
    if not 0 <= code < 11172 or code % 28:
        return False
    return "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"[code % 588 // 28] in vowels


_YA = re.compile(r"([가-힣])야(?:만)?\s*(?:하|한|할|함|합|해|했|됩|된|돼)")
DEONTIC_FIXED = re.compile(
    r"필요(?:가|성이)?\s*있|필요(?:하다|합니다|해요|하며|하고|한다)"
    r"|요구(?:된다|됩니다)|바람직(?:하다|합니다|해요)|시급(?:하다|합니다|해요)"
    r"|마땅(?:하다|합니다)|않으면\s*안\s*(?:된|됩|돼)"
)
HEDGE = re.compile(
    r"수\s*(?:도\s*)?있"
    r"|[을ㄹ]?지도\s*모르|것\s*같|듯(?:하|해|했|싶|\s*싶|\s*하)"
    r"|[가-힣]해\s보(?:여|였|인다|입니다|이는|이며|이고)(?!\s?(?:주|줬|줄|준|줘|드))"
    r"|(?:[로으]|것으로)\s*(?:보인다|보입니다|보이며|보이고|보여요|보인다는)"
    r"|(?:판단|추정|예상|전망|기대|우려|해석)(?:된다|됩니다|돼요|되며|되고|한다|합니다)"
    r"|여겨(?:진|집|져)|가능성[이도은을에]|여지[가도]?\s*있"
    r"|단정하기|배제할\s*수\s*없|아마도?\s"
    r"|(?:다|라)고\s*(?:한다|합니다|해요|하더라|전했|전합니다|알려졌|알려져)|것으로\s*알려(?:졌|져)"   # hearsay: "빠르다고 한다"
)


# A plan stated as a plan ("-ㄹ 예정이다") is a speech act of its own: neither a promise nor a fact.
SCHEDULED = re.compile(r"(?:예정|계획)(?:이다|입니다|이에요|이며|이고|이라|임|이었)|예정[.)\]]*\s*$")
# A marker inside a clause that modifies a noun ("고를 수 있는 색", "챙겨야 할 짐") says what the
# noun is like. It is content, not the writer's reservation or demand about the sentence.
ADNOMINAL = frozenset({"는", "은", "던", "을", "었던", "았던", "었을", "았을"})  # endings on a predicate stem, not particles
PREDICATE_NOUN = re.compile(r"것|듯|터|텐|모양|셈|뿐|점|사실|경우")  # "-ㄹ 수 있을 것", "-ㄹ 수 있는 점": still a statement


def _main_clause(text: str, end: int) -> bool:
    word = re.match(r"[가-힣]*", text[end:]).group(0)
    rest = text[end + len(word):].lstrip()
    modifies = (word in ADNOMINAL and text[end - 1] in "있없하같르싶") or (not word and text[end - 1] in "할한될된")
    return not (modifies and rest) or bool(PREDICATE_NOUN.match(rest))


def modality_counts(text: str, main_only: bool = False) -> tuple[Counter[str], Counter[str]]:
    def keep(m: re.Match[str]) -> bool:
        return not main_only or _main_clause(text, m.end())

    deontic: Counter[str] = Counter()
    for m in _YA.finditer(text):
        if _open_syllable_with(m.group(1), "ㅏㅐㅓㅔㅕㅘㅙㅚㅝㅞ") and keep(m):
            deontic["-야 하다"] += 1
    deontic.update(re.sub(r"\s+", " ", m.group(0)) for m in DEONTIC_FIXED.finditer(text) if keep(m))
    hedge = Counter(re.sub(r"\s+", " ", m.group(0)) for m in HEDGE.finditer(text) if keep(m))
    return deontic, hedge


def modality_classes(sentence: str) -> set[str]:
    """Speech-act markers carried by the sentence's own predicates (noun-modifying clauses excluded)."""
    deontic, hedge = modality_counts(sentence, main_only=True)
    return (({"당위"} if deontic else set()) | ({"추측"} if hedge else set())
            | ({"예정"} if SCHEDULED.search(sentence.strip()) else set()))


def modifier_modals(sentence: str) -> tuple[int, int]:
    """(possibility and obligation markers inside noun-modifying clauses, all such markers)."""
    every, main = modality_counts(sentence), modality_counts(sentence, main_only=True)
    total = sum(c.total() for c in every)
    return total - sum(c.total() for c in main), total


# ============================================================================ register & endings

NOUNS_ENDING_IN_YO = {"필요", "중요", "주요", "개요", "수요", "소요", "강요", "요요", "동요", "풍요"}


def _batchim(char: str) -> int:
    code = ord(char) - 0xAC00
    return code % 28 if 0 <= code < 11172 else -1


def _has_ssangsiot_batchim(char: str) -> bool:
    return _batchim(char) == 20


def _past_mark(char: str) -> bool:
    """ㅆ on the syllable before an ending marks the past (했·었·았·였·됐); the stems 있 and 겠 do not ("있다", "하겠다")."""
    return _has_ssangsiot_batchim(char) and char not in "있겠"


def _hapsyo(s: str) -> bool:
    """'-ㅂ니다/-습니다/-ㅂ니까': the syllable before 니다·니까 closes on ㅂ. '아니다', '어머니다', '-으니까' do not."""
    return s.endswith(("니다", "니까")) and len(s) >= 3 and _batchim(s[-3]) == 17


def ending_signature(sentence: str) -> str | None:
    s = sentence.strip().rstrip(" \"'”’)]}.?!…")
    if len(s) < 2 or not ("가" <= s[-1] <= "힣"):
        return None
    if s.endswith("입니다"):
        return "-입니다"
    if s.endswith("니다") and _hapsyo(s):  # past: ㅆ on the syllable before 습 (했습니다), 있·겠 aside
        past = s[-3] == "습" and len(s) >= 4 and _past_mark(s[-4])
        return "-았/었습니다" if past else "-ㅂ/습니다"
    if s.endswith("요") and s[-2:] not in NOUNS_ENDING_IN_YO:
        return "-았/었어요" if len(s) >= 3 and _past_mark(s[-3]) else "-아요/어요"
    if s.endswith("다"):
        return "-았/었다" if _past_mark(s[-2]) else "-다"
    return None


def register_of(sentence: str) -> str | None:
    s = sentence.strip().rstrip(" \"'”’)]}.?!…")
    if not s or not "가" <= s[-1] <= "힣":
        return None
    if _hapsyo(s) or s.endswith("시오"):
        return "합쇼체"
    if s.endswith("요"):
        return None if s[-2:] in NOUNS_ENDING_IN_YO else "해요체"
    if s.endswith("다"):
        return "한다체"
    return None


def register_counts(text: str) -> Counter[str]:
    body = plain_prose(unquoted_prose(text))
    return Counter(r for a, b in sentence_spans(body) if (r := register_of(body[a:b])))


def dominant_register(text: str) -> str | None:
    tally = register_counts(text)
    if not tally:
        return None
    name, top = tally.most_common(1)[0]
    return name if top >= 3 and top * 2 > sum(tally.values()) else None


# ============================================================================ registry

COLUMNS = ("id", "layer", "family", "role", "detector", "pattern", "exclude", "unit", "fire",
           "policy", "genres", "terse", "keep_when", "fix", "long")
EVIDENCE_COLUMNS = ("id", "genre", "corpus", "measured", "n_h", "n_ai", "lor", "lor_lo", "lor_hi",
                    "support", "fp10k", "fp_doc_hi", "families", "robust", "sim", "fix_gain", "tier")
ALLOWED = {
    "layer": {"tool", "lex", "syn", "disc", "fmt", "norm", "hum"},
    "role": {"norm", "guard", "tell", "protect"},
    "detector": {"regex", "metric", "llm"},
    "unit": {"hit", "sent", "para", "doc"},
    "policy": {"remove", "keep_one", "reduce", "move", "restructure", "flag", "protect", "fix", "off"},
}
TIERS = ("validated2", "validated1", "observe", "candidate", "rejected")
FIRE_ATOM = re.compile(r"^(?:(n|per1k|para|run|share)>=(\d+(?:\.\d+)?)|tail)$")


@dataclass(frozen=True)
class Feature:
    id: str
    layer: str
    family: str
    role: str
    detector: str
    pattern: str
    exclude: str
    unit: str
    fire: str
    policy: str
    genres: str
    terse: str
    keep_when: str
    fix: str
    long: str
    rx: re.Pattern[str] | None = field(default=None, compare=False, repr=False)
    ex: re.Pattern[str] | None = field(default=None, compare=False, repr=False)


class RegistryError(ValueError):
    pass


def _read_tsv(path: Path, columns: tuple[str, ...]) -> list[dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or tuple(lines[0].split("\t")) != columns:
        raise RegistryError(f"{path.name}: 머리줄이 {columns}와 다릅니다")
    rows = []
    for n, line in enumerate(lines[1:], 2):
        if not line.strip():
            continue
        cells = line.split("\t")
        if len(cells) != len(columns):
            raise RegistryError(f"{path.name}:{n}: 열 {len(cells)}개 (기대 {len(columns)}개)")
        rows.append(dict(zip(columns, cells)))
    return rows


def parse_fire(expr: str) -> list[tuple[str, float]]:
    atoms = []
    for part in expr.split("&"):
        m = FIRE_ATOM.match(part.strip())
        if not m:
            raise RegistryError(f"fire 식을 읽을 수 없습니다: {expr}")
        atoms.append(("tail", 0.0) if m.group(0) == "tail" else (m.group(1), float(m.group(2))))
    return atoms


def fire_for(feature: Feature, genre: str) -> str:
    if ";" not in feature.fire and ":" not in feature.fire:
        return feature.fire
    default = ""
    for part in feature.fire.split(";"):
        key, _, expr = part.partition(":")
        if key == genre:
            return expr
        if key == "*":
            default = expr
    return default


def load_features(path: Path = FEATURES_PATH) -> list[Feature]:
    feats, seen = [], set()
    for row in _read_tsv(path, COLUMNS):
        for col, allowed in ALLOWED.items():
            if row[col] not in allowed:
                raise RegistryError(f"{row['id']}: {col}={row[col]!r}")
        if row["id"] in seen:
            raise RegistryError(f"중복 id: {row['id']}")
        seen.add(row["id"])
        if row["detector"] == "regex" and not row["pattern"]:
            raise RegistryError(f"{row['id']}: regex 특징에 pattern이 없습니다")
        for part in row["fire"].split(";"):
            parse_fire(part.partition(":")[2] if ":" in part else part)
        rx = re.compile(row["pattern"]) if row["detector"] in ("regex", "llm") and row["pattern"] else None
        ex = re.compile(row["exclude"]) if row["exclude"] else None
        feats.append(Feature(**row, rx=rx, ex=ex))
    return feats


def load_evidence(path: Path = EVIDENCE_PATH) -> dict[tuple[str, str], dict[str, str]]:
    if not path.exists():
        return {}
    return {(r["id"], r["genre"]): r for r in _read_tsv(path, EVIDENCE_COLUMNS)}


def _num(row: dict[str, str], key: str) -> float | None:
    try:
        return float(row.get(key, ""))
    except ValueError:
        return None


def tier_of(row: dict[str, str] | None, detector: str = "regex") -> str:
    """Tier from measured evidence. No row means not measured: candidate."""
    if not row:
        return "candidate"
    lor, lo, hi = _num(row, "lor"), _num(row, "lor_lo"), _num(row, "lor_hi")
    support, fp_hi = _num(row, "support") or 0, _num(row, "fp_doc_hi")
    sim, gain, robust = _num(row, "sim"), _num(row, "fix_gain"), _num(row, "robust") == 1
    signs = row.get("families", "").split()
    all_plus = bool(signs) and all(s.endswith("+") for s in signs)
    mixed = any(s.endswith("+") for s in signs) and any(s.endswith("-") for s in signs)
    if (hi is not None and hi < 0) or (mixed and not robust) or (gain is not None and gain < -0.1):
        return "rejected"
    if None in (lor, lo, fp_hi) or support < 25:
        return "candidate"
    llm = detector == "llm"
    if gain is not None and gain < 0.05:
        return "observe" if lo > 0 else "candidate"
    if lor >= 2.0 and lo >= 1.0 and fp_hi <= 0.10 and all_plus and robust and (not llm or (sim or 0) >= 0.85):
        return "validated2"
    if lor >= 1.0 and lo > 0 and fp_hi <= 0.20 and all_plus and (not llm or (sim or 0) >= 0.70):
        return "validated1"
    return "observe" if lo > 0 else "candidate"


def applies(feature: Feature, genre: str) -> bool:
    if feature.genres in ("", "*"):
        return True
    items = [g.strip() for g in feature.genres.split(",") if g.strip()]
    excluded = {g[1:] for g in items if g.startswith("-")}
    included = {g for g in items if not g.startswith("-")}
    if genre in excluded:
        return False
    return genre in included if included else True


_REGISTRY: tuple[list[Feature], dict[tuple[str, str], dict[str, str]]] | None = None


def registry() -> tuple[list[Feature], dict[tuple[str, str], dict[str, str]]]:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = (load_features(), load_evidence())
    return _REGISTRY


def evidence_for(evidence: dict, feature: Feature, genre: str) -> dict[str, str] | None:
    return evidence.get((feature.id, genre)) or evidence.get((feature.id, "*"))


# ============================================================================ detection

@dataclass
class Doc:
    raw: str
    body: str
    sents: list[tuple[int, int]]
    paras: list[tuple[int, int]]
    nonspace: int

    @classmethod
    def of(cls, text: str) -> "Doc":
        raw = normalize(text)
        body = unquoted_prose(raw)
        return cls(raw, body, sentence_spans(body), paragraph_spans(body), max(1, char_counts(raw)[1]))

    def sent_index(self, pos: int) -> int:
        starts = [a for a, _ in self.sents]
        return max(0, bisect.bisect_right(starts, pos) - 1)

    def para_index(self, pos: int) -> int:
        starts = [a for a, _ in self.paras]
        return max(0, bisect.bisect_right(starts, pos) - 1)


@dataclass
class Hit:
    start: int
    end: int
    sent: int
    para: int


def regex_hits(feature: Feature, doc: Doc) -> list[Hit]:
    hits = []
    for m in feature.rx.finditer(doc.body) if feature.rx else ():
        if m.end() == m.start():
            continue
        if feature.ex and feature.ex.search(doc.body[max(0, m.start() - WINDOW): m.end() + WINDOW]):
            continue
        start = m.start() + len(m.group(0)) - len(m.group(0).lstrip())  # skip a leading newline/space
        hits.append(Hit(start, m.end(), doc.sent_index(start), doc.para_index(start)))
    return hits


# Symbols by what they do. Pictographs (and keycap digits) are decoration; arrows, "※" and "=" join
# clauses the way a connective does and are never counted.
_PICTO = "(?:[0-9#*]\ufe0f?\u20e3|[\U0001F300-\U0001FAFF\u2600-\u2793\u2B50])"
EMOJI = re.compile(_PICTO)
_MARKER = "(?:" + _PICTO + "[\ufe0f\U0001F3FB-\U0001F3FF]*[ \t]+)"  # a pictograph standing where a bullet or number goes
MARKER_LINE = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?" + _MARKER, re.MULTILINE)
BOLD = re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__")
NUMBERED = re.compile(r"^[ \t]*\d+(?:\.\d+)*[.)]\s", re.MULTILINE)  # list items; heading numbers are structure
# Bold at the head of a line or list item ("**제목**", "- **키**: 값", "1. **굵은 문장** 뒤 설명") is
# structure whatever follows it, also when a pictograph marker leads the line.
_LEAD = r"^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?" + _MARKER + "?"
STRUCTURAL_BOLD = re.compile(_LEAD + r"(?:\*\*[^*\n]+\*\*|__[^_\n]+__)", re.MULTILINE)
PAREN_EN = re.compile(r"[가-힣]+\s?\(([A-Za-z][A-Za-z0-9 .\-]{1,40})\)")
SHORT_BULLET = re.compile(r"^\s*[-*+]\s(.{1,30})$")
CHAT_LINE = re.compile(r"^[ \t]*(?:\[?\d{1,2}:\d{2}\]?[ \t]*)?([가-힣A-Za-z0-9_]{1,12})[ \t]*[:：][ \t]*\S", re.MULTILINE)


def _style_sentences(doc: Doc) -> list[str]:
    body = plain_prose(doc.body)
    out = []
    for a, b in sentence_spans(body):
        s = body[a:b].strip()
        line_start = body.rfind("\n", 0, a) + 1
        if len(s) >= 5 and not LIST_LINE.match(body[line_start:b]):
            out.append(s)
    return out


def metric(name: str, doc: Doc) -> tuple[float, list[Hit], str]:
    """(value, locations, note) for a metric feature."""
    if name == "decoration":
        p = TABLE_ROW.sub(_blank, prose(doc.raw))
        keys = [m.span() for m in STRUCTURAL_BOLD.finditer(p)]
        found = [m.start() for m in BOLD.finditer(p) if not any(a <= m.start() < b for a, b in keys)]
        found += [m.start() for m in EMOJI.finditer(p)]
        return len(found), [Hit(s, s + 1, doc.sent_index(s), doc.para_index(s)) for s in sorted(found)], ""
    if name == "anchor_tokens":
        return len(number_values(doc.raw)) + len(latin_terms(doc.raw)), [], ""
    if name == "paren_english_repeat":
        seen, hits = set(), []
        for m in PAREN_EN.finditer(doc.body):
            key = m.group(1).strip().lower()
            if key in seen:
                hits.append(Hit(m.start(), m.end(), doc.sent_index(m.start()), doc.para_index(m.start())))
            seen.add(key)
        return len(hits), hits, ""
    if name == "no_long_sentence":
        lengths = [len(s) for s in _style_sentences(doc)]
        if len(lengths) < 8:
            return 0, [], ""
        sd = statistics.pstdev(lengths)
        note = f"문장 {len(lengths)}개 · 최장 {max(lengths)}자 · 표준편차 {sd:.1f}"
        return (1 if max(lengths) < 100 and sd < 10 else 0), [], note
    if name == "monotone_run":
        best, where = 0, None
        body = plain_prose(doc.body)
        for pa, pb in paragraph_spans(body):
            if LIST_LINE.match(body[pa:pb]):
                continue
            run_sig, run, run_start = None, 0, pa
            for a, b in sentence_spans(body[pa:pb]):
                sig = ending_signature(body[pa + a: pa + b])
                if sig and sig == run_sig:
                    run += 1
                else:
                    run_sig, run, run_start = sig, 1 if sig else 0, pa + a
                if run > best:
                    best, where = run, run_start
        hits = [Hit(where, where + 1, doc.sent_index(where), doc.para_index(where))] if where is not None and best >= 2 else []
        return best, hits, ""
    if name == "short_bullet_runs":
        runs, run, hits, offset = 0, 0, [], 0
        for line in doc.body.split("\n") + [""]:
            if SHORT_BULLET.match(line):
                run += 1
                if run == 3:
                    runs += 1
                    hits.append(Hit(offset, offset + 1, doc.sent_index(offset), doc.para_index(offset)))
            else:
                run = 0
            offset += len(line) + 1
        return runs, hits, ""
    if name == "deontic_para_tails":
        best = run = 0
        for pa, pb in doc.paras:
            spans = sentence_spans(doc.body[pa:pb])
            tail = doc.body[pa + spans[-1][0]: pa + spans[-1][1]] if spans else ""
            run = run + 1 if "당위" in modality_classes(tail) else 0
            best = max(best, run)
        return best, [], ""
    raise RegistryError(f"알 수 없는 지표: {name}")


@dataclass
class Detection:
    feature: Feature
    hits: list[Hit]
    value: float
    fired: bool
    note: str = ""


def _tail_filter(hits: list[Hit], doc: Doc) -> list[Hit]:
    if not doc.sents:
        return hits
    cut = min(doc.sents[max(0, len(doc.sents) - 2)][0], int(len(doc.body) * 0.75))
    return [h for h in hits if h.start >= cut]


def _max_run(indices: set[int]) -> int:
    best = run = 0
    prev = None
    for i in sorted(indices):
        run = run + 1 if prev is not None and i == prev + 1 else 1
        best, prev = max(best, run), i
    return best


def detect(feature: Feature, doc: Doc, genre: str = "general") -> Detection:
    note = ""
    if feature.detector == "metric":
        value, hits, note = metric(feature.pattern, doc)
    else:
        hits = regex_hits(feature, doc)
        value = float(len(hits))
    atoms = parse_fire(fire_for(feature, genre) or "n>=1")
    if any(a == "tail" for a, _ in atoms):
        hits = _tail_filter(hits, doc)
        if feature.detector != "metric":
            value = float(len(hits))
    if feature.unit == "sent" and feature.detector != "metric":
        count = float(len({h.sent for h in hits}))
    elif feature.unit == "para" and feature.detector != "metric":
        count = float(len({h.para for h in hits}))
    else:
        count = value
    fired = feature.detector != "llm" or bool(feature.rx)
    for atom, k in atoms:
        if atom == "tail":
            continue
        if atom == "n":
            ok = count >= k
        elif atom == "per1k":
            ok = value * 1000 / doc.nonspace >= k
        elif atom == "para":
            ok = max(Counter(h.para for h in hits).values(), default=0) >= k
        elif atom == "run":
            ok = _max_run({h.sent for h in hits}) >= k
        else:  # share
            ok = len({h.sent for h in hits}) / max(1, len(doc.sents)) >= k
        fired = fired and ok
    if feature.detector == "llm" and not feature.rx:
        fired = False
    return Detection(feature, hits, count, fired, note)


def count_feature(feature: Feature, text: str | Doc) -> float:
    doc = text if isinstance(text, Doc) else Doc.of(text)
    if feature.detector == "metric":
        return metric(feature.pattern, doc)[0]
    return float(len(regex_hits(feature, doc)))


# ============================================================================ scope
# Traces of informal, hand-typed writing, by character class and line shape rather than by word
# list: bare jamo runs and doubled punctuation, lines that end without a full stop, dependent
# nouns written solid, a symbol standing where a connective would. Two of the four kinds mean a
# personal memo. Used only to protect.

JAMO_RUN = re.compile(r"(?<![가-힣ㄱ-ㅎㅏ-ㅣ])[ㄱ-ㅎㅏ-ㅣ]{2,}(?![가-힣ㄱ-ㅎㅏ-ㅣ])")
LOOSE_PUNCT = re.compile(r"(?<=[가-힣ㄱ-ㅎ])(?:,,+|\.\.(?!\.)|~+|!!+)(?=\s|$)", re.MULTILINE)
# Dependent nouns written solid: "-ㄹ수 있다", "-ㄹ때", "-는게". The syllable before 수/때 must end in ㄹ.
SOLID_SU = re.compile(r"([가-힣])수\s?(?:있|없)")
SOLID_TTAE = re.compile(r"([가-힣])때(?=[가-힣\s])")
SOLID_GE = re.compile(r"[가-힣](?:는|은|한|할|던)(?:게|건|걸)(?=\s)")
LINE_END = re.compile(r"[.!?…][\"”’')\]]*$")
# "배포가 끝남 ⇒ 알림 보내기", "→ 그래서 다시 돌림", "여기서 큐 = 대기 줄": one symbol doing a
# connective's work between words. Number changes ("3초 → 1초") and chains ("기획 → 개발 → 검증",
# a flow, not a sentence) are not this.
SYMBOL_JOIN = re.compile(r"(?:(?<=[가-힣A-Za-z)\]?!] )|^[ \t]*(?:[-*+][ \t]+)?)(?:⇒|→|=>|->|=)(?=[ \t]+[가-힣A-Za-z(\[])")


def _rieul_final(char: str) -> bool:
    code = ord(char) - 0xAC00
    return 0 <= code < 11172 and code % 28 == 8


# Endings outside today's written and spoken registers, as a grammatical class with word-edge
# conditions: old polite closings (-나이다, -소이다, -옵니다), exclamatory and rhetorical closings
# (-도다, -로다, -노라, -랴, -리까, -ㄹ꼬), uncontracted connectives (-건마는, -지마는, -거늘, -더면),
# and the pre-1988 spelling -읍니다. Words that only look alike are kept out by the stem before them
# ("정도다", "프로다", "찾아옵니다", "하십시오", "안건만"). Used only to lock.
_SENTENCE_END = r"(?=[.!?…])"
_CLAUSE_END = r"(?=[\s,.!?…\"”’)]|$)"
OLD_ENDING = re.compile(
    r"(?:나이다|더이다|소이다|(?:사|하|이|으)옵니다|옵나이다|옵소서|[가-힣]소서|[았었였겠없있]읍니다"
    r"|[았었였겠하없있]도다|이로다|[가-힣]노라|[가-힣]랴|[가-힣]리까|[았었였겠]노)" + _SENTENCE_END
    + r"|(?:[가-힣](?:건마는|언마는|지마는|거늘)|이언만)" + _CLAUSE_END, re.MULTILINE)
OLD_AFTER_STEM = re.compile(r"([가-힣])(?:(꼬)" + _SENTENCE_END + r"|(진대|더면)" + _CLAUSE_END + ")", re.MULTILINE)


def old_endings(doc: Doc) -> int:
    body = plain_prose(prose(doc.raw))
    n = len(OLD_ENDING.findall(body))
    for m in OLD_AFTER_STEM.finditer(body):  # "-ㄹ꼬", "-ㄹ진대" need a ㄹ stem; "-더면" a tense or copula stem
        stem = m.group(1)
        n += _rieul_final(stem) if m.group(3) != "더면" else (_has_ssangsiot_batchim(stem) or stem in "니하이")
    return n


def solid_nouns(body: str) -> int:
    return (sum(1 for rx in (SOLID_SU, SOLID_TTAE) for m in rx.finditer(body) if _rieul_final(m.group(1)))
            + len(SOLID_GE.findall(body)))


def informal_trace(doc: Doc) -> list[str]:
    """Kinds of informal trace present (at most four names)."""
    body = plain_prose(prose(doc.raw))
    kinds = []
    if len(JAMO_RUN.findall(body)) + len(LOOSE_PUNCT.findall(body)) >= 2:
        kinds.append("자모·겹친 문장부호")
    lines = [s for line in body.split("\n") if len(s := line.strip()) >= 12 and not s.startswith(">")]
    if len(lines) >= 4 and sum(1 for s in lines if not LINE_END.search(s)) * 2 >= len(lines):
        kinds.append("마침표 없는 줄")
    if solid_nouns(body) >= 3:
        kinds.append("붙여 쓴 의존명사")
    if any(len(SYMBOL_JOIN.findall(line)) == 1 for line in body.split("\n")):
        kinds.append("말을 잇는 기호")
    return kinds


def scope_of(doc: Doc, genre: str, mode: str, *, voice: dict | None = None, forced: str | None = None) -> tuple[str, str]:
    """(scope, why). The scope is the most the revision may do."""
    if mode == "diagnose":
        return "diagnose", "진단만 요청"
    if forced in SCOPES:
        return forced, "사용자가 정한 범위"
    if mode == "deep":
        return "paragraph", "깊게 요청"
    if not sentence_spans(plain_prose(doc.body)):
        return "suggest", "고칠 문장이 없다(본문이 코드 블록이나 표 안에 있다)"
    if voice and genre in NO_PROFILE:
        return "located", "필자 표본이 기준 문체"
    # Locks rest on the surface: two traces under any label, one when the label says the same.
    told = "" if genre in NO_PROFILE or genre in ("note", "literary") else f" — 장르 값({genre})과 달리 잠근다. 답변 첫 줄에 알린다(글에는 적지 않는다)"
    kinds = informal_trace(doc)
    if len(kinds) >= 2 or (kinds and genre == "note"):
        return "typo", "필자 메모로 보인다(" + ", ".join(kinds) + ")" + told
    old = old_endings(doc)
    if old >= 2 or (old and genre == "literary"):
        return "suggest", f"옛 글로 보인다(지금은 쓰지 않는 어미 {old}곳)" + told
    if genre in ("note", "literary"):
        named = "노트라고" if genre == "note" else "문학이라고"
        spelling = ". 영문 표기와 용어·외래어의 철자는 필자의 표기라 고치지 않고 끝에 적는다" if genre == "note" else ""
        return "located", f"{named} 했지만 본문에 그 표지가 없어 초안으로 읽는다. 답변 첫 줄에 알린다(글에는 적지 않는다){spelling}"
    if genre in NO_PROFILE:
        return "proof", "기준 문체가 없는 글(장르 프로필 없음)"
    return "located", f"{genre} 프로필이 기준 문체"


# ============================================================================ scan

LABEL = {"validated2": "검증", "validated1": "검증", "observe": "관찰", "candidate": "후보", "rejected": "기각"}
# What an open scope looks for: five kinds of excess, each with a test that can fail, and plain
# errors. (name, what it is, the test). Printed at the head of the scan; SKILL.md names the same seven.
EXCESS: tuple[tuple[str, str, str], ...] = (
    ("되풀이", "한 문장이나 한 문단 안에서 같은 말을 낱말만 바꿔 다시 한 절, 거의 그대로 두 번 나온 문장",
     "겹친 절만 던다. 문장은 거의 같은 문장이 따로 남을 때만 한쪽을 지운다. 요약과 본문이 같은 사실을 말하는 것, 앞 문장을 풀어 주는 문장은 되풀이가 아니다"),
    ("겹말", "한 문장 안에서 같은 낱말이나 같은 뜻이 두 번(“미리 사전에”, “발표한 내용을 발표했다”)", "한쪽을 던다. 수치에 붙은 ‘약·정도·이상’은 겹말이 아니다"),
    ("수치 옆 평가", "숫자나 항목 머리가 이미 말한 것을 정도 부사·평가 명사로 한 번 더 말함(“불량률이 3%에서 1%로 현저히 낮아졌다”), 마지막 문단에서 본문에 없는 기대·다짐으로 맺는 문장",
     "평가를 빼도 숫자가 같은 말을 하면 뺀다. 마지막 문단의 기대·다짐은 평가하는 말만 덜고 문장은 둔다(`--allow-drop`이면 지워도 사실과 요청이 줄지 않을 때 지운다). 한 일이나 결과가 든 문장은 평가하는 말만 덜고 문장은 둔다. 숫자 없이 혼자 선 필자의 판단은 둔다"),
    ("글 밖의 말", "글머리에서 앞으로 할 작업을 예고하거나 진행을 중계하는 문장과 문단(“이제 설정 파일을 살펴보겠습니다”), 작성 조건, 도구가 한 말",
     "지우지 않는다. 그 문장도 본문처럼 틀린 곳만 고치고, 높낮이가 본문과 달라도 맞추지 않는다. 지울 만하면 답변 끝에 적는다. `--allow-drop`이면 이유·범위·받은 지시·결과가 들지 않은 문장을 지운다"),
    ("얹은 말", "동사 하나로 될 말을 명사에 ‘진행·수행·실시하다’를 얹어 늘인 서술어(“검토를 진행했다”), 자기가 한 일을 남 일처럼 쓴 피동",
     "얹은 동사를 빼도 뜻과 서법(예정·진행)이 그대로면 본동사로 쓴다(“검토했다”). ‘진행하다’가 본뜻이면(회의를 진행했다) 둔다"),
    ("옮긴 말", "영어의 전치사나 there is를 그대로 옮겨 조사·‘있다’ 자리에 선 구: 행위자 뒤의 ‘에 의해’, 대상 뒤의 ‘에 대해·대한’, 수단 뒤의 ‘을 통해’, 출처 뒤의 ‘(으)로부터’, ‘에 있어(서)’, ‘가지고 있다’, 있다는 뜻의 ‘존재하다’, 수량어 뒤의 ‘-들’",
     "조사 하나(이·가, 을·를, 에, 에서, 에게서, 으로, 마다)나 ‘있다’로 바꿔 읽는다(“위원회에 의해 결정된” → “위원회가 결정한”). 뜻·서법·높낮이가 그대로고 바꾼 조사가 뒤 서술어와 맞으면 그 구만 바꾼다. 새 낱말이 필요하거나 목적어가 겹치거나 뜻이 좁아지면 둔다. 실제 경로와 중개(‘창문을 통해’, ‘대리인을 통해’), 법령 문장, 제목과 표 머리는 둔다"),
    ("틀린 곳", "문장이 서지 않거나 규범에 어긋난 곳 네 가지. 표기: 정답이 하나인 맞춤법·띄어쓰기, 숫자·영문·코드 뒤 조사의 받침 맞춤(‘3은’, ‘API는’), 뜻이 갈리거나 짝이 맞지 않는 문장부호(따옴표·괄호). 호응: 주어·목적어와 서술어가 맞지 않음(“장점은 속도가 빠르다”), 나란히 놓인 구의 꼴이 다름, 조사나 서술어가 빠져 뜻이 서지 않음. 태: 겹친 피동(‘-되어지다’), 하는 쪽이 문장에 있는데 쓴 피동, 스스로 하는 일에 붙은 ‘-시키다’. 가리킴: 지시어나 빠진 주어가 둘 이상으로 읽힘",
     "문장마다 주어·목적어와 서술어만 남겨 읽는다. 말이 안 되면 조사·어미·어순을 바로잡고(“장점은 속도가 빠르다는 것이다”), 그래도 서지 않으면 서술어 하나를 바꾸거나 빠진 말을 글에 있는 낱말로 채운다. 사실·평가·이유는 보태지 않고 유보와 높낮이는 그대로 둔다. `[다시 볼 문장]`에 오르지 않은 문장은 걸리지 않으면 더 나은 표현이 떠올라도 둔다. 개조식 줄, 항목 이름, 표 칸은 문장이 아니라서 호응을 따지지 않는다. 있는 문장부호와 기호는 다른 것으로 바꾸지 않는다. 고치는 길이 여럿이고 뜻이 갈리면 두고 끝에 적는다. 사실이 틀려 보이는 곳은 고치지 않고 [확인 필요]로 적는다"),
    ("짜임", "문장은 서지만 읽는 사람이 관계를 다시 맞춰야 하는 곳 세 가지. 기록이 주어: 문서·표·항목·번호를 주어로 세우고 글쓴이가 하는 일(적다·넣다·두다·받다)을 서술어로 씀(“회의록은 마감을 금요일로 적는다”). 끊긴 맞섬: 이웃한 두 문장이 맞서는 사실을 말하는데 잇는 말이 없음. 수 토막: 서술어 없이 수와 항목만 늘어놓은 토막이 앞 문장의 내역임(“참석자는 12명이다. 1팀 5, 2팀 7.”)",
     "기록이 주어면 기록을 자리(‘에는·에서는’)로 돌려 적힌 상태로 쓴다(“회의록에는 마감이 금요일로 적혀 있다”). 프로그램·함수가 제 동작을 하는 문장과 사람·기관이 주어인 문장은 둔다. 끊긴 맞섬은 두 문장만 읽어도 맞섬이 분명할 때 ‘-지만·반면·그러나’ 하나로 잇는다(“안내문에는 5월로 적혀 있지만 일정표에는 6월로 돼 있다”). 원인과 결과, 나열·보충이거나 관계가 둘로 읽히면 두고, 있는 접속어는 바꾸지 않는다. 수 토막은 앞 문장 끝 괄호에 넣는다(“참석자는 12명이다(1팀 5, 2팀 7).”). 수·이름·식별자·꼬리표, 끝맺음 종류, 유보는 그대로 두고 사실을 보태지 않는다. 문장을 합치면 사라진 문장의 수·식별자·낱말이 합친 문장에 다 남아야 한다. 짚은 곳만·깊게의 서술형 문장만 대상이고 개조식 줄, 표 칸, 메모와 교정만 범위는 둔다"),
)
KEEP = ("장르 관습이 지키는 것은 꼴이다: 보고·안내·요청·인사의 맺음, 예정·진행·추측·당위 서법, 높낮이와 개조식 끝맺음, 정착된 개념어, 제목이나 항목 키가 붙은 요약 절."
        " 유보와 멀쩡한 복문도 둔다. 관습은 위 다섯 가지를 면해 주지 않는다."
        " 옮긴 말의 검사를 통과한 구 말고는 뜻과 문법이 맞는 표현을 더 흔한 표현으로 바꾸지 않는다. 한자어와 전문어를 쉬운 말로 풀지 않는다. 짜임의 검사를 통과한 곳과 `[다시 볼 문장]`의 빠진 조사·서술어 말고는 멀쩡한 문장과 개조식 줄에 조사·끝맺음·접속어·주어를 채워 넣지 않고, 문장을 쪼개지 않는다."
        " 굵은 글씨, 줄표, 쌍점, 목록, 표, 문장 머리의 대괄호 꼬리표는 필자가 정한 서식이라 그대로 둔다."
        " 수치에 붙은 근사·범위 표지(약, 정도, 가량, 이상)는 수치의 일부라 그대로 둔다.")
UNCHANGED = "찾은 곳이 없으면 네 점검에서 가장 걸렸던 두 구절을 계획에 `원문 구절 | 둠 | 그 말을 받치는 것`으로 적고 원문을 돌려준다."
OPEN = ("located", "paragraph")  # scopes in which the text is a draft to be searched for excess
PROOF_FINDS = ("겹말", "얹은 말", "옮긴 말", "틀린 곳")  # what a proofread text is searched for: what is mended inside a sentence
MEMO_FINDS = ("겹말", "틀린 곳")  # what a memo is searched for: the joins between its words
LOCKED = ("suggest", "typo")
POLICY_NOTE = {
    "remove": "그 문장이나 구절만 지우고 빠진 정보는 끝에 묻는다",
    "fix": "정답 하나로 고친다",
    "keep_one": "제 몫을 하는 하나만 남기고 나머지는 뒤쪽 내용을 바로 말한다",
    "reduce": "몰린 것을 덜되 한두 번은 둔다",
    "move": "지우거나 서법을 바꾸지 않고 자리만 옮긴다",
    "restructure": "같은 뜻을 다른 구조로 쓰고 내용을 보태지 않는다",
    "flag": "표시만 한다",
}


def _snippet(doc: Doc, hit: Hit) -> str:
    a, b = doc.sents[hit.sent] if doc.sents else (0, len(doc.body))
    ctx = doc.body[max(a, hit.start - 10): min(b, hit.end + 10)].strip().replace("\n", " ")
    line, col = line_col(doc.body, hit.start)
    return f'L{line}:{col} "{ctx}"'


def _evidence_line(ev: dict[str, str] | None) -> str:
    if not ev:
        return "[미측정]"
    parts = [f"LOR {float(ev['lor']):+.1f} [{float(ev['lor_lo']):.1f}, {float(ev['lor_hi']):.1f}]"]
    if ev.get("fp10k"):
        parts.append(f"사람 글 1만 자당 {ev['fp10k']}회")
    if ev.get("families"):
        parts.append(f"계열 {ev['families']}")
    if ev.get("sim"):
        parts.append(f"일치도 {ev['sim']}")
    return "근거: " + " · ".join(parts)


def load_voice(path: str | None) -> dict:
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def ledger(doc: Doc) -> dict[str, object]:
    deontic_lines, hedge_lines, scheduled_lines = [], [], []
    for a, b in doc.sents:
        classes = modality_classes(doc.body[a:b])
        line = line_col(doc.body, a)[0]
        for name, lines in (("당위", deontic_lines), ("추측", hedge_lines), ("예정", scheduled_lines)):
            if name in classes:
                lines.append(line)
    att = [line_col(doc.raw, s)[0] for _, s, e in quotes(prose(doc.raw)) if attributed(prose(doc.raw), s, e)]
    return {
        "numbers": sorted(number_values(doc.raw), key=lambda v: float(v)),
        "latin_terms": sorted(latin_terms(doc.raw)),
        "attributed_quote_lines": att,
        "placeholders": sum(placeholders(doc.raw).values()),
        "links": len(links(doc.raw)),
        "code_blocks": len(FENCE.findall(doc.raw)),
        "headings": len(HEADING.findall(prose(doc.raw))),
        "deontic_lines": sorted(set(deontic_lines)),
        "hedge_lines": sorted(set(hedge_lines)),
        "scheduled_lines": sorted(set(scheduled_lines)),
    }


def style_stats(doc: Doc, features: list[Feature]) -> dict[str, object]:
    lengths = [len(s) for s in _style_sentences(doc)]
    by_id = {f.id: f for f in features}
    regs = register_counts(doc.raw)
    out: dict[str, object] = {
        "register": dict(regs.most_common()),
        "sentence_median": statistics.median(lengths) if lengths else 0,
        "sentence_max": max(lengths, default=0),
        "monotone_run": metric("monotone_run", doc)[0],
    }
    for fid in ("fmt.conn_comma", "fmt.dash_aside"):
        if fid in by_id:
            out[fid] = count_feature(by_id[fid], doc)
    return out


def scan(text: str, *, genre: str = "general", mode: str = "default", voice: dict | None = None,
         scope: str | None = None, allow_drop: bool = False) -> dict[str, object]:
    features, evidence = registry()
    doc = Doc.of(text)
    habits = set((voice or {}).get("habits", []))
    scope, why = scope_of(doc, genre, mode, voice=voice, forced=scope)
    label, genre = genre, "column" if genre == "literary" and scope in OPEN else genre  # an opened essay is a column draft
    detections = {f.id: detect(f, doc, genre) for f in features}
    tiers = {f.id: (tier_of(evidence_for(evidence, f, genre), f.detector) if f.role == "tell" else f.role) for f in features}

    # Paragraph clusters: distinct families among firing, located tell features.
    fams_by_para: dict[int, set[str]] = {}
    for f in features:
        d = detections[f.id]
        if f.role == "tell" and f.policy != "off" and tiers[f.id] != "rejected" and f.id not in habits and d.fired and applies(f, genre):
            for h in d.hits:
                fams_by_para.setdefault(h.para, set()).add(f.family)
    cluster_paras = {p for p, fams in fams_by_para.items() if len(fams) >= 2}

    candidates, deferred, judgment, watch, protect = [], [], [], [], []
    for f in features:
        d = detections[f.id]
        tier = tiers[f.id]
        if not applies(f, genre) or f.policy == "off" or tier == "rejected":
            continue
        if f.role == "protect" or f.id in habits:
            if d.hits or (f.detector == "metric" and d.value):
                protect.append({"id": f.id, "terse": f.terse, "count": d.value,
                                "where": [_snippet(doc, h) for h in d.hits[:3]], "habit": f.id in habits})
            continue
        entry = {"id": f.id, "terse": f.terse, "tier": tier, "label": LABEL.get(tier, "규범"),
                 "count": d.value, "fire": fire_for(f, genre), "policy": f.policy,
                 "where": [_snippet(doc, h) for h in d.hits[:3]], "more": max(0, len(d.hits) - 3),
                 "evidence": _evidence_line(evidence_for(evidence, f, genre)) if f.role == "tell" else "",
                 "keep_when": f.keep_when, "fix": f.fix, "note": d.note, "role": f.role}
        if f.detector == "llm":
            if scope not in OPEN and mode != "diagnose":
                continue  # no reference style: nothing is judged, so nothing is offered
            validated = tier in ("validated2", "validated1")
            # A defect question: asked wherever a reference style licenses judgment, never hunted elsewhere.
            standing = f.role == "guard" and mode in ("default", "deep")
            if mode == "light" and tier != "validated2":
                continue
            if mode == "default" and not validated and not standing and not d.hits:
                continue  # unmeasured judgment tells with no located span are read only in deep/diagnose
            if f.rx is not None and not d.hits:
                continue
            if f.role == "guard":
                entry["label"] = "주의"
            entry["long"] = f.long if standing or mode in ("deep", "diagnose") else ""
            entry["act"] = mode != "diagnose" and (validated or mode == "deep" or standing)
            judgment.append(entry)
            continue
        if not d.fired:
            continue
        # What the scope lets the revision act on: nothing (suggest), unambiguous errors (proof), everything located.
        entry["act"] = scope in ("located", "paragraph") or (scope == "proof" and (f.role == "norm" or f.layer == "tool"))
        if f.role in ("norm",) or f.layer == "tool":
            entry["label"] = "규범"
            candidates.append(entry)
            continue
        if f.role == "guard":
            entry["label"] = "주의"
            if mode in ("light", "diagnose") or f.policy == "flag":
                watch.append(entry)
            else:
                candidates.append(entry)
            continue
        in_cluster = [h for h in d.hits if h.para in cluster_paras]
        if mode == "diagnose":
            (candidates if tier != "observe" else watch).append(entry)
        elif tier == "validated2":
            candidates.append(entry)
        elif tier == "validated1":
            if mode != "light" or in_cluster:
                candidates.append(entry)
        elif tier == "observe":
            if mode == "deep":
                watch.append(entry)
        elif mode == "deep":
            candidates.append(entry)
        elif mode == "default" and in_cluster:
            entry["where"] = [_snippet(doc, h) for h in in_cluster[:3]]
            entry["more"] = max(0, len(in_cluster) - 3)
            entry["cluster"] = True
            candidates.append(entry)
        elif mode == "default":
            deferred.append({"id": f.id, "terse": f.terse, "count": d.value, "where": [_snippet(doc, h) for h in d.hits[:2]]})

    speakers = Counter(m.group(1) for m in CHAT_LINE.finditer(doc.raw))
    hint = ("대화 기록으로 보인다. --genre chat으로 다시 스캔한다."
            if genre != "chat" and sum(1 for n in speakers.values() if n >= 2) >= 2 else "")
    with_ws, without_ws = char_counts(doc.raw)
    warn_rate, stop_rate = RATE[mode]
    touched = set()
    for c in candidates:
        if not c["act"]:
            continue
        for h in detections[c["id"]].hits:
            touched.add(h.sent)
    measured = bool(evidence)
    asking = scope in OPEN and mode in ("default", "deep")
    lead = lead_paragraphs(doc)
    proofing = scope == "proof" and mode in ("default", "deep")
    memo = scope == "typo" and mode in ("default", "deep")
    if scope in LOCKED:  # a locked text: only unambiguous slips are worth a line
        candidates = [c for c in candidates if c["label"] == "규범"]
        deferred, watch = [], []
    review = review_sentences(doc) if scope in REVIEW_SCOPES and mode in ("default", "deep") else {}
    return {
        "genre": label, "mode": mode,
        "scope": {"id": scope, "label": SCOPE_LABEL[scope], "why": why,
                  "rule": LIGHT_RULE if scope == "located" and mode == "light" else SCOPE_RULE[scope]},
        "finds": [{"name": n, "what": w, "test": t} for n, w, t in EXCESS if asking or (proofing and n in PROOF_FINDS) or (memo and n in MEMO_FINDS)],
        # the edges are pointed at only when the user asked for cuts: naming them otherwise reads as an invitation
        "allow_drop": allow_drop,
        "last_paragraph_line": line_col(doc.body, doc.paras[-1][0])[0] if asking and allow_drop and len(doc.paras) > 1 else None,
        "lead_lines": [line_col(doc.body, doc.paras[lead[0]][0])[0], line_col(doc.body, doc.paras[lead[-1]][1])[0]] if asking and allow_drop and lead else None,
        "chars": {"with_spaces": with_ws, "without_spaces": without_ws},
        "sentences": len(doc.sents), "paragraphs": len(doc.paras),
        "evidence": "측정됨" if measured else "없음(미측정)", "hint": hint,
        "review": [{"n": k + 1, "line": line_col(doc.body, doc.sents[k][0])[0], "labels": labels,
                    "snippet": (s := " ".join(doc.body[slice(*doc.sents[k])].split()))[:40] + ("…" if len(s) > 40 else "")}
                   for k, labels in review.items()],
        "candidates": candidates, "deferred": deferred, "judgment": judgment,
        "watch": watch, "protect": protect, "ledger": ledger(doc),
        "style": style_stats(doc, features),
        "budget": {"warn_rate": warn_rate, "stop_rate": stop_rate,
                   "candidate_sentences": len(touched), "total_sentences": len(doc.sents)},
    }


def render_scan(result: dict[str, object]) -> str:
    ch = result["chars"]
    out = [
        f"scan · 장르 {result['genre']} · 모드 {result['mode']} · 공백 포함 {ch['with_spaces']}자 / 제외 {ch['without_spaces']}자"
        f" · 문장 {result['sentences']} · 문단 {result['paragraphs']}",
        *([f"안내: {result['hint']}"] if result.get("hint") else []),
    ]
    sc = result["scope"]
    out += [f"[범위] {sc['label']} — {sc['why']}. {sc['rule']}", ""]
    if result["finds"] and sc["id"] in ("proof", "typo"):
        out.append("[찾을 것] 전문을 읽고 아래 네 가지만 찾아 그 문장 안에서 고친다." if sc["id"] == "proof"
                   else "[찾을 것] 전문을 읽고 아래 두 가지만 찾아 그 줄에서 고친다.")
        out += [f" {f['name']} — {f['what']}. {f['test']}." for f in result["finds"]]
        if sc["id"] == "proof":
            out.append(f"[둘 것] {KEEP}")
    elif result["finds"]:
        a, b = result["lead_lines"] or (0, 0)
        spots = ([f"글머리({a}~{b}행)" if b > a else f"글머리({a}행)"] if a else []) + (
            [f"끝 문단({result['last_paragraph_line']}행부터)"] if result["last_paragraph_line"] else [])
        drop = (" 문장을 통째로 지우는 것은 글머리(첫 제목 앞에서 이어지는 예고·중계 문단들)와 마지막 문단의 글 밖의 말·기대·다짐뿐이다."
                " 대괄호 꼬리표로 시작하는 문단은 주장이라 본문이다. 본문 문장은 겹쳐 보여도 지우지 않고 답변 끝에 적는다."
                if result["allow_drop"] else " 문장과 문단은 통째로 지우지 않고, 지울 만한 문장은 답변 끝에 적는다.")
        out.append("[찾을 것] 스크립트는 문장 결함을 일부만 짚는다(`[다시 볼 문장]`). 전문을 문장마다 읽고 먼저 틀린 곳의 네 점검(표기, 호응, 태, 가리킴)을 하고,"
                   " 다음에 짜임과 옮긴 말, 아래 다섯 가지 넘침을 찾아 계획에 `원문 구절 | 종류 | 어떻게`로 적는다."
                   + drop + f" {''.join(s + ', ' for s in spots)}수치가 든 문장은 꼭 본다.")
        out += [f" {f['name']} — {f['what']}. {f['test']}." for f in result["finds"]]
        out += [f"[둘 것] {KEEP}", f"[무수정] {UNCHANGED}"]
    if result.get("review"):
        out.append(f"[다시 볼 문장] {len(result['review'])}개 — {REVIEW_RULE}.")
        out += [f" {r['n']}번 문장({r['line']}행) \"{r['snippet']}\" — {', '.join(r['labels'])}" for r in result["review"]]
    listing = sc["id"] == "diagnose"  # a diagnosis lists everything and acts on nothing
    detailed = result["mode"] in ("deep", "diagnose")
    open_ = [c for c in result["candidates"] if listing or c["act"]]
    shut = [c for c in result["candidates"] if not listing and not c["act"]]
    if open_:
        out.append(f"[고칠 후보] {len(open_)}개")
    for c in open_:
        head = f" {c['label']} {c['id']}  {c['count']:g}회 (임계 {c['fire']})  정책 {c['policy']}"
        if note := POLICY_NOTE.get(c["policy"]):
            head += f"({note})"
        if c.get("cluster"):
            head += "  군집: 같은 문단에 다른 계열과 겹침"
        out.append(head)
        out.append(f"      {c['terse']}")
        if c["evidence"] and c["evidence"] != "[미측정]":
            out.append(f"      {c['evidence']}")
        if c["note"]:
            out.append(f"      {c['note']}")
        if c["where"]:
            out.append("      " + "   ".join(c["where"]) + (f"   (+{c['more']})" if c["more"] else ""))
        out.append(f"      둘 때: {c['keep_when']}")
        out.append(f"      방식: {c['fix']}")
    if shut:
        note = {"suggest": "본문에서 고치지 않고 답변 끝에 제안으로 적는다",
                "typo": "조사·어미의 틀린 꼴이면 그 줄에서 고치고, 용어·외래어 표기면 답변 끝에 제안으로 적는다"}.get(sc["id"], "고치지 않고 답변 끝에 알리기만 한다")
        out.append(f"[범위 밖] 이 범위에서는 {note}")
        for c in shut:
            out.append(f" {c['id']}  {c['count']:g}회  {c['terse']}" + (f"  {c['where'][0]}" if c["where"] else ""))
    if detailed:  # the long criteria, lone unmeasured hits and things not to add are read only on request
        asked, shown = ([j for j in result["judgment"] if j["act"] == flag] for flag in (True, False))
        for group, head in ((asked, f"[세부 기준] {len(asked)}개 — 찾을 것을 좁혀 본 항목이다"), (shown, f"[읽고 판단할 항목] {len(shown)}개 — 표시만 한다")):
            if group:
                out.append(head)
            for j in group:
                out.append(f" {j['label']} {j['id']}  {j['terse']}")
                if j["where"]:
                    out.append("      후보 위치: " + "   ".join(j["where"]))
                if j["long"]:
                    out.append(f"      기준: {j['long']}")
                out.append(f"      둘 때: {j['keep_when']}")
        if result["watch"]:
            out.append("[주의] 늘리지 말 것")
            for w in result["watch"]:
                out.append(f" {w['id']}  {w['count']:g}회  {w['terse']}" + (f"  {w['where'][0]}" if w["where"] else ""))
    kept = [p for p in result["protect"] if p["where"] or p["habit"]]  # counts alone are in the ledger below
    if kept:
        out.append("[보호] 지우거나 바꾸지 말 것")
        for p in kept:
            tag = " (필자 습관)" if p["habit"] else ""
            out.append(f" {p['id']}{tag}  {p['terse']}" + (f"  {'   '.join(p['where'])}" if p["where"] else f"  {p['count']:g}"))
    led = result["ledger"]
    def listed(items: list[str]) -> str:
        return (" · ".join(items[:12]) + (" …" if len(items) > 12 else "")) if items else "없음"

    out += [
        "[보존 원장]",
        f" 수 {len(led['numbers'])}: {listed(led['numbers'])}",
        f" 영문 {len(led['latin_terms'])}: {listed(led['latin_terms'])}",
        f" 화자 인용 {len(led['attributed_quote_lines'])} · 자리표시자 {led['placeholders']} · 링크 {led['links']}"
        f" · 코드 블록 {led['code_blocks']} · 제목 {led['headings']}",
        f" 서법 문장: 당위 {led['deontic_lines']} · 추측 {led['hedge_lines']} · 예정 {led['scheduled_lines']}",
    ]
    st = result["style"]
    regs = " · ".join(f"{k} {v}" for k, v in st["register"].items()) or "판정 불가"
    out.append(f"[문체] 높낮이 {regs} · 문장 길이 중앙값 {st['sentence_median']:g}자(최장 {st['sentence_max']}자)")
    return "\n".join(out)


# ============================================================================ gate

GATE_CODES: tuple[tuple[str, str, str], ...] = (
    ("empty_output", "위반", "결과가 비어 있음"),
    ("number_injected", "위반", "원문·자료에 없는 수치"),
    ("quote_altered", "위반", "따옴표·낫표 안 8자 이상 구간이 바뀜(화자가 붙은 인용 포함)"),
    ("quote_invented", "위반", "초안의 인용이 자료에 없음"),
    ("approx_lost", "위반", "원문 수치에 붙은 근사·범위 표지(약, 정도, 이상, 미만 같은 말)가 그 수에서 사라짐"),
    ("code_altered", "위반", "코드 블록이 바뀜"),
    ("placeholder_altered", "위반", "자리표시자·태그가 사라지거나 바뀜"),
    ("link_injected", "위반", "원문에 없던 링크"),
    ("keep_lost", "위반", "--keep 이름이 결과에서 사라짐(횟수만 줄면 알리기만 한다)"),
    ("modality_lost", "위반", "가까운 문장쌍(유사도 0.50 이상)에서 문장 서술어의 당위·추측 표지가 사라짐"),
    ("register_shift", "위반", "지배 높낮이가 바뀜(초안은 혼용을 확인 항목으로)"),
    ("over_revised", "위반", "새로 쓴 글자가 중단선 이상(가볍게 30%, 기본 20%, 300자 미만은 확인)"),
    ("scope_exceeded", "위반", "제안만에서 원문을 바꿈, 메모 교정에서 줄 수·들여쓰기·영문·기호·줄 끝맺음을 바꾸거나 줄을 넉 자 넘게 늘림, 교정만에서 문장 안 수리(끝맺음 종류·수치·영문이 같고 넉 자 넘게 늘지 않음)를 넘거나 문장을 늘림"),
    ("filled", "위반", "짚은 곳만에서 꼴만 채운 문장(조사·끝맺음·띄어 넣기)이 둘 이상이거나 바뀐 문장의 20% 초과. 메모 표지가 없으면 확인"),
    ("sentence_dropped", "위반", "열린 범위에서 문장을 통째로 지움(깊게는 확인). --allow-drop이면 글머리·끝 문단의 비과거 문장과 도구 흔적은 통과, 그 과거 서술과 글머리의 이어지는 문단은 확인, 본문은 위반"),
    ("length_over", "위반", "글자 수 한도 초과"),
    ("change_rate", "확인", "지운 것을 포함한 변경률이 경고선 이상(가볍게 15%, 기본 30%, 깊게 50%), 기본에서 새로 쓴 글자 10% 이상(짜임으로 계획한 문장은 빼고 센다)"),
    ("ungrounded_edit", "확인", "짚은 곳만에서 후보도 계획도 없는 문장, 넉 자 넘게 늘거나 끝맺음 종류가 바뀐 문장을 고친 비율이 한도 초과(가볍게 10%, 기본 20%). 틀린 곳(두 범위)·짜임(짚은 곳만)으로 계획한 서술형 문장과 [다시 볼 문장]은 넉 자 한도 없음"),
    ("flag_unplanned", "확인", "짚은 곳만·문단 다듬기·교정만(기본·깊게)에서 [다시 볼 문장]에 오른 문장이 그대로인데 계획에 그 구절이 없음"),
    ("no_judgment", "확인", "짚은 곳만·기본 모드에서 바뀐 곳도 찾아본 기록(서로 다른 문장의 두 구절)도 없음"),
    ("sentence_added", "확인", "가볍게·기본 모드에서 문장 수가 늘어남(나누기와 덧붙이기는 깊게에서만)"),
    ("sentence_merged", "확인", "짚은 곳만(가볍게 제외)에서 이웃 문장에 합쳐진 문장이 셋 이상이면서 문장 수의 5분의 1 초과(깊게는 제외). 합친 문장은 수·영문·꼬리표·서법과 낱말 머리 4분의 3이 남아야 하고, 아니면 sentence_dropped"),
    ("choppy", "확인", "문장이 둘 이상 늘면서 문장 길이 중앙값이 3분의 1 넘게 줄어듦"),
    ("comma_only_edit", "확인", "문장부호(쉼표·줄표·쌍점)만 바뀐 문장"),
    ("modality_uncertain", "확인", "유사도 0.35~0.50 짝의 서법 소실, 서법 문장 삭제, 예정 표지 소실"),
    ("modifier_dropped", "확인", "명사를 꾸미는 절의 가능·당위 표현이 사라짐(내용 삭제로 본다)"),
    ("injected", "확인", "특징이 원문보다 늘어남(몰림 특징은 임계를 넘을 때, 초안은 있으면)"),
    ("protect_lost", "확인", "시점 값이 결과에서 사라짐, 유보·구어 종결·필자 습관이 줄어듦"),
    ("keep_one_wiped", "확인", "하나는 남길 특징이 0이 됨"),
    ("content_added", "확인", "원문에 없던 낱말 머리가 30% 이상"),
    ("anchor_dropped", "확인", "제목·항목 키의 낱말이 본문에 2회 이상 나오다가 사라짐"),
    ("number_dropped", "확인", "원문 수치가 사라짐"),
    ("term_dropped", "확인", "원문 영문 용어가 사라짐"),
    ("term_added", "확인", "새 영문 표현"),
    ("inline_code_dropped", "확인", "인라인 코드가 사라짐"),
    ("link_dropped", "확인", "원문 링크가 사라짐"),
    ("placeholder_added", "확인", "새 자리표시자·태그"),
    ("hayeot_up", "확인", "'하였'이 늘어남(하였체 원문은 새 문장 수까지 허용)"),
    ("hayeot_down", "확인", "평서 '-하였-'을 '-했-'으로 낮춤(합쇼체 '-하였습니다'는 대상이 아님)"),
    ("spelling", "확인", "정답이 하나인 맞춤법·높임 오류"),
    ("memo_respelled", "확인", "메모 교정에서 낱말 머리(앞 두 음절)의 철자가 바뀌거나 원문에 두 번 이상 나온 꼴이 모두 사라짐"),
    ("style_shift", "확인", "문장 끝맺음의 높낮이나 꼴이 바뀐 짝이 있음(셋 이상이면 위반, 화면 문구를 다수 높낮이로 맞춘 것은 제외)"),
    ("heading_changed", "확인", "제목이 사라지거나 생김"),
    ("format_stripped", "확인", "굵은 글씨가 줄어듦"),
    ("voice_drift", "확인", "필자 프로필보다 높낮이·문장 길이가 멀어짐"),
    ("target", "정보", "후보 특징의 전후 건수(종료 코드와 무관)"),
)


# Three things a reader of the gate output has to decide, in this order.
AXES = ("사실·인용", "서식·사람 신호", "과접촉·새 티")
AXIS = {code: 0 for code in (
    "empty_output", "number_injected", "approx_lost", "quote_altered", "quote_invented", "code_altered", "placeholder_altered",
    "link_injected", "keep_lost", "modality_lost", "modality_uncertain", "length_over", "content_added",
    "anchor_dropped", "number_dropped", "term_dropped", "term_added", "inline_code_dropped", "link_dropped",
    "placeholder_added", "modifier_dropped", "sentence_dropped")}
AXIS |= {code: 1 for code in (
    "register_shift", "protect_lost", "hayeot_up", "hayeot_down", "spelling", "heading_changed", "format_stripped",
    "voice_drift", "comma_only_edit", "style_shift", "filled", "memo_respelled")}
AXIS |= {code: 2 for code in (
    "over_revised", "scope_exceeded", "change_rate", "ungrounded_edit", "no_judgment", "flag_unplanned", "sentence_added", "choppy",
    "injected", "keep_one_wiped", "sentence_merged")}


def render_codes() -> str:
    lines = ["| 코드 | 구분 | 조건 |", "|---|---|---|"]
    lines += [f"| `{c}` | {k} | {d} |" for c, k, d in GATE_CODES]
    return "\n".join(lines)


def _bigrams(s: str) -> set[str]:
    t = re.sub(r"\s+", "", s)
    return {t[i:i + 2] for i in range(len(t) - 1)} or {t}


def similarity(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    return 2 * len(x & y) / (len(x) + len(y)) if x or y else 1.0


def align(src: list[str], dst: list[str]) -> list[tuple[int, int, float]]:
    """Monotone sentence alignment: exact runs first, best bigram-Dice pairs inside the rest."""
    pairs = []
    seq = difflib.SequenceMatcher(None, src, dst, autojunk=False)
    for tag, i1, i2, j1, j2 in seq.get_opcodes():
        if tag == "equal":
            pairs += [(i1 + k, j1 + k, 1.0) for k in range(i2 - i1)]
            continue
        if tag != "replace":
            continue
        n, m = i2 - i1, j2 - j1
        sims = [[similarity(src[i1 + a], dst[j1 + b]) for b in range(m)] for a in range(n)]
        score = [[0.0] * (m + 1) for _ in range(n + 1)]
        for a in range(1, n + 1):
            for b in range(1, m + 1):
                best = max(score[a - 1][b], score[a][b - 1])
                s = sims[a - 1][b - 1]
                if s >= 0.2:
                    best = max(best, score[a - 1][b - 1] + s)
                score[a][b] = best
        a, b, found = n, m, []
        while a and b:
            s = sims[a - 1][b - 1]
            if s >= 0.2 and score[a][b] == score[a - 1][b - 1] + s:
                found.append((i1 + a - 1, j1 + b - 1, s))
                a, b = a - 1, b - 1
            elif score[a][b] == score[a - 1][b]:
                a -= 1
            else:
                b -= 1
        pairs += reversed(found)
    return sorted(pairs)


def _text_sentences(doc: Doc) -> list[str]:
    return [doc.body[a:b].strip() for a, b in doc.sents]


def _first_line(doc: Doc, hits: list[Hit]) -> str:
    return f" ({line_col(doc.body, hits[0].start)[0]}행)" if hits and "\n" in doc.body else ""


def _spelling(doc: Doc, features: list[Feature]) -> list[Finding]:
    out = []
    for f in features:
        if not f.id.startswith("norm.sp_"):
            continue
        hits = regex_hits(f, doc)
        if not hits:
            continue
        fixes = dict(p.split("→", 1) for p in f.fix.split(", ") if "→" in p)
        words = Counter(doc.body[h.start:h.end] for h in hits)
        detail = ", ".join(f"{w}→{fixes.get(w, f.fix)} ×{n}" for w, n in words.items())
        out.append(Finding("spelling", f"맞춤법·높임: {detail}{_first_line(doc, hits)}", f.id))
    return out


STOP_STEMS = {"하는", "하고", "하지", "했다", "합니", "있다", "있습", "있는", "없다", "없는", "것이", "것은",
              "그리", "그러", "이는", "이를", "이번", "우리", "저는", "제가", "또한", "때문", "위해", "대한",
              "통해", "위한", "관한", "대해", "통한", "따라", "따른", "그것", "이것", "같은", "다른", "모든", "많은", "되는", "된다", "됩니", "입니", "이다",
              "아니", "에서", "으로", "하여", "해서", "했습", "하는데", "그는", "그의"}


def _stems(body: str) -> Counter[str]:
    return Counter(w[:2] for w in HANGUL_WORD.findall(body) if w[:2] not in STOP_STEMS)


PREDICATE_USE = re.compile(r"하|되|시키|했|한|할|해|됐|된|될")  # "도착하면": the word is doing a verb's work, not naming a subject


def _noun_stems(body: str) -> Counter[str]:
    return Counter(w[:2] for w in HANGUL_WORD.findall(body) if w[:2] not in STOP_STEMS and not PREDICATE_USE.match(w[2:]))


def _preservation(before: str, after: str, bad: list[Finding], warn: list[Finding]) -> None:
    src_nums, out_nums = number_values(before), number_values(after)
    if extra := sorted(out_nums - src_nums, key=float):
        bad.append(Finding("number_injected", "원문에 없던 수치: " + ", ".join(extra)))
    if gone := sorted(src_nums - out_nums, key=float):
        warn.append(Finding("number_dropped", "원문 수치가 사라짐: " + ", ".join(gone)))
    kept = {(v, kind) for v, kind, _ in approx_numbers(after)}
    if lost := [(written, v) for v, kind, written in approx_numbers(before) if v in out_nums and (v, kind) not in kept]:
        cleaned, tokens = number_tokens(after)
        bare = {_fmt_number(t[2]): cleaned[int(t[0]):int(t[1])] for t in reversed(tokens)}
        bad.append(Finding("approx_lost", "수치의 근사·범위 표지가 사라짐: " + ", ".join(f"{w} → {bare[v]}" for w, v in lost)
                           + " — 확신의 세기가 바뀐다. 되돌린다"))
    for body, start, end in quotes(before):  # every quoted span: what the writer put in quotes is not reworded
        if body not in after:
            bad.append(Finding("quote_altered", f"{'직접 인용' if attributed(before, start, end) else '따옴표 안 구간'}이 바뀜: {body[:40]}"))
    for block in FENCE.findall(before):
        if block not in after:
            bad.append(Finding("code_altered", f"코드 블록이 바뀜: {block.splitlines()[0][:40]}"))
    src_ph, out_ph = placeholders(before), placeholders(after)
    if gone := sorted((src_ph - out_ph).elements()):
        bad.append(Finding("placeholder_altered", "자리표시자·태그가 사라지거나 바뀜: " + ", ".join(gone)))
    if extra := sorted((out_ph - src_ph).elements()):
        warn.append(Finding("placeholder_added", "새 자리표시자·태그: " + ", ".join(extra)))
    src_links, out_links = links(before), links(after)
    if extra := sorted(out_links - src_links):
        bad.append(Finding("link_injected", "원문에 없던 링크: " + ", ".join(extra)))
    if gone := sorted(src_links - out_links):
        warn.append(Finding("link_dropped", "원문 링크가 사라짐: " + ", ".join(gone)))
    src_code = set(INLINE_CODE.findall(FENCE.sub("", before)))
    if gone := sorted(c for c in src_code if c not in after):
        warn.append(Finding("inline_code_dropped", "인라인 코드가 사라짐: " + ", ".join(gone)))
    src_terms, out_terms = latin_terms(before), latin_terms(after)
    if gone := sorted(src_terms - out_terms):
        warn.append(Finding("term_dropped", "원문 영문 이름·용어가 사라짐: " + ", ".join(gone)))
    if extra := sorted(out_terms - src_terms):
        warn.append(Finding("term_added", "새 영문 표현: " + ", ".join(extra)))
    src_heads = [h.strip() for h in HEADING.findall(prose(before))]   # a "# comment" inside code is not a heading
    out_heads = [h.strip() for h in HEADING.findall(prose(after))]
    parts = []
    if removed := [h for h in src_heads if h not in out_heads]:
        parts.append("사라진 제목: " + ", ".join(removed))
    if added := [h for h in out_heads if h not in src_heads]:
        parts.append("새 제목: " + ", ".join(added))
    if parts:
        warn.append(Finding("heading_changed", " / ".join(parts)))
    bold_src, bold_out = (len(BOLD.findall(prose(t))) for t in (before, after))
    if bold_out < bold_src:
        warn.append(Finding("format_stripped", f"굵은 글씨 {bold_src}→{bold_out} — 필자가 준 강조다. 되돌린다"))
    # a pictograph marker replaced by a number is the same list, not a new one
    lists_src, lists_out = (len(NUMBERED.findall(prose(t))) + len(MARKER_LINE.findall(prose(t))) for t in (before, after))
    if lists_out > lists_src:
        warn.append(Finding("injected", f"fmt.decoration 번호 항목 {lists_src}→{lists_out} — 원문에 없던 번호 목록", "fmt.decoration"))


DENSITY_GUARDS = frozenset({"fmt.conn_comma"})  # guards that count only when they crowd: a comma after a connective is a norm
HAYEOT_PLAIN = re.compile(r"하였(?!습니|어요|지요|죠)")
MARKS = re.compile(r"[,，—–:：·]")  # comma, dash, colon, middle dot: the writer's punctuation
PARTICLE = "은는이가을를의에도로와과"
# What grounds a planned edit: one of EXCESS by name, a feature id, or the user's own instruction
# ("지침: 900자 한도"). Taste ("더 자연스럽다") names none of them. A plan grounds edits and records
# what was looked at; it never buys a deletion past a preservation check.
PLAN_REASON = re.compile(r"되풀이|겹말|평가|글\s?밖|얹은|옮긴|틀린|틀렸|짜임|지침|한도")
PLAN_ID = re.compile(r"(?<![A-Za-z])[a-z]+\.[a-z0-9_]+")
PLAN_MARK = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _proof_sized(src: str, out: str) -> bool:
    """True when two sentences differ only the way proofreading changes one: spacing, a wrong
    character inside a word, or a missing particle. Swapped, added and dropped words are rewriting."""
    x, y = src.split(), out.split()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, x, y, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        a, b = "".join(x[i1:i2]), "".join(y[j1:j2])
        if a == b:
            continue
        if not a or not b:
            return False
        if len(a) == len(b):
            if sum(1 for p, q in zip(a, b) if p != q) > PROOF_EDIT:
                return False
        elif not (len(b) == len(a) + 1 and any(b[k] in PARTICLE and b[:k] + b[k + 1:] == a for k in range(1, len(b)))):
            return False
    return True


def plan_lines(plan: str) -> list[tuple[str, str]]:
    """(source phrase, reason) for every plan line that reads `원문 구절 | 근거 | 어떻게`."""
    out = []
    for line in plan.splitlines():
        cells = [c.strip() for c in PLAN_MARK.sub("", line).strip().strip("|").split("|")]
        phrase = cells[0].strip("\"'“”‘’`「」")
        if len(cells) >= 2 and len(_squash(phrase)) >= 4 and not set(_squash(phrase)) <= set("-:"):
            out.append((phrase, cells[1]))
    return out


def plan_grounds(plan: str, sentences: list[str]) -> tuple[set[int], int]:
    """(source sentences a plan grounds an edit of, lines that ground nothing).

    A line grounds the sentences that contain its phrase, and only when the reason names a kind of
    excess, a feature id or a user instruction. `둠` lines record what was kept and ground nothing."""
    squashed = [_squash(s) for s in sentences]
    known = {f.id for f in registry()[0]}
    covered: set[int] = set()
    void = 0
    for phrase, reason in plan_lines(plan):
        if reason.startswith("둠"):
            continue
        reasoned = PLAN_REASON.search(reason) or any(fid in known for fid in PLAN_ID.findall(reason))
        hits = {i for i, s in enumerate(squashed) if _squash(phrase) in s} if reasoned else set()
        void += not hits
        covered |= hits
    return covered, void


def plan_looked(plan: str | None, sentences: list[str]) -> bool:
    """True when the plan shows the text was searched: its phrases are found in two different
    source sentences (one, in a one-sentence text)."""
    squashed = [_squash(s) for s in sentences]
    seen = {next((i for i, s in enumerate(squashed) if _squash(phrase) in s), None) for phrase, _ in plan_lines(plan or "")} - {None}
    return len(seen) >= min(2, len(sentences))


def _heads(s: str) -> set[str]:
    """Content of a sentence: Hangul word heads, Latin terms, numbers."""
    return {w[:2] for w in HANGUL_WORD.findall(s)} | {t.lower() for t in re.findall(r"[A-Za-z]{2,}|\d+", s)}


# 옮긴 말: the registry's calque rows (their patterns only, whatever their policy) and '존재하다' for '있다'.
CALQUE_IDS = ("syn.by_passive", "syn.about_particle", "syn.via_particle", "syn.particle_calque",
              "syn.calque_relation", "syn.have_calque", "syn.plural_redundant")
EXIST = re.compile(r"존재(?:하|합|해|했|할|한|함)")


def _calques(sentence: str) -> int:
    doc, rows = Doc.of(sentence), {f.id: f for f in registry()[0]}
    return sum(len(regex_hits(rows[fid], doc)) for fid in CALQUE_IDS if fid in rows) + len(EXIST.findall(sentence))


def _new_heads(src: str, out: str) -> set[str]:
    """Word heads the output has and the source had not ('있-' and '없-' aside)."""
    return {h for h in _heads(out) - _heads(src) if h[0] not in "있없"}


def _phrase_swap(src: str, out: str) -> bool:
    """True when a calque phrase was read as a particle or '있다' and nothing else moved: fewer calques,
    no new word, the same kind of ending, not longer."""
    return (_calques(out) < _calques(src) and not _new_heads(src, out)
            and _ending_kind(src) == _ending_kind(out) and len(_squash(out)) <= len(_squash(src)))


REPAIR_GROWTH = 4  # characters (spaces aside) a sentence mended in place may grow by


def _repair_kept(src: str, out: str, ending: bool = True) -> bool:
    """True when a sentence was mended without becoming another one: the same kind of ending, the same numbers
    and Latin tokens, still mostly the source (bigram Dice 0.5). Any length: a planned agreement fix may grow."""
    return ((not ending or _ending_kind(src) == _ending_kind(out)) and number_values(src) == number_values(out)
            and LATIN.findall(src) == LATIN.findall(out) and similarity(src, out) >= 0.5)


def _repair_sized(src: str, out: str) -> bool:
    """A mend that also grew by four characters at most (spaces aside): what passes without a plan."""
    return _repair_kept(src, out) and len(_squash(out)) - len(_squash(src)) <= REPAIR_GROWTH


# A memo's own notation, counted per line: arrows and equals, ※, doubled punctuation, tildes and marks, words
# of bare jamo, pictographs, brackets, a colon with the space before it.
MEMO_SYMBOL = re.compile(r"⇒|→|←|↔|=>|->|<-|=|※|[.,]{2,}|[~!?]+|(?<![가-힣])[ㄱ-ㅎㅏ-ㅣ]+(?![가-힣])|" + _PICTO + r"|[()\[\]]|[ \t]*[:：]")


def _memo_ending(line: str) -> str | None:
    """How a memo line closes, read past trailing marks, jamo and pictographs ("된다고 함 ㅇㅇ" closes on 함)."""
    return _ending_kind(re.sub(r"[^가-힣]+$", "", line))


def _memo_breaks(x: str, y: str) -> list[str]:
    """What an edit of a memo line changed of the writer's notation; empty when it only mended joins."""
    checks = (("들여쓰기", re.match(r"[ \t]*", x).group(0) == re.match(r"[ \t]*", y).group(0)),
              ("영문", LATIN.findall(x) == LATIN.findall(y)),
              ("기호", Counter(MEMO_SYMBOL.findall(x)) == Counter(MEMO_SYMBOL.findall(y))),
              ("끝맺음", _memo_ending(x) == _memo_ending(y)),
              ("크기", len(_squash(y)) - len(_squash(x)) <= REPAIR_GROWTH))
    return [name for name, ok in checks if not ok]


def _norm_masked(text: str) -> str:
    """The text with every word a spelling row of the registry points at blanked (offsets kept)."""
    chars = list(text)
    for f in registry()[0]:
        for m in f.rx.finditer(text) if f.layer == "norm" and f.rx else ():
            a = max(text.rfind(" ", 0, m.start()), text.rfind("\n", 0, m.start())) + 1
            b = min([k for k in (text.find(" ", m.end()), text.find("\n", m.end())) if k >= 0] or [len(text)])
            chars[a:b] = " " * (b - a)
    return "".join(chars)


def _respelled_heads(x: str, y: str) -> list[str]:
    """Words of a memo line whose first two syllables were respelled (버젼 → 버전): a term's spelling, not a join.
    Words a spelling row points at (됬다 → 됐다) are joins put right and are left out."""
    masked, out = _norm_masked(x), []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, x, y, autojunk=False).get_opcodes():
        if tag == "equal" or not re.search(r"[가-힣]", x[i1:i2] + y[j1:j2]) or i1 >= len(x) or masked[i1] == " ":
            continue
        start = i1
        while start and "가" <= x[start - 1] <= "힣":
            start -= 1
        word = re.match(r"[가-힣]*", x[start:]).group(0)
        if len(word) >= 2 and i1 - start < 2 and word not in out:
            out.append(word)
    return out


def _filled(src: str, out: str) -> bool:
    """True when a sentence only gained form: particles, endings and connectives added with no new
    content word. That is how a note is 'tidied', not how a draft is trimmed. Spacing alone is proofreading."""
    a, b = _squash(src), _squash(out)
    return len(b) > len(a) and not (_heads(out) - _heads(src))


def _title_stems(text: str) -> set[str]:
    """Word heads of headings and item keys: what the document itself marks as its subjects."""
    body = prose(text)
    titles = HEADING.findall(body) + [m.group(0) for m in STRUCTURAL_BOLD.finditer(body)]
    return {w[:2] for t in titles for w in HANGUL_WORD.findall(t)} - STOP_STEMS


def _ending_kind(sentence: str) -> str | None:
    """How a sentence closes: one of the three registers, or 명사형 for a line closed on a noun, '-음', '-함'."""
    if register := register_of(sentence):
        return register
    s = sentence.strip().rstrip(" \"'”’)]}.…")
    return "명사형" if len(s) >= 5 and "가" <= s[-1] <= "힣" else None


PAST_BEFORE = ("습니다", "습니까", "어요", "아요", "지요", "네요", "다", "요", "죠", "음", "네")


def _past(sentence: str) -> bool:
    """True when the closing predicate is past: the syllable before the ending carries ㅆ (았·었·였·했·됐), 있·겠 aside."""
    s = sentence.strip().rstrip(" \"'”’)]}.?!…")
    end = next((e for e in PAST_BEFORE if s.endswith(e) and len(s) > len(e)), "")
    ch = s[-len(end) - 1] if end else ""
    return bool(ch) and _past_mark(ch)


BRACKET_TAG = re.compile(r"\[[^\[\]\n]+\](?!\()")
MERGE_KEPT = 3 / 4  # ponytail: share of a folded sentence's word heads that must survive; tune on human edits
CONTRAST = re.compile(r"지만|반면|그러나")  # the only joins a 짜임 merge may add: 하지만, 그렇지만, -였지만, 반면에 …
# Acts only a person does to a record, each as (stem, 한다체, past stem, 합쇼체, -어 form).
_ACTS = (("적", "적는다", "적었", "적습니다", "적어"), ("쓰", "쓴다", "썼", "씁니다", "써"), ("넣", "넣는다", "넣었", "넣습니다", "넣어"),
         ("빼", "뺀다", "뺐", "뺍니다", "빼"), ("두", "둔다", "두었|뒀", "둡니다", "두어|둬"), ("바꾸", "바꾼다", "바꾸었|바꿨", "바꿉니다", "바꾸어|바꿔"),
         ("정하", "정한다", "정했|정하였", "정합니다", "정해"), ("받", "받는다", "받았", "받습니다", "받아"), ("닫", "닫는다", "닫았", "닫습니다", "닫아"),
         ("옮기", "옮긴다", "옮겼", "옮깁니다", "옮겨"), ("고치", "고친다", "고쳤", "고칩니다", "고쳐"), ("주", "준다", "주었|줬", "줍니다", "주어|줘"),
         ("돌리", "돌린다", "돌렸", "돌립니다", "돌려"), ("붙이", "붙인다", "붙였", "붙입니다", "붙여"))


# a syllable closing a verb's -어 form (미뤄, 알려, 모아): open, on ㅏ ㅐ ㅓ ㅕ ㅘ ㅙ ㅝ
A_FORM = "".join(chr(0xAC00 + (lead * 21 + vowel) * 28) for lead in range(19) for vowel in (0, 1, 4, 6, 9, 10, 14))


def _act_rx(stems: str) -> re.Pattern[str]:
    """A sentence closing on one of these acts: finite (적었다, 적어요), negated (적지 않는다) or carried by 주다·두다
    (적어 둔다). After another verb's -어 form 주다·두다 only help it (알려 준다, 미뤄 둔다), so they do not count there."""
    rows = [r for r in _ACTS if r[0] in stems.split()]
    def finite(rs: list) -> str:
        return "|".join(f"{p}|{h}|(?:{past})(?:다|습니다|어요)|(?:{link})요" for _, p, past, h, link in rs) or "(?!)"
    aux = finite([r for r in rows if r[0] in ("주", "두")])
    return re.compile(rf"(?<![가-힣])(?:(?:{'|'.join(r[4] for r in rows)})\s+(?:{aux})|(?<![{A_FORM}] )(?:{aux})"
                      rf"|(?:{finite([r for r in rows if r[0] not in ('주', '두')])})"
                      rf"|(?:{'|'.join(r[0] for r in rows)})지\s+않(?:는다|았다|습니다|았습니다|아요|았어요))[.?!…\"”’)\]]*\s*$")


AGENT_ACT = _act_rx("적 넣 두 받")  # what a record states once its state is described (적혀 있다): the 짜임 allowance
HUMAN_ACT = _act_rx(" ".join(r[0] for r in _ACTS))


def _contrast_or_bracket(host_src: str, gone: str, host_out: str) -> bool:
    """True when a merge made a contrast explicit or put the folded sentence in brackets, nothing else."""
    def gained(pattern: str) -> bool:
        return len(re.findall(pattern, host_out)) > len(re.findall(pattern, host_src)) + len(re.findall(pattern, gone))
    return gained(CONTRAST.pattern) or gained(r"\(")
MERGE_GROWN = 1 / 2  # the host must have grown by half the folded sentence: a neighbour that merely repeats it carried nothing


def _carried(gone: str, host: str) -> bool:
    """True when a source sentence lives on inside an output sentence: every number, Latin token, bracket tag and
    modality class of it, and two thirds of its word heads."""
    heads = _heads(gone)
    return (number_values(gone) <= number_values(host) and set(LATIN.findall(gone)) <= set(LATIN.findall(host))
            and set(BRACKET_TAG.findall(gone)) <= set(BRACKET_TAG.findall(host))
            and modality_classes(gone) <= modality_classes(host)
            and len(heads & _heads(host)) >= len(heads) * MERGE_KEPT)


def merged_sentences(src: "Doc", src_s: list[str], out_s: list[str], partner: dict[int, int]) -> dict[int, int]:
    """Source sentence -> the neighbour (same paragraph) whose output sentence it was folded into."""
    found = {}
    for i, s in enumerate(src_s):
        if i in partner:
            continue
        for k in (i - 1, i + 1):
            if (k in partner and src.para_index(src.sents[k][0]) == src.para_index(src.sents[i][0]) and _carried(s, out_s[partner[k]])
                    and len(_squash(out_s[partner[k]])) - len(_squash(src_s[k])) >= len(_squash(s)) * MERGE_GROWN):
                found[i] = k
                break
    return found


TAG_HEAD = re.compile(r"[ \t]*(?:\*\*)?\[[^\[\]\n]+\](?!\()")  # "[결론] …": a bracket tag opens a claim


def heading_sentences(doc: Doc) -> set[int]:
    return {k for k, (a, _) in enumerate(doc.sents) if HEADING.match(doc.body, doc.body.rfind("\n", 0, a) + 1)}


def lead_paragraphs(doc: Doc) -> list[int]:
    """Paragraphs of the lead: the first prose paragraph and the ones that follow it up to the first heading.
    A paragraph that narrates in the past, opens on a bracket tag or holds a list or table ends the lead.
    A tagged first paragraph is a claim, so it leaves no lead; without a heading the lead is the first paragraph."""
    heads, order, bounded = heading_sentences(doc), [], False
    for k, (a, _) in enumerate(doc.sents):
        if k in heads:
            if order:
                bounded = True
                break
        elif not order or order[-1] != doc.para_index(a):
            order.append(doc.para_index(a))
    lead = []
    for n, p in enumerate(order if bounded else order[:1]):
        a, b = doc.paras[p]
        text = doc.body[a:b]
        if TAG_HEAD.match(text):
            break
        content = (any(LIST_LINE.match(line) or TABLE_ROW.match(line) for line in text.split("\n"))
                   or any(_past(doc.body[x:y]) for x, y in doc.sents if a <= x < b))
        if n and content:
            break
        lead.append(p)
        if content:
            break
    return lead


# ============================================================================ sentences to look at again
# Six sentence defects the form alone points at, listed by the scan as [다시 볼 문장] for the reviser to fix or keep
# with a reason. Each reads word groups against closed lists, not a parse: it misses what the lists leave out.
# ponytail: closed word lists stand in for a morphological analyzer; swap one in if recall matters more than size.
REVIEW_SCOPES = ("located", "paragraph", "proof")
REVIEW_RULE = ("형태로 짚은 결함 후보다. 읽는 사람이 성분을 다시 맞춰 읽어야 하면 고치고, 두면 계획에 `원문 구절 | 둠 | 이유`를 적는다."
               " 조사가 빠졌거나 서술어 없이 나열한 문장은 빠진 조사나 ‘있다·이다’를 채워도 된다(사실은 보태지 않는다)")
R_AGENT, R_PARTICLE, R_TAG, R_LIST, R_PROCESS, R_QUOTES = (
    "문서·번호가 사람처럼 행동함", "조사가 빠짐", "꼬리표를 서술어로 씀", "서술어 없이 나열함", "작성 과정을 말함", "인용 부호를 섞어 씀")
RECORD_NOUNS = frozenset("문서 기록 표 목록 개요 규칙 결정 회의록 보고서 명세서 안내문 일정표 계획서 초안 지침 로드맵 공지 요약 메모 노트"
                         " 파일 양식 템플릿 체크리스트 설명서 매뉴얼 가이드 항목 목차 부록 본문".split())
ORDINAL = re.compile(r"\d+(?:차|번|호|안)")
# What may stand bare before 있다·없다·같다·다르다: bound nouns, adverbs, numerals and counters, and nouns written
# apart from those predicates as one word (상관없다). A word ending like a particle or a verb form is not bare either.
BOUND_NOUNS = frozenset("수 리 줄 것 거 게 건 걸 데 바 적 뿐 셈 턱 지 듯 터 나위 따름 때문 만큼".split())
NOT_BARE = frozenset("잘 다 더 또 좀 꼭 늘 곧 막 안 못 덜 꽤 딱 영 참 아주 매우 너무 정말 진짜 엄청 완전 조금 약간 살짝 다소 훨씬 전혀 별로"
                     " 거의 서로 함께 아직 이미 항상 언제나 따로 여기 거기 저기 어디 언제 그냥 원래 계속 다시 오래 멀리 혹시 반드시 자주 가끔"
                     " 결국 모두 전부 바로 똑 마치 아마 하나 둘 셋 넷 몇 여럿 개 명 가지 번 군데 곳 권 대 장 쪽 마리 회 종"
                     " 상관 관계 틀림 쓸데 재미 맛 멋 소용 어이 끊임 거침 빈틈 손색 다름 문제".split())
NOT_BARE_TAIL = "은는이가을를에의도로와과만서께랑나든야고어아여워해려져쳐켜겨혀게지며면니다요라자러히록듯돼써떠깨놔봐줘둬펴차"
EXIST_PRED = re.compile(r"(?:있|없)(?:다|습니다|어요|었다|었습니다|었어요|고|으며|지만|어서|어|으면|는데|으나|으니|겠다|겠습니다|네요|죠)"
                        r"|같(?:다|습니다|아요|았다|았습니다|았어요|고|으며|지만|아서|아|으면|은데|으나|네요|죠)"
                        r"|다르(?:다|고|며|지만|면|네요|죠)|다릅니다|달라(?:요|서)?|달랐(?:다|습니다|어요)|다른데")
TAG_PREDICATE = re.compile(r"(?!\[\d+\])" + BRACKET_TAG.pattern + "(?:이다|입니다|이고|이며|이었|였|이에요|예요)")  # [1] is a citation
ORDER_TALK = re.compile(r"(?:(?:결론|요점|핵심|본론|답)(?:부터|[을를은만] 먼저)|먼저 (?:결론|요점|핵심)[을를만]?)\s*(?:말|얘기|이야기|정리|적|쓰)")
WORK_LOG = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?:검사|게이트)\s*[:：]\s*(?:통과|수동)|바뀐\s?비율\s*[:：]?\s*\d", re.MULTILINE)
CORNER_QUOTE = re.compile(r"「([^」\n]+)」")
DOUBLE_QUOTE = re.compile(r"“[^”\n]+”|\"[^\"\n]*[가-힣][^\"\n]*\"")
COPULA_END = re.compile(r"(?:이다|입니다|이에요|예요)$")
_EDGE = ".,!?…\"'“”‘’()[]{}<>「」『』*_~:;"


def _words(sentence: str) -> list[str]:
    return [w.strip(_EDGE) for w in sentence.split() if w.strip(_EDGE)]


COUNTED = re.compile(r"[A-Za-z0-9.%@+-]*[0-9][A-Za-z0-9.%+-]*[가-힣]{0,2}|[A-Za-z][A-Za-z0-9.%+-]*")  # 2개, 9층, 8.8GB, BM25
COUNT_WORDS = frozenset("한 두 세 네 하나 둘 셋 넷 다섯 여섯 일곱 여덟 아홉 열 몇 여럿 개 명 가지 번 군데 곳 권 대 장 쪽 마리 회 종 벌 층 단계 건 줄 쌍".split())
LIST_TAIL = "은는이가을를에로만께고며면지게요니히다"  # in a list a noun may end like 도·서·과 (속도, 보고서, 성과)


def _bare(word: str, tails: str = NOT_BARE_TAIL) -> bool:
    """A Hangul noun standing without a particle, as far as its last syllable and the lists can tell."""
    return (bool(re.fullmatch(r"[가-힣]{1,8}", word)) and word not in BOUND_NOUNS | NOT_BARE
            and (word[-1] not in tails or word in NOUNS_ENDING_IN_YO) and not word.endswith("에서"))


def _record_agent(sentence: str) -> bool:
    """The first subject or topic near the head is a record or an identifier, and the sentence closes on a person's act."""
    stem = next((w[:-1] for w in _words(sentence)[:3] if len(w) >= 2 and w[-1] in "은는이가도"), "")
    record = (stem in RECORD_NOUNS or any(len(n) > 1 and stem.endswith(n) for n in RECORD_NOUNS)
              or bool(IDENT_TOKEN.fullmatch(stem) or ORDINAL.fullmatch(stem) or re.fullmatch(r"[A-Z]{5,}", stem)))
    return record and bool(HUMAN_ACT.search(sentence))


def _particle_dropped(sentence: str) -> bool:
    """A bare noun right before 있다·없다·같다·다르다 closing a clause ('시간 없다'), nothing between them."""
    raw = sentence.split()
    return any(re.fullmatch(r"[가-힣]+", a) and _bare(a) and EXIST_PRED.fullmatch(b.rstrip(_EDGE)) for a, b in zip(raw, raw[1:]))


def _bare_list(sentence: str) -> bool:
    """Four or more short comma parts, every word bare, closing on a noun or a noun with 이다 ('A, B, C, D다').
    A part with a particle or a verb in it makes a sentence: '사과, 배, 귤, 감을 샀다' is not this."""
    if ":" in sentence or "：" in sentence:
        return False  # a label and its values
    plain = re.sub(r"\([^()\n]*\)", "", sentence)  # a bracketed note rides on its item: '환경 3개(D-12)'
    parts = [_words(p) for p in re.split(r"(?<!\d)[,，、]|[,，、](?!\d{3})", plain.strip().rstrip(".!?…"))]  # 1,200 is one number
    if len(parts) < 4 or any(not p or len(p) > 3 for p in parts):
        return False
    *body, last = [w for p in parts for w in p]
    if not all(_bare(w, LIST_TAIL) or COUNTED.fullmatch(w) or w in COUNT_WORDS for w in body):
        return False
    stem = COPULA_END.sub("", last)
    if stem != last:
        return bool(stem)
    if last.endswith("다") and len(last) >= 3 and not _batchim(last[-2]) and last[-2] not in "하되":
        return True  # a vowel-final noun with the copula's 다 ('네트워크다'); a verb is two syllables or carries ㅆ
    return _bare(last, LIST_TAIL) or bool(COUNTED.fullmatch(last))


def _quote_spans(text: str) -> list[int]:
    """Ends of 「」 used as quotation marks in a text that also quotes with double quotes. A 「」 holding a title
    (a law, an article) neither closes on a sentence ending nor is followed by a quoting verb, so it is left out."""
    if not DOUBLE_QUOTE.search(text):
        return []
    return [m.end() - 1 for m in CORNER_QUOTE.finditer(text)
            if re.search(r"[.?!…다요까죠]$", m.group(1).strip()) or re.match(r"\s*(?:이?라고|고\s|하고|하며)", text[m.end():m.end() + 6])]


def review_sentences(doc: Doc) -> dict[int, list[str]]:
    """Sentence index -> the plain names of the defects found in it (a heading or a table row is not a sentence;
    bullet lines are left to the record and tag checks)."""
    found: dict[int, list[str]] = {}
    for m in WORK_LOG.finditer(doc.body):
        found.setdefault(doc.sent_index(m.start()), []).append(R_PROCESS)
    for pos in _quote_spans(prose(doc.raw)):  # the closing mark: an attributed quote is blanked in the body
        found.setdefault(doc.sent_index(pos), []).append(R_QUOTES)
    for k, (a, b) in enumerate(doc.sents):
        line = doc.body[doc.body.rfind("\n", 0, a) + 1: b]
        if HEADING.match(line) or TABLE_ROW.match(line):
            continue
        s, listed = doc.body[a:b], bool(LIST_LINE.match(line))
        for label, hit in ((R_AGENT, _record_agent(s)), (R_TAG, TAG_PREDICATE.search(s)), (R_PROCESS, ORDER_TALK.search(s)),
                           (R_PARTICLE, not listed and _particle_dropped(s)), (R_LIST, not listed and _bare_list(s))):
            if hit and label not in found.get(k, []):
                found.setdefault(k, []).append(label)
    return dict(sorted(found.items()))


def gate(before: str, after: str, *, mode: str = "default", genre: str = "general", keep: tuple[str, ...] = (),
         limit: int | None = None, no_spaces: bool = False, allow_register: bool = False, allow_drop: bool = False,
         voice: dict | None = None, scope: str | None = None, plan: str | None = None) -> dict[str, object]:
    features, evidence = registry()
    before, after = normalize(before), normalize(after)
    bad: list[Finding] = []
    warn: list[Finding] = []
    info: list[str] = []
    notes: list[str] = []
    if not after.strip():
        bad.append(Finding("empty_output", "결과가 비어 있습니다"))
        return _result(0.0 if not before else 1.0, after, bad, warn, info)

    _preservation(before, after, bad, warn)

    for name in keep:  # a name is kept when it is still there; how often it is said is not a fact
        if name and name in before and name not in after:
            bad.append(Finding("keep_lost", f"이름 '{name}'이 결과에 없다(원문 {before.count(name)}회)"))
        elif name and after.count(name) < before.count(name):
            notes.append(f"이름 {name} {before.count(name)}→{after.count(name)}회(남아 있어 보존으로 본다)")

    src, out = Doc.of(before), Doc.of(after)
    src_s, out_s = _text_sentences(src), _text_sentences(out)
    pairs = align(src_s, out_s)

    # modality, sentence by sentence
    partner = {i: j for i, j, _ in pairs}
    scope_id, _ = scope_of(src, genre, mode, voice=voice, forced=scope)
    # two sentences joined into one (a contrast made explicit, a number fragment put in brackets): not a drop.
    # Only where a draft is open; 교정만 keeps every sentence as it was (3.7.0).
    merged = merged_sentences(src, src_s, out_s, partner) if mode != "light" and scope_id in OPEN else {}
    aligned_src = {i for i, _, _ in pairs} | set(merged)
    if merged:
        notes.append("합친 문장 " + ", ".join(str(line_col(src.body, src.sents[i][0])[0]) for i in sorted(merged)[:8]) + "행")
        if mode != "deep" and len(merged) >= 3 and len(merged) * 5 > len(src_s):
            warn.append(Finding("sentence_merged", f"문장 {len(merged)}개를 앞뒤 문장에 합침 — 맞섬이 분명한 두 문장과 수 토막만 합친다. 그 밖은 깊게에서 한다"))

    def planned_as(word: str) -> set[int]:
        return {i for phrase, reason in plan_lines(plan or "") if word in reason for i, s in enumerate(src_s) if _squash(phrase) in _squash(s)}
    # planned as 틀린 곳 on a sentence that closes as a sentence (not a bullet line or a label): a repair, which may grow.
    # Planned as 짜임 in an open scope: a shaped sentence, either one closing as a sentence or one half of a merge that
    # made a contrast explicit or put a fragment in brackets (a cause joined in is no allowance).
    shaped = {i for i in planned_as("짜임") if register_of(src_s[i]) or i in merged or i in merged.values()} if scope_id in OPEN else set()
    fused = {x for i, k in merged.items() if (i in shaped or k in shaped) and _contrast_or_bracket(src_s[k], src_s[i], out_s[partner[k]])
             for x in (i, k)}  # a planned merge: both halves
    shaped = {i for i in shaped if i not in merged and i not in merged.values()} | fused
    # sentences the scan listed under [다시 볼 문장]: grounded, and mended by the repair rule rather than the four-character cap.
    # Filling a predicate into a bare list may turn a noun ending into a sentence ending.
    review = review_sentences(src) if scope_id in REVIEW_SCOPES and mode in ("default", "deep") else {}
    predicated = {i for i, labels in review.items() if R_LIST in labels}
    repaired = {i for i in planned_as("틀린") if register_of(src_s[i])} | shaped | set(review)
    # where a record's state may now be described: a 짜임 or listed sentence that had a record doing the writer's act
    shaped_out = {partner[i] for i in shaped | set(review) if i in partner and AGENT_ACT.search(src_s[i])}
    # volume: the stop-line is on everything newly written; the 10% question leaves out planned 짜임 sentences
    rate, written = change_rate(before, after), written_rate(before, after)
    warn_rate, stop_rate = RATE[mode]
    short = len(before.strip()) < SHORT_TEXT
    mended_shape = {i for i in shaped if i in partner and (i in fused or _repair_kept(src_s[i], out_s[partner[i]]))}
    asked = written - sum(_diff(src_s[i], out_s[partner[i]])[1] for i in mended_shape) / max(1, len(before))
    if stop_rate is not None and written >= stop_rate and not short:
        bad.append(Finding("over_revised", f"새로 쓴 글자 {written:.1%} — {mode} 모드 중단선 {stop_rate:.0%} 이상. 다듬기가 아니라 다시 쓰기다"))
    elif rate >= warn_rate or asked >= WRITTEN_WARN.get(mode, 1.0) or (stop_rate is not None and short and written >= stop_rate):
        cut = written * 2 < rate
        line = f"새로 쓴 글자 경고선 {WRITTEN_WARN[mode]:.0%}" if rate < warn_rate and asked >= WRITTEN_WARN.get(mode, 1.0) else f"경고선 {warn_rate:.0%}"
        warn.append(Finding("change_rate", f"바뀐 비율 {rate:.1%}(새로 쓴 글자 {written:.1%}) — {line} 이상. "
                            + ("덜어 낸 분량이다. 지운 말의 사실이 다른 자리에 남아 있으면 둔다" if cut else "다시 쓴 분량이 많다. 과다 수정인지 확인")))

    aligned_dst = {j for _, j, _ in pairs}
    for i, j, sim in pairs:
        if sim >= 1.0:
            continue
        lost = modality_classes(src_s[i]) - modality_classes(out_s[j])
        for k in (j - 1, j + 1):  # a marker may move only into a sentence split off from this one
            if 0 <= k < len(out_s) and k not in aligned_dst:
                lost -= modality_classes(out_s[k])
        line = line_col(src.body, src.sents[i][0])[0]
        (in_src, all_src), (in_out, all_out) = modifier_modals(src_s[i]), modifier_modals(out_s[j])
        if sim >= 0.50 and in_out < in_src and all_out < all_src:  # dropped, not moved onto the sentence's own predicate
            warn.append(Finding("modifier_dropped", f"꾸미는 절의 가능·당위 표현이 사라짐 (원문 {line}행): {src_s[i][:40]} → {out_s[j][:40]} — 뜻이 줄지 않았는지 확인"))
        if not lost:
            continue
        msg = f"{'·'.join(sorted(lost))} 표지 소실 (원문 {line}행, 짝 유사도 {sim:.2f}): {src_s[i][:40]} → {out_s[j][:40]}"
        if sim >= 0.50 and lost - {"예정"}:
            bad.append(Finding("modality_lost", msg))
        elif sim >= 0.50:
            warn.append(Finding("modality_uncertain", msg + " — 예정을 다짐이나 사실로 바꾼 것이 아닌지 확인"))
        elif sim >= 0.35:
            warn.append(Finding("modality_uncertain", msg))
    for i, s in enumerate(src_s):
        if i not in aligned_src and modality_classes(s):
            warn.append(Finding("modality_uncertain", f"서법 문장이 사라짐: {s[:40]} — 같은 말이 다른 문장에 남아 있으면 둔다"))

    # register
    src_reg, out_reg = dominant_register(before), dominant_register(after)
    if src_reg and out_reg and src_reg != out_reg and not allow_register:
        bad.append(Finding("register_shift", f"문체 높낮이 {src_reg} → {out_reg}"))
    elif not allow_register:  # the source's own choice of closing holds sentence by sentence, mixed layers included
        # screen copy speaks with one voice: bringing a line to the screen's own majority register is not a shift
        home = next(iter(dict(register_counts(before).most_common(1))), None) if genre == "ui" else None
        moves = Counter((a, b) for i, j, sim in pairs if sim < 1.0 and i not in predicated
                        and (a := _ending_kind(src_s[i])) and (b := _ending_kind(out_s[j])) and a != b and b != home)
        if moves:  # three sentences or more turned to another kind of ending is a restyled text, not a slip
            listed = ", ".join(f"{a}→{b} {n}곳" for (a, b), n in moves.most_common())
            many = moves.total() >= 3
            (bad if many else warn).append(Finding("style_shift", f"문장 끝맺음이 바뀜: {listed} — 원문이 고른 높낮이와 꼴(서술형·명사형)을 따른다"
                                                   + (". 세 곳 이상이라 되돌린다" if many else "")))
    # ponytail: fixed cut-offs (two more sentences, median down by a third); tune when measured on human edits
    len_src, len_out = ([len(x) for x in _style_sentences(d)] for d in (src, out))
    if len_src and len(len_out) >= len(len_src) + 2 and statistics.median(len_out) * 3 <= statistics.median(len_src) * 2:
        warn.append(Finding("choppy", f"문장 {len(len_src)}→{len(len_out)}개, 길이 중앙값 {statistics.median(len_src):g}→{statistics.median(len_out):g}자"
                                      " — 문장을 토막 내지 않았는지 확인"))
    hb, ha = src.body.count("하였"), out.body.count("하였")
    if ha > hb:
        pure = hb >= 1 and hb >= src.body.count("했")
        allowed = max(0, len(out_s) - len(src_s)) if pure else 0
        if ha - hb > allowed:
            warn.append(Finding("hayeot_up", f"'하였' {hb}→{ha} (격식 올림)"))
    pb, pa = len(HAYEOT_PLAIN.findall(src.body)), len(HAYEOT_PLAIN.findall(out.body))
    if pa < pb and out.body.count("했") > src.body.count("했"):
        warn.append(Finding("hayeot_down", f"평서 '-하였-' {pb}→{pa} (문어 종결을 낮춤)"))

    # registry: injection, protection, keep_one
    habits = set((voice or {}).get("habits", []))
    for f in features:
        if f.detector == "llm" or f.policy == "off" or f.id.startswith("norm.sp_"):
            continue
        tier = tier_of(evidence_for(evidence, f, genre), f.detector) if f.role == "tell" else f.role
        if tier == "rejected":
            continue
        n_before = count_feature(f, src)
        if f.role == "protect" or f.id in habits:
            n_after = count_feature(f, out)
            if f.family == "specificity" and f.detector == "regex":  # facts are a set: said once is said
                gone = sorted({src.body[h.start:h.end] for h in regex_hits(f, src)} - {out.body[h.start:h.end] for h in regex_hits(f, out)})
                if gone:
                    warn.append(Finding("protect_lost", f"{f.id} 사라진 값: {', '.join(gone[:6])} — {f.terse}", f.id))
            elif n_after < n_before:  # a hedge or a spoken ending is the writer's every time
                warn.append(Finding("protect_lost", f"{f.id} {n_before:g}→{n_after:g} — {f.terse}", f.id))
            continue
        d_after = detect(f, out, genre)
        if f.id == "syn.observer_voice":  # a planned repair may say what a record holds
            d_after.value -= sum(h.sent in shaped_out for h in d_after.hits)
        if d_after.value > n_before and (f.role != "tell" and f.id not in DENSITY_GUARDS or d_after.fired):  # a density must fire
            warn.append(Finding("injected", f"{f.id} {n_before:g}→{d_after.value:g}{_first_line(out, d_after.hits)} — {f.terse}", f.id))
        if f.policy == "keep_one":
            atoms = dict(parse_fire(fire_for(f, genre) or "n>=1"))
            if n_before >= atoms.get("n", 2) and d_after.value == 0:
                warn.append(Finding("keep_one_wiped", f"{f.id} {n_before:g}→0 — 제 몫을 하는 하나는 남긴다", f.id))

    warn += _spelling(out, features)

    # grounding: what changed, and whether the scope, a located candidate or a planned reason covers it
    exact = {i for i, j, _ in pairs if src_s[i] == out_s[j]}
    changed, commas, small, fills, swaps = [], [], set(), [], set()
    for i in range(len(src_s)):
        if i in exact:
            continue
        j = partner.get(i)
        if j is not None:
            if _filled(src_s[i], out_s[j]):
                fills.append(i)
            a, b = _squash(src_s[i]), _squash(out_s[j])
            if a == b:
                continue  # spacing only
            if MARKS.sub("", a) == MARKS.sub("", b):
                commas.append(i)
            elif _proof_sized(src_s[i], out_s[j]):
                small.add(i)
            elif _phrase_swap(src_s[i], out_s[j]):
                swaps.add(i)
        changed.append(i)
    # planned as 틀린 곳 on a sentence that closes as a sentence (not a bullet line or a label): a repair, which may
    # grow past the four-character cap and is not a fill (a punctuation-only edit is still reported)
    fills = [i for i in fills if i not in repaired]

    def rows(indices: list[int]) -> str:
        return ", ".join(str(line_col(src.body, src.sents[i][0])[0]) for i in indices[:8])

    def tidy(text: str) -> str:
        return re.sub(r"[ \t]+(?=\n|$)", "", text).strip()

    def mended(i: int) -> bool:  # a repair that stayed the same sentence (a listed bare list may gain its predicate)
        return i in partner and _repair_kept(src_s[i], out_s[partner[i]], ending=i not in predicated)

    planned_phrases = [_squash(phrase) for phrase, _ in plan_lines(plan or "")]
    idle = [i for i in review if i in partner and _squash(src_s[i]) == _squash(out_s[partner[i]])
            and not any(p in _squash(src_s[i]) for p in planned_phrases)]
    if idle:
        warn.append(Finding("flag_unplanned", "[다시 볼 문장]에 오른 문장을 그대로 두고 계획에도 적지 않음("
                            + ", ".join(f"{i + 1}번 {line_col(src.body, src.sents[i][0])[0]}행" for i in idle[:8])
                            + ") — 고치거나, 두면 계획에 `원문 구절 | 둠 | 이유`를 적는다"))
    if commas:
        warn.append(Finding("comma_only_edit", f"문장부호만 바뀐 문장 {len(commas)}개(원문 {rows(commas)}행) — 원문의 문장부호는 그대로 둔다"))
    # whole sentences dropped from a draft: only the edges' words about the work (not done work) go unasked,
    # and the lead's further announcement paragraphs are asked about
    if scope_id in OPEN and not (limit is not None and char_counts(before)[1 if no_spaces else 0] > limit):
        heads = heading_sentences(src)
        paras = [src.para_index(a) for a, _ in src.sents]
        prose_paras = [paras[k] for k in range(len(paras)) if k not in heads]
        lead = lead_paragraphs(src)
        edges = set(lead[:1]) | set(prose_paras[-1:])
        # ponytail: tool traces ("물론입니다! …") go only on request too; drop `if allow_drop else set()` to let them go by default
        tool = {h.sent for f in features if f.layer == "tool" for h in detect(f, src, genre).hits} if allow_drop else set()
        for i, s in enumerate(src_s):
            if i in aligned_src or i in heads or i in tool or any(similarity(s, o) >= 0.8 for o in out_s):
                continue
            edge, line = paras[i] in edges, line_col(src.body, src.sents[i][0])[0]
            if not allow_drop:  # no sentence or paragraph leaves the text unless the user asked for cuts
                if mode == "deep":
                    warn.append(Finding("sentence_dropped", f"문장을 지움(원문 {line}행): {s[:40]} — 한 일·결과·받은 지시가 들어 있었으면 되살린다"))
                else:
                    bad.append(Finding("sentence_dropped", f"문장을 통째로 지움(원문 {line}행): {s[:40]} — 되살린다. 지울 만하면 답변 끝에 적는다."
                                                           " 사용자가 지워 달라고 했으면 --allow-drop"))
                continue
            if edge and not _past(s):
                continue  # an announcement, running commentary, a hope or a pledge
            if not edge and paras[i] in lead:
                warn.append(Finding("sentence_dropped", f"글머리의 이어지는 문단을 지움(원문 {line}행): {s[:40]} — 예고·중계가 아니라 찾은 사실·이유·범위가 들어 있으면 되살린다"))
            elif edge or mode == "deep":
                warn.append(Finding("sentence_dropped", f"{'가장자리의' if edge else '본문'} 문장을 지움(원문 {line}행): {s[:40]} — 한 일·결과·받은 지시가 들어 있었으면 되살린다"))
            else:
                bad.append(Finding("sentence_dropped", f"본문 문장을 통째로 지움(원문 {line}행): {s[:40]} — 되살린다. 겹쳐 보이면 답변 끝에 적는다. 문장을 빼는 일은 깊게에서 한다"))
    added = len(out_s) - len(src_s)
    if mode in UNGROUNDED_LIMIT or scope_id in ("suggest", "typo", "proof"):  # a closed scope holds in every mode
        scanned = scan(before, genre=genre, mode=mode, voice=voice, scope=scope)
        dets = {f.id: detect(f, src, genre) for f in features}
        located = {h.sent for c in scanned["candidates"] if c["act"] for h in dets[c["id"]].hits}
        if scope_id == "suggest":
            if tidy(before) != tidy(after):
                touched = [i for i in range(len(src_s)) if i not in exact]
                bad.append(Finding("scope_exceeded", f"제안만 범위인데 원문이 바뀜(원문 {rows(touched) or '?'}행) — 원문으로 되돌리고 고칠 곳은 끝에 제안으로 적는다"))
        elif scope_id == "typo":  # a memo: the joins between words may be mended, the writer's notation is locked line by line
            old_lines, new_lines = ([(n, l.rstrip()) for n, l in enumerate(t.split("\n"), 1) if l.strip()] for t in (before, after))
            if len(old_lines) != len(new_lines):
                bad.append(Finding("scope_exceeded", f"메모 교정 범위인데 줄 수가 달라짐({len(old_lines)}→{len(new_lines)}줄) — 줄을 더하거나 빼거나 합치지 않는다. 원문으로 되돌린다"))
            else:
                broken: dict[str, list[int]] = {}
                fixed, respelled = [], []
                for (n, x), (_, y) in zip(old_lines, new_lines):
                    if x != y:
                        fixed.append(n)
                        for kind in _memo_breaks(x, y):
                            broken.setdefault(kind, []).append(n)
                        respelled += [f"{w}({n}행)" for w in _respelled_heads(x, y)]
                if broken:
                    listed = ", ".join(f"{kind} {', '.join(map(str, rows_[:6]))}행" for kind, rows_ in broken.items())
                    bad.append(Finding("scope_exceeded", f"메모 교정 범위인데 필자의 표기를 바꿈: {listed} — 그 줄을 원문으로 되돌린다."
                                                         " 영문 표기·기호·줄 끝맺음은 고치지 않고, 틀려 보이면 끝에 '원문 → 제안'으로 적는다"))
                if respelled:
                    warn.append(Finding("memo_respelled", "낱말 머리의 철자를 바꿈: " + ", ".join(respelled[:6])
                                        + " — 용어·외래어의 표기면 되돌리고 끝에 제안으로 적는다"))
                if fixed:
                    notes.append("고친 줄: " + ", ".join(map(str, fixed[:12])) + "행")
            src_heads = Counter(w[:2] for w in HANGUL_WORD.findall(_norm_masked(prose(before))))
            out_heads = Counter(w[:2] for w in HANGUL_WORD.findall(prose(after)))
            if gone := [h for h, k in src_heads.items() if k >= 2 and not out_heads[h]]:
                warn.append(Finding("memo_respelled", "원문에 두 번 이상 나온 꼴이 모두 사라짐: " + ", ".join(gone[:6])
                                    + " — 같은 꼴을 되풀이했으면 필자의 표기다. 되돌리고 끝에 제안으로 적는다"))
        elif scope_id == "proof":
            fixed_in_place = {i for i in changed if i in partner and (_repair_sized(src_s[i], out_s[partner[i]]) or (i in repaired and mended(i)))}
            loose = [i for i in changed if i not in located and i not in small and i not in swaps and i not in fixed_in_place]
            parts = []
            if loose:
                parts.append(f"낱말·구조를 바꾼 문장 {len(loose)}개(원문 {rows(loose)}행)")
            if added > 0:
                parts.append(f"문장 수 {len(src_s)}→{len(out_s)}")
            if parts:
                bad.append(Finding("scope_exceeded", "교정만 범위: " + ", ".join(parts) + " — 원문으로 되돌린다. 고칠 만한 곳은 끝에 알린다"))
        elif scope_id == "located" and mode in UNGROUNDED_LIMIT:
            planned, void = plan_grounds(plan, src_s) if plan else (set(), 0)
            if limit is not None and char_counts(before)[1 if no_spaces else 0] > limit:
                # the user's length limit grounds every cut: sentences dropped or made shorter
                planned |= {i for i in changed if i not in partner or len(out_s[partner[i]]) < len(src_s[i])}
            if mode == "default" and tidy(before) == tidy(after) and not plan_looked(plan, src_s):
                warn.append(Finding("no_judgment", "짚은 곳만 범위인데 바뀐 곳도 찾아본 기록도 없다 — 넘침이 없었다면 네 점검에서 가장 걸렸던 두 구절을 서로 다른 문장에서 골라"
                                                   " 계획에 `원문 구절 | 둠 | 그 말을 받치는 것`으로 적고 다시 돌린다. 억지로 고치라는 뜻이 아니다"))
            near = {k for s in located for k in (s - 1, s, s + 1)} | set(review)
            # a planned 옮긴 말 that brought in a new word is not that kind of edit
            moved = {i for phrase, reason in plan_lines(plan or "") if "옮긴" in reason
                     for i, s in enumerate(src_s) if _squash(phrase) in _squash(s) and i in partner and _new_heads(s, out_s[partner[i]])}
            # a plan grounds a mend, never a rewrite: grown past the repair size or a changed kind of ending
            grown = {i for i in changed if i in partner and (len(_squash(out_s[partner[i]])) - len(_squash(src_s[i])) > REPAIR_GROWTH
                                                             or _ending_kind(src_s[i]) != _ending_kind(out_s[partner[i]]))
                     and not (i in repaired and mended(i))}
            grown -= fused
            planned |= fused
            loose = [i for i in changed if i in moved or i in grown or (i not in near and i not in planned and i not in small and i not in swaps)]
            if len(changed) >= 2 and len(loose) / len(changed) > UNGROUNDED_LIMIT[mode]:
                tail = f" 계획 {void}줄은 원문 구절이나 종류가 없어 세지 않았다." if void else ""
                warn.append(Finding("ungrounded_edit", f"후보도 계획도 없는 문장 {len(loose)}/{len(changed)}개를 고침(원문 {rows(loose)}행) — 계획에 `원문 구절 | 종류 | 어떻게`를 적어 넘기거나 되돌린다.{tail}"))
            if added > 0:
                warn.append(Finding("sentence_added", f"문장 수 {len(src_s)}→{len(out_s)} — 문장을 쪼개거나 덧붙이는 일은 깊게에서만 한다"))
            touched = len(src_s) - len(exact)  # every sentence that differs at all, spacing included
            if len(fills) >= 2 or (fills and len(fills) / touched > 0.20):
                # a draft is trimmed; filling in particles, endings and spaces is what gets done to a writer's note
                memo = [k for k in informal_trace(src) if k != "마침표 없는 줄"]
                (bad if memo else warn).append(Finding("filled", f"꼴만 채운 문장 {len(fills)}/{touched}개(원문 {rows(fills)}행) — 조사·끝맺음·접속어·띄어쓰기를 채워 넣지 않는다. "
                                                                 + ("필자의 메모 표지(" + ", ".join(memo) + ")가 있는 글이다. 원문으로 되돌린다" if memo else "틀린 곳을 바로잡은 것이 아니면 되돌린다")))
        # target table (info only)
        for c in scanned["candidates"] if mode in UNGROUNDED_LIMIT else ():
            f = next(x for x in features if x.id == c["id"])
            a = count_feature(f, out)
            ok = a <= 1 if f.policy == "keep_one" else a < c["count"]
            info.append(f"{c['id']} {c['count']:g}→{a:g} {'해소' if ok else '그대로'}")

    # content added / anchors dropped
    sb, sa = _stems(src.body), _stems(out.body)
    if len(sb) >= 12:
        new = [w for w in sa if w not in sb]
        if len(new) / len(sb) >= 0.30:
            warn.append(Finding("content_added", f"원문에 없던 낱말 머리 {len(new)}/{len(sb)}: {', '.join(new[:10])}"))
    # anchors: the words the document's own headings and item keys name (numbers, Latin terms and
    # --keep names have their own checks). Repeated filler is not an anchor.
    tb, ta = _noun_stems(plain_prose(src.body)), _stems(plain_prose(out.body))
    dropped = sorted(w for w in _title_stems(before) if tb[w] >= 2 and not ta[w])
    if dropped:
        warn.append(Finding("anchor_dropped", "제목·항목 키의 낱말이 본문에서 사라짐: " + ", ".join(dropped[:10])))

    if voice:
        _voice_drift(after, voice, warn)

    bad += length_findings(after, limit, no_spaces)
    return _result(rate, after, bad, warn, info, SCOPE_LABEL[scope_id], notes)


def gate_draft(text: str, *, facts: str | None = None, limit: int | None = None, no_spaces: bool = False) -> dict[str, object]:
    """Self-check for a new draft. With a fact ledger, numbers, quotes and Latin terms must come from it."""
    features, _ = registry()
    text = normalize(text)
    if not text.strip():
        return _result(None, text, [Finding("empty_output", "결과가 비어 있습니다")], [], [])
    bad: list[Finding] = []
    warn: list[Finding] = []
    doc = Doc.of(text)
    if facts is not None:
        facts = normalize(facts)
        if extra := sorted(number_values(text) - number_values(facts), key=float):
            bad.append(Finding("number_injected", "자료에 없는 수치: " + ", ".join(extra)))
        for body, start, end in quotes(text):
            if attributed(text, start, end) and body not in facts:
                bad.append(Finding("quote_invented", f"자료에 없는 인용: {body[:40]}"))
        if extra := sorted(latin_terms(text) - latin_terms(facts)):
            warn.append(Finding("term_added", "자료에 없는 영문: " + ", ".join(extra)))
    for f in features:
        if f.role in ("guard", "norm") and not f.id.startswith("norm.sp_") and f.detector != "llm":
            d = detect(f, doc)
            if d.value and (f.id not in DENSITY_GUARDS or d.fired):
                warn.append(Finding("injected", f"{f.id} 초안에 {d.value:g}회{_first_line(doc, d.hits)} — {f.terse}", f.id))
    warn += _spelling(doc, features)
    regs = register_counts(text)
    if len(regs) >= 2 and sum(regs.values()) >= 4:
        (top, top_n), (sec, sec_n) = regs.most_common(2)
        if sec_n >= 2 or sec_n / sum(regs.values()) >= 0.25:
            warn.append(Finding("register_shift", f"문체 높낮이 혼용: {top} {top_n}문장, {sec} {sec_n}문장"))
    return _result(None, text, bad + length_findings(text, limit, no_spaces), warn, [])


def length_findings(text: str, limit: int | None, no_spaces: bool) -> list[Finding]:
    if limit is None:
        return []
    with_ws, without_ws = char_counts(text)
    size, label = (without_ws, "공백 제외") if no_spaces else (with_ws, "공백 포함")
    if size > limit:
        return [Finding("length_over", f"{label} {size}자 — 한도 {limit}자를 {size - limit}자 넘음")]
    return []


def _voice_drift(after: str, voice: dict, warn: list[Finding]) -> None:
    reg = dominant_register(after)
    if voice.get("dominant_register") and reg and reg != voice["dominant_register"]:
        warn.append(Finding("voice_drift", f"지배 높낮이 {reg} — 필자는 {voice['dominant_register']}"))
    lengths = [len(s) for s in _style_sentences(Doc.of(after))]
    q = voice.get("sentence_length", {})
    if lengths and q.get("p10") is not None:
        med = statistics.median(lengths)
        if not q["p10"] <= med <= q["p90"]:
            warn.append(Finding("voice_drift", f"문장 길이 중앙값 {med:g}자 — 필자 범위 {q['p10']:g}~{q['p90']:g}자"))


def _result(rate: float | None, text: str, bad: list[Finding], warn: list[Finding], info: list[str],
            scope: str | None = None, notes: list[str] | None = None) -> dict[str, object]:
    with_ws, without_ws = char_counts(text)
    return {
        "code": 2 if bad else 1 if warn else 0,
        "scope": scope,
        "change_rate": None if rate is None else round(rate, 4),
        "chars": {"with_spaces": with_ws, "without_spaces": without_ws},
        "violations": [asdict(f) for f in bad],
        "warnings": [asdict(f) for f in warn],
        "target": info,
        "notes": notes or [],
    }


VERDICT = {0: "통과", 1: "확인 필요", 2: "채택 금지"}


def render_gate(result: dict[str, object]) -> str:
    chars = result["chars"]
    lines = [f"판정: {VERDICT[result['code']]} ({result['code']})"]
    if result.get("scope"):
        lines.append(f"범위: {result['scope']}")
    if result["change_rate"] is not None:
        lines.append(f"바뀐 비율: {result['change_rate']:.1%}")
    lines.append(f"글자 수: 공백 포함 {chars['with_spaces']} / 공백 제외 {chars['without_spaces']}")
    tagged = [("위반", f) for f in result["violations"]] + [("확인", f) for f in result["warnings"]]
    for axis, name in enumerate(AXES):  # facts first, then form, then over-editing
        group = [f"[{kind}] {f['code']}: {f['detail']}" for kind, f in tagged if AXIS.get(f["code"], 2) == axis]
        if group:
            lines += [f"■ {name}", *group]
    if result["target"]:
        lines.append("[표적] " + " · ".join(result["target"]))
    if result["notes"]:
        lines.append("[알림] " + " · ".join(result["notes"]))
    return "\n".join(lines)


# ============================================================================ voice

FIRST_PERSON = re.compile(r"(?<![가-힣])(?:나는|내가|저는|제가|나의|저의|우리는|우리가)(?![가-힣])")


def voice_profile(samples: list[str]) -> dict[str, object]:
    features, _ = registry()
    docs = [Doc.of(s) for s in samples if s.strip()]
    if not docs:
        raise ValueError("표본이 비어 있습니다")
    lengths = sorted(len(s) for d in docs for s in _style_sentences(d))
    regs: Counter[str] = Counter()
    endings: Counter[str] = Counter()
    openers: Counter[str] = Counter()
    nonspace = sum(d.nonspace for d in docs)
    for d in docs:
        regs += register_counts(d.raw)
        for a, b in d.sents:
            s = d.body[a:b].strip()
            if sig := ending_signature(s):
                endings[sig] += 1
            if first := re.match(r"[가-힣]+", s):
                openers[first.group(0)] += 1

    def q(p: float) -> float:
        return float(lengths[min(len(lengths) - 1, int(p * (len(lengths) - 1)))]) if lengths else 0.0

    densities, habits = {}, []
    for f in features:
        if f.role in ("tell", "guard") and f.policy != "off" and f.detector != "llm":
            total = sum(count_feature(f, d) for d in docs)
            densities[f.id] = round(total * 1000 / nonspace, 2)
            fired = sum(1 for d in docs if detect(f, d).fired)
            if fired * 2 >= len(docs) and total:
                habits.append(f.id)
    dominant = regs.most_common(1)[0][0] if regs else None
    return {
        "samples": len(docs), "chars": nonspace,
        "register": dict(regs.most_common()), "dominant_register": dominant,
        "sentence_length": {"p10": q(0.10), "median": q(0.5), "p90": q(0.90)},
        "endings_top": endings.most_common(5),
        "first_person_per1k": round(sum(len(FIRST_PERSON.findall(d.body)) for d in docs) * 1000 / nonspace, 2),
        "openers_top": openers.most_common(8),
        "densities": {k: v for k, v in densities.items() if v},
        "habits": habits,
    }


# ============================================================================ CLI

def _read_input(path_arg: str) -> str:
    if path_arg == "-":
        return sys.stdin.read()
    return Path(path_arg).read_text(encoding="utf-8")


def _gate_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="check_revision.py gate", description="원문과 고친 글을 대조한다. 원문 없이 주면 초안만 점검한다.")
    p.add_argument("--before", help="원문 파일 또는 '-' (없으면 초안 점검)")
    p.add_argument("--after", required=True, help="고친 글/초안 파일 또는 '-'")
    p.add_argument("--mode", choices=MODES, default="default")
    p.add_argument("--deep", action="store_true", help="--mode deep과 같다")
    p.add_argument("--genre", choices=GENRES, default="general")
    p.add_argument("--scope", choices=SCOPES, help="사용자가 범위를 직접 정했을 때만: suggest 제안만, typo 메모 교정, proof 교정만, located 짚은 곳만, paragraph 문단 다듬기")
    p.add_argument("--plan", help="계획 파일. 한 줄에 '원문 구절 | 종류 | 어떻게'(종류는 넘침 이름, 후보 id, '지침: …'). 찾은 곳이 없으면 두 구절을 '원문 구절 | 둠 | 받치는 것'으로")
    p.add_argument("--keep", default="", help="쉼표로 구분한 한글 고유명사(등장 횟수가 줄면 위반)")
    p.add_argument("--facts", help="새 초안의 사실 원장 파일")
    p.add_argument("--limit", type=int, help="글자 수 한도 (기본은 공백 포함)")
    p.add_argument("--no-spaces", action="store_true", help="--limit을 공백 제외 글자 수로 센다")
    p.add_argument("--allow-register", action="store_true", help="사용자가 높낮이 변경을 요청했을 때")
    p.add_argument("--allow-drop", action="store_true", help="사용자가 예고·중계·군말 문장을 지워 달라고 했을 때")
    p.add_argument("--voice", help="voice 하위 명령이 만든 프로필 JSON")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    cmd = args_in.pop(0) if args_in and args_in[0] in ("scan", "gate", "voice", "codes") else "gate"
    try:
        registry()
    except (OSError, RegistryError, re.error) as error:
        print(f"입력 오류: 규칙 파일을 읽을 수 없습니다 — {error}", file=sys.stderr)
        return 3

    if cmd == "codes":
        print(render_codes())
        return 0

    if cmd == "voice":
        p = argparse.ArgumentParser(prog="check_revision.py voice", description="필자 표본의 계량 프로필을 JSON으로 낸다.")
        p.add_argument("samples", nargs="+")
        a = p.parse_args(args_in)
        try:
            profile = voice_profile([_read_input(s) for s in a.samples])
        except (OSError, UnicodeDecodeError, ValueError) as error:
            print(f"입력 오류: {error}", file=sys.stderr)
            return 3
        print(json.dumps(profile, ensure_ascii=False, indent=2))
        return 0

    if cmd == "scan":
        p = argparse.ArgumentParser(prog="check_revision.py scan", description="고칠 후보와 보존 원장을 낸다.")
        p.add_argument("input", help="파일 또는 '-'")
        p.add_argument("--genre", choices=GENRES, default="general")
        p.add_argument("--mode", choices=MODES, default="default")
        p.add_argument("--scope", choices=SCOPES, help="사용자가 범위를 직접 정했을 때만")
        p.add_argument("--allow-drop", action="store_true", help="사용자가 예고·중계·군말 문장을 지워 달라고 했을 때")
        p.add_argument("--voice")
        p.add_argument("--json", action="store_true")
        a = p.parse_args(args_in)
        try:
            text, voice = _read_input(a.input), load_voice(a.voice)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            print(f"입력 오류: {error}", file=sys.stderr)
            return 3
        result = scan(text, genre=a.genre, mode=a.mode, voice=voice, scope=a.scope, allow_drop=a.allow_drop)
        print(json.dumps(result, ensure_ascii=False, indent=2) if a.json else render_scan(result))
        return 0

    a = _gate_parser().parse_args(args_in)
    if a.before == "-" and a.after == "-":
        print("입력 오류: --before와 --after에 동시에 '-'를 쓸 수 없습니다.", file=sys.stderr)
        return 3
    try:
        after = _read_input(a.after)
        before = _read_input(a.before) if a.before else None
        facts = _read_input(a.facts) if a.facts else None
        plan = _read_input(a.plan) if a.plan else None
        voice = load_voice(a.voice)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        print(f"입력 오류: {error}", file=sys.stderr)
        return 3
    mode = "deep" if a.deep else a.mode
    if before is None:
        result = gate_draft(after, facts=facts, limit=a.limit, no_spaces=a.no_spaces)
    else:
        keep = tuple(k.strip() for k in a.keep.split(",") if k.strip())
        result = gate(before, after, mode=mode, genre=a.genre, keep=keep, limit=a.limit, no_spaces=a.no_spaces,
                      allow_register=a.allow_register, allow_drop=a.allow_drop, voice=voice, scope=a.scope, plan=plan)
    print(json.dumps(result, ensure_ascii=False, indent=2) if a.json else render_gate(result))
    return int(result["code"])


if __name__ == "__main__":
    raise SystemExit(main())
