"""Génération des séries d'exercices d'un support narré (mode « Podcast +
exercices » / « Lecture + exercices » de l'appli), en deux temps :

1. PLAN (kind "narration_exercises") : une section par partie du cours, UN
   BLOC PAR SÉRIE. Le bloc porte le déclencheur (at_seconds, anchor) et, dans
   "content", la notion travaillée et l'esquisse numérotée de ses exercices.
   Le plan s'itère avec la machinerie commune (/course_material/modify_plan_CELERY,
   verrous "validated").
2. GÉNÉRATION depuis le plan : un appel LLM PAR BLOC (en parallèle), qui rend
   la série au format d'échange importé par l'appli
   (COURSES/docs/narration-exercises-json.md).

Ou, au cas par cas, comme les plans détaillés de quiz :

2'. PLAN DÉTAILLÉ d'une série (kind "narration_exercise_series") depuis son
    bloc du plan : un bloc = UN exercice (exercise_type, template, fichiers,
    esquisse détaillée, consignes de rendu), itérable comme les autres plans ;
3'. GÉNÉRATION des exercices des blocs ciblés de ce plan détaillé : un appel
    LLM par exercice (en parallèle).

Chaque sortie est validée avec les mêmes règles que l'analyseur de l'appli ;
en cas d'erreur, le LLM reçoit la liste des erreurs et régénère. Après le
dernier essai, les éléments encore invalides sont retirés (avertissements).
"""

import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from langchain_core.prompts import ChatPromptTemplate

from app.chains.assessment_plan_generator import _gather_limited, _normalize_plan
from app.chains.course_plan_generator import _find_block, _invoke_json, assign_plan_ids
from app.models.dto.exercises.narration_exercises_dtos import (
    EXERCISE_TYPES,
    NarrationExerciseItemsRequestDto,
    NarrationExerciseSeriesPlanRequestDto,
    NarrationExercisesFromPlanRequestDto,
    NarrationExercisesRequestDto,
)

PLAN_KIND = "narration_exercises"
SERIES_PLAN_KIND = "narration_exercise_series"


RULES = ("sequence_in", "set_equals", "text_in", "self")
AUDIO_EXTENSIONS = ("mp3", "wav", "m4a", "aac", "ogg", "opus")

MAX_ATTEMPTS = 3
_NARRATION_MAX_CHARS = 40000
_COURSE_TEXT_MAX_CHARS = 20000
_PEDAGOGICAL_MAX_CHARS = 15000
_MAX_ERRORS_SHOWN = 40

_MEDIA_REF = re.compile(r"//media:([^\"'\s)<>]+)")
_ATTR_REF = re.compile(r"""\b(?:src|href|poster)\s*=\s*["']([^"']+)["']""", re.I)


# ── Contexte de validation ────────────────────────────────────────────────────


class _Context:
    def __init__(self, request: NarrationExercisesRequestDto):
        self.types: Set[str] = {
            t for t in (request.exercise_types or EXERCISE_TYPES) if t in EXERCISE_TYPES
        } or set(EXERCISE_TYPES)
        self.templates: Dict[str, Any] = {t.key: t for t in request.templates}
        if not self.templates:
            self.types.discard("template")
        self.files: Set[str] = {_basename(f.name).lower() for f in request.files}
        self.audio_files: Set[str] = {
            name for name in self.files if name.rsplit(".", 1)[-1] in AUDIO_EXTENSIONS
        }
        anchors = {_strip_hash(a) for a in request.anchors if a}
        for segment in request.segments:
            target = (segment.target or "").strip()
            # Une cible de segment est un sélecteur ; seul un "#id" simple est
            # une ancre utilisable.
            if re.fullmatch(r"#[A-Za-z][\w\-:.]*", target):
                anchors.add(target[1:])
        self.anchors: Set[str] = {a for a in anchors if a}
        self.audio_end: Optional[float] = (
            max(s.end_seconds for s in request.segments) if request.segments else None
        )
        self.triggers = request.triggers


def _basename(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _strip_hash(anchor: str) -> str:
    anchor = anchor.strip()
    return anchor[1:] if anchor.startswith("#") else anchor


# ── Validation ────────────────────────────────────────────────────────────────


def _html_errors(html: str, ctx: _Context) -> List[str]:
    errors = []
    if not html.lstrip().lower().startswith("<!doctype html>"):
        errors.append("le HTML doit être un document complet commençant par <!doctype html>")
    if re.search(r"\d\s*(?:d|s|l)?vh\b", html):
        errors.append("pas d'unité vh dans le HTML (la vue prend la hauteur du contenu)")
    referenced = set(_MEDIA_REF.findall(html))
    for value in _ATTR_REF.findall(html):
        lowered = value.strip().lower()
        if lowered.startswith(("http:", "https:", "data:", "#", "javascript:", "mailto:", "//media:", "about:")):
            continue
        referenced.add(value.strip())
    for name in sorted(referenced):
        if _basename(name).lower() not in ctx.files:
            errors.append(f"fichier inconnu « {name} » (seuls les fichiers fournis sont utilisables)")
    return errors


def _content_errors(content: Any, ctx: _Context, required: bool = True) -> List[str]:
    if content is None:
        return ["contenu requis"] if required else []
    if isinstance(content, str):
        return [] if content.strip() or not required else ["contenu vide"]
    if not isinstance(content, dict):
        return ["contenu : une chaîne, {type: text, content} ou {type: html, html}"]
    kind = content.get("type")
    if kind == "text":
        text = content.get("content")
        if not isinstance(text, str) or not text.strip():
            return ["contenu texte vide"]
        return []
    if kind == "html":
        html = content.get("html")
        if not isinstance(html, str) or not html.strip():
            return ["contenu html vide"]
        return _html_errors(html, ctx)
    return [f"type de contenu inconnu « {kind} » (text ou html)"]


def _quiz_errors(exercise: Dict[str, Any], ctx: _Context) -> List[str]:
    errors = [f"question : {e}" for e in _content_errors(exercise.get("question"), ctx)]
    answers = exercise.get("answers")
    if not isinstance(answers, list) or len(answers) < 2:
        return errors + ["au moins 2 réponses"]
    correct = 0
    for index, answer in enumerate(answers):
        if not isinstance(answer, dict):
            errors.append(f"answers[{index}] : objet attendu")
            continue
        errors += [f"answers[{index}].content : {e}" for e in _content_errors(answer.get("content"), ctx)]
        errors += [
            f"answers[{index}].explanation : {e}"
            for e in _content_errors(answer.get("explanation"), ctx, required=False)
        ]
        if answer.get("correct") is True:
            correct += 1
        elif "correct" in answer and not isinstance(answer.get("correct"), bool):
            errors.append(f"answers[{index}].correct : booléen attendu")
    if exercise.get("type") == "quiz_single" and correct != 1:
        errors.append(f"quiz_single : exactement une bonne réponse (trouvé {correct})")
    if exercise.get("type") == "quiz_multiple" and correct < 1:
        errors.append("quiz_multiple : au moins une bonne réponse")
    return errors


def _template_errors(exercise: Dict[str, Any], ctx: _Context) -> List[str]:
    key = exercise.get("template")
    info = ctx.templates.get(key) if isinstance(key, str) else None
    if info is None:
        return [f"template inconnu « {key} » (disponibles : {', '.join(sorted(ctx.templates)) or 'aucun'})"]
    errors: List[str] = []
    params = exercise.get("params")
    if params is not None and not isinstance(params, dict):
        errors.append("params : objet attendu")
        params = None
    evaluation = exercise.get("evaluation")
    rule = info.default_rule
    solutions: Any = None
    if evaluation is not None:
        if not isinstance(evaluation, dict):
            return errors + ["evaluation : objet {rule, solutions} attendu"]
        rule = evaluation.get("rule") or rule
        solutions = evaluation.get("solutions")
    if rule not in RULES:
        errors.append(f"evaluation.rule inconnue « {rule} » ({', '.join(RULES)})")
    elif rule != "self":
        if not isinstance(solutions, list) or not solutions:
            errors.append(f"evaluation.solutions requis pour la règle {rule}")
        elif rule in ("sequence_in", "set_equals"):
            if not all(isinstance(s, list) and s for s in solutions):
                errors.append("evaluation.solutions : liste de listes non vides")
            else:
                brick_ids = _item_ids(params)
                if brick_ids is not None:
                    for s in solutions:
                        unknown = [str(i) for i in s if i not in brick_ids]
                        if unknown:
                            errors.append(f"solution avec des id absents de params : {', '.join(unknown)}")
        elif rule == "text_in" and not all(isinstance(s, str) and s.strip() for s in solutions):
            errors.append("evaluation.solutions : liste de textes")
    if isinstance(params, dict):
        bricks = params.get("bricks")
        if isinstance(bricks, list):
            ids = [b.get("id") for b in bricks if isinstance(b, dict)]
            if len(ids) != len(bricks) or not all(isinstance(i, str) and i for i in ids):
                errors.append("params.bricks : chaque brique a un id texte")
            elif len(set(ids)) != len(ids):
                errors.append("params.bricks : id en double")
    files = exercise.get("files")
    if files is not None:
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            errors.append("files : liste de noms de fichiers")
        else:
            for name in files:
                if _basename(name).lower() not in ctx.files:
                    errors.append(f"files : fichier inconnu « {name} »")
    errors += [f"explanation : {e}" for e in _content_errors(exercise.get("explanation"), ctx, required=False)]
    return errors


def _item_ids(params: Optional[Dict[str, Any]]) -> Optional[Set[Any]]:
    """Ids des éléments à ordonner (params.bricks), si le template en a."""
    if not isinstance(params, dict) or not isinstance(params.get("bricks"), list):
        return None
    return {b.get("id") for b in params["bricks"] if isinstance(b, dict)}


def _pronunciation_errors(exercise: Dict[str, Any], ctx: _Context) -> List[str]:
    errors: List[str] = []
    target = exercise.get("target")
    prompt = exercise.get("prompt")
    if target is None and prompt is None:
        errors.append("target et/ou prompt requis")
    if target is not None:
        if isinstance(target, str):
            if not target.strip():
                errors.append("target vide")
        elif isinstance(target, dict):
            if not isinstance(target.get("text"), str) or not target["text"].strip():
                errors.append("target.text requis")
        else:
            errors.append("target : texte ou {text, pinyin}")
    errors += [f"prompt : {e}" for e in _content_errors(prompt, ctx, required=False)]
    audio = exercise.get("referenceAudio")
    if audio is not None:
        if not isinstance(audio, str) or _basename(audio).lower() not in ctx.audio_files:
            errors.append(f"referenceAudio « {audio} » : doit être un des fichiers audio fournis")
    errors += [f"explanation : {e}" for e in _content_errors(exercise.get("explanation"), ctx, required=False)]
    return errors


def exercise_errors(exercise: Any, ctx: _Context) -> List[str]:
    if not isinstance(exercise, dict):
        return ["exercice : objet attendu"]
    kind = exercise.get("type")
    if kind not in ctx.types:
        return [f"type « {kind} » non autorisé ({', '.join(sorted(ctx.types))})"]
    if kind in ("quiz_single", "quiz_multiple"):
        return _quiz_errors(exercise, ctx)
    if kind == "template":
        return _template_errors(exercise, ctx)
    return _pronunciation_errors(exercise, ctx)


def _at_seconds_errors(at: Any, ctx: _Context) -> List[str]:
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return ["at_seconds : nombre attendu"]
    if ctx.audio_end is None:
        return ["at_seconds interdit : le support n'a pas de narration"]
    if at < 0 or at > ctx.audio_end:
        return [f"at_seconds {at} hors de l'audio (0 → {ctx.audio_end})"]
    return []


def _anchor_errors(anchor: Any, ctx: _Context) -> List[str]:
    if not isinstance(anchor, str) or _strip_hash(anchor) not in ctx.anchors:
        return [f"ancre « {anchor} » inconnue (utiliser un des ids fournis)"]
    return []


def series_trigger_errors(series: Dict[str, Any], ctx: _Context) -> List[str]:
    errors: List[str] = []
    at = series.get("at_seconds")
    anchor = series.get("anchor")
    if at is not None:
        errors += _at_seconds_errors(at, ctx)
    if anchor is not None:
        errors += _anchor_errors(anchor, ctx)
    if at is None and anchor is None:
        errors.append("déclencheur requis : at_seconds et/ou anchor")
    if ctx.triggers == "timecode" and at is None:
        errors.append("at_seconds requis")
    if ctx.triggers == "anchor" and anchor is None:
        errors.append("anchor requis")
    return errors


def _series_label(index: int, series: Any) -> str:
    sid = series.get("id") if isinstance(series, dict) else None
    return f"series[{index}]" + (f" ({sid})" if sid else "")


def validate_exercises_json(data: Any, ctx: _Context) -> List[str]:
    """Toutes les erreurs, préfixées de leur chemin. Liste vide = valide."""
    if not isinstance(data, dict):
        return ["la réponse doit être un objet JSON {title, series}"]
    errors: List[str] = []
    if "templates" in data:
        errors.append("templates : interdit, n'utiliser que les templates fournis")
    series_list = data.get("series")
    if not isinstance(series_list, list) or not series_list:
        return errors + ["series : liste non vide requise"]
    for index, series in enumerate(series_list):
        label = _series_label(index, series)
        if not isinstance(series, dict):
            errors.append(f"{label} : objet attendu")
            continue
        errors += [f"{label} : {e}" for e in series_trigger_errors(series, ctx)]
        exercises = series.get("exercises")
        if not isinstance(exercises, list) or not exercises:
            errors.append(f"{label} : exercises vide")
            continue
        for ex_index, exercise in enumerate(exercises):
            ex_id = exercise.get("id") if isinstance(exercise, dict) else None
            ex_label = f"{label}.exercises[{ex_index}]" + (f" ({ex_id})" if ex_id else "")
            errors += [f"{ex_label} : {e}" for e in exercise_errors(exercise, ctx)]
    return errors


# ── Normalisation / élagage ──────────────────────────────────────────────────


def normalize_exercises_json(data: Dict[str, Any], ctx: _Context) -> Dict[str, Any]:
    """Ids uniques, ancres sans '#', timecodes arrondis, séries triées."""
    series_list = [s for s in data.get("series", []) if isinstance(s, dict)]
    seen_series: Set[str] = set()
    for index, series in enumerate(series_list, start=1):
        sid = series.get("id") if isinstance(series.get("id"), str) else ""
        if not sid or sid in seen_series:
            sid = f"serie-{index}"
        seen_series.add(sid)
        series["id"] = sid
        if isinstance(series.get("anchor"), str):
            series["anchor"] = _strip_hash(series["anchor"])
        at = series.get("at_seconds")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            series["at_seconds"] = round(float(at), 1)
        seen_ex: Set[str] = set()
        for ex_index, exercise in enumerate(series.get("exercises") or [], start=1):
            if not isinstance(exercise, dict):
                continue
            eid = exercise.get("id") if isinstance(exercise.get("id"), str) else ""
            if not eid or eid in seen_ex:
                eid = f"{sid}-ex-{ex_index}"
            seen_ex.add(eid)
            exercise["id"] = eid
            if exercise.get("type") == "pronunciation" and isinstance(exercise.get("referenceAudio"), str):
                exercise["referenceAudio"] = _basename(exercise["referenceAudio"])
    series_list.sort(
        key=lambda s: s["at_seconds"] if isinstance(s.get("at_seconds"), float) else float("inf")
    )
    data["series"] = series_list
    data.pop("templates", None)
    return data


def prune_invalid(data: Any, ctx: _Context) -> Tuple[Dict[str, Any], List[str]]:
    """Retire exercices et séries invalides ; rend (json, avertissements)."""
    warnings: List[str] = []
    if not isinstance(data, dict):
        return {"series": []}, ["réponse inexploitable"]
    kept_series = []
    for index, series in enumerate(data.get("series") or []):
        label = _series_label(index, series)
        if not isinstance(series, dict):
            warnings.append(f"{label} retirée : objet attendu")
            continue
        trigger = series_trigger_errors(series, ctx)
        if trigger:
            warnings.append(f"{label} retirée : {'; '.join(trigger)}")
            continue
        kept = []
        for ex_index, exercise in enumerate(series.get("exercises") or []):
            errors = exercise_errors(exercise, ctx)
            if errors:
                warnings.append(f"{label}.exercises[{ex_index}] retiré : {'; '.join(errors)}")
            else:
                kept.append(exercise)
        if not kept:
            warnings.append(f"{label} retirée : plus aucun exercice valide")
            continue
        series["exercises"] = kept
        kept_series.append(series)
    data["series"] = kept_series
    data.pop("templates", None)
    return data, warnings



# ── Prompts ───────────────────────────────────────────────────────────────────


_CONTEXT_RULES = """Fonctionnement côté apprenant :
- En mode audio, quand la lecture atteint le at_seconds d'une série, l'audio se met en pause et les exercices de la série s'enchaînent, au centre de l'écran, puis l'audio reprend.
- En mode lecture, la série se déclenche quand l'élément HTML d'id « anchor » remonte au-dessus de 45 % de l'écran.
- Après chaque réponse, la correction et l'explication s'affichent, puis on passe à l'exercice suivant (pas de nouvel essai)."""


_TYPES_SUMMARY = """TYPES D'EXERCICES
- quiz_single : QCM à UNE bonne réponse (3-4 réponses plausibles).
- quiz_multiple : QCM à au moins une bonne réponse (idéalement 2 ou plus).
- template : exercice interactif dans une page HTML existante (uniquement les templates fournis), ex. remettre des briques dans l'ordre.
- pronunciation : l'apprenant écoute le modèle, s'enregistre, puis s'auto-évalue. Seulement pour une langue étrangère et une phrase effectivement travaillée dans le cours."""


_PLAN_SYSTEM_PROMPT = """Tu es un concepteur pédagogique. Tu construis le PLAN des séries d'exercices courtes qui interrompent un cours narré (audio + support HTML) pour vérifier et ancrer ce que l'apprenant vient d'entendre.

""" + _CONTEXT_RULES + """

""" + _TYPES_SUMMARY + """

Réponds UNIQUEMENT par un objet JSON, sans texte autour, de la forme :
{
  "kind": "narration_exercises",
  "sections": [
    {
      "title": "<partie du cours>",
      "blocks": [
        {
          "pedagogical_format": "<intitulé court de la série>",
          "at_seconds": 42.5,
          "anchor": "ch2",
          "content": "Notion : <ce que la série vérifie>\n1. quiz_single — <angle testé, bonne réponse, idée des distracteurs>\n2. template sentence_bricks — <phrase à construire>\n3. pronunciation — <phrase à prononcer, fichier audio modèle s'il existe>"
        }
      ]
    }
  ]
}

RÈGLES DU PLAN
- CHAQUE BLOC = UNE SÉRIE. Les sections regroupent les séries par partie du cours, dans l'ordre du cours.
- Une série vient APRÈS la notion qu'elle travaille : at_seconds = fin (end_seconds) du segment qui termine cette notion, jamais au milieu d'une phrase, et dans l'étendue de l'audio.
- anchor = id (sans #) d'un élément situé APRÈS la notion travaillée, pris UNIQUEMENT dans la liste des ancres fournie (de préférence la cible du segment suivant).
- Les exercices ne portent que sur ce qui a déjà été entendu ou lu au moment du déclenchement.
- Répartis les séries sur tout le cours ; 2 à 4 exercices par série sauf consigne contraire ; varie les types.
- "content" est une ESQUISSE : une ligne par exercice, numérotée, commençant par son type (et la clé du template pour un template). Le contenu final sera généré plus tard depuis ce plan.
- N'utilise que les types autorisés, les templates, fichiers et ancres fournis ; n'invente aucun nom.
- N'ajoute NI "id" NI "validated" : le serveur les gère.
- Écris dans la langue d'enseignement du cours (celle de la narration)."""


_EXERCISE_FORMATS = """TYPES D'EXERCICES

1. quiz_single (exactement UNE bonne réponse) et quiz_multiple (au moins une, idéalement 2 ou plus ; l'appli annonce « plusieurs réponses possibles ») :
{"id": "ex-1", "type": "quiz_single", "question": <contenu>, "answers": [{"content": <contenu>, "correct": true}, {"content": <contenu>, "correct": false, "explanation": <contenu>}], "explanation": <contenu>}
- 3 ou 4 réponses plausibles, dans l'ordre où elles seront affichées (pas de mélange par l'appli : varie la position de la bonne réponse).
- explanation d'une réponse fausse : pourquoi elle est fausse (affichée si cochée). explanation générale : toujours affichée.

2. template (exercice interactif dans une page HTML existante, la page construit la réponse) :
{"id": "ex-2", "type": "template", "template": "<clé fournie>", "params": {...}, "evaluation": {"rule": "sequence_in", "solutions": [["id1", "id2"]]}, "explanation": <contenu>}
- N'utilise QUE les clés de template fournies, avec des params de la forme de l'exemple fourni.
- Règles : sequence_in (réponse = liste ordonnée égale à une des solutions ; donne tous les ordres acceptables), set_equals (mêmes éléments, ordre libre), text_in (texte égal à une des solutions), self (la page juge).
- Pour un jeu d'ordonnancement, ajoute 1 ou 2 éléments pièges absents des solutions.
- Ne crée jamais de template (pas de champ "templates").

3. pronunciation (l'apprenant écoute le modèle, s'enregistre, puis s'auto-évalue) :
{"id": "ex-3", "type": "pronunciation", "target": {"text": "<phrase>", "pinyin": "<romanisation si pertinent>"}, "prompt": <contenu d'aide facultatif : découpage, pièges>, "referenceAudio": "<fichier audio fourni, facultatif>", "explanation": <contenu>}
- referenceAudio : uniquement un fichier audio de la liste fournie qui correspond EXACTEMENT à la phrase ; sinon omets le champ.

CONTENUS (<contenu>)
- Une chaîne de texte simple (préféré pour les énoncés et réponses courts), ou
- {"type": "html", "html": "<!doctype html>..."} quand la mise en forme apporte quelque chose (caractères + pinyin, tableau, image du cours).
- Un HTML est TOUJOURS un document complet : il commence par <!doctype html>, puis <html>, <head> avec <meta charset="utf-8"> et <meta name="viewport" content="width=device-width, initial-scale=1">, styles dans le <head>, contenu dans le <body>. Chaque bloc est autonome (répète les styles).
- Fond clair, texte foncé, pas d'unité vh ni de hauteur plein écran, pas de script, pas de ressource externe.
- Images et sons : uniquement les fichiers fournis, appelés par //media:<nom> (ex. <img src="//media:baozi.png">). N'invente aucun nom de fichier.

LANGUE
- Écris les consignes, questions et explications dans la langue d'enseignement du cours (celle de la narration), et le contenu étudié dans sa langue."""


_SERIES_SYSTEM_PROMPT = """Tu es un concepteur pédagogique. Tu rédiges UNE série d'exercices courte qui interrompt un cours narré (audio + support HTML), à partir de son esquisse dans le plan validé.

""" + _CONTEXT_RULES + """

Réponds UNIQUEMENT par un objet JSON, sans texte autour, de la forme :
{
  "title": "<titre court de la série>",
  "exercises": [ <exercice>, ... ]
}

RÈGLES DE LA SÉRIE
- Suis l'esquisse du bloc : mêmes exercices, dans le même ordre, avec les mêmes types. Respecte ses consignes ("generation_instructions" s'il y en a).
- Les exercices ne portent que sur ce qui a déjà été entendu ou lu au moment du déclenchement de la série.

""" + _EXERCISE_FORMATS



_CONTEXT_PROMPT = """{course_block}
{request_block}
{templates_block}
{files_block}
{anchors_block}
{narration_block}
{course_text_block}
{pedagogical_block}
{additional_block}"""

_PLAN_HUMAN_PROMPT = _CONTEXT_PROMPT + """
Génère le JSON du plan des séries d'exercices."""

_SERIES_HUMAN_PROMPT = _CONTEXT_PROMPT + """
BLOC DU PLAN À RÉDIGER (série déclenchée à {trigger}) :
{block_json}

Génère le JSON de cette série."""


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[… tronqué]"


def _format_segments(request: NarrationExercisesRequestDto) -> str:
    if not request.segments:
        return "NARRATION : aucune (pas d'audio) — n'utilise PAS at_seconds, uniquement anchor.\n"
    lines = []
    for segment in request.segments:
        target = f" {segment.target}" if segment.target else ""
        title = f" « {segment.title} »" if segment.title else ""
        lines.append(
            f"[{segment.start_seconds:.1f} → {segment.end_seconds:.1f}]{target}{title}\n{segment.narration_text.strip()}"
        )
    end = max(s.end_seconds for s in request.segments)
    body = _truncate("\n\n".join(lines), _NARRATION_MAX_CHARS)
    return f"NARRATION (segments horodatés, durée totale {end:.1f} s ; [début → fin] cible titre) :\n{body}\n"


def _request_block(request: NarrationExercisesRequestDto, ctx: _Context) -> str:
    lines = ["DEMANDE :"]
    lines.append(f"- Types autorisés : {', '.join(sorted(ctx.types))}")
    if request.series_count:
        lines.append(f"- Nombre de séries : {request.series_count}")
    if request.exercises_per_series:
        lines.append(f"- Exercices par série : {request.exercises_per_series}")
    triggers = {
        "timecode": "at_seconds obligatoire pour chaque série (anchor facultatif)",
        "anchor": "anchor obligatoire pour chaque série (at_seconds facultatif)",
        "both": "chaque série a at_seconds ET anchor quand c'est possible (au moins l'un des deux)",
    }[request.triggers]
    if ctx.audio_end is None and request.triggers != "anchor":
        triggers = "anchor obligatoire (pas d'audio)"
    lines.append(f"- Déclencheurs : {triggers}")
    return "\n".join(lines) + "\n"


def _templates_block(request: NarrationExercisesRequestDto, ctx: _Context) -> str:
    if "template" not in ctx.types:
        return "TEMPLATES : aucun — n'utilise pas le type template.\n"
    parts = ["TEMPLATES DISPONIBLES :"]
    for info in request.templates:
        part = [f"- {info.key}" + (f" — {info.title}" if info.title else "")]
        if info.description:
            part.append(f"  Description : {info.description.strip()}")
        if info.default_rule:
            part.append(f"  Règle par défaut : {info.default_rule}")
        if info.params_example is not None:
            part.append("  Exemple de params : " + json.dumps(info.params_example, ensure_ascii=False))
        if info.evaluation_example is not None:
            part.append("  Exemple d'evaluation : " + json.dumps(info.evaluation_example, ensure_ascii=False))
        parts.append("\n".join(part))
    return "\n".join(parts) + "\n"


def _files_block(request: NarrationExercisesRequestDto) -> str:
    if not request.files:
        return "FICHIERS : aucun — n'utilise aucune image ni aucun son, ni referenceAudio.\n"
    lines = ["FICHIERS DU COURS (les seuls utilisables) :"]
    for f in request.files:
        lines.append(f"- {_basename(f.name)}" + (f" ({f.kind})" if f.kind else ""))
    return "\n".join(lines) + "\n"


def _anchors_block(ctx: _Context) -> str:
    if not ctx.anchors:
        return "ANCRES : aucune — n'utilise pas anchor.\n"
    return "ANCRES DISPONIBLES (ids sans #) : " + ", ".join(sorted(ctx.anchors)) + "\n"


def build_prompt_inputs(request: NarrationExercisesRequestDto, ctx: _Context) -> Dict[str, str]:
    course = []
    if request.course_title:
        course.append(f"COURS : {request.course_title}")
    if request.material_title:
        course.append(f"SUPPORT : {request.material_title}")
    pedagogical = ""
    if request.pedagogical_json:
        pedagogical = "JSON PÉDAGOGIQUE DU SUPPORT :\n" + _truncate(
            json.dumps(request.pedagogical_json, ensure_ascii=False), _PEDAGOGICAL_MAX_CHARS
        ) + "\n"
    course_text = ""
    if request.course_text and request.course_text.strip():
        course_text = "TEXTE DU SUPPORT :\n" + _truncate(
            request.course_text.strip(), _COURSE_TEXT_MAX_CHARS
        ) + "\n"
    additional = ""
    if request.additional_instructions and request.additional_instructions.strip():
        additional = "INSTRUCTIONS SUPPLÉMENTAIRES :\n" + request.additional_instructions.strip() + "\n"
    return {
        "course_block": "\n".join(course) + ("\n" if course else ""),
        "request_block": _request_block(request, ctx),
        "templates_block": _templates_block(request, ctx),
        "files_block": _files_block(request),
        "anchors_block": _anchors_block(ctx),
        "narration_block": _format_segments(request),
        "course_text_block": course_text,
        "pedagogical_block": pedagogical,
        "additional_block": additional,
    }


def _prompt(human: str, feedback: Optional[str]) -> ChatPromptTemplate:
    messages = [("system", "{system}"), ("human", human)]
    if feedback is not None:
        messages.append(("human", "{feedback}"))
    return ChatPromptTemplate.from_messages(messages)


def _feedback(errors: List[str], what: str) -> str:
    shown = errors[:_MAX_ERRORS_SHOWN]
    more = len(errors) - len(shown)
    return (
        "ATTENTION — ta précédente réponse était invalide :\n"
        + "\n".join(f"- {e}" for e in shown)
        + (f"\n- … et {more} autre(s)" if more > 0 else "")
        + f"\nCorrige ces problèmes et renvoie {what} COMPLET."
    )


async def _invoke_with_retries(
    human: str,
    inputs: Dict[str, str],
    llm: Any,
    check,
    what: str,
    max_attempts: int,
) -> Tuple[Any, List[str], List[Dict[str, Any]]]:
    """Invoque le LLM ; [check] normalise la réponse et rend (donnée, erreurs).
    Redemande avec la liste des erreurs tant qu'il en reste (max_attempts)."""
    attempts: List[Dict[str, Any]] = []
    data: Any = None
    errors: List[str] = []
    feedback: Optional[str] = None
    for _ in range(max(1, max_attempts)):
        step_inputs = dict(inputs)
        if feedback is not None:
            step_inputs["feedback"] = feedback
        try:
            raw = await _invoke_json(_prompt(human, feedback), llm, step_inputs)
        except Exception as error:  # JSON illisible : on redemande
            data, errors = None, [f"réponse non JSON : {error}"]
        else:
            data, errors = check(raw)
        attempts.append({"errors": errors})
        if not errors:
            break
        feedback = _feedback(errors, what)
    return data, errors, attempts


# ── Étape 1 : plan ────────────────────────────────────────────────────────────


def _normalize_trigger(holder: Dict[str, Any]) -> None:
    if isinstance(holder.get("anchor"), str):
        holder["anchor"] = _strip_hash(holder["anchor"]) or None
        if holder["anchor"] is None:
            holder.pop("anchor")
    at = holder.get("at_seconds")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        holder["at_seconds"] = round(float(at), 1)


def _plan_blocks(plan: Dict[str, Any]):
    for section in plan.get("sections", []):
        if not isinstance(section, dict):
            continue
        for block in section.get("blocks") or []:
            if isinstance(block, dict):
                yield section, block


def validate_exercise_plan(plan: Any, ctx: _Context) -> List[str]:
    if not isinstance(plan, dict) or not isinstance(plan.get("sections"), list):
        return ["la réponse doit être un objet {kind, sections}"]
    errors: List[str] = []
    count = 0
    for s_index, section in enumerate(plan["sections"]):
        if not isinstance(section, dict) or not isinstance(section.get("blocks"), list):
            errors.append(f"sections[{s_index}] : objet {{title, blocks}} attendu")
            continue
        for b_index, block in enumerate(section["blocks"]):
            label = f"sections[{s_index}].blocks[{b_index}]"
            if not isinstance(block, dict):
                errors.append(f"{label} : objet attendu")
                continue
            count += 1
            if not str(block.get("content") or "").strip():
                errors.append(f"{label} : content (esquisse des exercices) requis")
            errors += [f"{label} : {e}" for e in series_trigger_errors(block, ctx)]
    if count == 0:
        errors.append("le plan doit contenir au moins une série (un bloc)")
    return errors


def _check_plan(ctx: _Context):
    def check(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
        plan = _normalize_plan(raw)
        plan["kind"] = PLAN_KIND
        for _, block in _plan_blocks(plan):
            block.pop("id", None)
            block.pop("validated", None)
            _normalize_trigger(block)
        return plan, validate_exercise_plan(plan, ctx)
    return check


def prune_exercise_plan(plan: Dict[str, Any], ctx: _Context) -> Tuple[Dict[str, Any], List[str]]:
    """Retire les déclencheurs invalides, puis les blocs restés sans
    déclencheur ou sans esquisse, puis les sections vides."""
    warnings: List[str] = []
    sections = []
    for section in plan.get("sections", []):
        if not isinstance(section, dict):
            continue
        kept = []
        for block in section.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            label = block.get("pedagogical_format") or "série"
            for field, check in (("at_seconds", _at_seconds_errors), ("anchor", _anchor_errors)):
                if block.get(field) is not None and check(block[field], ctx):
                    warnings.append(f"« {label} » : {field} {block[field]!r} retiré (invalide)")
                    block.pop(field)
            errors = series_trigger_errors(block, ctx)
            if errors or not str(block.get("content") or "").strip():
                warnings.append(f"« {label} » retirée : {'; '.join(errors) or 'esquisse vide'}")
                continue
            kept.append(block)
        if kept:
            section["blocks"] = kept
            sections.append(section)
    plan["sections"] = sections
    return plan, warnings


async def generate_exercise_plan(
    request: NarrationExercisesRequestDto,
    llm: Any,
    max_attempts: int = MAX_ATTEMPTS,
) -> Tuple[Dict[str, Any], List[str], Dict[str, Any]]:
    """
    Rend (plan avec IDs, avertissements, debug_info).

    Raises:
        ValueError: aucune série exploitable dans le plan.
    """
    ctx = _Context(request)
    inputs = {"system": _PLAN_SYSTEM_PROMPT, **build_prompt_inputs(request, ctx)}
    plan, errors, attempts = await _invoke_with_retries(
        _PLAN_HUMAN_PROMPT, inputs, llm, _check_plan(ctx), "le JSON du plan", max_attempts
    )
    warnings: List[str] = []
    if errors:
        plan, warnings = prune_exercise_plan(plan or {"sections": []}, ctx)
    if not any(True for _ in _plan_blocks(plan)):
        raise ValueError("Aucune série exploitable dans le plan : " + "; ".join(errors[:10]))
    plan["kind"] = PLAN_KIND
    plan = assign_plan_ids(plan)
    debug_info = {
        "plan_prompt": _prompt(_PLAN_HUMAN_PROMPT, None).format(**inputs),
        "attempts": attempts,
        "warnings": warnings,
    }
    return plan, warnings, debug_info


# ── Étape 2 : séries depuis le plan ───────────────────────────────────────────


def _trigger_label(block: Dict[str, Any]) -> str:
    parts = []
    if isinstance(block.get("at_seconds"), (int, float)):
        parts.append(f"{block['at_seconds']} s")
    if isinstance(block.get("anchor"), str):
        parts.append(f"l'ancre #{_strip_hash(block['anchor'])}")
    return " / ".join(parts) or "?"


def _check_series(block_id: str, block: Dict[str, Any], ctx: _Context):
    def check(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
        if not isinstance(raw, dict):
            return {}, ["la réponse doit être un objet {title, exercises}"]
        series = {
            "id": block_id,
            "title": raw.get("title") if isinstance(raw.get("title"), str) and raw["title"].strip()
            else block.get("pedagogical_format") or "",
            "exercises": raw.get("exercises") if isinstance(raw.get("exercises"), list) else [],
        }
        # Le déclencheur vient du plan, jamais du LLM.
        for field in ("at_seconds", "anchor"):
            if block.get(field) is not None:
                series[field] = block[field]
        data = normalize_exercises_json({"series": [series]}, ctx)
        if "templates" in raw:
            # normalize retire le champ ; on le signale pour que le LLM cesse.
            return data, ["templates : interdit, n'utiliser que les templates fournis"]
        return data, validate_exercises_json(data, ctx)
    return check


async def _generate_one_series(
    block_id: str,
    block: Dict[str, Any],
    section_title: str,
    inputs: Dict[str, str],
    ctx: _Context,
    llm: Any,
    max_attempts: int,
) -> Dict[str, Any]:
    """Rend {"plan_block", "series" | None, "warnings", "attempts"}."""
    block = dict(block)
    _normalize_trigger(block)
    trigger_errors = series_trigger_errors(block, ctx)
    if trigger_errors:
        return {"plan_block": block_id, "series": None, "attempts": [],
                "warnings": [f"{block_id} : {e}" for e in trigger_errors]}
    shown = {k: v for k, v in block.items() if k not in ("id", "validated")}
    step_inputs = dict(inputs)
    step_inputs["block_json"] = json.dumps(
        {"section": section_title, **shown}, ensure_ascii=False, indent=2
    )
    step_inputs["trigger"] = _trigger_label(block)
    data, errors, attempts = await _invoke_with_retries(
        _SERIES_HUMAN_PROMPT, step_inputs, llm, _check_series(block_id, block, ctx),
        "le JSON de la série", max_attempts,
    )
    warnings: List[str] = []
    if errors:
        data, warnings = prune_invalid(data or {"series": []}, ctx)
        warnings = [f"{block_id} : {w}" for w in warnings]
    series = (data or {}).get("series") or []
    return {"plan_block": block_id, "series": series[0] if series else None,
            "warnings": warnings, "attempts": attempts}


async def generate_series_from_plan(
    request: NarrationExercisesFromPlanRequestDto,
    llm: Any,
    max_attempts: int = MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """
    Génère la série de chaque bloc ciblé (un appel LLM par bloc, en parallèle).

    Rend {"series": [série + "plan_block"], "warnings", "failed_blocks",
    "debug_info"}. Un bloc introuvable ou sans série valide est listé dans
    failed_blocks ; les autres séries sont rendues quand même.
    """
    ctx = _Context(request)
    inputs = {"system": _SERIES_SYSTEM_PROMPT, **build_prompt_inputs(request, ctx)}
    plan = request.plan_json or {}
    targets = list(dict.fromkeys(request.target_block_ids))
    jobs = []
    failed: List[str] = []
    for block_id in targets:
        section, index = _find_block(plan, block_id)
        if section is None:
            failed.append(block_id)
            continue
        jobs.append(_generate_one_series(
            block_id, section["blocks"][index], section.get("title", ""),
            inputs, ctx, llm, max_attempts,
        ))
    results = await _gather_limited(jobs)
    series_list: List[Dict[str, Any]] = []
    warnings: List[str] = [f"{b} : bloc introuvable dans le plan" for b in failed]
    attempts: Dict[str, Any] = {}
    for result in results:
        warnings += result["warnings"]
        attempts[result["plan_block"]] = result["attempts"]
        if result["series"] is None:
            failed.append(result["plan_block"])
        else:
            series_list.append({**result["series"], "plan_block": result["plan_block"]})
    if not series_list and targets:
        raise ValueError("Aucune série valide générée : " + "; ".join(warnings[:10]))
    return {
        "series": series_list,
        "warnings": warnings,
        "failed_blocks": failed,
        "debug_info": {
            "series_prompt": _prompt(_SERIES_HUMAN_PROMPT, None).format(
                **inputs, block_json="<bloc>", trigger="<déclencheur>"
            ),
            "attempts": attempts,
        },
    }


# ── Plan détaillé d'une série ─────────────────────────────────────────────────


_SERIES_PLAN_SYSTEM_PROMPT = """Tu es un concepteur pédagogique. Tu construis le PLAN DÉTAILLÉ d'UNE série d'exercices courte qui interrompt un cours narré (audio + support HTML), à partir de son bloc dans le plan général.

""" + _CONTEXT_RULES + """

""" + _TYPES_SUMMARY + """

Réponds UNIQUEMENT par un objet JSON, sans texte autour, de la forme :
{
  "title": "<titre court de la série>",
  "sections": [
    {
      "title": "Exercices",
      "blocks": [
        {
          "pedagogical_format": "<type lisible, ex. QCM à réponse unique>",
          "exercise_type": "quiz_single",
          "content": "Énoncé : …\nBonne réponse : …\nDistracteurs : … (et pourquoi ils sont faux)\nExplication : …",
          "generation_instructions": "<rendu : texte simple ou HTML, image à afficher, mise en forme des caractères…>"
        },
        {
          "pedagogical_format": "Phrase à reconstruire",
          "exercise_type": "template",
          "template": "<clé fournie>",
          "content": "Consigne : …\nÉléments : … (+ pièges)\nOrdre(s) accepté(s) : …",
          "course_files": ["<fichier fourni>"]
        }
      ]
    }
  ]
}

RÈGLES DU PLAN DÉTAILLÉ
- CHAQUE BLOC = UN EXERCICE, dans l'ordre où la série les présentera. Suis l'esquisse du bloc du plan général (mêmes exercices, mêmes types) sauf consigne contraire.
- "exercise_type" : un des types autorisés. "template" : uniquement une clé de template fournie (pour exercise_type "template").
- "content" fixe le FOND : énoncé, bonne(s) réponse(s), distracteurs plausibles, explication ; pour un template, les données (éléments, ordres acceptés…) ; pour une prononciation, la phrase, sa romanisation et les pièges.
- "generation_instructions" (facultatif) fixe le RENDU : texte simple ou HTML, image du cours à afficher, mise en forme.
- "course_files" (facultatif) : fichiers du cours que l'exercice utilise (images, audio modèle d'une prononciation), pris UNIQUEMENT dans la liste fournie.
- Les exercices ne portent que sur ce qui a déjà été entendu ou lu au moment du déclenchement de la série.
- N'ajoute NI "id" NI "validated" : le serveur les gère. N'ajoute ni at_seconds ni anchor : le déclencheur vient du plan général.
- Écris dans la langue d'enseignement du cours (celle de la narration)."""


_SERIES_PLAN_HUMAN_PROMPT = _CONTEXT_PROMPT + """
BLOC DU PLAN GÉNÉRAL (série déclenchée à {trigger}) :
{block_json}

Génère le JSON du plan détaillé de cette série."""


_ITEM_SYSTEM_PROMPT = """Tu es un concepteur pédagogique. Tu rédiges UN exercice d'une série courte qui interrompt un cours narré (audio + support HTML), à partir de son bloc dans le plan détaillé validé de la série.

""" + _CONTEXT_RULES + """

Réponds UNIQUEMENT par l'objet JSON de l'exercice, sans texte autour.

RÈGLES DE L'EXERCICE
- Respecte le bloc : son type ("exercise_type"), son template, son fond ("content") et son rendu ("generation_instructions").
- N'utilise que les fichiers du cours (de préférence ceux de "course_files" du bloc).
- L'exercice ne porte que sur ce qui a déjà été entendu ou lu au moment du déclenchement de la série.

""" + _EXERCISE_FORMATS


_ITEM_HUMAN_PROMPT = _CONTEXT_PROMPT + """
SÉRIE : « {series_title} », déclenchée à {trigger}.

BLOC DU PLAN DÉTAILLÉ À RÉDIGER :
{block_json}

Génère le JSON de cet exercice."""


def _series_plan_block_errors(block: Dict[str, Any], ctx: _Context) -> List[str]:
    errors: List[str] = []
    kind = block.get("exercise_type")
    if kind not in ctx.types:
        errors.append(f"exercise_type « {kind} » non autorisé ({', '.join(sorted(ctx.types))})")
    if kind == "template":
        key = block.get("template")
        if key not in ctx.templates:
            errors.append(
                f"template inconnu « {key} » (disponibles : {', '.join(sorted(ctx.templates)) or 'aucun'})"
            )
    files = block.get("course_files")
    if files is not None:
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            errors.append("course_files : liste de noms de fichiers")
        else:
            for name in files:
                if _basename(name).lower() not in ctx.files:
                    errors.append(f"course_files : fichier inconnu « {name} »")
    if not str(block.get("content") or "").strip():
        errors.append("content (fond de l'exercice) requis")
    return errors


def validate_series_plan(plan: Any, ctx: _Context) -> List[str]:
    if not isinstance(plan, dict) or not isinstance(plan.get("sections"), list):
        return ["la réponse doit être un objet {title, sections}"]
    errors: List[str] = []
    count = 0
    for s_index, section in enumerate(plan["sections"]):
        if not isinstance(section, dict) or not isinstance(section.get("blocks"), list):
            errors.append(f"sections[{s_index}] : objet {{title, blocks}} attendu")
            continue
        for b_index, block in enumerate(section["blocks"]):
            label = f"sections[{s_index}].blocks[{b_index}]"
            if not isinstance(block, dict):
                errors.append(f"{label} : objet attendu")
                continue
            count += 1
            errors += [f"{label} : {e}" for e in _series_plan_block_errors(block, ctx)]
    if count == 0:
        errors.append("le plan doit contenir au moins un exercice (un bloc)")
    return errors


def _source_trigger(source_block: Dict[str, Any]) -> Dict[str, Any]:
    trigger: Dict[str, Any] = {}
    for field in ("at_seconds", "anchor"):
        if source_block.get(field) is not None:
            trigger[field] = source_block[field]
    _normalize_trigger(trigger)
    return trigger


def _check_series_plan(ctx: _Context, source_block: Dict[str, Any]):
    trigger = _source_trigger(source_block)

    def check(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
        plan = _normalize_plan(raw)
        plan["kind"] = SERIES_PLAN_KIND
        plan.pop("at_seconds", None)
        plan.pop("anchor", None)
        plan.update(trigger)
        if not isinstance(plan.get("title"), str) or not plan["title"].strip():
            plan["title"] = source_block.get("pedagogical_format") or ""
        for _, block in _plan_blocks(plan):
            for field in ("id", "validated", "at_seconds", "anchor"):
                block.pop(field, None)
            if isinstance(block.get("course_files"), list):
                block["course_files"] = [
                    _basename(f) for f in block["course_files"] if isinstance(f, str)
                ]
        return plan, validate_series_plan(plan, ctx)
    return check


def prune_series_plan(plan: Dict[str, Any], ctx: _Context) -> Tuple[Dict[str, Any], List[str]]:
    warnings: List[str] = []
    sections = []
    for section in plan.get("sections", []):
        if not isinstance(section, dict):
            continue
        kept = []
        for block in section.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            errors = _series_plan_block_errors(block, ctx)
            if errors:
                label = block.get("pedagogical_format") or block.get("exercise_type") or "exercice"
                warnings.append(f"« {label} » retiré : {'; '.join(errors)}")
                continue
            kept.append(block)
        if kept:
            section["blocks"] = kept
            sections.append(section)
    plan["sections"] = sections
    return plan, warnings


async def generate_series_plan(
    request: NarrationExerciseSeriesPlanRequestDto,
    llm: Any,
    max_attempts: int = MAX_ATTEMPTS,
) -> Tuple[Dict[str, Any], List[str], Dict[str, Any]]:
    """
    Plan détaillé d'UNE série depuis son bloc du plan général : rend (plan
    avec IDs, avertissements, debug_info). Le plan porte le déclencheur du
    bloc source (at_seconds, anchor) et son id (source_block_id).

    Raises:
        ValueError: aucun exercice exploitable.
    """
    ctx = _Context(request)
    source = dict(request.source_block or {})
    trigger_errors = series_trigger_errors(_source_trigger(source), ctx)
    if trigger_errors:
        raise ValueError("Bloc source sans déclencheur valide : " + "; ".join(trigger_errors))
    shown = {k: v for k, v in source.items() if k not in ("id", "validated")}
    if request.section_title:
        shown = {"section": request.section_title, **shown}
    inputs = {
        "system": _SERIES_PLAN_SYSTEM_PROMPT,
        **build_prompt_inputs(request, ctx),
        "block_json": json.dumps(shown, ensure_ascii=False, indent=2),
        "trigger": _trigger_label(source),
    }
    plan, errors, attempts = await _invoke_with_retries(
        _SERIES_PLAN_HUMAN_PROMPT, inputs, llm, _check_series_plan(ctx, source),
        "le JSON du plan détaillé", max_attempts,
    )
    warnings: List[str] = []
    if errors:
        plan, warnings = prune_series_plan(plan or {"sections": []}, ctx)
    if not any(True for _ in _plan_blocks(plan)):
        raise ValueError("Aucun exercice exploitable dans le plan détaillé : " + "; ".join(errors[:10]))
    plan["kind"] = SERIES_PLAN_KIND
    if source.get("id"):
        plan["source_block_id"] = source["id"]
    plan = assign_plan_ids(plan)
    debug_info = {
        "plan_prompt": _prompt(_SERIES_PLAN_HUMAN_PROMPT, None).format(**inputs),
        "attempts": attempts,
        "warnings": warnings,
    }
    return plan, warnings, debug_info


# ── Exercices du plan détaillé, au cas par cas ────────────────────────────────


def _check_item(block_id: str, block: Dict[str, Any], ctx: _Context):
    def check(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
        if isinstance(raw, dict) and isinstance(raw.get("exercises"), list) and raw["exercises"]:
            raw = raw["exercises"][0]  # le LLM a enveloppé l'exercice
        if not isinstance(raw, dict):
            return {}, ["la réponse doit être l'objet JSON de l'exercice"]
        exercise = dict(raw)
        exercise["id"] = block_id
        if isinstance(exercise.get("referenceAudio"), str):
            exercise["referenceAudio"] = _basename(exercise["referenceAudio"])
        errors = exercise_errors(exercise, ctx)
        expected = block.get("exercise_type")
        if expected and exercise.get("type") != expected:
            errors.append(f"type attendu « {expected} » (bloc du plan), reçu « {exercise.get('type')} »")
        key = block.get("template")
        if expected == "template" and key and exercise.get("template") != key:
            errors.append(f"template attendu « {key} » (bloc du plan)")
        return exercise, errors
    return check


async def _generate_one_item(
    block_id: str,
    block: Dict[str, Any],
    inputs: Dict[str, str],
    ctx: _Context,
    llm: Any,
    max_attempts: int,
) -> Dict[str, Any]:
    shown = {k: v for k, v in block.items() if k not in ("id", "validated")}
    step_inputs = dict(inputs)
    step_inputs["block_json"] = json.dumps(shown, ensure_ascii=False, indent=2)
    exercise, errors, attempts = await _invoke_with_retries(
        _ITEM_HUMAN_PROMPT, step_inputs, llm, _check_item(block_id, block, ctx),
        "le JSON de l'exercice", max_attempts,
    )
    if errors:
        return {"plan_block": block_id, "exercise": None, "attempts": attempts,
                "warnings": [f"{block_id} retiré : {'; '.join(errors)}"]}
    return {"plan_block": block_id, "exercise": exercise, "attempts": attempts, "warnings": []}


async def generate_items_from_series_plan(
    request: NarrationExerciseItemsRequestDto,
    llm: Any,
    max_attempts: int = MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """
    Rédige l'exercice de chaque bloc ciblé du plan détaillé d'une série (un
    appel LLM par bloc, en parallèle). Rend {"exercises": [exercice +
    "plan_block"], "warnings", "failed_blocks", "debug_info"}.
    """
    ctx = _Context(request)
    plan = request.plan_json or {}
    inputs = {
        "system": _ITEM_SYSTEM_PROMPT,
        **build_prompt_inputs(request, ctx),
        "series_title": str(plan.get("title") or ""),
        "trigger": _trigger_label(plan),
    }
    targets = list(dict.fromkeys(request.target_block_ids))
    jobs = []
    failed: List[str] = []
    for block_id in targets:
        section, index = _find_block(plan, block_id)
        if section is None:
            failed.append(block_id)
            continue
        jobs.append(_generate_one_item(
            block_id, section["blocks"][index], inputs, ctx, llm, max_attempts,
        ))
    results = await _gather_limited(jobs)
    exercises: List[Dict[str, Any]] = []
    warnings: List[str] = [f"{b} : bloc introuvable dans le plan" for b in failed]
    attempts: Dict[str, Any] = {}
    for result in results:
        warnings += result["warnings"]
        attempts[result["plan_block"]] = result["attempts"]
        if result["exercise"] is None:
            failed.append(result["plan_block"])
        else:
            exercises.append({**result["exercise"], "plan_block": result["plan_block"]})
    if not exercises and targets:
        raise ValueError("Aucun exercice valide généré : " + "; ".join(warnings[:10]))
    return {
        "exercises": exercises,
        "warnings": warnings,
        "failed_blocks": failed,
        "debug_info": {
            "item_prompt": _prompt(_ITEM_HUMAN_PROMPT, None).format(
                **inputs, block_json="<bloc>"
            ),
            "attempts": attempts,
        },
    }
