import asyncio
import json
import unittest

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.chains.course_plan_generator import apply_plan_operations
from app.chains.narration_exercise_generator import (
    _Context,
    build_prompt_inputs,
    generate_exercise_plan,
    generate_items_from_series_plan,
    generate_series_from_plan,
    generate_series_plan,
    normalize_exercises_json,
    prune_invalid,
    validate_exercises_json,
)
from app.chains.course_plan_generator import _modify_system_prompt
from app.models.dto.exercises.narration_exercises_dtos import (
    NarrationExerciseItemsRequestDto,
    NarrationExerciseSeriesPlanRequestDto,
    NarrationExercisesFromPlanRequestDto,
    NarrationExercisesRequestDto,
)

DOC = (
    '<!doctype html><html><head><meta charset="utf-8"></head>'
    '<body><img src="//media:baozi.png"></body></html>'
)


def _request(**overrides):
    data = {
        "material_title": "Petit-déjeuner",
        "segments": [
            {"title": "Intro", "target": "#intro", "start_seconds": 0,
             "end_seconds": 30.2, "narration_text": "Bonjour."},
            {"title": "Commander", "target": "#order", "start_seconds": 30.2,
             "end_seconds": 95.0, "narration_text": "我要一个包子."},
            {"title": "Fin", "target": ".outro > p", "start_seconds": 95.0,
             "end_seconds": 120.0, "narration_text": "Au revoir."},
        ],
        "anchors": ["recap"],
        "files": [{"name": "images/baozi.png", "kind": "image"},
                  {"name": "wo-yao.mp3", "kind": "audio"}],
        "templates": [{
            "key": "sentence_bricks",
            "default_rule": "sequence_in",
            "params_example": {"prompt": "…", "bricks": [{"id": "wo", "text": "我"}]},
        }],
    }
    data.update(overrides)
    return NarrationExercisesRequestDto(**data)


def _valid_json():
    return {
        "title": "Exercices",
        "series": [
            {
                "title": "Commander",
                "at_seconds": 95.04,
                "anchor": "#recap",
                "exercises": [
                    {"type": "quiz_single", "question": "Comment dit-on « je veux » ?",
                     "answers": [{"content": "我要", "correct": True},
                                 {"content": "你好", "explanation": "Bonjour."}]},
                    {"type": "quiz_multiple", "question": {"type": "html", "html": DOC},
                     "answers": [{"content": "包子", "correct": True},
                                 {"content": "馒头", "correct": True},
                                 {"content": "茶"}]},
                    {"type": "template", "template": "sentence_bricks",
                     "params": {"bricks": [{"id": "wo", "text": "我"},
                                           {"id": "yao", "text": "要"},
                                           {"id": "ma", "text": "吗"}]},
                     "evaluation": {"rule": "sequence_in", "solutions": [["wo", "yao"]]}},
                    {"type": "pronunciation",
                     "target": {"text": "我要", "pinyin": "wǒ yào"},
                     "referenceAudio": "sounds/wo-yao.mp3"},
                ],
            },
            {"title": "Début", "at_seconds": 30.2, "anchor": "order",
             "exercises": [{"type": "pronunciation", "target": "你好"}]},
        ],
    }


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.ctx = _Context(_request())

    def test_valid_json_has_no_errors(self):
        data = normalize_exercises_json(_valid_json(), self.ctx)
        self.assertEqual(validate_exercises_json(data, self.ctx), [])

    def test_normalize_ids_anchor_order_and_audio_name(self):
        data = normalize_exercises_json(_valid_json(), self.ctx)
        self.assertEqual([s["at_seconds"] for s in data["series"]], [30.2, 95.0])
        self.assertEqual(data["series"][1]["anchor"], "recap")
        ids = [e["id"] for e in data["series"][1]["exercises"]]
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(data["series"][1]["exercises"][3]["referenceAudio"], "wo-yao.mp3")

    def test_anchors_come_from_list_and_simple_segment_targets(self):
        self.assertEqual(self.ctx.anchors, {"intro", "order", "recap"})

    def test_reports_app_parser_rules(self):
        data = _valid_json()
        exercises = data["series"][0]["exercises"]
        exercises[0]["answers"][1]["correct"] = True          # 2 bonnes en single
        exercises[1]["question"]["html"] = "<p>fragment</p>"  # pas de doctype
        exercises[2]["evaluation"]["solutions"] = [["wo", "zz"]]
        exercises[3]["referenceAudio"] = "absent.mp3"
        data["series"][1]["at_seconds"] = 500
        data["series"][1]["anchor"] = "nowhere"
        errors = "\n".join(validate_exercises_json(data, self.ctx))
        self.assertIn("exactement une bonne réponse", errors)
        self.assertIn("<!doctype html>", errors)
        self.assertIn("zz", errors)
        self.assertIn("absent.mp3", errors)
        self.assertIn("hors de l'audio", errors)
        self.assertIn("nowhere", errors)

    def test_unknown_media_and_vh_are_rejected(self):
        data = _valid_json()
        data["series"][0]["exercises"][1]["question"]["html"] = DOC.replace(
            "baozi.png", "invente.png"
        ).replace("<body>", '<body style="height:100vh">')
        errors = "\n".join(validate_exercises_json(data, self.ctx))
        self.assertIn("invente.png", errors)
        self.assertIn("vh", errors)

    def test_templates_root_and_unknown_template_are_rejected(self):
        data = _valid_json()
        data["templates"] = {"x": {"html": DOC}}
        data["series"][0]["exercises"][2]["template"] = "x"
        errors = "\n".join(validate_exercises_json(data, self.ctx))
        self.assertIn("templates : interdit", errors)
        self.assertIn("template inconnu « x »", errors)

    def test_trigger_mode_and_no_audio(self):
        ctx = _Context(_request(segments=[], triggers="both"))
        data = _valid_json()
        errors = "\n".join(validate_exercises_json(data, ctx))
        self.assertIn("pas de narration", errors)
        ctx = _Context(_request(triggers="anchor"))
        data = _valid_json()
        del data["series"][1]["anchor"]
        self.assertIn("anchor requis", "\n".join(validate_exercises_json(data, ctx)))

    def test_disallowed_type(self):
        ctx = _Context(_request(exercise_types=["quiz_single"]))
        errors = "\n".join(validate_exercises_json(_valid_json(), ctx))
        self.assertIn("type « pronunciation » non autorisé", errors)

    def test_prune_keeps_valid_exercises_only(self):
        data = _valid_json()
        data["series"][0]["exercises"][0]["answers"] = [{"content": "seul"}]
        data["series"][1]["at_seconds"] = 999
        pruned, warnings = prune_invalid(data, self.ctx)
        self.assertEqual(len(pruned["series"]), 1)
        self.assertEqual(len(pruned["series"][0]["exercises"]), 3)
        self.assertEqual(len(warnings), 2)

    def test_prompt_lists_inputs(self):
        inputs = build_prompt_inputs(_request(), self.ctx)
        self.assertIn("[30.2 → 95.0] #order « Commander »", inputs["narration_block"])
        self.assertIn("baozi.png (image)", inputs["files_block"])
        self.assertIn("sentence_bricks", inputs["templates_block"])
        self.assertIn("intro, order, recap", inputs["anchors_block"])


def _plan_response(**block_overrides):
    block = {
        "pedagogical_format": "Commander",
        "at_seconds": 95.04,
        "anchor": "#recap",
        "content": "Notion : 我要\n1. quiz_single — sens de 我要\n2. pronunciation — 我要",
    }
    block.update(block_overrides)
    return {
        "sections": [
            {"title": "Commander", "blocks": [
                block,
                {"pedagogical_format": "Début", "at_seconds": 30.2,
                 "content": "1. quiz_single — salutations", "id": "x", "validated": True},
            ]},
        ],
    }


def _series_response():
    return {
        "title": "Commander",
        "at_seconds": 1.0,  # ignoré : le déclencheur vient du plan
        "exercises": _valid_json()["series"][0]["exercises"],
    }


def _plan():
    return {
        "kind": "narration_exercises",
        "sections": [{"id": "s1", "title": "Commander", "blocks": [
            {"id": "s1.b1", "pedagogical_format": "Commander", "content": "…",
             "at_seconds": 95.0, "anchor": "recap", "validated": False},
            {"id": "s1.b2", "pedagogical_format": "Début", "content": "…",
             "at_seconds": 30.2, "validated": False},
            {"id": "s1.b3", "pedagogical_format": "Perdu", "content": "…",
             "at_seconds": 999, "validated": False},
        ]}],
    }


def _from_plan_request(targets):
    return NarrationExercisesFromPlanRequestDto(
        **_request().model_dump(), plan_json=_plan(), target_block_ids=targets
    )


class PlanTests(unittest.TestCase):
    def test_plan_ids_kind_and_normalized_triggers(self):
        llm = FakeListChatModel(responses=[json.dumps(_plan_response(), ensure_ascii=False)])
        plan, warnings, debug = asyncio.run(generate_exercise_plan(_request(), llm))
        self.assertEqual(warnings, [])
        self.assertEqual(plan["kind"], "narration_exercises")
        blocks = plan["sections"][0]["blocks"]
        self.assertEqual([b["id"] for b in blocks], ["s1.b1", "s1.b2"])
        self.assertEqual(blocks[0]["at_seconds"], 95.0)
        self.assertEqual(blocks[0]["anchor"], "recap")
        self.assertFalse(blocks[1]["validated"])  # le LLM ne verrouille rien
        self.assertIn("plan_prompt", debug)

    def test_plan_retries_then_prunes_invalid_triggers(self):
        bad = json.dumps(_plan_response(at_seconds=500, anchor="nowhere"), ensure_ascii=False)
        llm = FakeListChatModel(responses=[bad] * 3)
        plan, warnings, debug = asyncio.run(generate_exercise_plan(_request(), llm))
        self.assertEqual(len(debug["attempts"]), 3)
        self.assertIn("hors de l'audio", debug["attempts"][0]["errors"][0])
        # Le 1er bloc perd ses deux déclencheurs puis disparaît ; le 2e reste.
        self.assertEqual([b["pedagogical_format"] for b in plan["sections"][0]["blocks"]], ["Début"])
        self.assertEqual(len(warnings), 3)

    def test_plan_without_any_series_raises(self):
        llm = FakeListChatModel(responses=['{"sections": []}'] * 3)
        with self.assertRaises(ValueError):
            asyncio.run(generate_exercise_plan(_request(), llm))

    def test_plan_modifications_keep_ids_and_locks(self):
        plan = _plan()
        plan["sections"][0]["blocks"][1]["validated"] = True
        merged, applied, rejected = apply_plan_operations(plan, [
            {"op": "replace", "target": "s1.b1", "block": {"content": "nouveau"}},
            {"op": "delete", "target": "s1.b2"},
            {"op": "insert_after", "target": "s1.b1", "blocks": [
                {"pedagogical_format": "Ajout", "content": "1. quiz_single", "at_seconds": 50}]},
        ])
        blocks = merged["sections"][0]["blocks"]
        self.assertEqual(blocks[0]["anchor"], "recap")  # patch partiel
        self.assertEqual(blocks[1]["id"], "s1.b4")
        self.assertEqual(len(rejected), 1)


class SeriesFromPlanTests(unittest.TestCase):
    def test_one_series_per_block_with_plan_trigger(self):
        llm = FakeListChatModel(responses=[json.dumps(_series_response(), ensure_ascii=False)])
        result = asyncio.run(generate_series_from_plan(_from_plan_request(["s1.b1"]), llm))
        series = result["series"][0]
        self.assertEqual(series["plan_block"], "s1.b1")
        self.assertEqual(series["id"], "s1.b1")
        self.assertEqual(series["at_seconds"], 95.0)
        self.assertEqual(series["anchor"], "recap")
        self.assertEqual(len(series["exercises"]), 4)
        self.assertEqual(result["failed_blocks"], [])

    def test_invalid_trigger_unknown_block_and_retry(self):
        bad = _series_response()
        bad["exercises"][0]["answers"][1]["correct"] = True
        llm = FakeListChatModel(responses=[
            "pas du json",
            json.dumps(bad, ensure_ascii=False),
            json.dumps(_series_response(), ensure_ascii=False),
        ])
        result = asyncio.run(generate_series_from_plan(
            _from_plan_request(["s1.b1", "s1.b3", "s9.b9"]), llm
        ))
        self.assertEqual([s["plan_block"] for s in result["series"]], ["s1.b1"])
        self.assertEqual(sorted(result["failed_blocks"]), ["s1.b3", "s9.b9"])
        self.assertEqual(len(result["debug_info"]["attempts"]["s1.b1"]), 3)
        self.assertTrue(any("hors de l'audio" in w for w in result["warnings"]))

    def test_prunes_after_last_attempt(self):
        bad = _series_response()
        bad["exercises"][0]["answers"][1]["correct"] = True
        llm = FakeListChatModel(responses=[json.dumps(bad, ensure_ascii=False)] * 3)
        result = asyncio.run(generate_series_from_plan(_from_plan_request(["s1.b1"]), llm))
        self.assertEqual(len(result["series"][0]["exercises"]), 3)
        self.assertEqual(len(result["warnings"]), 1)

    def test_raises_when_nothing_usable(self):
        llm = FakeListChatModel(responses=["{}"] * 3)
        with self.assertRaises(ValueError):
            asyncio.run(generate_series_from_plan(_from_plan_request(["s1.b1"]), llm))


def _series_plan_response(**overrides):
    quiz = {"pedagogical_format": "QCM", "exercise_type": "quiz_single",
            "content": "Énoncé : sens de 我要\nBonne réponse : je veux",
            "course_files": ["images/baozi.png"], "at_seconds": 3, "id": "x"}
    quiz.update(overrides)
    return {"title": "", "at_seconds": 1, "sections": [{"title": "Exercices", "blocks": [
        quiz,
        {"pedagogical_format": "Briques", "exercise_type": "template",
         "template": "sentence_bricks", "content": "Consigne : construire 我要"},
    ]}]}


def _source_block():
    return {"id": "s1.b1", "pedagogical_format": "Commander", "content": "…",
            "at_seconds": 95.04, "anchor": "#recap", "validated": True}


def _series_plan_request(**overrides):
    return NarrationExerciseSeriesPlanRequestDto(
        **_request().model_dump(), source_block=_source_block(), **overrides
    )


def _detailed_plan():
    return {
        "kind": "narration_exercise_series", "source_block_id": "s1.b1",
        "title": "Commander", "at_seconds": 95.0, "anchor": "recap",
        "sections": [{"id": "s1", "title": "Exercices", "blocks": [
            {"id": "s1.b1", "pedagogical_format": "QCM", "exercise_type": "quiz_single",
             "content": "…", "validated": False},
            {"id": "s1.b2", "pedagogical_format": "Prononciation",
             "exercise_type": "pronunciation", "content": "我要", "validated": False},
        ]}],
    }


def _items_request(targets):
    return NarrationExerciseItemsRequestDto(
        **_request().model_dump(), plan_json=_detailed_plan(), target_block_ids=targets
    )


class SeriesPlanTests(unittest.TestCase):
    def test_trigger_from_source_ids_and_files(self):
        llm = FakeListChatModel(responses=[json.dumps(_series_plan_response(), ensure_ascii=False)])
        plan, warnings, _ = asyncio.run(generate_series_plan(_series_plan_request(), llm))
        self.assertEqual(warnings, [])
        self.assertEqual(plan["kind"], "narration_exercise_series")
        self.assertEqual(plan["source_block_id"], "s1.b1")
        self.assertEqual((plan["at_seconds"], plan["anchor"]), (95.0, "recap"))
        self.assertEqual(plan["title"], "Commander")
        blocks = plan["sections"][0]["blocks"]
        self.assertEqual([b["id"] for b in blocks], ["s1.b1", "s1.b2"])
        self.assertNotIn("at_seconds", blocks[0])
        self.assertEqual(blocks[0]["course_files"], ["baozi.png"])

    def test_retries_then_prunes_unknown_template_and_type(self):
        bad = _series_plan_response(exercise_type="dictation")
        bad["sections"][0]["blocks"][1]["template"] = "invente"
        llm = FakeListChatModel(responses=[json.dumps(bad, ensure_ascii=False)] * 3)
        with self.assertRaises(ValueError):
            asyncio.run(generate_series_plan(_series_plan_request(), llm))
        bad["sections"][0]["blocks"][1]["template"] = "sentence_bricks"
        llm = FakeListChatModel(responses=[json.dumps(bad, ensure_ascii=False)] * 3)
        plan, warnings, debug = asyncio.run(generate_series_plan(_series_plan_request(), llm))
        self.assertEqual(len(debug["attempts"]), 3)
        self.assertEqual([b["exercise_type"] for b in plan["sections"][0]["blocks"]], ["template"])
        self.assertIn("dictation", warnings[0])

    def test_source_without_valid_trigger_is_refused(self):
        request = NarrationExerciseSeriesPlanRequestDto(
            **_request().model_dump(), source_block={"content": "…", "at_seconds": 999}
        )
        with self.assertRaises(ValueError):
            asyncio.run(generate_series_plan(request, FakeListChatModel(responses=["{}"])))

    def test_modify_prompt_rules_per_kind(self):
        series_rules = _modify_system_prompt({"kind": "narration_exercise_series"})
        self.assertIn("UN exercice", series_rules)
        self.assertNotIn("NE crée PAS d'exercices", series_rules)


class ItemsTests(unittest.TestCase):
    def _quiz(self):
        return _valid_json()["series"][0]["exercises"][0]

    def test_one_exercise_per_block_with_block_id(self):
        llm = FakeListChatModel(responses=[json.dumps(self._quiz(), ensure_ascii=False)])
        result = asyncio.run(generate_items_from_series_plan(_items_request(["s1.b1"]), llm))
        exercise = result["exercises"][0]
        self.assertEqual((exercise["id"], exercise["plan_block"]), ("s1.b1", "s1.b1"))
        self.assertEqual(exercise["type"], "quiz_single")

    def test_wrong_type_is_retried_then_failed(self):
        llm = FakeListChatModel(responses=[json.dumps(self._quiz(), ensure_ascii=False)] * 3)
        with self.assertRaises(ValueError):
            asyncio.run(generate_items_from_series_plan(_items_request(["s1.b2"]), llm))
        pron = {"type": "pronunciation", "target": "我要"}
        llm = FakeListChatModel(responses=[
            json.dumps(self._quiz(), ensure_ascii=False),
            json.dumps({"exercises": [pron]}, ensure_ascii=False),
        ])
        result = asyncio.run(generate_items_from_series_plan(_items_request(["s1.b2", "s9"]), llm))
        self.assertEqual([e["type"] for e in result["exercises"]], ["pronunciation"])
        self.assertEqual(result["failed_blocks"], ["s9"])
        self.assertEqual(len(result["debug_info"]["attempts"]["s1.b2"]), 2)


if __name__ == "__main__":
    unittest.main()
