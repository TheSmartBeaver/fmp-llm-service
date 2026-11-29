"""DTO de la génération des séries d'exercices d'un support narré.

Deux temps : un PLAN (kind "narration_exercises", un bloc = une série), puis
la génération des séries des blocs ciblés, au format d'échange que l'appli
importe (COURSES/docs/narration-exercises-json.md) : séries déclenchées à un
timecode de l'audio et/ou à une ancre du support, exercices de quiz, template
et prononciation.
"""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app.models.dto.llm_config.llm_config_dto import LLMConfigDto


EXERCISE_TYPES = ("quiz_single", "quiz_multiple", "template", "pronunciation")


class ExerciseNarrationSegmentDto(BaseModel):
    """Segment du JSON de narration : ce que dit la voix, quand, et où."""

    title: str = ""
    target: Optional[str] = Field(
        default=None, description='Ancre HTML visée par le segment, ex "#ch2"'
    )
    start_seconds: float
    end_seconds: float
    narration_text: str = ""


class ExerciseCourseFileDto(BaseModel):
    """Fichier lié au support, utilisable par le HTML des exercices."""

    name: str = Field(description='Nom avec extension, ex "baozi.png"')
    kind: Optional[str] = Field(
        default=None, description="image, audio, video ou other"
    )


class ExerciseTemplateInfoDto(BaseModel):
    """Template d'exercice disponible (déjà en base côté appli)."""

    key: str
    title: Optional[str] = None
    description: Optional[str] = None
    default_rule: Optional[str] = Field(
        default=None, description="sequence_in, set_equals, text_in ou self"
    )
    params_example: Optional[Dict[str, Any]] = Field(
        default=None, description="Exemple de params d'un exercice existant"
    )
    evaluation_example: Optional[Dict[str, Any]] = None


class NarrationExercisesRequestDto(BaseModel):
    course_title: Optional[str] = None
    material_title: Optional[str] = None
    segments: List[ExerciseNarrationSegmentDto] = Field(default_factory=list)
    course_text: Optional[str] = Field(
        default=None, description="Texte du support (balises retirées, borné)"
    )
    anchors: List[str] = Field(
        default_factory=list, description="Ids HTML présents dans le support"
    )
    pedagogical_json: Optional[Dict[str, Any]] = None
    files: List[ExerciseCourseFileDto] = Field(default_factory=list)
    templates: List[ExerciseTemplateInfoDto] = Field(default_factory=list)
    exercise_types: List[str] = Field(default_factory=lambda: list(EXERCISE_TYPES))
    series_count: Optional[int] = Field(
        default=None, description="Nombre de séries souhaité (sinon au choix)"
    )
    exercises_per_series: Optional[int] = None
    triggers: Literal["timecode", "anchor", "both"] = "both"
    additional_instructions: Optional[str] = None
    llm_config: Optional[LLMConfigDto] = None


class NarrationExercisesFromPlanRequestDto(NarrationExercisesRequestDto):
    """Génération des séries des blocs ciblés d'un plan d'exercices.

    Le contexte (narration, support, fichiers, templates) est le même que pour
    le plan : chaque série est rédigée depuis son bloc.
    """

    plan_json: Dict[str, Any]
    target_block_ids: List[str]


class NarrationExerciseSeriesPlanRequestDto(NarrationExercisesRequestDto):
    """Plan détaillé d'UNE série (un bloc = un exercice) depuis son bloc du
    plan général, comme les plans détaillés de questions de quiz."""

    source_block: Dict[str, Any] = Field(
        description="Bloc du plan général (série) : at_seconds/anchor, esquisse"
    )
    section_title: Optional[str] = None


class NarrationExerciseItemsRequestDto(NarrationExercisesRequestDto):
    """Génération des exercices des blocs ciblés du plan détaillé d'une série."""

    plan_json: Dict[str, Any]
    target_block_ids: List[str]


class NarrationExercisesTaskResponse(BaseModel):
    task_id: str
    status: str


class NarrationExercisesFromPlanResultResponse(BaseModel):
    success: bool = True
    series: List[Dict[str, Any]] = Field(
        default_factory=list,
        description='Séries au format d\'import, chacune avec "plan_block" (id du bloc source)',
    )
    warnings: List[str] = Field(default_factory=list)
    failed_blocks: List[str] = Field(
        default_factory=list, description="Blocs sans série valide générée"
    )
    debug_info: Dict[str, Any] = Field(default_factory=dict)


class NarrationExerciseItemsResultResponse(BaseModel):
    success: bool = True
    exercises: List[Dict[str, Any]] = Field(
        default_factory=list,
        description='Exercices au format d\'import, chacun avec "plan_block" (id du bloc du plan détaillé)',
    )
    warnings: List[str] = Field(default_factory=list)
    failed_blocks: List[str] = Field(default_factory=list)
    debug_info: Dict[str, Any] = Field(default_factory=dict)
