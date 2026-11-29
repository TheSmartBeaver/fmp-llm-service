# http://127.0.0.1:8003/docs
# uvicorn app.main:app --reload 
# pip3 install -r requirements.txt
# source env/bin/activate 
# uvicorn app.main:app --host 127.0.0.1 --port 8003 --reload

import os
from dotenv import find_dotenv, load_dotenv
from fastapi import FastAPI
import socketio
from app.routers.chat import router
from app.routers.flashcard.router import flashcard_router
from app.routers.embedding.router import embedding_router
from app.routers.mindmap.router import mindmap_router
from app.routers.course_material.router import course_material_router
from app.routers.device.router import device_router
from app.routers.utils.router import utils_router
from app.routers.quiz.router import quiz_router
from app.routers.marketing.router import marketing_router
from app.routers.course_translation.router import course_translation_router
from app.routers.audio.router import audio_router
from app.routers.exercises.router import exercises_router
from app.services.lifespan import customlifespan
from app.services.socket import sio

load_dotenv(find_dotenv())
print(find_dotenv())

app = FastAPI(
    title="FMP LLM Service",
    version="1.0.0",
    lifespan=customlifespan
)

socket_app = socketio.ASGIApp(sio, other_asgi_app=None)

app.mount("/socket.io", socket_app)

app.include_router(router)
app.include_router(flashcard_router)
app.include_router(embedding_router)
app.include_router(mindmap_router)
app.include_router(course_material_router)
app.include_router(device_router)
app.include_router(utils_router)
app.include_router(quiz_router)
app.include_router(marketing_router)
app.include_router(course_translation_router)
app.include_router(audio_router)
app.include_router(exercises_router)

@app.get("/")
def root():
    return {"status": "ok", "message": "Freelance Bot API is running"}