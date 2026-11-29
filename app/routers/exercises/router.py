import uuid

from celery.result import AsyncResult
from fastapi import APIRouter, Header, HTTPException

from app.models.dto.exercises.narration_exercises_dtos import (
    NarrationExerciseItemsRequestDto,
    NarrationExerciseItemsResultResponse,
    NarrationExerciseSeriesPlanRequestDto,
    NarrationExercisesFromPlanRequestDto,
    NarrationExercisesFromPlanResultResponse,
    NarrationExercisesRequestDto,
    NarrationExercisesTaskResponse,
)
from app.workers.celery_app import celery
from app.workers.tasks import (
    generate_narration_exercise_items_task,
    generate_narration_exercise_series_plan_task,
    generate_narration_exercises_from_plan_task,
    generate_narration_exercises_plan_task,
)


exercises_router = APIRouter(prefix="/exercises")


def _check_placeable(request: NarrationExercisesRequestDto) -> None:
    if not request.segments and not request.anchors:
        raise HTTPException(
            status_code=400,
            detail="Ni narration ni ancre : impossible de placer les séries.",
        )


@exercises_router.post(
    "/generate_plan_CELERY", response_model=NarrationExercisesTaskResponse
)
async def generate_narration_exercises_plan(
    request: NarrationExercisesRequestDto,
    auth_uid: str = Header(..., alias="X-Auth-Uid"),
):
    """
    Lance la génération asynchrone du PLAN des séries d'exercices d'un support
    narré : kind "narration_exercises", un bloc = une série (at_seconds et/ou
    anchor, esquisse numérotée des exercices dans "content").

    Résultat via GET /course_material/plan_result/{task_id}, itération via
    POST /course_material/modify_plan_CELERY. Notification :
    "narration_exercises_plan_generated".
    """
    _check_placeable(request)
    task_id = str(uuid.uuid4())
    generate_narration_exercises_plan_task.apply_async(
        args=[task_id, request.model_dump(), auth_uid],
        task_id=task_id,
    )
    return NarrationExercisesTaskResponse(task_id=task_id, status="pending")


@exercises_router.post(
    "/generate_from_plan_CELERY", response_model=NarrationExercisesTaskResponse
)
async def generate_narration_exercises_from_plan(
    request: NarrationExercisesFromPlanRequestDto,
    auth_uid: str = Header(..., alias="X-Auth-Uid"),
):
    """
    Lance la génération asynchrone des séries des blocs ciblés du plan (un
    appel LLM par bloc, en parallèle ; le déclencheur vient du bloc).

    Résultat via GET /exercises/result/{task_id}. Notification :
    "narration_exercises_generated" (ou "narration_exercises_error").
    """
    _check_placeable(request)
    if not request.target_block_ids:
        raise HTTPException(status_code=400, detail="Aucun bloc ciblé.")
    task_id = str(uuid.uuid4())
    generate_narration_exercises_from_plan_task.apply_async(
        args=[task_id, request.model_dump(), auth_uid],
        task_id=task_id,
    )
    return NarrationExercisesTaskResponse(task_id=task_id, status="pending")


@exercises_router.post(
    "/generate_series_plan_CELERY", response_model=NarrationExercisesTaskResponse
)
async def generate_narration_exercise_series_plan(
    request: NarrationExerciseSeriesPlanRequestDto,
    auth_uid: str = Header(..., alias="X-Auth-Uid"),
):
    """
    Lance la génération asynchrone du PLAN DÉTAILLÉ d'une série (kind
    "narration_exercise_series", un bloc = un exercice) depuis son bloc du
    plan général (source_block).

    Résultat via GET /course_material/plan_result/{task_id}, itération via
    POST /course_material/modify_plan_CELERY. Notification :
    "narration_exercises_series_plan_generated".
    """
    _check_placeable(request)
    task_id = str(uuid.uuid4())
    generate_narration_exercise_series_plan_task.apply_async(
        args=[task_id, request.model_dump(), auth_uid],
        task_id=task_id,
    )
    return NarrationExercisesTaskResponse(task_id=task_id, status="pending")


@exercises_router.post(
    "/generate_items_CELERY", response_model=NarrationExercisesTaskResponse
)
async def generate_narration_exercise_items(
    request: NarrationExerciseItemsRequestDto,
    auth_uid: str = Header(..., alias="X-Auth-Uid"),
):
    """
    Lance la rédaction asynchrone des exercices des blocs ciblés du plan
    détaillé d'une série (un appel LLM par exercice).

    Résultat via GET /exercises/items_result/{task_id}. Notification :
    "narration_exercises_items_generated".
    """
    if not request.target_block_ids:
        raise HTTPException(status_code=400, detail="Aucun bloc ciblé.")
    task_id = str(uuid.uuid4())
    generate_narration_exercise_items_task.apply_async(
        args=[task_id, request.model_dump(), auth_uid],
        task_id=task_id,
    )
    return NarrationExercisesTaskResponse(task_id=task_id, status="pending")


def _task_result(task_id: str, label: str):
    """Résultat d'une tâche Celery : 202 en cours, 500 en échec."""
    task_result = AsyncResult(task_id, app=celery)
    if task_result.state == "SUCCESS":
        return task_result.result
    if task_result.state == "FAILURE":
        raise HTTPException(
            status_code=500,
            detail={"status": "FAILURE", "task_id": task_id,
                    "error": str(task_result.info)},
        )
    raise HTTPException(
        status_code=202,
        detail={"status": task_result.state, "task_id": task_id,
                "message": f"La génération {label} est en cours..."},
    )


@exercises_router.get(
    "/items_result/{task_id}", response_model=NarrationExerciseItemsResultResponse
)
async def get_narration_exercise_items_result(task_id: str):
    """
    Récupère le résultat d'une rédaction d'exercices depuis un plan détaillé.

    Raises:
        HTTPException 202: tâche en cours ; 500: échec.
    """
    try:
        result = _task_result(task_id, "des exercices")
        return NarrationExerciseItemsResultResponse(
            success=result.get("success", True),
            exercises=result.get("exercises", []),
            warnings=result.get("warnings", []),
            failed_blocks=result.get("failed_blocks", []),
            debug_info=result.get("debug_info", {}),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération du résultat: {str(e)}",
        )


@exercises_router.get(
    "/result/{task_id}", response_model=NarrationExercisesFromPlanResultResponse
)
async def get_narration_exercises_result(task_id: str):
    """
    Récupère le résultat d'une génération de séries depuis le plan.

    Raises:
        HTTPException 202: tâche en cours ; 500: échec.
    """
    try:
        task_result = AsyncResult(task_id, app=celery)

        if task_result.state == "PENDING":
            raise HTTPException(
                status_code=202,
                detail={"status": "PENDING", "task_id": task_id,
                        "message": "La génération des exercices est en cours..."},
            )
        elif task_result.state == "SUCCESS":
            result = task_result.result
            return NarrationExercisesFromPlanResultResponse(
                success=result.get("success", True),
                series=result.get("series", []),
                warnings=result.get("warnings", []),
                failed_blocks=result.get("failed_blocks", []),
                debug_info=result.get("debug_info", {}),
            )
        elif task_result.state == "FAILURE":
            raise HTTPException(
                status_code=500,
                detail={"status": "FAILURE", "task_id": task_id,
                        "error": str(task_result.info)},
            )
        else:
            raise HTTPException(
                status_code=202,
                detail={"status": task_result.state, "task_id": task_id,
                        "message": f"État actuel: {task_result.state}"},
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Erreur lors de la récupération du résultat: {str(e)}",
        )
