"""시장 세션 시계 (미국 23시간 거래 / 국내 KRX·NXT).

- us_reference_session / research_context : 뉴스 분석용 참고 시각 (주문 권한과 무관)
- kr_session / us_trading_day               : 수동 주문 도구(order_cli.py)의 세션 판정

Source: https://www.nasdaq.com/23-5-trading (checked 2026-12-07).
Special holidays, early closes and halts must be verified separately.
여기 값은 '통상 주간 시간표'이며 임시 휴장·조기 폐장·거래정지·증권사 지원 여부를 보장하지 않는다.
최종 판단은 항상 증권사 서버의 주문 접수/거절 응답이다.
"""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
US_OVERNIGHT_START = datetime(2026, 12, 6, 21, tzinfo=ET)

# 미국 세션 이름 (us_reference_session 반환값 중 주문 가능한 것)
US_ORDER_SESSIONS = ("overnight", "pre_market", "regular", "after_market")

# 국내 세션 경계 (KST). NXT 메인마켓은 09:00:30 시작, 애프터마켓은 KRX 종가 단일가 종료 후 15:40 부터로 보수적으로 잡는다.
NXT_PRE = (time(8, 0), time(8, 50))
KR_REGULAR = (time(9, 0), time(15, 20))
NXT_MAIN = (time(9, 0, 30), time(15, 20))
KRX_CLOSE_AUCTION = (time(15, 20), time(15, 30))
NXT_AFTER = (time(15, 40), time(20, 0))
KR_ORDER_SESSIONS = ("nxt_pre", "regular", "nxt_after")


def kr_reference_sessions(now: datetime) -> dict[str, str]:
    """Venue-specific reference clock, never an order permission or live status.

    KRX after-market effective 2026-09-14; see MARKET_HOURS.md.
    Holidays, eligible instruments and broker/account capabilities are separate.
    Existing kr_session/order gates intentionally remain unchanged.
    """
    if now.tzinfo is None:
        raise ValueError("Timezone-aware datetime required")
    local = now.astimezone(KST)
    result = {"KRX": "closed", "NXT": "closed"}
    if local.weekday() >= 5:
        return result
    t = local.time()
    if time(9) <= t < time(15, 20):
        result["KRX"] = "regular"
    elif time(15, 20) <= t < time(15, 30):
        result["KRX"] = "closing_auction"
    elif time(15, 40) <= t < time(16):
        result["KRX"] = "closing_price"
    elif local.date() >= date(2026, 9, 14) and time(16) <= t < time(20):
        result["KRX"] = "after_market"
    if NXT_PRE[0] <= t < NXT_PRE[1]:
        result["NXT"] = "pre_market"
    elif NXT_MAIN[0] <= t < NXT_MAIN[1]:
        result["NXT"] = "regular"
    elif NXT_AFTER[0] <= t < NXT_AFTER[1]:
        result["NXT"] = "after_market"
    elif local.date() >= date(2026, 9, 14) and time(15, 30) <= t < time(15, 40):
        result["NXT"] = "opening_auction"
    return result


def us_reference_session(now: datetime) -> tuple[str, date]:
    """Return normal weekly session and ET trading date, NOT live market status."""
    if now.tzinfo is None:
        raise ValueError("Timezone-aware datetime required")
    local = now.astimezone(ET)
    t = local.time()
    trade_date = local.date() + timedelta(days=1) if t >= time(21) else local.date()
    if trade_date.weekday() >= 5:
        return "closed", trade_date
    if time(20) <= t < time(21):
        return "maintenance", trade_date
    if t >= time(21) or t < time(4):
        return ("overnight" if local >= US_OVERNIGHT_START else "closed"), trade_date
    if t < time(9, 30):
        return "pre_market", trade_date
    if t < time(16):
        return "regular", trade_date
    return "after_market", trade_date


def us_trading_day(d: date) -> bool | None:
    """NYSE 휴장일 여부. True=거래일, False=휴장, None=판정 불가(holidays 라이브러리에 NYSE 달력 없음)."""
    if d.weekday() >= 5:
        return False
    try:
        import holidays
        cal = holidays.financial_holidays("NYSE", years=d.year)
    except Exception:  # noqa: BLE001 - 달력을 못 구하면 '모름'으로 돌려 호출부가 결정
        return None
    return d not in cal


def kr_session(now: datetime) -> str:
    """국내 통상 세션 (요일만 반영, 공휴일은 호출부가 별도 확인).
    반환: nxt_pre / regular / krx_close_auction / nxt_after / closed"""
    if now.tzinfo is None:
        raise ValueError("Timezone-aware datetime required")
    local = now.astimezone(KST)
    if local.weekday() >= 5:
        return "closed"
    t = local.time()
    if NXT_PRE[0] <= t < NXT_PRE[1]:
        return "nxt_pre"
    if KR_REGULAR[0] <= t < KR_REGULAR[1]:
        return "regular"
    if KRX_CLOSE_AUCTION[0] <= t < KRX_CLOSE_AUCTION[1]:
        return "krx_close_auction"
    if NXT_AFTER[0] <= t < NXT_AFTER[1]:
        return "nxt_after"
    return "closed"


def research_context(now: datetime) -> str:
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    local = now.astimezone(ET)
    session, trade_date = us_reference_session(now)
    return (
        f"[국내 시장 시각 참고] KST {now.astimezone(KST):%Y-%m-%d %H:%M}, "
        f"통상 세션={kr_reference_sessions(now)}. 주문 가능 여부를 뜻하지 않는다.\n"
        f"[시장 시각 참고] 미국 동부 {local:%Y-%m-%d %H:%M %Z}, "
        f"통상 세션={session}, 미국 거래일={trade_date.isoformat()}.\n"
        "이는 주간 시간표 참고값이며 휴장일·조기폐장·거래정지를 반영한 실시간 개장 판정이 아니다. "
        "거래소 공식 공지로 당일 실제 운영 여부를 확인하라.\n"
        "미국 정규장 종가, 현재 야간/시간외 주가, 지수선물을 구분하고 각각 관측시각·시간대·출처 URL을 명시하라. "
        "야간 개별주식 가격을 공식 지수 종가처럼 쓰지 마라. 지연 시세·이전 거래일 자료는 표시하라.\n"
        "한국 KRX/NXT의 당일 휴장·특별 개장시간·세션 변경도 공식 공지로 확인하라. "
        "거래소 운영시간과 증권사 API/모의투자 지원시간은 별개다. "
        "이 봇의 자동매매 루프는 국내 정규장 전용이며, 미국/NXT 주문은 사람이 직접 실행하는 수동 주문 도구로만 가능하다.\n"
        "뉴스의 게시일과 실제 사건일을 구분하고 미래 예정 이벤트를 이미 발생한 것처럼 쓰지 마라. "
        "최신 수치를 확인하지 못하면 미확인으로 표시하고 확신도를 낮춰라."
    )
