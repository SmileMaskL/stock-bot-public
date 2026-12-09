"""Versioned review requirements; not a completion score or live permission.

These are open review requirements, not automatically observed failures.
Closing one requires reviewed evidence, not a larger database or passing CI.
"""
REVIEW_VERSION = '2026-12-09-v2'
SCORE_POLICY = {
    'version':'profitability-stability-v1',
    'scale_max':10,
    # User review goal only; never a measured score or automatic pass threshold.
    'desired_review_target_out_of_10':9.9,
    'weights':{'profitability':4, 'stability':4, 'execution_integration':2},
    'minimum_fraction_in_each_category':0.9,
    'user_loss_targets_pct':{'daily':0.5,'peak_drawdown':0.5},
    'profit_ceiling':None,
    'critical_gates':['net_out_of_sample_profitability', 'user_loss_limit_verified',
                      'order_reconciliation_and_recovery', 'live_session_integration',
                      'independent_monitoring'],
    'evidence_required':['source_commit', 'strategy_version', 'account_scope',
                         'observation_period', 'acceptance_criteria', 'reviewed_results'],
    'missing_evidence':'unmeasured_not_passed',
    'live_authorized':False,
    'meaning':'Internal acceptance rubric; not expected return, safety probability or profit guarantee',
}
REQUIREMENTS = (
    ('broker', '주문·체결 대사', '모의 DB만으로 증권사 주문별 일치를 입증할 수 없음',
     '매수·매도·부분체결·취소·응답 유실의 주문별 증권사 결과와 DB 일치 증거'),
    ('profitability', '전략 수익성', '개선 전략의 독립 검증 표본과 실제 비용 근거 부족',
     '전략 버전별 학습 외 기간 성과, 수수료·세금·슬리피지 차감 결과와 비교 기준'),
    ('risk', '손실 통제', '다양한 시장에서 손실 한도 준수 검증 미완료',
     '사용자 손실 허용치 확정 및 급락·갭·거래정지·미체결 상황의 노출/낙폭 검증'),
    ('recovery', '장애 복구', '가상 응답 테스트만으로 실제 서버 장애 동작을 확정할 수 없음',
     '중단/재시작·잠금·상태 저장 실패·응답 유실 후 중복 주문 없는 복구 기록'),
    ('hosting', '운영 환경', 'GitHub 예약 지연·누락과 독립 감시 공백을 해결하지 못함',
     '실전 운영 환경의 가동·독립 감시·복구·비용 한도 검증'),
    ('sessions', '시간외 실전 통합', '시간표는 계획 모듈이며 주문 실행 통합 미완료',
     '최신 API 지원 확인, 거래소별 시세/주문/취소/청산 및 세션 전환 대사 통합 검증'),
    ('approval', '실전 전환', '실전 계좌·자금 한도·사용자 최종 승인 미완료',
     '모의 기록과 분리된 계좌/DB/키, 확정 자금·손실 한도와 명시적 시작 승인'),
)


def assessment_requirements():
    return {
        'assessment_version': REVIEW_VERSION,
        'overall_score_out_of_10': None,
        'implementation_completion_pct': None,
        'score_status': 'unmeasured',
        'score_policy': SCORE_POLICY,
        'requirements': [dict(id=i, title=t, reason=r, acceptance=a, status='not_verified')
                         for i, t, r, a in REQUIREMENTS],
    }


def blocker_lines():
    return [
        '', '## 실전 전환 미완료 원인과 해소 조건', '',
        '종합 점수·제작 완성도: 미측정. 9.9/10 목표 충족은 미검증입니다.',
        f"개선 목표: {SCORE_POLICY['desired_review_target_out_of_10']:g}점 / {SCORE_POLICY['scale_max']:g}점. 실제 인수 기준별 근거와 종합 검토가 필요한 목표이며 현재 점수가 아닙니다.",
        '평가 배점: 수익성 4점 + 안정성 4점 + 실행 통합 2점. 내부 검토 기준이며 수익 보장이 아닙니다.',
        '기존 영역별 최소 기준 90%와 필수 검증 요건은 그대로 유지합니다. 표본 수·테스트 통과율이 99%여도 9.9점 달성을 뜻하지 않습니다. 사용자 실전 승인은 별도입니다.',
        '사용자 목표: 하루 손실·계좌 고점 대비 하락 각각 0.5% 이내, 수익 상한 없음. 목표 달성이나 체결 가격을 보장하지 않습니다.',
        '수익성: 비용 차감 독립 성과·비교 기준·비용 민감도·시장 환경별 재현성. 안정성: 계좌 낙폭·손실 한도·대사/복구·감시.',
        '아래는 검토가 필요한 항목이며 당일 장애 발생 목록이 아닙니다. 뉴스 수집·DB 증가·테스트 통과만으로 완료 처리하지 않습니다.',
        '', '| 항목 | 미완료 원인 | 해소에 필요한 근거 |', '| --- | --- | --- |',
        *[f'| {t} | {r} | {a} |' for _, t, r, a in REQUIREMENTS],
        '', f'평가 요구사항 버전: {REVIEW_VERSION}. 항목 개수를 완료율로 환산하지 않습니다.',
    ]
