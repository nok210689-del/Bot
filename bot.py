
import os
import json
import asyncio
import time

from contextlib import asynccontextmanager
from urllib.parse import urlencode

import discord
import uvicorn

from discord.ext import commands
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from config import (
    TOKEN,
    GUILD_ID,
    GITHUB_BASE_URL,
    NOTICE_CHANNEL_ID,
)

from reservation import (
    ReservationView,
)

from application import (
    set_bot,
    process_application,
    save_inviter,
    save_invite,
    claim_deleted_invite,
)

from message_forward import (
    setup_message_forward,
)


# ==========================================
# 패널 명령어 사용 권한
# ==========================================

PANEL_OWNER_ID = 218196720058630147


# ==========================================
# 초대 API 설정
# ==========================================

INVITE_FETCH_MIN_INTERVAL = 3.0
INVITE_RETRY_DELAY = 2.5
INVITE_MAX_ATTEMPTS = 2
INVITE_DEFAULT_BLOCK_TIME = 60.0


# ==========================================
# 지원서 데이터 모델
# ==========================================

class ApplyData(BaseModel):

    discord_id: str
    nickname: str
    role_type: str
    job: str
    apply_date: str

    level: int = Field(ge=1, le=200)


# ==========================================
# Discord 봇 설정
# ==========================================

intents = discord.Intents.default()

intents.members = True
intents.message_content = True
intents.invites = True
intents.guild_reactions = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
)

set_bot(bot)

setup_message_forward(bot)


# ==========================================
# 초대 기록 캐시 및 잠금
# ==========================================

invite_cache = {}

invite_lock = asyncio.Lock()
invite_api_lock = asyncio.Lock()

invite_blocked_until = 0.0
last_invite_fetch_at = 0.0

views_registered = False


# ==========================================
# 봇 실행 상태
# ==========================================

bot_start_error = None
bot_shutdown_started = False


# ==========================================
# Discord HTTP 오류 상세 진단
# ==========================================

def log_discord_http_error(e):

    response = getattr(
        e,
        "response",
        None,
    )

    headers = getattr(
        response,
        "headers",
        {},
    ) or {}

    body = getattr(
        e,
        "text",
        str(e),
    )

    print("\n" + "=" * 55)
    print("[Discord API 상세 진단]")

    print(
        f"예외 유형: {type(e).__name__}"
    )

    print(
        f"HTTP 상태: {getattr(e, 'status', None)}"
    )

    print(
        f"Discord 오류 코드: "
        f"{getattr(e, 'code', None)}"
    )

    print(
        f"응답 내용: {body}"
    )

    if response is not None:

        print(
            f"응답 사유: "
            f"{getattr(response, 'reason', None)}"
        )

        print(
            f"요청 주소: "
            f"{getattr(response, 'url', None)}"
        )

    # 응답 헤더 출력
    header_names = (
        "Retry-After",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "X-RateLimit-Reset-After",
        "X-RateLimit-Bucket",
        "X-RateLimit-Scope",
        "X-RateLimit-Global",
        "CF-Ray",
        "Server",
        "Date",
    )

    print("\n[응답 헤더]")

    for name in header_names:

        value = headers.get(name)

        if value is not None:
            print(f"{name}: {value}")

    # JSON 응답 분석
    try:

        data = (
            body
            if isinstance(body, dict)
            else json.loads(body)
        )

    except (TypeError, ValueError):

        data = {}

    if isinstance(data, dict):

        print("\n[JSON 응답 데이터]")

        for key in (
            "message",
            "retry_after",
            "global",
            "code",
        ):

            if key in data:
                print(f"{key}: {data[key]}")

        retry_after = data.get("retry_after")

        if retry_after is not None:

            print(
                f"[진단] Discord 재시도 대기 시간: "
                f"{retry_after}초"
            )

        global_limit = data.get("global")

        if global_limit is not None:

            print(
                f"[진단] Global 제한 여부: "
                f"{global_limit}"
            )

    # 제한 유형 추정
    scope = headers.get(
        "X-RateLimit-Scope"
    )

    global_header = headers.get(
        "X-RateLimit-Global"
    )

    print("\n[제한 유형 판별]")

    if scope == "global" or str(global_header).lower() == "true":

        print(
            "[진단 결과] Discord 봇의 Global Rate Limit"
        )

    elif scope == "user":

        print(
            "[진단 결과] Discord 인증 주체의 Route 제한"
        )

    elif scope == "shared":

        print(
            "[진단 결과] Discord 공유 리소스 제한"
        )

    elif getattr(e, "status", None) == 429:

        print(
            "[진단 결과] 429 발생. "
            "응답 헤더만으로 제한 유형 확정 불가"
        )

    if headers.get("CF-Ray"):

        print(
            "[Cloudflare] CF-Ray 응답 식별자 확인됨"
        )

        print(
            "[주의] CF-Ray 존재만으로 IP 차단이 "
            "확정되는 것은 아닙니다."
        )

    print("=" * 55 + "\n")


# ==========================================
# 초대 API 차단 시간 확인
# ==========================================

def is_invite_api_blocked():

    return time.monotonic() < invite_blocked_until


# ==========================================
# 초대 API 429 차단 시간 설정
# ==========================================

def set_invite_api_block(retry_after=None):

    global invite_blocked_until

    if retry_after is None:
        retry_after = INVITE_DEFAULT_BLOCK_TIME

    try:

        retry_after = float(retry_after)

    except (TypeError, ValueError):

        retry_after = INVITE_DEFAULT_BLOCK_TIME

    retry_after = max(retry_after, 5.0)

    invite_blocked_until = max(
        invite_blocked_until,
        time.monotonic() + retry_after,
    )

    print(
        f"[초대 API 차단] "
        f"{retry_after:.1f}초 동안 조회 중단"
    )


# ==========================================
# Discord 429 재시도 시간 확인
# ==========================================

def get_retry_after(error):

    retry_after = getattr(
        error,
        "retry_after",
        None,
    )

    if retry_after is not None:
        return retry_after

    response = getattr(
        error,
        "response",
        None,
    )

    headers = getattr(
        response,
        "headers",
        {},
    ) or {}

    value = headers.get("Retry-After")

    if value is not None:

        try:
            return float(value)

        except (TypeError, ValueError):
            pass

    body = getattr(
        error,
        "text",
        None,
    )

    try:

        data = json.loads(body)

        return data.get("retry_after")

    except (TypeError, ValueError, AttributeError):

        return None


# ==========================================
# 초대 API 조회
# ==========================================

async def fetch_invites(guild):

    global last_invite_fetch_at

    async with invite_api_lock:

        if is_invite_api_blocked():

            remaining = (
                invite_blocked_until
                - time.monotonic()
            )

            print(
                f"[초대 조회 대기] "
                f"429 차단 중 "
                f"({remaining:.1f}초 남음)"
            )

            return None

        elapsed = (
            time.monotonic()
            - last_invite_fetch_at
        )

        wait_time = (
            INVITE_FETCH_MIN_INTERVAL
            - elapsed
        )

        if wait_time > 0:
            await asyncio.sleep(wait_time)

        if is_invite_api_blocked():
            return None

        last_invite_fetch_at = time.monotonic()

        try:

            invites = await guild.invites()

            print(
                f"[초대 API] 조회 성공 "
                f"- {len(invites)}개"
            )

            return invites

        except discord.Forbidden as e:

            print(
                "[초대 조회 오류] "
                "초대 조회 권한이 없습니다."
            )

            log_discord_http_error(e)

        except discord.HTTPException as e:

            print(
                f"[초대 조회 오류] "
                f"상태={e.status} "
                f"/ 코드={getattr(e, 'code', None)} "
                f"/ 내용={e}"
            )

            log_discord_http_error(e)

            if e.status == 429:

                retry_after = get_retry_after(e)

                set_invite_api_block(
                    retry_after
                )

        except asyncio.CancelledError:

            raise

        except Exception as e:

            print(
                f"[초대 조회 예외] "
                f"{type(e).__name__}: {e}"
            )

        return None


# ==========================================
# 초대 링크 갱신
# ==========================================

async def refresh_invites(guild):

    invites = await fetch_invites(guild)

    if invites is None:
        return False

    current = {}

    for invite in invites:

        current[invite.code] = (
            invite.uses or 0
        )

        inviter_id = (
            invite.inviter.id
            if invite.inviter
            else None
        )

        save_invite(
            guild_id=guild.id,
            code=invite.code,
            inviter_id=inviter_id,
            max_uses=invite.max_uses,
            uses=invite.uses or 0,
        )

    invite_cache[guild.id] = current

    print(
        f"[초대 추적] "
        f"초대 링크 {len(invites)}개 확인"
    )

    return True


# ==========================================
# 초대 링크 생성 감지
# ==========================================

@bot.event
async def on_invite_create(invite):

    if invite.guild is None:

        print("[초대 생성 오류] 서버 정보 없음")
        return

    print(
        f"[초대 생성 이벤트 수신] "
        f"code={invite.code} / "
        f"guild={invite.guild.id} / "
        f"inviter={invite.inviter}"
    )

    inviter_id = (
        invite.inviter.id
        if invite.inviter
        else None
    )

    success = save_invite(
        guild_id=invite.guild.id,
        code=invite.code,
        inviter_id=inviter_id,
        max_uses=invite.max_uses,
        uses=invite.uses or 0,
    )

    if success:

        async with invite_lock:

            cache = invite_cache.setdefault(
                invite.guild.id,
                {},
            )

            cache[invite.code] = (
                invite.uses or 0
            )

        print(
            f"[초대 생성 기록 완료] "
            f"{invite.code} / {inviter_id}"
        )

    else:

        print(
            f"[초대 생성 기록 실패] {invite.code}"
        )


# ==========================================
# 초대 링크 삭제 감지
# ==========================================

@bot.event
async def on_invite_delete(invite):

    if invite.guild is None:
        return

    async with invite_lock:

        cache = invite_cache.get(
            invite.guild.id,
            {},
        )

        cache.pop(invite.code, None)

    print(
        f"[초대 삭제] {invite.code} "
        "- DB 기록 보존"
    )


# ==========================================
# 초대자 확인
# ==========================================

async def detect_used_invite(guild, member_id):

    if guild.id not in invite_cache:

        print(
            "[초대 추적] "
            "초대 캐시가 없어 확인을 중단합니다."
        )

        return None

    old_invites = invite_cache.get(
        guild.id,
        {},
    ).copy()

    for attempt in range(INVITE_MAX_ATTEMPTS):

        new_invites = await fetch_invites(guild)

        if new_invites is None:
            return None

        current_invites = {
            invite.code: invite.uses or 0
            for invite in new_invites
        }

        used_invites = [
            invite
            for invite in new_invites
            if (invite.uses or 0)
            > old_invites.get(invite.code, 0)
        ]

        if len(used_invites) == 1:

            used = used_invites[0]

            inviter_id = (
                used.inviter.id
                if used.inviter
                else None
            )

            invite_cache[guild.id] = (
                current_invites
            )

            if inviter_id is not None:
                return inviter_id

        elif len(used_invites) > 1:

            print(
                "[초대 추적] "
                "여러 초대 링크 사용 감지"
            )

            invite_cache[guild.id] = (
                current_invites
            )

            return None

        deleted_codes = (
            set(old_invites)
            - set(current_invites)
        )

        if deleted_codes:

            inviter_id = claim_deleted_invite(
                guild.id,
                list(deleted_codes),
                member_id,
            )

            if inviter_id is not None:

                invite_cache[guild.id] = (
                    current_invites
                )

                print(
                    "[초대 추적] "
                    "삭제된 초대 링크와 입장자 연결 성공"
                )

                return inviter_id

        invite_cache[guild.id] = (
            current_invites
        )

        print(
            f"[초대 추적] "
            f"사용 횟수 갱신 대기 "
            f"({attempt + 1}/{INVITE_MAX_ATTEMPTS})"
        )

        if attempt < INVITE_MAX_ATTEMPTS - 1:

            await asyncio.sleep(
                INVITE_RETRY_DELAY
            )

    return None


# ==========================================
# 지원서 작성 버튼
# ==========================================

class ApplyView(discord.ui.View):

    def __init__(self):

        super().__init__(
            timeout=None
        )

    @discord.ui.button(
        label="📝 지원서 작성",
        style=discord.ButtonStyle.primary,
        custom_id="persistent_apply_button",
    )
    async def apply_callback(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):

        await interaction.response.defer(
            ephemeral=True,
        )

        params = urlencode({
            "discord_id": str(interaction.user.id)
        })

        apply_url = (
            f"{GITHUB_BASE_URL.rstrip('/')}/"
            f"?{params}"
        )

        view = discord.ui.View()

        view.add_item(
            discord.ui.Button(
                label="지원서 작성 페이지 열기",
                style=discord.ButtonStyle.link,
                url=apply_url,
            )
        )

        await interaction.followup.send(
            "아래 버튼을 눌러 지원서를 작성해 주세요.",
            view=view,
            ephemeral=True,
        )


# ==========================================
# 봇 준비 완료
# ==========================================

@bot.event
async def on_ready():

    global views_registered

    print("=" * 40)

    print(
        f"[Discord.py 버전] "
        f"{discord.__version__}"
    )

    print(
        f"[초대 인텐트 활성화] "
        f"{bot.intents.invites}"
    )

    print(
        f"[멤버 인텐트 활성화] "
        f"{bot.intents.members}"
    )

    print(
        f"[반응 인텐트 활성화] "
        f"{bot.intents.guild_reactions}"
    )

    print(
        f"[Gateway 인텐트 값] "
        f"{bot.intents.value}"
    )

    print(
        f"[초대 이벤트 핸들러 등록] "
        f"{callable(getattr(bot, 'on_invite_create', None))}"
    )

    print(f"Discord 로그인 완료: {bot.user}")
    print(f"서버 ID: {GUILD_ID}")

    print("=" * 40)

    if not views_registered:

        bot.add_view(ApplyView())
        bot.add_view(ReservationView())

        views_registered = True

        print("[완료] 지원서 버튼 등록")
        print("[완료] 예약현황 버튼 등록")

    guild = bot.get_guild(GUILD_ID)

    if guild is None:

        print(
            "[초대 추적] "
            "대상 서버를 찾을 수 없습니다."
        )

        return

    if guild.id in invite_cache:

        print(
            "[초대 추적] "
            "기존 캐시 유지"
        )

        return

    async with invite_lock:

        if guild.id not in invite_cache:

            await refresh_invites(guild)


# ==========================================
# 멤버 입장 및 초대한 사람 확인
# ==========================================

@bot.event
async def on_member_join(member):

    if member.guild.id != GUILD_ID:
        return

    print(
        f"[입장 감지] "
        f"{member} ({member.id})"
    )

    async with invite_lock:

        inviter_id = await detect_used_invite(
            member.guild,
            member.id,
        )

        if inviter_id is None:

            print(
                f"[입장] {member} ({member.id}) "
                "- 초대자 확인 불가"
            )

            return

        save_inviter(
            member.id,
            inviter_id,
        )

        inviter = bot.get_user(inviter_id)

        print(
            f"[초대 기록 완료] "
            f"입장자: {member} ({member.id})"
        )

        print(
            f"[초대한 사람] "
            f"{inviter or inviter_id} "
            f"({inviter_id})"
        )


# ==========================================
# 지원 패널 명령어
# ==========================================

@bot.command(name="패널")
async def panel_command(ctx):

    if ctx.author.id != PANEL_OWNER_ID:

        await ctx.reply(
            "패널 명령어 사용 권한이 없습니다."
        )

        return

    embed = discord.Embed(
        title="🍁 RICE 공대 지원 접수처",
        description=(
            "메이플랜드 RICE 공대 손님 및 용병 지원 접수처입니다.\n\n"
            "👥 **손님 지원**\n"
            f"<#{NOTICE_CHANNEL_ID}> 채널에서 "
            "환불 및 주의사항을 반드시 확인해 주세요.\n\n"
            "⚔️ **용병 지원**\n"
            "지원서 제출 후 관리자 승인을 기다려 주세요.\n"
            "승인 완료 시 규칙 채널을 안내해 드립니다.\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "📝 **지원서 작성**\n"
            "아래 버튼을 눌러 지원서를 작성해 주세요.\n\n"
            "⚠️ **버튼이 작동하지 않나요?**\n"
            "예약 문의는 예약 안내를 받으신 담당자 "
            "또는 아래 담당자에게 DM으로 문의해 주세요.\n"
            f"[📩 공대 담당자에게 DM 보내기]"
            f"(https://discord.com/users/{PANEL_OWNER_ID})"
        ),
        color=0x5865F2,
    )

    await ctx.send(
        embed=embed,
        view=ApplyView(),
    )


# ==========================================
# Discord 봇 실행 및 상세 오류 진단
# ==========================================

async def run_discord_bot():

    global bot_start_error

    print("[서버] Discord 봇 연결 시도")
    print(f"[Discord.py 버전] {discord.__version__}")

    try:

        await bot.start(
            TOKEN,
            reconnect=False,
        )

        print("[서버] Discord 봇 정상 종료")

    except asyncio.CancelledError:

        print("[서버] Discord 봇 실행 취소")
        raise

    except discord.LoginFailure as e:

        bot_start_error = e

        print("=" * 55)
        print("[Discord 로그인 실패]")
        print(f"오류 유형: {type(e).__name__}")
        print(f"오류 내용: {e}")
        print("=" * 55)

    except discord.HTTPException as e:

        bot_start_error = e

        log_discord_http_error(e)

        if e.status == 429:

            print(
                "[Discord 429] "
                "자동 재로그인을 하지 않습니다."
            )

    except Exception as e:

        bot_start_error = e

        print("=" * 55)
        print("[Discord 봇 실행 예외]")
        print(f"예외 유형: {type(e).__name__}")
        print(f"오류 내용: {e}")
        print("=" * 55)

        import traceback

        traceback.print_exc()

    finally:

        if not bot.is_closed():

            try:

                await bot.close()

                print(
                    "[서버] Discord 봇 세션 정리 완료"
                )

            except Exception as e:

                print(
                    f"[봇 세션 정리 오류] "
                    f"{type(e).__name__}: {e}"
                )

        print("[서버] Discord 봇 실행 종료")


# ==========================================
# FastAPI 설정 및 봇 종료 관리
# ==========================================

@asynccontextmanager
async def lifespan(app: FastAPI):

    global bot_shutdown_started

    bot_shutdown_started = False

    print("[서버] Discord 봇 시작")

    bot_task = asyncio.create_task(
        run_discord_bot(),
        name="discord-bot-task",
    )

    try:

        yield

    finally:

        if bot_shutdown_started:
            return

        bot_shutdown_started = True

        print(
            "[서버] Discord 봇 종료 중..."
        )

        if not bot_task.done():
            bot_task.cancel()

        results = await asyncio.gather(
            bot_task,
            return_exceptions=True,
        )

        for result in results:

            if isinstance(result, BaseException):

                if isinstance(
                    result,
                    asyncio.CancelledError,
                ):
                    continue

                print(
                    f"[봇 태스크 종료 오류] "
                    f"{type(result).__name__}: {result}"
                )

        if not bot.is_closed():

            try:

                await bot.close()

                print(
                    "[서버] Discord 봇 세션 정리 완료"
                )

            except Exception as e:

                print(
                    f"[봇 종료 오류] "
                    f"{type(e).__name__}: {e}"
                )

        print(
            "[서버] Discord 봇 완전 종료 완료"
        )


app = FastAPI(
    lifespan=lifespan,
)


# ==========================================
# CORS 설정
# ==========================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==========================================
# UptimeRobot 상태 확인
# ==========================================

@app.get("/")
@app.head("/")
async def health_check():

    return {
        "status": "ok"
    }


# ==========================================
# Discord 봇 실제 연결 상태 확인
# ==========================================

@app.head("/bot-health")
@app.get("/bot-health")
async def bot_health_check():

    if (
        bot.is_ready()
        and not bot.is_closed()
        and bot_start_error is None
    ):

        return {
            "status": "online",
            "bot": str(bot.user),
        }

    print(
        "[상태 확인] Discord 봇 오프라인 감지"
    )

    raise HTTPException(
        status_code=503,
        detail="Discord bot is offline",
    )


# ==========================================
# 지원서 접수 API
# ==========================================

@app.post("/api/apply")
async def apply_application(data: ApplyData):

    try:

        result = await process_application(data)

        return result

    except ValueError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e),
        )

    except HTTPException:

        raise

    except Exception as e:

        print(
            f"[지원서 처리 오류] "
            f"{type(e).__name__}: {e}"
        )

        raise HTTPException(
            status_code=500,
            detail="지원서 처리 중 오류가 발생했습니다.",
        )


# ==========================================
# 서버 실행
# ==========================================

if __name__ == "__main__":

    port = int(
        os.environ.get("PORT", 10000)
    )

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        timeout_keep_alive=75,
        workers=1,
    )
