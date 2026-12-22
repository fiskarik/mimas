"""Authenticated server-side bridge for Yandex Speech Realtime interviews.

The assessment engine owns questions, answers, and evaluation. Realtime is used
only for speech transcription and speaking the current persisted question.
Two upstream sockets prevent VAD-triggered replies from becoming interview turns.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import AsyncExitStack
from decimal import Decimal
import json
import logging
import os
import re
import time
from uuid import uuid4
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from ai_core.interview.schemas import CandidateAnswer
from ai_core.llm.base import ProviderError
from ai_core.interview.state import InterviewState, Phase
from backend.yandex_budget import BudgetExceeded, YandexBudget

LOGGER = logging.getLogger(__name__)
SAMPLE_RATE = 44100
PCM_BYTES_PER_SECOND = SAMPLE_RATE * 2
MAX_AUDIO_CHUNK_BYTES = PCM_BYTES_PER_SECOND * 2
# Push-to-talk commits one complete answer on release. No server VAD timer
# may turn a thinking pause into an incomplete answer. Realtime recognition
# normally answers within a second; after this wait SpeechKit transcribes the
# same held audio instead (Yandex realtime STT has failed and cut answers short).
TRANSCRIPTION_TIMEOUT_SECONDS = 8.0
MAX_FALLBACK_AUDIO_BYTES = PCM_BYTES_PER_SECOND * 120
# Provider output deltas are not microphone frames: one delta can contain
# several seconds of speech. Bound it separately, then forward small frames.
MAX_TTS_DELTA_BYTES = 8 * 1024 * 1024
TTS_DOWNSTREAM_CHUNK_BYTES = PCM_BYTES_PER_SECOND // 2
AUDIO_WINDOW_BYTES = PCM_BYTES_PER_SECOND * 60
# See https://aistudio.yandex.ru/ru/docs/ai-studio/pricing . Both audio
# directions and text tokens are included in the conservative reservation.
INPUT_AUDIO_RUB_PER_SECOND = Decimal('0.0264')
OUTPUT_AUDIO_RUB_PER_SECOND = Decimal('0.0203')
INPUT_TEXT_RUB_PER_TOKEN = Decimal('0.0003')
OUTPUT_TEXT_RUB_PER_TOKEN = Decimal('0.0005')
WINDOW_RESERVATION_RUB = Decimal('10.00')
VOICE_MODEL = 'speech-realtime-deepseek-v4-flash'
VOICE_FALLBACK_MODEL = 'speech-realtime-260528'
VOICE_INSTRUCTIONS = (
    'Ты голос профессионального интервью Aitne. На каждый текстовый запрос '
    'произноси только сам вопрос дословно. Не отвечай на него, не пересказывай, '
    'не добавляй вступления, подсказки, оценки или завершающие фразы. '
    'Говори на языке вопроса.'
)
STT_INSTRUCTIONS = (
    'Точно распознавай речь кандидата. Не отвечай ему и не подсказывай. '
    'Вопросы и оценку ведёт другое приложение.'
)


class VoiceProtocolError(Exception):
    pass


class VoiceTransientUpstreamError(VoiceProtocolError):
    pass


def _provider_error_code(event: dict) -> str:
    """Keep diagnostics useful without logging transcripts or provider payloads."""
    error = event.get('error')
    if not isinstance(error, dict):
        return 'unknown'
    value = str(error.get('code') or error.get('type') or 'unknown')
    return value if re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value) else 'other'


def _provider_close_reason(exc: ConnectionClosed) -> str:
    value = str(getattr(getattr(exc, 'rcvd', None), 'reason', ''))
    return value if re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value) else 'other'


async def _open_yandex_channel(stack: AsyncExitStack, url: str, headers: dict,
                               *, transcribe: bool, max_size: int):
    """Do not announce readiness until Yandex accepts the session settings."""
    channel = 'stt' if transcribe else 'tts'
    urls = (url, url.replace('/' + VOICE_MODEL, '/' + VOICE_FALLBACK_MODEL))
    for attempt, candidate_url in enumerate(urls):
        context = connect(candidate_url, additional_headers=headers, ping_interval=20,
                          open_timeout=15, close_timeout=2, max_size=max_size)
        stream = None
        try:
            stream = await context.__aenter__()
            await stream.send(json.dumps(_session_update(transcribe=transcribe),
                                         ensure_ascii=False))
            for _ in range(5):
                packet = await asyncio.wait_for(stream.recv(), timeout=10)
                event = json.loads(packet)
                if event.get('type') == 'session.updated':
                    stack.push_async_exit(context.__aexit__)
                    return stream
                if event.get('type') == 'error':
                    code = _provider_error_code(event)
                    if code in ('upstream_unavailable', 'server_error'):
                        raise VoiceTransientUpstreamError(code)
                    raise VoiceProtocolError(
                        'Не удалось настроить голосовой сервис (' + code + ').')
            raise VoiceProtocolError('Голосовой сервис не подтвердил подключение.')
        except (ConnectionClosed, TimeoutError, OSError, VoiceTransientUpstreamError) as exc:
            LOGGER.warning('Yandex voice %s model=%s connection failed: %s code=%s reason=%s',
                           channel, VOICE_MODEL if attempt == 0 else VOICE_FALLBACK_MODEL,
                           type(exc).__name__,
                           getattr(getattr(exc, 'rcvd', None), 'code', None),
                           _provider_close_reason(exc) if isinstance(exc, ConnectionClosed)
                           else str(exc) if isinstance(exc, VoiceTransientUpstreamError)
                           else 'none')
            if stream is not None:
                await context.__aexit__(None, None, None)
            if attempt:
                raise VoiceProtocolError(
                    'Голосовой сервис временно недоступен. Подключитесь повторно.') from exc
            await asyncio.sleep(1)
        except Exception:
            if stream is not None:
                await context.__aexit__(None, None, None)
            raise


class VoiceSpend:
    """One 60-second audio allowance at a time, reserved before media flows."""

    def __init__(self, budget: YandexBudget):
        self.budget = budget
        self.reservation: str | None = None
        self.input_bytes = 0
        self.output_bytes = 0
        self.input_text_tokens = 0
        self.output_text_tokens = 0
        self.used_provider = False
        self.lock = asyncio.Lock()

    def _actual(self) -> Decimal:
        return (
            Decimal(self.input_bytes) / PCM_BYTES_PER_SECOND * INPUT_AUDIO_RUB_PER_SECOND
            + Decimal(self.output_bytes) / PCM_BYTES_PER_SECOND * OUTPUT_AUDIO_RUB_PER_SECOND
            + Decimal(self.input_text_tokens) * INPUT_TEXT_RUB_PER_TOKEN
            + Decimal(self.output_text_tokens) * OUTPUT_TEXT_RUB_PER_TOKEN
        )

    def _usage(self, uncertain: bool = False) -> dict:
        return {
            'input_audio_seconds': round(self.input_bytes / PCM_BYTES_PER_SECOND, 2),
            'output_audio_seconds': round(self.output_bytes / PCM_BYTES_PER_SECOND, 2),
            'input_text_tokens': self.input_text_tokens,
            'output_text_tokens': self.output_text_tokens,
            'estimate': True,
            'uncertain': uncertain,
        }

    def _settle(self, uncertain: bool = False):
        if self.reservation is None:
            return
        if not self.used_provider:
            self.budget.release(self.reservation)
        else:
            actual = max(self._actual(), Decimal('0.05'))
            if uncertain:
                # The upstream may have charged for frames whose receipt was lost.
                actual = max(actual, WINDOW_RESERVATION_RUB)
            self.budget.settle(self.reservation, actual, self._usage(uncertain))
        self.reservation = None

    async def start(self):
        async with self.lock:
            self.reservation = self.budget.reserve(
                'speech_realtime', 'voice_interview', WINDOW_RESERVATION_RUB)

    async def audio(self, direction: str, size: int):
        async with self.lock:
            if self.reservation is None:
                raise VoiceProtocolError('Голосовая сессия не запущена.')
            old = self.input_bytes if direction == 'input' else self.output_bytes
            if old + size > AUDIO_WINDOW_BYTES:
                self._settle()
                self.reservation = self.budget.reserve(
                    'speech_realtime', 'voice_interview', WINDOW_RESERVATION_RUB)
                self.input_bytes = self.output_bytes = 0
                self.input_text_tokens = self.output_text_tokens = 0
            if direction == 'input':
                self.input_bytes += size
            else:
                self.output_bytes += size
            self.used_provider = True

    async def usage(self, response: dict):
        usage = response.get('usage') or {}
        input_details = usage.get('input_token_details') or {}
        output_details = usage.get('output_token_details') or {}
        async with self.lock:
            self.input_text_tokens += max(0, int(input_details.get('text_tokens', usage.get('input_tokens')) or 0))
            self.output_text_tokens += max(0, int(output_details.get('text_tokens', usage.get('output_tokens')) or 0))
            if usage:
                self.used_provider = True

    async def finish(self, uncertain: bool = False):
        async with self.lock:
            self._settle(uncertain)


def _session_update(*, transcribe: bool) -> dict:
    return {
        'type': 'session.update',
        'session': {
            'type': 'realtime',
            'instructions': STT_INSTRUCTIONS if transcribe else VOICE_INSTRUCTIONS,
            'output_modalities': ['text'] if transcribe else ['audio'],
            'max_output_tokens': 64 if transcribe else 256,
            'audio': {
                'input': {
                    'format': {'type': 'audio/pcm', 'rate': SAMPLE_RATE},
                    **({'languages': ['ru-RU']} if transcribe else {}),
                    'turn_detection': None,
                },
                'output': {
                    'format': {'type': 'audio/pcm', 'rate': SAMPLE_RATE},
                    'voice': 'dasha',
                },
            },
        },
    }


def _question_prompt(question: str) -> dict:
    # Questions may contain arbitrary words. JSON quoting keeps the source text
    # explicit, while the session instruction asks the model to speak it exactly.
    return {
        'type': 'conversation.item.create',
        'item': {
            'type': 'message',
            'role': 'user',
            'content': [{
                'type': 'input_text',
                'text': 'Произнеси дословно текст вопроса из поля question: '
                        + json.dumps({'question': question}, ensure_ascii=False),
            }],
        },
    }


def _audio_bytes(encoded: str, *, max_bytes: int = MAX_AUDIO_CHUNK_BYTES) -> bytes:
    if not isinstance(encoded, str) or len(encoded) > ((max_bytes + 2) // 3) * 4:
        raise VoiceProtocolError('Слишком большой фрагмент звука.')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise VoiceProtocolError('Неверный формат звука.') from None
    if not raw or len(raw) % 2 or len(raw) > max_bytes:
        raise VoiceProtocolError('Неверный размер фрагмента звука.')
    return raw


def _tts_audio_chunks(encoded: str):
    """Validate a provider delta and yield browser-sized, PCM-aligned frames."""
    raw = _audio_bytes(encoded, max_bytes=MAX_TTS_DELTA_BYTES)
    for offset in range(0, len(raw), TTS_DOWNSTREAM_CHUNK_BYTES):
        chunk = raw[offset:offset + TTS_DOWNSTREAM_CHUNK_BYTES]
        yield chunk, base64.b64encode(chunk).decode('ascii')


def _transcription_timeout_seconds(audio_bytes: int) -> float:
    # A long held answer can take longer to transcribe after commit. This only
    # bounds provider failure; successful transcripts are submitted immediately.
    return min(20.0, TRANSCRIPTION_TIMEOUT_SECONDS
               + 0.1 * audio_bytes / PCM_BYTES_PER_SECOND)


def _looks_cut_short(transcript: str, audio_bytes: int) -> bool:
    """Realtime recognition has returned only the first phrase of a long held answer."""
    # Speech is about two words a second; under one word per two seconds the
    # transcript most likely lost part of the answer (seen: 5 s of speech -> 2 words).
    seconds = audio_bytes / PCM_BYTES_PER_SECOND
    return not transcript or (seconds >= 4 and len(transcript.split()) < seconds / 2)


async def _speechkit_transcript(database, pcm: bytes) -> str:
    """Recognize a held answer with SpeechKit when realtime recognition fails; '' if it cannot."""
    from backend.yandex_services import YandexServiceError, configured_yandex_services
    try:
        return (await configured_yandex_services(database).transcribe_pcm(pcm, SAMPLE_RATE)).strip()
    except (YandexServiceError, BudgetExceeded, ValueError) as exc:
        LOGGER.warning('SpeechKit fallback failed: %s', getattr(exc, 'code', type(exc).__name__))
        return ''


def _spoken_matches_question(spoken: str, question: str) -> bool:
    # Speech transcripts often spell technical terms phonetically. Reject only
    # a clearly different utterance; the persisted engine question stays truth.
    from difflib import SequenceMatcher
    import re
    roman = {
        'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo',
        'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
        'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
        'ф': 'f', 'х': 'kh', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'shch',
        'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
    }
    def normalized(value: str):
        letters = ''.join(re.findall(r'\w+', value.casefold(), flags=re.UNICODE))
        return ''.join(roman.get(char, char) for char in letters)
    return SequenceMatcher(None, normalized(spoken), normalized(question)).ratio() >= 0.65


def register_voice_route(app: FastAPI, database, load, public_view, submit_answer,
                         expire_if_due=None):
    active: dict[str, WebSocket] = {}

    @app.websocket('/api/ai/sessions/{iid}/voice')
    async def voice_interview(websocket: WebSocket, iid: str):
        await websocket.accept()
        send_lock = asyncio.Lock()

        async def send(payload: dict):
            async with send_lock:
                await websocket.send_json(payload)

        try:
            auth = await asyncio.wait_for(websocket.receive_json(), timeout=15)
            if not isinstance(auth, dict) or auth.get('type') != 'auth':
                raise VoiceProtocolError('Подключение к интервью не подтверждено.')
            token = auth.get('token')
            if not isinstance(token, str) or len(token) > 512:
                raise VoiceProtocolError('Ссылка на интервью недействительна.')
            if expire_if_due is not None:
                completed = await expire_if_due(iid, token)
                if completed is not None:
                    await send({'type': 'state', 'session': completed})
                    await websocket.close()
                    return
            row = load(iid, token)
            state = InterviewState.model_validate_json(row.state)
            if row.pending or state.pending_answer:
                pending = CandidateAnswer.model_validate_json(
                    row.pending or state.pending_answer.model_dump_json())
                await submit_answer(iid, pending, token)
                row = load(iid, token)
                state = InterviewState.model_validate_json(row.state)
            if state.phase != Phase.WAITING_FOR_ANSWER:
                raise VoiceProtocolError('Сначала запустите или восстановите интервью.')
            if not state.questions:
                raise VoiceProtocolError('В интервью пока нет вопроса.')
            api_key = os.getenv('YANDEX_API_KEY', '')
            folder_id = os.getenv('YANDEX_FOLDER_ID', '')
            if not api_key or not folder_id:
                raise VoiceProtocolError('Голосовая модель сейчас не настроена.')
            spend = VoiceSpend(YandexBudget(database))
            await spend.start()
            previous = active.get(iid)
            if previous and previous is not websocket:
                await previous.close(code=4000)
            active[iid] = websocket
        except WebSocketDisconnect:
            return
        except (HTTPException, VoiceProtocolError, BudgetExceeded, ProviderError, ValueError, asyncio.TimeoutError) as exc:
            if 'spend' in locals():
                await spend.finish()
            message = ('Месячный лимит AI исчерпан.' if isinstance(exc, BudgetExceeded)
                       else 'AI временно недоступен. Ответ сохранён; повторите подключение.'
                       if isinstance(exc, ProviderError)
                       else str(getattr(exc, 'detail', exc)))
            try:
                await send({'type': 'error', 'message': message})
                await websocket.close(code=4401)
            except (RuntimeError, WebSocketDisconnect):
                pass
            return

        failed = False
        connected = False
        deadline_at = row.started + min(state.limits.time_budget_seconds, 1200)
        model_uri = f'gpt://{quote(folder_id, safe="")}/{VOICE_MODEL}'
        upstream_url = f'wss://ai.api.cloud.yandex.net/v1/realtime/openai?model={model_uri}'
        headers = {'Authorization': f'Api-Key {api_key}'}

        try:
            async with AsyncExitStack() as upstream_stack:
                # Realtime can concatenate all committed audio on a connection,
                # even after conversation.item.delete. Give each held answer its
                # own channel. Keep the question audio and browser sockets alive.
                stt_stack = await upstream_stack.enter_async_context(AsyncExitStack())

                async def open_stt():
                    return await _open_yandex_channel(
                        stt_stack, upstream_url, headers,
                        transcribe=True, max_size=2 * 1024 * 1024)

                stt = await open_stt()
                tts = await _open_yandex_channel(
                    upstream_stack, upstream_url, headers,
                    transcribe=False, max_size=12 * 1024 * 1024)
                connected = True
                tts_send_lock = asyncio.Lock()
                current_question = state.questions[-1]
                speaking = False
                listening = False
                awaiting_playback = False
                spoken_question: str | None = None
                answer_ready = asyncio.Event()
                answer_held = False
                answer_audio_bytes = 0
                answer_audio = bytearray()

                async def stt_send(payload: dict):
                    nonlocal stt
                    if stt is None:
                        return
                    try:
                        await stt.send(json.dumps(payload, ensure_ascii=False))
                    except (ConnectionClosed, OSError):
                        # Keep buffering the current answer for SpeechKit.
                        stt = None

                async def tts_send(payload: dict):
                    async with tts_send_lock:
                        await tts.send(json.dumps(payload, ensure_ascii=False))

                async def speak(question):
                    nonlocal current_question, speaking, listening, spoken_question, awaiting_playback
                    nonlocal answer_held, answer_audio_bytes
                    answer_held = False
                    answer_audio_bytes = 0
                    answer_audio.clear()
                    current_question = question
                    speaking = True
                    listening = False
                    awaiting_playback = False
                    spoken_question = None
                    await send({'type': 'transcript', 'speaker': 'mimas', 'text': question.text})
                    await tts_send(_question_prompt(question.text))
                    await tts_send({'type': 'response.create'})

                await send({'type': 'ready', 'sample_rate': SAMPLE_RATE})
                await send({'type': 'state', 'session': public_view(row)})
                await speak(current_question)

                async def receive_client():
                    nonlocal speaking, listening, awaiting_playback, stt
                    nonlocal answer_held, answer_audio_bytes
                    while True:
                        try:
                            event = await asyncio.wait_for(websocket.receive_json(), timeout=30)
                        except asyncio.TimeoutError:
                            continue
                        if not isinstance(event, dict):
                            raise VoiceProtocolError('Неверное сообщение голосового интервью.')
                        kind = event.get('type')
                        if kind == 'stop':
                            return
                        if kind == 'playback_done':
                            if awaiting_playback:
                                awaiting_playback, listening = False, True
                            continue
                        if kind == 'interrupt':
                            if speaking:
                                speaking, listening, awaiting_playback = False, False, True
                                await tts_send({'type': 'response.cancel'})
                                await send({'type': 'speech_stopped'})
                            continue
                        if kind == 'start_answer':
                            if listening and not answer_held:
                                answer_held = True
                                answer_audio_bytes = 0
                                answer_audio.clear()
                                if stt is None:
                                    try:
                                        stt = await open_stt()
                                    except VoiceProtocolError:
                                        LOGGER.warning('Realtime STT unavailable, using SpeechKit')
                            continue
                        if kind == 'finish_answer':
                            if listening and answer_held:
                                answer_held = False
                                if not answer_audio_bytes:
                                    await send({'type': 'answer_retry', 'message':
                                                'Не услышал ответ. Удерживайте кнопку и повторите.'})
                                    continue
                                listening = False
                                answer_ready.set()
                            continue
                        if kind != 'audio':
                            raise VoiceProtocolError('Неизвестное сообщение голосового интервью.')
                        raw = _audio_bytes(event.get('audio'))
                        if not listening or not answer_held:
                            continue
                        await spend.audio('input', len(raw))
                        await stt_send({'type': 'input_audio_buffer.append',
                                        'audio': event['audio']})
                        answer_audio_bytes += len(raw)
                        answer_audio.extend(raw[:max(0, MAX_FALLBACK_AUDIO_BYTES - len(answer_audio))])

                async def recognize_answer() -> str | None:
                    # No VAD timer can commit a pause. Only release requests a
                    # transcript. Yandex requires response.create after commit.
                    await stt_send({'type': 'input_audio_buffer.commit'})
                    await stt_send({'type': 'response.create'})
                    pending_id = None
                    cancel_id = 'aitne-cancel-' + uuid4().hex
                    while stt is not None:
                        event = json.loads(await stt.recv())
                        kind = event.get('type')
                        if kind == 'input_audio_buffer.committed':
                            # Yandex may give the ID only with the transcript.
                            pending_id = event.get('item_id') or ''
                        elif kind == 'response.created':
                            payload = {'type': 'response.cancel', 'event_id': cancel_id}
                            response_id = (event.get('response') or {}).get('id')
                            if isinstance(response_id, str):
                                payload['response_id'] = response_id
                            await stt_send(payload)
                        elif kind == 'response.done':
                            await spend.usage(event.get('response') or {})
                        elif kind in ('conversation.item.input_audio_transcription.completed',
                                      'conversation.item.input_audio_transcription.failed'):
                            item_id = event.get('item_id')
                            if not isinstance(item_id, str) or pending_id not in ('', item_id):
                                continue
                            if kind.endswith('.failed'):
                                return None
                            return (event.get('transcript') or '').strip()
                        elif kind == 'error':
                            error = event.get('error')
                            if isinstance(error, dict) and error.get('event_id') == cancel_id:
                                continue
                            LOGGER.warning('Yandex voice stt error: code=%s', _provider_error_code(event))
                            return None
                    return None

                async def deliver(transcript: str):
                    nonlocal listening
                    if len(transcript) > 16000:
                        raise VoiceProtocolError('Ответ слишком длинный. Подключитесь заново и повторите его короче.')
                    listening = False
                    await send({'type': 'transcript', 'speaker': 'candidate', 'text': transcript})
                    try:
                        result = await submit_answer(
                            iid, CandidateAnswer(question_id=current_question.id, text=transcript), token)
                    except (HTTPException, BudgetExceeded, ProviderError) as exc:
                        # The answer endpoint checkpoints the transcript before
                        # provider I/O. Reconnect can resume a pending answer.
                        await send({'type': 'error', 'message': ('AI временно недоступен. Ответ сохранён.'
                                                               if isinstance(exc, ProviderError) else
                                                               str(getattr(exc, 'detail', exc)))})
                        raise VoiceProtocolError('Ответ сохранён. Подключитесь заново для продолжения.') from exc
                    await send({'type': 'state', 'session': result})
                    if result.get('phase') == Phase.WAITING_FOR_ANSWER and result.get('current_question'):
                        fresh = load(iid, token)
                        await speak(InterviewState.model_validate_json(fresh.state).questions[-1])
                    else:
                        await send({'type': 'speech_stopped'})

                async def receive_stt():
                    nonlocal stt, listening
                    while True:
                        await answer_ready.wait()
                        answer_ready.clear()
                        try:
                            transcript = await asyncio.wait_for(
                                recognize_answer(), timeout=_transcription_timeout_seconds(answer_audio_bytes))
                        except (TimeoutError, ConnectionClosed, OSError, StopAsyncIteration):
                            transcript = None
                        finally:
                            stt = None
                            await stt_stack.aclose()
                        if (_looks_cut_short(transcript or '', answer_audio_bytes)
                                and len(answer_audio) == answer_audio_bytes):
                            recovered = await _speechkit_transcript(database, bytes(answer_audio))
                            if len(recovered.split()) > len((transcript or '').split()):
                                transcript = recovered
                        if transcript is None:
                            raise VoiceProtocolError('Распознавание не удалось. Подключитесь заново и повторите ответ.')
                        if not transcript:
                            listening = True
                            await send({'type': 'answer_retry', 'message':
                                        'Речь не удалось распознать. Удерживайте кнопку и повторите.'})
                            continue
                        await deliver(transcript)

                async def receive_tts():
                    nonlocal speaking, listening, spoken_question, awaiting_playback
                    async for packet in tts:
                        event = json.loads(packet)
                        kind = event.get('type')
                        if kind == 'response.output_audio.delta' and speaking:
                            audio = event.get('delta')
                            if isinstance(audio, str):
                                for chunk, encoded in _tts_audio_chunks(audio):
                                    await spend.audio('output', len(chunk))
                                    await send({'type': 'audio', 'audio': encoded})
                        elif kind == 'response.output_audio_transcript.done':
                            spoken_question = event.get('transcript')
                        elif kind == 'response.done':
                            response = event.get('response') or {}
                            await spend.usage(response)
                            if speaking:
                                if spoken_question and not _spoken_matches_question(spoken_question, current_question.text):
                                    raise VoiceProtocolError('Озвученный вопрос отличается от текста. Подключитесь заново.')
                                speaking, listening, awaiting_playback = False, False, True
                                await send({'type': 'speech_stopped'})
                            status = (event.get('response') or {}).get('status')
                            if status in ('failed', 'incomplete'):
                                raise VoiceProtocolError('Не удалось озвучить вопрос. Подключитесь заново.')
                        elif kind == 'error':
                            LOGGER.warning('Yandex voice tts error: code=%s',
                                           _provider_error_code(event))
                            raise VoiceProtocolError('Озвучивание временно недоступно.')
                    raise VoiceProtocolError('Соединение с озвучиванием прервалось.')

                async def expire_at_deadline():
                    # The event loop may wake just before the wall-clock deadline.
                    # Let the persistent expiry check decide after a short grace.
                    await asyncio.sleep(max(0, deadline_at - time.time()) + 0.02)
                    if expire_if_due is not None:
                        for _ in range(10):
                            completed = await expire_if_due(iid, token)
                            if completed is not None:
                                await send({'type': 'state', 'session': completed})
                                return
                            await asyncio.sleep(0.05)
                    raise VoiceProtocolError('Время голосового интервью истекло.')

                tasks = [
                    asyncio.create_task(receive_client()),
                    asyncio.create_task(receive_stt()),
                    asyncio.create_task(receive_tts()),
                    asyncio.create_task(expire_at_deadline()),
                ]
                try:
                    finished, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in finished:
                        task.result()
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except WebSocketDisconnect:
            pass
        except ConnectionClosed as exc:
            failed = True
            LOGGER.warning('Yandex voice stream closed: code=%s reason=%s',
                           getattr(getattr(exc, 'rcvd', None), 'code', None),
                           _provider_close_reason(exc))
            try:
                await send({'type': 'error', 'message':
                            'Голосовой сервис прервал соединение. Пробуем подключиться снова.'})
            except (RuntimeError, WebSocketDisconnect):
                pass
        except (VoiceProtocolError, BudgetExceeded) as exc:
            failed = True
            message = 'Месячный лимит AI исчерпан.' if isinstance(exc, BudgetExceeded) else str(exc)
            try:
                await send({'type': 'error', 'message': message})
            except (RuntimeError, WebSocketDisconnect):
                pass
        except Exception as exc:
            failed = True
            LOGGER.warning('Voice runtime failed: %s', type(exc).__name__)
            try:
                await send({'type': 'error', 'message': 'Голосовое соединение прервалось. Ответы сохранены; подключитесь заново.'})
            except (RuntimeError, WebSocketDisconnect):
                pass
        finally:
            try:
                await spend.finish(uncertain=failed and connected)
            except Exception as exc:
                LOGGER.error('Voice budget settlement failed: %s', type(exc).__name__)
            if active.get(iid) is websocket:
                active.pop(iid, None)
            try:
                await websocket.close()
            except (RuntimeError, WebSocketDisconnect):
                pass
