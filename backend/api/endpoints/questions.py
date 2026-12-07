import asyncio
import json
import logging
import threading
import time
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from openai import APIStatusError, AuthenticationError, BadRequestError, RateLimitError
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db
from database import models
from database.schemas import (
    CreativityLevel,
    GeneratedQuestion,
    GenerateFollowUpRequest,
    GenerateQuestionRequest,
    GenerateQuestionResponse,
    QuestionCategoriesResponse,
    QuestionCategory,
    QuestionOut,
    QuestionStatus,
    QuestionType,
    RecoverableQuestionResponse,
    ResumeDrillFollowUpRequest,
    ResumeDrillQuestionRequest,
    TopicCount,
)
from database.session import AsyncSessionLocal
from utility.llm import generate_text, stream_text

router = APIRouter()
logger = logging.getLogger(__name__)

LANGUAGE_NAMES = {
    "en": "English",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
}

CREATIVITY_SAMPLING = {
    CreativityLevel.FOCUSED: (0.3, 0.75),
    CreativityLevel.BALANCED: (0.75, 0.95),
    CreativityLevel.CREATIVE: (1.1, 1.0),
}


def _sampling_for(creativity: CreativityLevel) -> tuple[float, float]:
    return CREATIVITY_SAMPLING.get(creativity, CREATIVITY_SAMPLING[CreativityLevel.BALANCED])


def _single_interview_question(text: str) -> str:
    """Trim model output to one natural interview question."""
    cleaned = text.strip()
    if not cleaned:
        return cleaned

    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if lines:
        first_list_item = next(
            (
                line
                for line in lines
                if line[:2].lower() in {"1.", "- ", "* "} or line.startswith(("①", "1、"))
            ),
            None,
        )
        if first_list_item:
            cleaned = first_list_item

    prefixes = ("1.", "1、", "-", "*", "①")
    for prefix in prefixes:
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()

    return cleaned


def _lang_prompt(lang: str) -> str:
    """Return a prompt suffix requiring the given language."""
    if lang == "en":
        return ""
    name = LANGUAGE_NAMES.get(lang, lang)
    return f" You MUST generate the entire question in {name}. Do NOT use English."


def _lang_system(lang: str) -> str:
    """Return a system-instruction suffix requiring the given language."""
    if lang == "en":
        return ""
    name = LANGUAGE_NAMES.get(lang, lang)
    return f" IMPORTANT: You must respond entirely in {name}. Never use English in your response."


def _job_description_prompt(job_description: str | None) -> str:
    """Return a bounded JD context block for question generation."""
    jd = (job_description or "").strip()
    if not jd:
        return ""
    return (
        "\n\nJob description context:\n"
        f"{jd[:6000]}\n\n"
        "Use this JD to tailor the interview question to the role's responsibilities, tech stack, "
        "business context, seniority, and required skills. Do not quote the JD verbatim unless needed."
    )


def _code_question_prompt(code_question_mode: str | None) -> str:
    mode = (code_question_mode or "mixed").strip().lower()
    if mode == "include":
        return (
            " Include a coding or code-reading element when it fits the role and question type. "
            "The question may ask the candidate to reason about a short snippet, write concise code, "
            "identify a bug, analyze complexity, or explain an API behavior through code. Keep it "
            "interview-sized and do not require a full project implementation."
        )
    if mode == "exclude":
        return (
            " Do NOT generate a coding exercise, code-writing task, or code-reading snippet. "
            "Ask a conceptual, design, debugging, tradeoff, or practical knowledge question instead."
        )
    return (
        " Coding or code-reading content is optional; include it only if it naturally improves the "
        "interview question."
    )


# ---------------------------------------------------------------------------
# Background generation infrastructure
# ---------------------------------------------------------------------------


class _GenerationState:
    """Thread-safe shared state between the LLM thread, flush task, and SSE generator."""

    def __init__(self):
        self.deltas: list[str] = []
        self.content: str = ""
        self.done: bool = False
        self.error: str | None = None
        self.response_id: str | None = None
        self._lock = threading.Lock()

    def add_delta(self, delta: str):
        with self._lock:
            self.deltas.append(delta)
            self.content += delta

    def mark_done(self, content: str, response_id: str | None):
        with self._lock:
            self.content = content
            self.response_id = response_id
            self.done = True

    def mark_error(self, error: str, partial_content: str):
        with self._lock:
            self.error = error
            self.content = partial_content
            self.done = True

    def get_new_deltas(self, cursor: int) -> tuple[list[str], int]:
        with self._lock:
            new = self.deltas[cursor:]
            return new, len(self.deltas)

    def snapshot(self) -> tuple[str, bool, str | None, str | None]:
        with self._lock:
            return self.content, self.done, self.error, self.response_id


def _run_llm_stream_in_thread(
    api_key: str,
    api_provider: str | None,
    model: str,
    instructions: str,
    prompt: str,
    max_output_tokens: int,
    temperature: float,
    top_p: float | None,
    state: _GenerationState,
):
    """Run the synchronous LLM streaming call in a background thread.

    Writes deltas into the shared state object. On completion or error,
    marks the state accordingly.
    """
    content = ""

    def _on_delta(delta: str) -> None:
        nonlocal content
        content += delta
        state.add_delta(delta)

    try:
        full_content, response_id = stream_text(
            api_key=api_key,
            api_provider=api_provider,
            model=model,
            instructions=instructions,
            prompt=prompt,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            top_p=top_p,
            on_delta=_on_delta,
        )
        state.mark_done(_single_interview_question(full_content or content), response_id)
    except Exception as e:
        logger.exception("LLM stream error")
        state.mark_error(str(e), content)


def _should_flush(content: str, last_flush_time: float) -> bool:
    """Decide whether to flush accumulated content to DB.

    Flush on sentence boundaries (. ? !) or if >1s since last flush.
    """
    if not content:
        return False
    elapsed = time.monotonic() - last_flush_time
    # Sentence-boundary check
    stripped = content.rstrip()
    if stripped and stripped[-1] in ".?!。？！" and elapsed > 0.3:
        return True
    # Time-based floor
    if elapsed >= 1.0:
        return True
    return False


async def _bg_flush_task(question_id: str, state: _GenerationState):
    """Background asyncio task: periodically flushes content to DB.

    Continues running even if the SSE generator is cancelled (client disconnect).
    """
    last_flush = time.monotonic()
    try:
        while True:
            await asyncio.sleep(0.2)
            content, done, error, _ = state.snapshot()

            if _should_flush(content, last_flush) or done:
                try:
                    async with AsyncSessionLocal() as flush_db:
                        if done:
                            final_status = (
                                QuestionStatus.INTERRUPTED if error else QuestionStatus.COMPLETED
                            )
                            await flush_db.execute(
                                update(models.Question)
                                .where(models.Question.id == question_id)
                                .values(
                                    content=content.strip() if content else "",
                                    status=final_status,
                                )
                            )
                        else:
                            await flush_db.execute(
                                update(models.Question)
                                .where(models.Question.id == question_id)
                                .values(content=content.strip())
                            )
                        await flush_db.commit()
                        last_flush = time.monotonic()
                except Exception:
                    logger.exception("Flush error for question %s", question_id)

            if done:
                break
    except Exception:
        logger.exception("Flush task fatal error for question %s", question_id)
        try:
            async with AsyncSessionLocal() as flush_db:
                await flush_db.execute(
                    update(models.Question)
                    .where(models.Question.id == question_id)
                    .values(status=QuestionStatus.INTERRUPTED)
                )
                await flush_db.commit()
        except Exception:
            logger.exception("Failed to mark question %s as interrupted", question_id)


# ---------------------------------------------------------------------------
# AI question generation (non-streaming)
# ---------------------------------------------------------------------------


async def generate_ai_question(
    position: str,
    difficulty: str,
    question_type: QuestionType | None = QuestionType.TECHNICAL,
    openai_api_key: str = "",
    language: str = "en",
    openai_model: str = "gpt-5.4-mini",
    creativity: CreativityLevel = CreativityLevel.BALANCED,
    job_description: str | None = None,
    code_question_mode: str = "mixed",
    api_provider: str | None = None,
) -> GeneratedQuestion:
    """Generate a question using configured LLM provider"""
    prompt = (
        f"Generate a {difficulty} level {question_type} interview question for a {position} position. "
        "The question must be specific and knowledge-based — test a concrete concept, principle, API, "
        "algorithm, or technical detail. Do NOT ask broad or open-ended questions like 'Tell me about...' "
        "or 'Describe your experience with...'. Return only the question."
        + _code_question_prompt(code_question_mode)
        + _job_description_prompt(job_description)
        + _lang_prompt(language)
    )

    temperature, top_p = _sampling_for(creativity)
    question_content = generate_text(
        api_key=openai_api_key,
        api_provider=api_provider,
        model=openai_model,
        instructions="You are an expert interview question generator." + _lang_system(language),
        prompt=prompt,
        max_output_tokens=500,
        temperature=temperature,
        top_p=top_p,
    )

    return GeneratedQuestion(
        content=_single_interview_question(question_content),
        question_type=question_type or QuestionType.TECHNICAL,
        position=position,
        difficulty=difficulty,
        expected_keywords=[
            "technical",
            "explanation",
            "examples",
        ],
    )


# ---------------------------------------------------------------------------
# Streaming endpoints
# ---------------------------------------------------------------------------


@router.post("/generate/stream")
async def generate_question_stream(
    req: GenerateQuestionRequest, db: AsyncSession = Depends(get_db)
):
    lang_p = _lang_prompt(req.language)
    if req.is_last_question:
        prompt = (
            f"Generate a {req.difficulty} level {req.question_type} interview question for a {req.position} position. "
            "This is the final question — it can be a broader, open-ended question that tests the candidate's "
            "overall understanding, design thinking, or practical experience. Return only the question."
            + _code_question_prompt(req.code_question_mode)
            + _job_description_prompt(req.job_description)
            + lang_p
        )
    else:
        prompt = (
            f"Generate a {req.difficulty} level {req.question_type} interview question for a {req.position} position. "
            "The question must be specific and knowledge-based — test a concrete concept, principle, API, "
            "algorithm, or technical detail. Do NOT ask broad or open-ended questions like 'Tell me about...' "
            "or 'Describe your experience with...'. Return only the question."
            + _code_question_prompt(req.code_question_mode)
            + _job_description_prompt(req.job_description)
            + lang_p
        )

    instructions = (
        "You are an expert interview question generator. "
        "Always generate specific, knowledge-based questions that test concrete understanding. "
        "Avoid broad, open-ended, or experience-based questions." + _lang_system(req.language)
    )

    # Create Question record immediately with status="generating"
    question_id = str(uuid.uuid4())
    question = models.Question(
        id=question_id,
        content="",
        position=req.position,
        difficulty=req.difficulty or "easy",
        question_type=req.question_type,
        expected_keywords=["technical", "explanation", "examples"],
        status=QuestionStatus.GENERATING,
        session_id=req.session_id,
    )
    db.add(question)
    await db.commit()
    created_at = question.created_at or datetime.now(UTC)

    # Shared state: thread writes deltas, flush task + SSE generator read
    state = _GenerationState()

    # Start LLM stream in background thread
    thread = threading.Thread(
        target=_run_llm_stream_in_thread,
        args=(
            req.openai_api_key,
            req.api_provider,
            req.openai_model,
            instructions,
            prompt,
            500,
            *_sampling_for(req.creativity),
            state,
        ),
        daemon=True,
    )
    thread.start()

    # Start background flush task (survives SSE disconnect)
    asyncio.create_task(_bg_flush_task(question_id, state))

    # SSE generator: reads from shared state, yields to client
    async def sse_iter():
        yield f"event: init\ndata: {json.dumps({'question_id': question_id})}\n\n"

        cursor = 0
        while True:
            new_deltas, cursor = state.get_new_deltas(cursor)
            for delta in new_deltas:
                yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

            content, done, error, response_id = state.snapshot()
            if done:
                new_deltas, cursor = state.get_new_deltas(cursor)
                for delta in new_deltas:
                    yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

                if error:
                    yield f"event: error\ndata: {json.dumps({'error': error})}\n\n"
                else:
                    final = {
                        "question_id": question_id,
                        "content": content.strip(),
                        "position": req.position,
                        "difficulty": req.difficulty or "easy",
                        "question_type": req.question_type,
                        "expected_keywords": ["technical", "explanation", "examples"],
                        "created_at": created_at.isoformat(),
                        "response_id": response_id,
                    }
                    yield f"event: final\ndata: {json.dumps(final)}\n\n"
                yield "event: end\ndata: {}\n\n"
                break

            await asyncio.sleep(0.05)

    return StreamingResponse(sse_iter(), media_type="text/event-stream")


@router.post("/generate/followup/stream")
async def generate_followup_stream(
    req: GenerateFollowUpRequest, db: AsyncSession = Depends(get_db)
):
    """Generate a follow-up question based on conversation history, streamed via SSE."""
    # Build conversation context for LLM
    conversation_text = ""
    for entry in req.conversation_history:
        label = "Interviewer" if entry.role == "interviewer" else "Candidate"
        conversation_text += f"{label}: {entry.content}\n\n"

    prompt = (
        f"Position: {req.position}, Difficulty: {req.difficulty}\n"
        f"This is follow-up #{req.follow_up_number} of {req.max_follow_ups}.\n\n"
        f"Conversation so far:\n{conversation_text}\n"
        "Based on the candidate's last answer, generate a probing follow-up question "
        "that digs deeper into their understanding. The follow-up must be specific and knowledge-based — "
        "ask about a concrete concept, mechanism, or technical detail related to their answer. "
        "Return only the follow-up question."
        + _code_question_prompt(req.code_question_mode)
        + _job_description_prompt(req.job_description)
        + _lang_prompt(req.language)
    )

    instructions = (
        "You are an expert technical interviewer conducting a multi-round interview. "
        "Generate specific, knowledge-based follow-up questions that probe concrete technical details "
        "based on the candidate's previous answers. Avoid broad or open-ended questions."
        + _lang_system(req.language)
    )

    # Create Question record immediately
    question_id = str(uuid.uuid4())
    question = models.Question(
        id=question_id,
        content="",
        position=req.position,
        difficulty=req.difficulty or "medium",
        question_type=QuestionType.TECHNICAL,
        expected_keywords=["depth", "understanding", "follow-up"],
        status=QuestionStatus.GENERATING,
        session_id=req.session_id,
    )
    db.add(question)
    await db.commit()
    created_at = question.created_at or datetime.now(UTC)

    # Shared state: thread writes deltas, flush task + SSE generator read
    state = _GenerationState()

    thread = threading.Thread(
        target=_run_llm_stream_in_thread,
        args=(
            req.openai_api_key,
            req.api_provider,
            req.openai_model,
            instructions,
            prompt,
            150,
            *_sampling_for(req.creativity),
            state,
        ),
        daemon=True,
    )
    thread.start()

    asyncio.create_task(_bg_flush_task(question_id, state))

    async def sse_iter():
        yield f"event: init\ndata: {json.dumps({'question_id': question_id})}\n\n"

        cursor = 0
        while True:
            new_deltas, cursor = state.get_new_deltas(cursor)
            for delta in new_deltas:
                yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

            content, done, error, response_id = state.snapshot()
            if done:
                new_deltas, cursor = state.get_new_deltas(cursor)
                for delta in new_deltas:
                    yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

                if error:
                    yield f"event: error\ndata: {json.dumps({'error': error})}\n\n"
                else:
                    final = {
                        "question_id": question_id,
                        "content": content.strip(),
                        "position": req.position,
                        "difficulty": req.difficulty or "medium",
                        "question_type": QuestionType.TECHNICAL,
                        "expected_keywords": ["depth", "understanding", "follow-up"],
                        "created_at": created_at.isoformat(),
                        "response_id": response_id,
                        "is_follow_up": True,
                        "follow_up_number": req.follow_up_number,
                    }
                    yield f"event: final\ndata: {json.dumps(final)}\n\n"
                yield "event: end\ndata: {}\n\n"
                break

            await asyncio.sleep(0.05)

    return StreamingResponse(sse_iter(), media_type="text/event-stream")


@router.post("/generate/resume/stream")
async def generate_resume_question_stream(
    req: ResumeDrillQuestionRequest, db: AsyncSession = Depends(get_db)
):
    """Generate a resume-project drilling question, streamed via SSE."""
    resume = await db.scalar(
        select(models.Resume).where(
            models.Resume.id == req.resume_id,
            models.Resume.user_id == req.user_id,
        )
    )
    if not resume:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found")

    project = req.project.model_dump()
    keywords = list(dict.fromkeys(req.project.tech_stack + req.project.evidence[:4]))
    if not keywords:
        keywords = ["resume", "project", "evidence"]

    prompt = (
        f"Position: {req.position}, Difficulty: {req.difficulty}\n"
        f"Resume filename: {resume.filename}\n"
        f"Project to drill: {json.dumps(project, ensure_ascii=False)}\n"
        f"Resume context excerpt:\n{resume.content_text[:6000]}\n\n"
        f"This is point {req.point_number} of {req.point_count} for this project, "
        f"question {req.question_number} of {req.questions_per_project} overall.\n"
        "Generate exactly one natural interview question. It should sound like a real interviewer "
        "speaking in one turn, not a written checklist. Pick one concrete angle only: implementation "
        "details, a technical tradeoff, ownership, metrics, a failure mode, or evidence behind one "
        "resume claim. Do not include multiple subquestions, numbered lists, bullets, or 'please explain "
        "A, B, C, and D' wording. Return only that one question." + _lang_prompt(req.language)
    )
    instructions = (
        "You are a demanding but constructive technical interviewer. Drill into resume project claims "
        "with specific, evidence-seeking questions. Ask one short, conversational question at a time. "
        "Avoid insults, lists, and generic prompts." + _lang_system(req.language)
    )

    question_id = str(uuid.uuid4())
    question = models.Question(
        id=question_id,
        content="",
        position=req.position,
        difficulty=req.difficulty or "medium",
        question_type=QuestionType.TECHNICAL,
        expected_keywords=keywords,
        status=QuestionStatus.GENERATING,
        session_id=req.session_id,
    )
    db.add(question)
    await db.commit()
    created_at = question.created_at or datetime.now(UTC)

    state = _GenerationState()
    thread = threading.Thread(
        target=_run_llm_stream_in_thread,
        args=(
            req.openai_api_key,
            req.api_provider,
            req.openai_model,
            instructions,
            prompt,
            500,
            *_sampling_for(req.creativity),
            state,
        ),
        daemon=True,
    )
    thread.start()
    asyncio.create_task(_bg_flush_task(question_id, state))

    async def sse_iter():
        yield f"event: init\ndata: {json.dumps({'question_id': question_id})}\n\n"
        cursor = 0
        while True:
            new_deltas, cursor = state.get_new_deltas(cursor)
            for delta in new_deltas:
                yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

            content, done, error, response_id = state.snapshot()
            if done:
                new_deltas, cursor = state.get_new_deltas(cursor)
                for delta in new_deltas:
                    yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

                if error:
                    yield f"event: error\ndata: {json.dumps({'error': error})}\n\n"
                else:
                    final = {
                        "question_id": question_id,
                        "content": content.strip(),
                        "position": req.position,
                        "difficulty": req.difficulty or "medium",
                        "question_type": QuestionType.TECHNICAL,
                        "expected_keywords": keywords,
                        "created_at": created_at.isoformat(),
                        "response_id": response_id,
                    }
                    yield f"event: final\ndata: {json.dumps(final)}\n\n"
                yield "event: end\ndata: {}\n\n"
                break

            await asyncio.sleep(0.05)

    return StreamingResponse(sse_iter(), media_type="text/event-stream")


@router.post("/generate/resume/followup/stream")
async def generate_resume_followup_stream(
    req: ResumeDrillFollowUpRequest, db: AsyncSession = Depends(get_db)
):
    """Generate a resume-project follow-up question, streamed via SSE."""
    resume = await db.scalar(
        select(models.Resume).where(
            models.Resume.id == req.resume_id,
            models.Resume.user_id == req.user_id,
        )
    )
    if not resume:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found")

    project = req.project.model_dump()
    conversation_text = ""
    for entry in req.conversation_history:
        label = "Interviewer" if entry.role == "interviewer" else "Candidate"
        conversation_text += f"{label}: {entry.content}\n\n"

    keywords = list(dict.fromkeys(req.project.tech_stack + ["depth", "ownership", "tradeoffs"]))
    should_shift_topic = req.force_new_topic or req.topic_depth > req.followups_per_point
    topic_strategy = (
        "Shift to a different important aspect of this project that has not been the focus of the "
        "current local thread. Start a new point from the same project instead of continuing the same "
        "metric, threshold, validation, implementation-detail, or ownership line unless the project has "
        "no other meaningful claims."
        if should_shift_topic
        else "Stay close to the candidate's last answer for this one follow-up, but do not ask more than "
        "one concrete detail."
    )
    prompt = (
        f"Position: {req.position}, Difficulty: {req.difficulty}\n"
        f"Project being drilled: {json.dumps(project, ensure_ascii=False)}\n"
        f"Original question: {req.original_question}\n\n"
        f"Conversation so far:\n{conversation_text}\n"
        f"This is point {req.point_number} of {req.point_count} for this project, "
        f"question {req.question_number} of {req.questions_per_project} overall.\n"
        f"Each point allows {req.followups_per_point} follow-up rounds before shifting.\n"
        f"Topic strategy: {topic_strategy}\n"
        "Generate exactly one natural follow-up question. Ask about one concrete thing only: a mechanism, "
        "number, decision, debugging detail, architecture tradeoff, or personal ownership. If the topic "
        "strategy says to shift, choose a new angle from the same project instead of continuing the same "
        "line of questioning. Do not include multiple subquestions, numbered lists, bullets, or broad "
        "checklist phrasing. Return only that one question." + _lang_prompt(req.language)
    )
    instructions = (
        "You are a demanding but constructive interviewer conducting a resume project drill. "
        "A good rhythm is one main question, one or two follow-ups on that local topic, then a new angle "
        "within the same project. Ask one short, conversational question at a time."
        + _lang_system(req.language)
    )

    question_id = str(uuid.uuid4())
    question = models.Question(
        id=question_id,
        content="",
        position=req.position,
        difficulty=req.difficulty or "medium",
        question_type=QuestionType.TECHNICAL,
        expected_keywords=keywords,
        status=QuestionStatus.GENERATING,
        session_id=req.session_id,
    )
    db.add(question)
    await db.commit()
    created_at = question.created_at or datetime.now(UTC)

    state = _GenerationState()
    thread = threading.Thread(
        target=_run_llm_stream_in_thread,
        args=(
            req.openai_api_key,
            req.api_provider,
            req.openai_model,
            instructions,
            prompt,
            650,
            *_sampling_for(req.creativity),
            state,
        ),
        daemon=True,
    )
    thread.start()
    asyncio.create_task(_bg_flush_task(question_id, state))

    async def sse_iter():
        yield f"event: init\ndata: {json.dumps({'question_id': question_id})}\n\n"
        cursor = 0
        while True:
            new_deltas, cursor = state.get_new_deltas(cursor)
            for delta in new_deltas:
                yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

            content, done, error, response_id = state.snapshot()
            if done:
                new_deltas, cursor = state.get_new_deltas(cursor)
                for delta in new_deltas:
                    yield f"event: content\ndata: {json.dumps({'delta': delta})}\n\n"

                if error:
                    yield f"event: error\ndata: {json.dumps({'error': error})}\n\n"
                else:
                    final = {
                        "question_id": question_id,
                        "content": content.strip(),
                        "position": req.position,
                        "difficulty": req.difficulty or "medium",
                        "question_type": QuestionType.TECHNICAL,
                        "expected_keywords": keywords,
                        "created_at": created_at.isoformat(),
                        "response_id": response_id,
                        "is_follow_up": True,
                    }
                    yield f"event: final\ndata: {json.dumps(final)}\n\n"
                yield "event: end\ndata: {}\n\n"
                break

            await asyncio.sleep(0.05)

    return StreamingResponse(sse_iter(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# Non-streaming generation
# ---------------------------------------------------------------------------


@router.post("/generate", response_model=GenerateQuestionResponse)
async def generate_question(
    request: GenerateQuestionRequest, db: AsyncSession = Depends(get_db)
) -> GenerateQuestionResponse:
    """Generate a new interview question"""
    try:
        question_data = await generate_ai_question(
            request.position,
            request.difficulty.value if request.difficulty else "medium",
            request.question_type,
            request.openai_api_key,
            request.language,
            request.openai_model,
            request.creativity,
            request.job_description,
            request.code_question_mode,
            request.api_provider,
        )

        question = models.Question(
            content=question_data.content,
            position=question_data.position,
            difficulty=question_data.difficulty,
            question_type=question_data.question_type,
            expected_keywords=question_data.expected_keywords,
            status=QuestionStatus.COMPLETED,
            session_id=request.session_id,
        )

        db.add(question)
        await db.commit()
        await db.refresh(question)

        return GenerateQuestionResponse(
            question_id=str(question.id),
            content=question.content or "",
            position=question.position or "",
            difficulty=question.difficulty or "",
            question_type=request.question_type or QuestionType.TECHNICAL,
            expected_keywords=question.expected_keywords or [],
            created_at=question.created_at or datetime.now(UTC),
        )

    except HTTPException:
        raise
    except AuthenticationError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid API key: {e.message}",
        )
    except BadRequestError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Model request rejected: {e.message}",
        )
    except RateLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded: {e.message}",
        )
    except APIStatusError as e:
        raise HTTPException(
            status_code=e.status_code if 400 <= e.status_code < 600 else status.HTTP_502_BAD_GATEWAY,
            detail=f"LLM provider error: {e.message}",
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate question: {str(e)}",
        )


# ---------------------------------------------------------------------------
# Recovery endpoints
# ---------------------------------------------------------------------------


@router.get("/recover")
async def recover_questions(
    session_id: str = Query(...),
    include_completed: bool = Query(False),
    db: AsyncSession = Depends(get_db),
) -> list[RecoverableQuestionResponse]:
    """Find questions for a session. By default only interrupted/generating; pass include_completed=true to get all."""
    if include_completed:
        status_filter = or_(
            models.Question.status == QuestionStatus.GENERATING,
            models.Question.status == QuestionStatus.INTERRUPTED,
            models.Question.status == QuestionStatus.COMPLETED,
        )
    else:
        status_filter = or_(
            models.Question.status == QuestionStatus.GENERATING,
            models.Question.status == QuestionStatus.INTERRUPTED,
        )
    stmt = (
        select(models.Question)
        .where(
            models.Question.session_id == session_id,
            status_filter,
        )
        .order_by(models.Question.created_at.asc())
    )
    result = await db.execute(stmt)
    questions = result.scalars().all()

    return [
        RecoverableQuestionResponse(
            question_id=str(q.id),
            content=q.content or "",
            status=q.status or "completed",
            position=q.position,
            difficulty=q.difficulty or "medium",
            question_type=q.question_type or "technical",
            created_at=q.created_at or datetime.now(UTC),
        )
        for q in questions
    ]


@router.post("/{question_id}/discard")
async def discard_question(
    question_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Discard an interrupted question."""
    stmt = (
        update(models.Question).where(models.Question.id == question_id).values(status="discarded")
    )
    await db.execute(stmt)
    await db.commit()
    return {"message": "Question discarded"}


# ---------------------------------------------------------------------------
# Other endpoints
# ---------------------------------------------------------------------------


@router.get("/categories", response_model=QuestionCategoriesResponse)
async def get_question_categories(db: AsyncSession = Depends(get_db)):
    """Get available question categories and positions"""
    try:
        # Get positions with question counts
        positions_query = select(
            models.Question.position, func.count(models.Question.id).label("count")
        ).group_by(models.Question.position)

        positions_result = await db.execute(positions_query)
        positions_data = positions_result.fetchall()

        positions = [
            QuestionCategory(value=pos[0], label=pos[0].title(), question_count=pos[1])
            for pos in positions_data
        ]

        # Get question types with counts
        question_types_query = (
            select(
                models.Question.position,
                models.Question.question_type,
                func.count(models.Question.id).label("count"),
            )
            .where(models.Question.question_type.isnot(None))
            .group_by(models.Question.position, models.Question.question_type)
        )

        question_types_result = await db.execute(question_types_query)
        question_types_data = question_types_result.fetchall()

        question_types = [
            TopicCount(position=qt[0], question_type=qt[1], count=qt[2])
            for qt in question_types_data
        ]

        return QuestionCategoriesResponse(positions=positions, question_types=question_types)

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get categories: {str(e)}",
        )


@router.get("/{question_id}", response_model=QuestionOut)
async def get_question(question_id: str, db: AsyncSession = Depends(get_db)):
    """Get a specific question by ID"""
    stmt = select(models.Question).where(models.Question.id == question_id)
    result = await db.execute(stmt)
    question = result.scalar_one_or_none()

    if not question:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found")

    return question
